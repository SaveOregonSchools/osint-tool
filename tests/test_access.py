"""Owner and transport invariants that also run without a UserMgr installation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4
import io
import os
import sqlite3
import subprocess

import pytest

import app
import common
import job_queue
import osint_common
import workspaces as ws
from providers import browsertrix_archive as crawler
from queries import linkedin_evidence_capture_v1 as evidence
from queries import linkedin_profile_collector_v1 as profiles
from queries import social_media_archive as archive


@pytest.fixture()
def root(tmp_path):
    root = tmp_path / "workspaces"
    ws.initialize(root)
    return root


def scope_for(directory):
    actor = SimpleNamespace(user_id=directory.name, session_id="x" * 43, role="User")
    return ws.Scope(directory, actor, SimpleNamespace(is_active=lambda identity: identity == actor))


def test_standalone_requires_an_explicit_mode_and_local_peer(monkeypatch):
    assert app.app.config["OSINT_ACCESS_MODE"] == "standalone"
    with app.app.test_client() as client:
        assert client.get("/").status_code == 200
        assert client.get("/", headers={"X-UserMgr-Role": "Admin"}).status_code == 403
        assert client.get("/", base_url="http://public.example").status_code == 403
        assert client.get("/", environ_overrides={"REMOTE_ADDR": "192.0.2.1"}).status_code == 403
        assert client.post("/refresh").status_code == 403
        with client.session_transaction() as state:
            token = state["csrf"]
        assert client.post("/run", headers={"Origin": "https://other.example"},
                           data={"csrf": token}).status_code == 403
    monkeypatch.delenv("OSINT_ACCESS_MODE")
    with pytest.raises(ValueError):
        app.create_app()
    monkeypatch.setenv("OSINT_ACCESS_MODE", "user-mgr")
    with pytest.raises(ValueError):
        app.create_app()
    monkeypatch.setenv("OSINT_ACCESS_MODE", "usermgr")
    monkeypatch.delenv("OSINT_RECHECK_KEY_FILE", raising=False)
    with pytest.raises((ImportError, KeyError, ValueError)):
        app.create_app()
    with pytest.raises(ws.WorkspaceError):
        job_queue.list_jobs()


def test_concurrent_provision_and_recreated_name(root):
    uid = str(uuid4())
    with ThreadPoolExecutor(8) as pool:
        assert len(set(pool.map(lambda _: ws.provision(root, uid), range(20)))) == 1
    directory = ws.lookup(root, uid)
    (directory / "evidence").write_bytes(b"original")
    assert (ws.provision(root, uid) / "evidence").read_bytes() == b"original"
    fresh = ws.provision(root, str(uuid4()))
    assert not (fresh / "evidence").exists()
    assert set(ws.audit(root)) == {directory, fresh}
    with pytest.raises(ws.WorkspaceError):
        ws.initialize(root)


@pytest.mark.parametrize("damage", ["owner", "directory", "index", "orphan", "marker"])
def test_broken_mapping_never_replaces_evidence(root, damage):
    uid = str(uuid4())
    directory = ws.provision(root, uid)
    original = directory / "evidence.txt"
    original.write_text("untouched")
    if damage == "owner":
        with closing(sqlite3.connect(root / "owners.sqlite")) as db, db:
            db.execute("DELETE FROM owners")
    elif damage == "directory":
        directory.rename(root / "preserved")
        original = root / "preserved/evidence.txt"
    elif damage == "index":
        (root / "owners.sqlite").rename(root / "saved-index")
    elif damage == "orphan":
        uid = str(uuid4())
        (directory.parent / uid).mkdir(mode=0o700)
    else:
        (directory / ".owner").write_text("mismatch")
    with pytest.raises(ws.WorkspaceError):
        ws.provision(root, uid)
    assert original.read_text() == "untouched"


def test_simultaneous_query_job_and_browser_storage(root):
    owners = [ws.provision(root, str(uuid4())) for _ in range(2)]
    job_queue.register_job_handler("test.private", lambda *_: {})
    def write(directory):
        with ws.using(scope_for(directory)):
            with closing(osint_common.connect_cache()) as db:
                osint_common.start_query_run(db, "fixture", "module",
                                             {"query": directory.name, "access_token": "hidden"})
            profiles.init_db()
            evidence.init_storage()
            path = archive._profile_path({"profile_filename": "browser.tar.gz"})
            path.parent.mkdir(parents=True)
            path.write_text(directory.name)
            return job_queue.enqueue_job(module_key="fixture", handler_key="test.private",
                                         label="private", payload={}, start_worker_now=False)
    with ThreadPoolExecutor(2) as pool:
        keys = list(pool.map(write, owners))
    for index, directory in enumerate(owners):
        with ws.using(scope_for(directory)):
            assert job_queue.get_job(keys[1-index]) is None
            assert job_queue.get_job(keys[index])["status"] == "queued"
            assert not job_queue._worker_thread
            assert (directory / "linkedin_browser_profile").is_dir()
            assert (directory / "linkedin_evidence_capture_v1/browser_profile").is_dir()
            assert archive._profile_path({"profile_filename": "browser.tar.gz"}).read_text() == directory.name
            with closing(osint_common.connect_cache()) as db:
                params, = db.execute("SELECT params_json FROM query_runs").fetchall()
                assert directory.name in params[0] and "hidden" not in params[0]
                assert owners[1-index].name not in params[0]
            with pytest.raises(ValueError):
                archive._profile_path({"profile_filename": "../other.tar.gz"})
            with pytest.raises(ValueError):
                archive._image({"browsertrix_image": "wrong/image:latest"})
            with pytest.raises(ValueError):
                common.protected_linkedin_url("https://example.org/in/linkedin.com/")


def test_download_only_accepts_own_recorded_archive(root):
    owner, other = [ws.provision(root, str(uuid4())) for _ in range(2)]
    def download(target):
        return app._job_download_path({"status": "completed", "module_key": "social_media_archive",
                                       "result": {"wacz_path": str(target)}})
    foreign = other / "social_media_archive/runs/a.wacz"
    foreign.parent.mkdir(parents=True)
    foreign.write_bytes(b"other")
    local = owner / "social_media_archive/runs/a.wacz"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"own")
    with ws.using(scope_for(owner)):
        assert download(local) == local
        assert download(foreign) is None
        assert download(owner / ".owner") is None
        assert download(f"../../{other.name}/social_media_archive/runs/a.wacz") is None
        if os.name == "posix":
            alias = local.with_name("link.wacz")
            alias.symlink_to(foreign)
            assert download(alias) is None
            with pytest.raises(ws.WorkspaceError):
                ws.private_path("social_media_archive/runs/link.wacz")


def test_revocation_stops_crawler_and_latches_failure(root, monkeypatch):
    scope = scope_for(ws.provision(root, str(uuid4())))
    calls = []
    class Process:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def communicate(self, timeout):
            scope.checker.is_active = lambda actor: False
            raise subprocess.TimeoutExpired("synthetic", timeout)
        def poll(self):
            return 1
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: Process())
    monkeypatch.setattr(crawler, "_stop_container", lambda exe, name: calls.append((exe, name)))
    with ws.using(scope):
        with pytest.raises(ws.AccessLost):
            crawler._run_container(["docker", "run", "--name", "fixture"],
                                   capture_output=True, timeout=60, check=False)
        assert calls == [("docker", "fixture")]
        scope.checker.is_active = lambda actor: True
        with pytest.raises(ws.AccessLost):
            ws.checkpoint()


def test_automation_cannot_read_interactive_jobs(monkeypatch):
    monkeypatch.setenv("OSINT_AUTOMATION_API_TOKEN", "synthetic")
    monkeypatch.setattr(app, "get_job", lambda key: {"module_key": "social_media_archive",
                                                     "automation": False, "status": "completed"})
    client = app.app.test_client()
    path = "/api/v1/social-profile-jobs/test"
    headers = {"Authorization": "Bearer synthetic"}
    assert client.get(path).status_code == 401
    for suffix in ("", "/content", "/media/image.png"):
        assert client.get(path + suffix, headers=headers).status_code == 404
    assert client.post("/api/v1/social-profile-jobs", json={},
                       headers={**headers, "Origin": "http://localhost"}).status_code == 403


def test_evidence_checkbox_works_without_inline_javascript():
    assert evidence._checkbox({"capture__present": "1"}, "capture") is False
    assert evidence._checkbox({"capture__present": "1", "capture__checkbox": "1"}, "capture") is True
    assert "onchange=" not in evidence._checkbox_input({}, "capture", "Capture")


def test_profile_collector_reads_uploaded_csv():
    data = b"person_name,linkedin_url\nExample,https://www.linkedin.com/in/example/\n"
    form = {"_files": {"linkedin_csv_file": io.BytesIO(data)}}
    assert profiles.parse_targets(profiles._csv_text_from_form(form))[0].input_name == "Example"

def test_unrestricted_launcher_rejects_protected_files(root, monkeypatch):
    owner = ws.provision(root, str(uuid4()))
    monkeypatch.setenv("OSINT_JOB_DB_PATH", str(owner / "job_queue.sqlite"))
    with pytest.raises(ws.WorkspaceError):
        app.create_app()
