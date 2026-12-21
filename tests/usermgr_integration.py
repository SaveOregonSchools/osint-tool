"""Explicit CI target. Requires the real pinned client and UserMgr server.

Use disposable SQLCipher, temporary key files, and both WSGI applications.
Only the TLS transport, OS socket metadata and proxy forwarding are simulated.
"""
from __future__ import annotations

import io
import json
import os
import re
import secrets
import socket
from types import SimpleNamespace

import pyotp
import pytest
import usermgr
import usermgr_client
from usermgr.apps import reserve
from usermgr.auth import hasher
from usermgr.recheck import issue_key
from usermgr.store import Store, create_user, keygen

import access
import app
import job_queue
import osint_worker
import register_osint
import workspaces as ws

HOST = "manager.example.test"
MANAGER = "https://" + HOST
ORIGIN = MANAGER + ":9442"
MOUNT = "/osint/"


def csrf(page):
    assert page.status_code == 200
    return re.search(r'name="csrf" value="([^"]+)"', page.text)[1]


def submit(client, route, form, **fields):
    result = client.post("/usermgr/" + route, headers={"Origin": MANAGER},
                         data={"csrf": csrf(form), **fields})
    assert result.status_code == 303
    return result


def signed_in(manager, username, password, factor):
    browser = manager.test_client()
    page = browser.get("/usermgr/login")
    assert 'name="otp"' not in page.text
    redirect = submit(browser, "login", page, username=username, password=password)
    if factor:
        assert redirect.location == "/usermgr/login/code"
        assert browser.get("/usermgr/").location == "/usermgr/login"
        assert browser.get_cookie(usermgr.SCOPED_COOKIE, domain=HOST, path=MOUNT) is None
        challenge = browser.get(redirect.location)
        assert 'name="otp"' in challenge.text and 'name="password"' not in challenge.text
        redirect = submit(browser, "login/code", challenge, otp=pyotp.TOTP(factor).now())
    assert redirect.location == "/usermgr/"
    return browser


def transport(manager):
    class Connection:
        offline = False

        def __init__(self, host, port, *, timeout, context):
            assert (host, port) == (HOST, 443) and context.check_hostname and timeout <= 10

        def request(self, method, path, body, headers):
            assert method == "POST" and "Cookie" not in headers
            assert path in {"/usermgr/api/register", "/usermgr/api/revalidate"}
            if self.offline:
                raise TimeoutError
            response = manager.test_client(use_cookies=False).post(
                path, base_url=MANAGER, headers=headers, data=body)
            self.response = SimpleNamespace(status=response.status_code, getheader=response.headers.get,
                                            read=lambda length: response.data[:length])

        def getresponse(self):
            return self.response

        def close(self):
            pass
    return Connection


def check(browser, path="/"):
    cookie = browser.get_cookie(usermgr.SCOPED_COOKIE, domain=HOST, path=MOUNT)
    return browser.application.test_client(use_cookies=False).get(
        "/internal/check/osint", headers={
            "Cookie": usermgr.SCOPED_COOKIE + "=" + (cookie.value if cookie else ""),
            "X-Original-URI": "/osint" + path,
        })


@pytest.fixture()
def site(monkeypatch, tmp_path):
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)
    root = tmp_path / "workspaces"
    ws.initialize(root)
    (tmp_path / "maintenance.lock").touch()
    monkeypatch.setenv("OSINT_ACCESS_MODE", "usermgr")
    monkeypatch.setenv("OSINT_WORKSPACE_ROOT", str(root))
    monkeypatch.setenv("USERMGR_ORIGIN", MANAGER)
    monkeypatch.setenv("OSINT_ORIGIN", ORIGIN)
    monkeypatch.setenv("USERMGR_APP_PORTS", json.dumps({MOUNT: 9442}))
    recheck = tmp_path / "keys" / "recheck"
    monkeypatch.setenv("USERMGR_RECHECK_HASHES", issue_key("osint", recheck))
    monkeypatch.setenv("OSINT_RECHECK_KEY_FILE", str(recheck))
    for name in ("PROXY", "SIGNING"):
        key = tmp_path / name
        key.write_text(secrets.token_urlsafe(32), encoding="ascii")
        key.chmod(0o600)
        monkeypatch.setenv("OSINT_" + name + "_KEY_FILE", str(key))
    if os.name != "posix":
        # Windows does not have the Gunicorn Linux peer or flock API.
        monkeypatch.setattr(socket, "AF_UNIX", 1, raising=False)
        monkeypatch.setattr(access, "acquire", lambda state: None if (state / "paused").exists()
                            else (state / "maintenance.lock").open("rb"))
    master = tmp_path / "keys" / "master"
    keygen(master)
    store = Store(tmp_path / "manager" / "test.db", master)
    operator, _ = store.initialize("operator")
    logins = {}
    with store.transaction() as db:
        reader, _ = create_user(db, "reader")
        admin, _ = create_user(db, "reviewer")
        invitation = reserve(db, "osint", MOUNT)
        for uid, name in ((operator, "operator"), (reader, "reader"), (admin, "reviewer")):
            password = secrets.token_urlsafe(32)
            factor = "" if uid == reader else pyotp.random_base32()
            logins[uid] = (name, password, factor)
            db.execute("UPDATE users SET password=?,factor=?,invitation=NULL,expires=NULL WHERE id=?",
                       (hasher.hash(password), factor, uid))
    manager = usermgr.create_app(store, MANAGER)
    manager.config.update(TESTING=True, SERVER_NAME=HOST, PREFERRED_URL_SCHEME="https")
    connection = transport(manager)
    monkeypatch.setattr(usermgr_client, "HTTPSConnection", connection)
    assert register_osint.register(MANAGER, invitation)["status"] == "pending"
    assert check(manager.test_client()).status_code == 403
    operator_ui = signed_in(manager, *logins[operator])
    page = operator_ui.get("/usermgr/")
    submit(operator_ui, "apps/osint", page, action="approve")
    assert check(manager.test_client()).status_code == 401
    assert operator_ui.get("/usermgr/launch/osint").status_code == 403
    submit(operator_ui, "users/" + reader, page, action="save", version=1, grant="osint")
    submit(operator_ui, "users/" + admin, page, action="save", version=1, grant="osint", role_osint="Admin")
    console = app.create_app()
    console.testing = True
    gateway = console.extensions["gateway"]
    users = {}
    for uid in (reader, admin):
        browser = signed_in(manager, *logins[uid])
        assert "Social OSINT Query Console" in browser.get("/usermgr/").text
        assert browser.get("/usermgr/launch/osint").location == ORIGIN + MOUNT
        users[uid] = (browser, console.test_client())

    def headers(uid, path="/"):
        response = check(users[uid][0], path)
        assert response.status_code == 204
        return {**{k: v for k, v in response.headers if k.lower().startswith("x-usermgr-")},
                "X-Forwarded-Host": HOST + ":9442", "X-Forwarded-Proto": "https",
                "X-Forwarded-Prefix": "/osint", "X-OSINT-Proxy": gateway.proxy}

    def visit(uid, path="/", *, data=None, supplied=None, method=None, extra=None):
        h = headers(uid, path) if supplied is None else supplied
        return users[uid][1].open(
            path, base_url=ORIGIN + MOUNT, method=method or ("POST" if data is not None else "GET"),
            headers={**h, "Origin": ORIGIN, **(extra or {})}, data=data,
            environ_overrides={"gunicorn.socket": SimpleNamespace(family=socket.AF_UNIX)})

    return SimpleNamespace(**locals())


def test_registration_sso_and_protected_routes(site):
    s = site
    reader, admin = s.reader, s.admin
    verified = s.headers(reader)
    assert s.console.test_client().get("/", headers=verified, base_url=ORIGIN).status_code == 403
    denied = s.console.test_client().get("/health")
    assert denied.status_code == 403 and denied.headers["X-OSINT-Access"] == "usermgr"
    assert denied.headers["Cache-Control"] == "private, no-store"
    for bad in ({"X-OSINT-Proxy": ""}, {"X-UserMgr-App": "other"}, {"X-UserMgr-Id": admin},
                {"X-UserMgr-Role": "Admin"}, {"X-Forwarded-Prefix": "/other"},
                {"X-UserMgr-Session": ""}, {"Authorization": "Bearer fake"}):
        assert s.visit(reader, extra=bad).status_code == 403
    assert ws.audit(s.root) == []
    page = s.visit(reader, "/query/social_media_archive")
    token = csrf(page)
    assert "/usermgr/account" in page.text and "/usermgr/signout" in page.text
    assert "ssh -N" not in page.text and "linkedin_evidence_capture_v1" not in page.text
    assert all(item in page.headers["Set-Cookie"] for item in ("Secure", "HttpOnly", "SameSite=Lax", "Path=/osint/"))
    assert s.visit(reader, "/health").status_code == 403
    assert s.visit(admin, "/health").status_code == 200
    assert s.visit(reader, "/query/linkedin_profile_collector_v1").status_code == 403
    assert s.visit(admin, "/query/linkedin_profile_collector_v1").status_code == 200
    assert s.visit(reader, "/refresh", data={"csrf": token}).status_code == 403
    for route in access.WRITE:
        assert s.visit(reader, "/" + route, data={"qkey": "social_media_archive"}).status_code == 403
        assert s.visit(reader, "/" + route, data={"csrf": token, "qkey": "meta_ad_library_search"}).status_code == 403
    for method in ("HEAD", "PUT", "OPTIONS", "DELETE"):
        assert s.visit(reader, "/run", method=method).status_code == 403
    assert s.visit(reader, "/run", data={"csrf": token}, extra={"Origin": MANAGER}).status_code == 403
    assert s.visit(reader, "/api/v1/social-profile-jobs", data={"csrf": token}).status_code == 403
    assert s.visit(admin, "/plugin_action", data={"csrf": csrf(s.visit(admin, "/query/social_media_archive"))}).status_code == 403
    (s.tmp_path / "paused").touch()
    assert s.visit(reader).status_code == 503


def test_owner_downloads_uploads_jobs_and_rollback_on_revocation(site, monkeypatch):
    s = site
    reader, admin = s.reader, s.admin
    page = s.visit(reader, "/query/social_media_archive")
    token = csrf(page)
    directory = ws.lookup(s.root, reader)
    assert [p.name for p in directory.iterdir()] == [".owner"]
    profiles = directory / "social_media_archive" / "profiles"
    profiles.mkdir(parents=True)
    (profiles / "mine.tar.gz").write_bytes(b"synthetic")
    form = dict(operation="archive", csrf=token, qkey="social_media_archive",
                profile_filename="mine.tar.gz", facebook_urls="https://www.facebook.com/example/")
    assert "queued" in s.visit(reader, "/run", data=form).text
    assert s.visit(admin, "/jobs").status_code == 200
    other = ws.lookup(s.root, admin)
    assert not (other / "social_media_archive").exists()
    assert "No background jobs" in s.visit(admin, "/jobs").text
    assert not (other / "osint_cache.db").exists()

    def fake_archive(payload, update):
        assert ws.current.get().actor.user_id == reader
        update(1, 2)
        filename = ws.private_path("social_media_archive/runs/test.wacz")
        filename.parent.mkdir()
        filename.write_bytes(b"private archive")
        return {"wacz_path": "runs/test.wacz"}
    monkeypatch.setitem(job_queue._handlers, "social_media_archive.batch", fake_archive)
    assert osint_worker.dispatch(s.gateway)
    assert not osint_worker.dispatch(s.gateway)
    jobs = s.visit(reader, "/jobs")
    path = re.search('href="/osint(/jobs/[a-f0-9]+/download)"', jobs.text)[1]
    assert s.visit(admin, path).status_code == 404
    with s.visit(reader, path) as result:
        assert result.data == b"private archive"

    class Upload:
        META = {"key": "bluesky_profile_lookup", "name": "Test", "headers": ["result"]}
        @staticmethod
        def export_rows(form):
            assert ws.current.get().directory == directory
            assert form["_files"]["csv_file"].read() == b"synthetic"
            yield from (["private"] for _ in range(300))
    monkeypatch.setitem(app.REGISTRY, "bluesky_profile_lookup", Upload)
    def fields():
        return {"csrf": token, "qkey": "bluesky_profile_lookup",
                "csv_file": (io.BytesIO(b"synthetic"), "sample.csv")}
    with s.visit(reader, "/export", data=fields()) as download:
        chunks = iter(download.response)
        assert next(chunks).startswith(b"result")
        original = s.headers(reader)
        submit(s.operator_ui, "users/" + reader, s.page, action="save", version=2)
        with pytest.raises(ws.AccessLost):
            list(chunks)
    assert s.visit(reader, supplied=original).status_code == 403
    submit(s.operator_ui, "users/" + reader, s.page, action="save", version=3, grant="osint")
    assert s.visit(reader, "/run", data=form).status_code == 403
    with s.visit(reader, path) as restored:
        assert restored.status_code == 200 and restored.data == b"private archive"
    assert ws.lookup(s.root, reader) == directory
    assert len(ws.audit(s.root)) == 2


def test_logout_expiration_outage_and_queued_revocation(site, monkeypatch):
    s = site
    admin = s.admin
    page = s.visit(admin, "/query/social_media_archive")
    before = s.headers(admin)
    submit(s.operator_ui, "users/" + admin, s.page, action="save", version=2, grant="osint")
    assert s.visit(admin, supplied=before).status_code == 403
    assert s.visit(admin, "/run", data={"csrf": csrf(page)}).status_code == 403
    original = s.headers(admin)
    s.connection.offline = True
    assert s.visit(admin, supplied=original).status_code == 403
    s.connection.offline = False
    assert s.visit(admin).status_code == 200
    actor = usermgr_client.trusted_session(original, "osint")
    ran = []
    monkeypatch.setitem(job_queue._handlers, "synthetic", lambda *args: ran.append(True))
    scope = ws.Scope(ws.lookup(s.root, admin), actor, s.gateway.checker)
    with ws.using(scope):
        key = job_queue.enqueue_job(module_key="test", handler_key="synthetic", label="Logout", payload={})
    browser = s.users[admin][0]
    submit(browser, "logout", browser.get("/usermgr/signout"))
    assert s.visit(admin, supplied=original).status_code == 403
    assert osint_worker.dispatch(s.gateway)
    with ws.using(scope):
        assert job_queue.get_job(key)["status"] == "failed"
    assert not ran
    reader = s.headers(s.reader)
    with s.store.transaction() as db:
        db.execute("UPDATE sessions SET seen=0 WHERE user_id=?", (s.reader,))
    assert s.visit(s.reader, supplied=reader).status_code == 403
    fresh = signed_in(s.manager, *s.logins[s.reader])
    s.users[s.reader] = (fresh, s.console.test_client())
    new = s.headers(s.reader)
    submit(s.operator_ui, "users/" + s.reader, s.page, action="disable", version=2)
    assert s.visit(s.reader, supplied=new).status_code == 403


def test_download_stops_during_revocation(site, monkeypatch):
    s = site
    uid = s.reader
    assert s.visit(uid).status_code == 200
    path = ws.lookup(s.root, uid) / "social_media_archive/runs/history.wacz"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"private" * 100000)
    monkeypatch.setattr(app, "get_job", lambda job: {
        "module_key": "social_media_archive", "status": "completed",
        "result": {"wacz_path": "runs/history.wacz"},
    })
    with s.visit(uid, "/jobs/history/download") as download:
        assert download.content_length == path.stat().st_size
        chunks = iter(download.response)
        first = next(chunks)
        assert 0 < len(first) < download.content_length
        submit(s.operator_ui, "users/" + uid, s.page, action="save", version=2)
        with pytest.raises(ws.AccessLost):
            list(chunks)
    assert path.read_bytes() == b"private" * 100000
