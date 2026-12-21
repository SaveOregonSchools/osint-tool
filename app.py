from __future__ import annotations

import csv
import importlib
import io
import json
import os
import pkgutil
import secrets
import sys
import threading
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from flask import (
    Flask, Response, abort, g, make_response, redirect, render_template,
    request, send_file, session, url_for,
)
from werkzeug.datastructures import FileStorage, MultiDict
from werkzeug.wsgi import ClosingIterator


if "OSINT_ACCESS_MODE" not in os.environ:
    load_dotenv(Path(__file__).with_name(".env"))

import access
import workspaces as ws
from console_ui import template_context as _template_context
from job_queue import get_job, list_jobs, queue_counts, start_worker
from osint_common import enforce_source_access

DATA_ROOT = ws.DEFAULT_DATA
_registry_lock = threading.RLock()

PLUGIN_PACKAGE = "queries"
PLUGIN_DIR = Path(__file__).parent / PLUGIN_PACKAGE
REGISTRY: dict[str, Any] = {}
PLUGIN_FINGERPRINT: tuple[tuple[str, int], ...] | None = None


def plugin_fingerprint() -> tuple[tuple[str, int], ...]:
    """Return a cheap signature of query plugin files for auto-reload."""
    return tuple(
        sorted(
            (path.name, path.stat().st_mtime_ns)
            for path in PLUGIN_DIR.glob("*.py")
            if not path.name.startswith("_")
        )
    )


def load_plugins() -> dict[str, Any]:
    """Load/reload query plugins from the local queries/ directory.

    A plugin is a Python module with:
    - META: dict with at least key/name/description
    - render_fields(form): returns HTML for input fields
    - run(form): returns (headers, rows)
    - export_rows(form): yields rows for CSV export

    This mirrors the plugin pattern in the IRS 990 console, but swaps the
    SQLite/local-database back end for remote OSINT/API queries.
    """
    loaded: dict[str, Any] = {}
    base_dir = str(Path(__file__).parent)
    if base_dir not in sys.path:
        sys.path.insert(0, base_dir)

    for info in pkgutil.iter_modules([str(PLUGIN_DIR)]):
        if info.name.startswith("_"):
            continue

        module_name = f"{PLUGIN_PACKAGE}.{info.name}"
        try:
            if module_name in sys.modules:
                mod = importlib.reload(sys.modules[module_name])
            else:
                mod = importlib.import_module(module_name)

            required = ("render_fields", "run", "export_rows")
            meta = getattr(mod, "META", None)
            if not isinstance(meta, dict) or not all(callable(getattr(mod, name, None)) for name in required):
                raise ValueError("Plugin contract is incomplete.")
            key = meta.get("key")
            if not isinstance(key, str) or not key or key in loaded:
                raise ValueError("Invalid or duplicate plugin key.")
            loaded[key] = mod
        except Exception as exc:  # pragma: no cover - visible in app UI/logs
            print(f"Failed to load plugin {module_name}: {exc}", file=sys.stderr)
            traceback.print_exc()

    return loaded


def ensure_registry() -> None:
    global REGISTRY, PLUGIN_FINGERPRINT
    with _registry_lock:
        current_fingerprint = plugin_fingerprint()
        if not REGISTRY or current_fingerprint != PLUGIN_FINGERPRINT:
            REGISTRY = load_plugins()
            PLUGIN_FINGERPRINT = current_fingerprint


def request_payload() -> dict[str, Any]:
    """Return form fields plus uploaded files for plugins that support CSV upload.

    Existing text-only plugins can continue to use this like a normal dict.
    File-aware plugins can read form.get("_files") to access request.files.
    """
    form: dict[str, Any] = request.form.to_dict(flat=True)
    form.pop("csrf", None)
    form["_files"] = request.files
    return form


def _stream_export(form, generator):
    # Werkzeug closes request files before the first streaming iteration.
    # Transfer their existing spooled streams, including repeated field names.
    uploads = MultiDict()
    for name, file in request.files.items(multi=True):
        uploads.add(name, FileStorage(file.stream, file.filename, name, headers=file.headers))
        file.stream = io.BytesIO()
    form["_files"] = uploads
    return ClosingIterator(generator, [file.close for _, file in uploads.items(multi=True)])


def _automation_api_auth_error() -> tuple[dict[str, Any], int] | None:
    configured = str(os.getenv("OSINT_AUTOMATION_API_TOKEN") or "").strip()
    if not configured or configured == "replace_with_a_long_random_token":
        return {
            "error": "automation_api_not_configured",
            "message": "Set OSINT_AUTOMATION_API_TOKEN before using the automation API.",
        }, 503
    supplied = str(request.headers.get("Authorization") or "")
    if not supplied.startswith("Bearer ") or not secrets.compare_digest(supplied[7:].strip().encode(), configured.encode()):
        return {"error": "unauthorized", "message": "Supply the configured token as a Bearer token."}, 401
    return None


def _api_job(job_id: str) -> tuple[dict[str, Any] | None, tuple[dict[str, Any], int] | None]:
    job = get_job(job_id)
    if not job or job.get("module_key") != "social_media_archive" or not job.get("automation"):
        return None, ({"error": "not_found", "message": "Unknown social profile review job."}, 404)
    return job, None


def _job_content_path(job: dict[str, Any]) -> Path | None:
    value = str((job.get("result") or {}).get("content_path") or "")
    if not value:
        return None
    target = Path(value).resolve()
    if not target.is_relative_to(DATA_ROOT) or not target.is_file():
        return None
    return target


def _job_download_path(job: dict[str, Any]) -> Path | None:
    """Return a completed job's primary downloadable artifact within data/."""
    if job.get("status") != "completed":
        return None
    result = job.get("result") or {}
    if ws.current.get():
        if job.get("module_key") != "social_media_archive" or not result.get("wacz_path"):
            return None
        module = ws.private_path("social_media_archive")
        file = module / str(result["wacz_path"])
        if not file.is_relative_to(module / "runs") or file.suffix.lower() != ".wacz":
            return None
        try:
            ws._ordinary(file, private=False)
        except (ws.WorkspaceError, OSError):
            return None
        return file
    module_key = str(job.get("module_key") or "").strip()
    for key in ("wacz_path", "artifact_path", "result_path", "output_path", "file_path", "content_path"):
        value = str(result.get(key) or "").strip()
        if not value:
            continue
        recorded = Path(value)
        candidates = [recorded] if recorded.is_absolute() else [DATA_ROOT / module_key / recorded, DATA_ROOT / recorded]
        for candidate in candidates:
            target = candidate.resolve()
            if target.is_relative_to(DATA_ROOT) and target.is_file():
                return target
    return None


def csv_row(values: list[Any] | tuple[Any, ...]) -> str:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(values)
    return buf.getvalue()


DATA_ACCESS_MODE_OPTIONS = [
    ("official", "Official APIs only"),
    ("approved", "Official + approved research APIs"),
    ("unofficial", "Include unofficial local tools"),
]


def _query_options() -> list[tuple[str, Any]]:
    return sorted(
        REGISTRY.items(),
        key=lambda item: item[1].META.get("name", item[0]).casefold(),
    )


def _module_flag(qkey: str | None, name: str) -> bool:
    return bool(qkey in REGISTRY and getattr(REGISTRY[qkey], name, False))


def _render_home() -> str:
    ensure_registry()
    return render_template(
        "home.html",
        **_template_context(title="Social OSINT - Home", qkey=None, registry=REGISTRY),
    )


def _render_query(
    qkey: str,
    form: dict[str, Any] | None = None,
    headers: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    error: str | None = None,
    result_actions: str = "",
    normalize_query_url: bool = False,
) -> str:
    ensure_registry()
    custom_results_html = None
    if headers and rows is not None and qkey in REGISTRY and hasattr(REGISTRY[qkey], "render_results"):
        custom_results_html = REGISTRY[qkey].render_results(form or {}, headers, rows)
    return render_template(
        "query.html",
        **_template_context(
            title="Social OSINT - Query Console",
            registry=REGISTRY,
            query_options=_query_options(),
            qkey=qkey,
            form=form,
            headers=headers,
            rows=rows,
            error=error,
            result_actions=result_actions,
            custom_results_html=custom_results_html,
            normalize_query_url=normalize_query_url,
            query_page_url=url_for("query_page", qkey=qkey),
            hide_preview_limit=_module_flag(qkey, "HIDE_PREVIEW_LIMIT"),
            hide_csv_export=_module_flag(qkey, "HIDE_CSV_EXPORT"),
            run_button_label=getattr(REGISTRY[qkey], "RUN_BUTTON_LABEL", "Run Preview") if qkey in REGISTRY else "Run Preview",
            data_access_modes=DATA_ACCESS_MODE_OPTIONS if g.is_admin else DATA_ACCESS_MODE_OPTIONS[:1],
            len=len,
        ),
    )


# Record the route table once so independent Flask instances have the same endpoints.
_rules = []


def route(path, *, methods):
    def register(view):
        _rules.append((path, methods, view))
        return view
    return register


@route("/", methods=["GET"])
def home():
    return _render_home()


@route("/resources", methods=["GET"])
def resources():
    return render_template("resources.html", **_template_context(title="Social OSINT - Resources"))


@route("/evidence-checklist", methods=["GET"])
def evidence_checklist():
    return redirect(url_for("resources") + "#evidence-checklist")


DEFAULT_JOB_REFRESH_SECONDS = 15
MAX_JOB_REFRESH_SECONDS = 3600


def _job_refresh_seconds(value: Any) -> int:
    try:
        seconds = int(str(value))
    except (TypeError, ValueError):
        return DEFAULT_JOB_REFRESH_SECONDS
    return max(0, min(seconds, MAX_JOB_REFRESH_SECONDS))


@route("/jobs", methods=["GET"])
def jobs_page():
    ensure_registry()
    start_worker()
    jobs = list_jobs()
    counts = queue_counts()
    requested_refresh = request.args.get("refresh")
    refresh_seconds = _job_refresh_seconds(
        requested_refresh if requested_refresh is not None else (session if g.actor else request.cookies).get("jobs_refresh_seconds")
    )
    rendered = render_template(
        "jobs.html",
        **_template_context(
            title="Social OSINT - Background Jobs",
            jobs=jobs,
            counts=counts,
            active=bool(counts.get("queued") or counts.get("running")),
            refresh_seconds=refresh_seconds,
        ),
    )
    response = make_response(rendered)
    if requested_refresh is not None and g.actor:
        session["jobs_refresh_seconds"] = refresh_seconds
    elif requested_refresh is not None:
        response.set_cookie(
            "jobs_refresh_seconds",
            str(refresh_seconds),
            max_age=365 * 24 * 60 * 60,
            samesite="Lax",
            path=request.script_root or "/",
        )
    return response


@route("/jobs/<job_id>/download", methods=["GET"])
def download_job_result(job_id: str):
    job = get_job(job_id)
    if not job:
        return "Unknown job.", 404
    if job.get("status") != "completed":
        return "This job has not completed.", 409
    target = _job_download_path(job)
    if target is None:
        return "This job does not have an available downloadable result.", 404
    return send_file(target, as_attachment=True, download_name=target.name)


@route("/query/<qkey>", methods=["GET"])
def query_page(qkey: str):
    ensure_registry()
    if qkey not in REGISTRY:
        return redirect(url_for("home"))
    return _render_query(qkey, form={}, headers=None, rows=None, error=None)


@route("/refresh", methods=["POST"])
def refresh():
    global REGISTRY, PLUGIN_FINGERPRINT
    with _registry_lock:
        REGISTRY = load_plugins()
        PLUGIN_FINGERPRINT = plugin_fingerprint()
    return redirect(url_for("home"))


@route("/select", methods=["POST"])
def select():
    ensure_registry()
    qkey = request.form.get("qkey")
    if qkey not in REGISTRY:
        return redirect(url_for("home"))
    return redirect(url_for("query_page", qkey=qkey))


@route("/run", methods=["GET", "POST"])
def run():
    if request.method == "GET":
        return redirect(url_for("home"))

    ensure_registry()
    qkey = request.form.get("qkey")
    form = request_payload()

    if qkey not in REGISTRY:
        return redirect(url_for("home"))

    error = None
    headers, rows = None, None
    result_actions_html = ""

    try:
        enforce_source_access(REGISTRY[qkey].META, form)
        headers, rows = REGISTRY[qkey].run(form)
        if not _module_flag(qkey, "DISABLE_ROW_LIMIT"):
            try:
                lim = max(1, int(form.get("_limit", "500")))
            except Exception:
                lim = 500
            rows = rows[:lim]
        if not g.actor and hasattr(REGISTRY[qkey], "result_actions"):
            try:
                result_actions_html = REGISTRY[qkey].result_actions(form, headers, rows)
            except Exception:
                result_actions_html = ""
    except ValueError as exc:
        # Some HTTP libraries subclass ValueError and include a credential-bearing URL.
        error = str(exc) if type(exc) is ValueError else "Check the input fields and provider settings."
    except (ws.AccessLost, ws.WorkspaceError):
        raise
    except Exception:
        error = "Query failed. Check the provider, access mode and input settings."

    return _render_query(
        qkey,
        form=form,
        headers=headers,
        rows=rows,
        error=error,
        result_actions=result_actions_html,
        normalize_query_url=True,
    )


@route("/plugin_action", methods=["POST"])
def plugin_action():
    ensure_registry()
    qkey = request.form.get("qkey")
    if qkey not in REGISTRY:
        return "Unknown query key.", 400
    mod = REGISTRY[qkey]
    if not hasattr(mod, "handle_action"):
        return "This plugin does not support actions.", 400
    try:
        message = mod.handle_action(request.form.to_dict(flat=True))
        return render_template("message.html", **_template_context(
            title="Action complete", message=message, qkey=qkey))
    except Exception:
        return render_template("message.html", **_template_context(
            title="Action unavailable", message="Could not open this output folder.", qkey=qkey)), 400


@route("/export", methods=["GET", "POST"])
def export():
    if request.method == "GET":
        return redirect(url_for("home"))

    ensure_registry()
    qkey = request.form.get("qkey")
    form = request_payload()

    if qkey not in REGISTRY:
        return "Unknown query key.", 400
    try:
        enforce_source_access(REGISTRY[qkey].META, form)
    except RuntimeError:
        abort(403)

    def generate():
        if hasattr(REGISTRY[qkey], "export_headers"):
            headers = REGISTRY[qkey].export_headers(form)
        else:
            headers = getattr(REGISTRY[qkey], "HEADERS", REGISTRY[qkey].META.get("headers", []))

        yield csv_row(headers)
        for row in REGISTRY[qkey].export_rows(form):
            yield csv_row(row)

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%MZ")
    base = REGISTRY[qkey].META.get("key", qkey)
    filename = f"{base}_{ts}.csv"
    return Response(
        _stream_export(form, generate()),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def _headers_for_export(qkey: str, form: dict[str, Any]) -> list[str]:
    if hasattr(REGISTRY[qkey], "export_headers"):
        return REGISTRY[qkey].export_headers(form)
    return getattr(REGISTRY[qkey], "HEADERS", REGISTRY[qkey].META.get("headers", []))


@route("/export_jsonl", methods=["GET", "POST"])
def export_jsonl():
    if request.method == "GET":
        return redirect(url_for("home"))

    ensure_registry()
    qkey = request.form.get("qkey")
    form = request_payload()

    if qkey not in REGISTRY:
        return "Unknown query key.", 400
    try:
        enforce_source_access(REGISTRY[qkey].META, form)
    except RuntimeError:
        abort(403)

    def generate():
        headers = _headers_for_export(qkey, form)
        for row in REGISTRY[qkey].export_rows(form):
            yield json.dumps(dict(zip(headers, row)), ensure_ascii=False) + "\n"

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%MZ")
    base = REGISTRY[qkey].META.get("key", qkey)
    filename = f"{base}_{ts}.jsonl"
    return Response(
        _stream_export(form, generate()),
        mimetype="application/x-ndjson",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@route("/raw_json_export", methods=["GET", "POST"])
def raw_json_export():
    if request.method == "GET":
        return redirect(url_for("home"))

    ensure_registry()
    qkey = request.form.get("qkey")
    form = request_payload()

    if qkey not in REGISTRY:
        return "Unknown query key.", 400
    try:
        enforce_source_access(REGISTRY[qkey].META, form)
    except RuntimeError:
        abort(403)

    def generate():
        headers = _headers_for_export(qkey, form)
        raw_idx = headers.index("raw_json") if "raw_json" in headers else -1
        for row in REGISTRY[qkey].export_rows(form):
            if raw_idx >= 0 and raw_idx < len(row) and row[raw_idx]:
                raw = str(row[raw_idx])
                yield raw if raw.endswith("\n") else raw + "\n"
            else:
                yield json.dumps(dict(zip(headers, row)), ensure_ascii=False) + "\n"

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%MZ")
    base = REGISTRY[qkey].META.get("key", qkey)
    filename = f"{base}_raw_{ts}.jsonl"
    return Response(
        _stream_export(form, generate()),
        mimetype="application/x-ndjson",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@route("/archive_urls", methods=["GET", "POST"])
def archive_urls():
    if request.method == "GET":
        return redirect(url_for("home"))

    ensure_registry()
    qkey = request.form.get("qkey")
    form = request_payload()

    if qkey not in REGISTRY:
        return "Unknown query key.", 400
    try:
        enforce_source_access(REGISTRY[qkey].META, form)
    except RuntimeError:
        abort(403)

    url_columns = {
        "canonical_url",
        "tweet_url",
        "post_url",
        "permalink_url",
        "ad_library_public_url",
        "ad_detail_url",
        "video_url",
        "comment_url",
        "url",
        "link",
    }

    def generate():
        headers = _headers_for_export(qkey, form)
        yield csv_row(["plugin_key", "url_column", "url", "notes"])
        for row in REGISTRY[qkey].export_rows(form):
            row_map = dict(zip(headers, row))
            for column, value in row_map.items():
                if column in url_columns and value:
                    yield csv_row([qkey, column, value, "Manual archive/screenshot review recommended."])

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%MZ")
    base = REGISTRY[qkey].META.get("key", qkey)
    filename = f"{base}_archive_urls_{ts}.csv"
    return Response(
        _stream_export(form, generate()),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@route("/health", methods=["GET"])
def health():
    ensure_registry()
    return {"ok": True, "plugins": list(REGISTRY.keys())}


@route("/api/v1/social-profile-jobs", methods=["POST"])
def create_social_profile_job():
    auth_error = _automation_api_auth_error()
    if auth_error:
        return auth_error
    if not request.is_json:
        return {"error": "invalid_content_type", "message": "Send a JSON request body."}, 415
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return {"error": "invalid_json", "message": "The request body must be a JSON object."}, 400
    ensure_registry()
    module = REGISTRY.get("social_media_archive")
    if module is None or not hasattr(module, "enqueue_profile_review"):
        return {"error": "unavailable", "message": "The social media archive module is unavailable."}, 503
    try:
        result = module.enqueue_profile_review(payload)
    except ValueError as exc:
        return {"error": "validation_error", "message": str(exc)}, 400
    except RuntimeError as exc:
        return {"error": "submission_error", "message": str(exc)}, 503
    job_id = str(result["job_id"])
    result["status_url"] = url_for("social_profile_job_status", job_id=job_id)
    result["content_url"] = url_for("social_profile_job_content", job_id=job_id)
    return result, 202


@route("/api/v1/social-profile-jobs/<job_id>", methods=["GET"])
def social_profile_job_status(job_id: str):
    auth_error = _automation_api_auth_error()
    if auth_error:
        return auth_error
    job, error = _api_job(job_id)
    if error:
        return error
    assert job is not None
    response = {
        key: job.get(key)
        for key in (
            "id",
            "group_id",
            "module_key",
            "label",
            "status",
            "progress_current",
            "progress_total",
            "message",
            "created_at",
            "started_at",
            "completed_at",
            "error",
            "result",
        )
    }
    response["content_url"] = url_for("social_profile_job_content", job_id=job_id)
    return response


@route("/api/v1/social-profile-jobs/<job_id>/content", methods=["GET"])
def social_profile_job_content(job_id: str):
    auth_error = _automation_api_auth_error()
    if auth_error:
        return auth_error
    job, error = _api_job(job_id)
    if error:
        return error
    assert job is not None
    if job.get("status") not in {"completed", "failed"}:
        return {"error": "not_ready", "message": "The job has not finished yet.", "status": job.get("status")}, 409
    content_path = _job_content_path(job)
    if content_path is None:
        message = str((job.get("result") or {}).get("content_error") or job.get("error") or "")
        return {"error": "content_unavailable", "message": message or "No extracted content bundle is available."}, 404
    try:
        bundle = json.loads(content_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"error": "content_unavailable", "message": "The extracted content bundle could not be read."}, 500
    for item in bundle.get("media", []):
        filename = Path(str(item.get("file") or "")).name
        item["download_url"] = url_for("social_profile_job_media", job_id=job_id, filename=filename)
    return bundle


@route("/api/v1/social-profile-jobs/<job_id>/media/<filename>", methods=["GET"])
def social_profile_job_media(job_id: str, filename: str):
    auth_error = _automation_api_auth_error()
    if auth_error:
        return auth_error
    job, error = _api_job(job_id)
    if error:
        return error
    assert job is not None
    content_path = _job_content_path(job)
    if content_path is None or Path(filename).name != filename:
        return {"error": "not_found", "message": "Unknown media file."}, 404
    media_path = (content_path.parent / "media" / filename).resolve()
    if not media_path.is_relative_to(content_path.parent.resolve()) or not media_path.is_file():
        return {"error": "not_found", "message": "Unknown media file."}, 404
    return send_file(media_path, as_attachment=True)


def create_app():
    application = Flask(__name__)
    for path, methods, view in _rules:
        application.add_url_rule(path, view_func=view, methods=methods)
    def known_module(key):
        ensure_registry()
        return key in REGISTRY

    application.extensions["known_module"] = known_module
    access.install(application)
    return application


app = create_app()

if __name__ == "__main__":
    if app.config["OSINT_ACCESS_MODE"] != "standalone":
        raise SystemExit("Protected mode requires a private Gunicorn socket.")
    app.run(host="127.0.0.1", debug=False)
