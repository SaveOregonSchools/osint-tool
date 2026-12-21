"""OSINT web boundary. The proxy supplies identity, UserMgr rechecks the login."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import secrets
import socket
from urllib.parse import urlsplit

from flask import abort, g, request, session
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.wsgi import ClosingIterator

import workspaces as ws

MOUNT = "/osint"
COOKIE = "osint_session"
READ = {"home", "query_page", "resources", "evidence_checklist", "jobs_page",
        "download_job_result", "static"}
WRITE = {"run", "select", "export", "export_jsonl", "raw_json_export", "archive_urls"}
API = {"create_social_profile_job", "social_profile_job_status",
       "social_profile_job_content", "social_profile_job_media"}
# New plugins require an explicit review before granting ordinary users access.
USER_MODULES = frozenset({
    "bluesky_author_feed_scan", "bluesky_keyword_search", "bluesky_profile_lookup",
    "osint_wayback_lookup", "osint_common_crawl_lookup", "osint_gdelt_search",
    "google_ads_transparency_link_builder", "web_page_inspector", "social_media_archive",
    "x_conversation_replies_scan", "x_full_archive_search", "x_recent_search",
    "x_user_lookup", "x_user_timeline_scan", "youtube_channel_scan",
    "youtube_keyword_search", "youtube_video_comments_scan",
})


def can_run(key):
    return g.is_admin or key in USER_MODULES


def _secret(name):
    path = Path(os.environ[name])
    if not path.is_absolute():
        raise ValueError("Use absolute paths for service credentials.")
    ws._ordinary(path)
    key = path.read_text("ascii").strip()
    if not re.fullmatch("[A-Za-z0-9_-]{43}", key):
        raise ValueError("Invalid service credential.")
    return key


def _origin(name):
    value = os.environ[name]
    if (not re.fullmatch(r"https://[a-z0-9][a-z0-9.-]*(?::[1-9][0-9]{0,4})?", value)
            or urlsplit(value).port == 443):
        raise ValueError("Configure a canonical HTTPS origin.")
    return value


class Gateway:
    def __init__(self, *, worker=False):
        from usermgr_client import Revalidator, trusted_session

        self.parse = trusted_session
        self.manager = _origin("USERMGR_ORIGIN")
        recheck = _secret("OSINT_RECHECK_KEY_FILE")
        self.checker = Revalidator(self.manager, "osint", recheck)
        self.root = Path(os.environ["OSINT_WORKSPACE_ROOT"])
        if not self.root.is_absolute() or self.root.is_relative_to(ws.DEFAULT_DATA):
            raise ValueError("Keep protected workspaces outside the standalone data directory.")
        ws.audit(self.root)
        self.state = self.root.parent
        if not worker:
            self.origin = _origin("OSINT_ORIGIN")
            self.proxy = _secret("OSINT_PROXY_KEY_FILE")
            self.signing = _secret("OSINT_SIGNING_KEY_FILE")
            if (urlsplit(self.origin).hostname != urlsplit(self.manager).hostname
                    or len({self.proxy, recheck, self.signing}) != 3):
                raise ValueError("Check the application host and independent keys.")

    def authenticate(self):
        h = request.headers
        peer = request.environ.get("gunicorn.socket")
        host = self.origin.removeprefix("https://")
        if (not hasattr(socket, "AF_UNIX") or getattr(peer, "family", None) != socket.AF_UNIX
                or not secrets.compare_digest(h.get("X-OSINT-Proxy", "").encode(), self.proxy.encode())
                or h.get("Host") != host or h.get("X-Forwarded-Host") != host
                or h.get("X-Forwarded-Proto") != "https" or not request.is_secure
                or h.get("X-Forwarded-Prefix") != MOUNT or request.script_root != MOUNT
                or "Authorization" in h or set(request.cookies) - {COOKIE}
                or len(request.cookies.getlist(COOKIE)) > 1):
            abort(403)
        actor = self.parse(h, "osint")
        try:
            if actor and self.checker.is_active(actor) is True:
                return actor
        except Exception:
            pass
        abort(403)


def acquire(state):
    """Controller writes paused before attempting LOCK_EX. No busy waiting."""
    if os.path.lexists(state / "paused"):
        return None
    try:
        import fcntl
        lock = (state / "maintenance.lock").open("rb")
    except (ImportError, OSError):
        return None
    try:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if not os.path.lexists(state / "paused"):
            return lock
    except OSError:
        pass
    lock.close()
    return None


def _local():
    if (request.remote_addr not in {"127.0.0.1", "::1"}
            or not re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?", request.host)
            or any(k.lower().startswith(("forwarded", "x-forwarded-", "x-usermgr-", "x-osint-"))
                   for k in request.headers.keys())):
        abort(403)


def _bind(actor, gateway):
    binding = "local"
    if actor:
        fields = (actor.user_id, actor.session_id, actor.app_id, actor.role)
        binding = hashlib.sha256("\0".join(fields).encode()).hexdigest()
    if session.get("binding") != binding:
        session.clear()
        if request.method == "POST":
            abort(403)
        session.update(binding=binding, csrf=secrets.token_urlsafe(32))
    if request.method == "POST":
        expected = gateway.origin if gateway else request.host_url.rstrip("/")
        origin = request.headers.get("Origin")
        if ((gateway or origin is not None) and origin != expected
                or request.mimetype not in ("multipart/form-data", "application/x-www-form-urlencoded")
                or request.args or len(request.form.getlist("csrf")) != 1
                or not session.get("csrf")
                or not secrets.compare_digest(request.form["csrf"].encode(), session["csrf"].encode())
                or len(request.form.getlist("qkey")) > 1):
            abort(403)


def _guarded(source, scope):
    # Flask normally tears down request locals before running an export.
    # Restore only the workspace, never the login cookie or request.
    iterator = iter(source)
    batch = bytearray()
    index = 0
    while True:
        scope.check(force=False)
        with ws.using(scope):
            try:
                part = next(iterator)
            except StopIteration:
                break
        data = part.encode() if isinstance(part, str) else part
        for offset in range(0, len(data), 262144):
            batch.extend(data[offset:offset + 262144])
            if len(batch) >= 262144 or index % 128 == 0:
                scope.check()
                yield bytes(batch)
                batch.clear()
        index += 1
    if batch:
        scope.check()
        yield bytes(batch)


def install(app):
    mode = os.environ.get("OSINT_ACCESS_MODE")
    if mode not in {"standalone", "usermgr"}:
        raise ValueError("Set OSINT_ACCESS_MODE explicitly to standalone or usermgr.")
    gateway = Gateway() if mode == "usermgr" else None
    if gateway:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=1, x_prefix=1)
        app.extensions["gateway"] = gateway
    else:
        ws.check_standalone_store()
    app.config.update(
        DEBUG=False, OSINT_ACCESS_MODE=mode, MAX_CONTENT_LENGTH=100 * 1024 * 1024,
        SECRET_KEY=gateway.signing if gateway else secrets.token_bytes(32),
        SESSION_COOKIE_NAME=COOKIE, SESSION_COOKIE_PATH=MOUNT + "/" if gateway else "/",
        SESSION_COOKIE_SECURE=bool(gateway), SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_DOMAIN=None,
    )

    @app.before_request
    def authorize():
        if gateway:
            g.actor = gateway.authenticate()
        else:
            _local()
            g.actor = None
        g.is_admin = not gateway or g.actor.role == "Admin"
        endpoint = request.endpoint
        if endpoint in API:
            method = "POST" if endpoint == "create_social_profile_job" else "GET"
            if gateway or "Origin" in request.headers or request.method != method:
                abort(403)
            return  # Separate local bearer credential, checked at each API endpoint.
        if request.method in {"GET", "HEAD"}:
            if endpoint not in READ and not (endpoint == "health" and g.is_admin):
                if gateway or endpoint not in WRITE:
                    abort(403 if gateway or endpoint else 404)
        elif request.method == "POST":
            if endpoint not in WRITE and not (endpoint == "refresh" and g.is_admin
                                               or endpoint == "plugin_action" and not gateway):
                abort(403)
        else:
            abort(403)
        if endpoint in {"static", "health"}:
            return
        _bind(g.actor, gateway)
        key = (request.view_args or {}).get("qkey") or request.form.get("qkey")
        if key and not can_run(key):
            abort(403)
        if gateway and endpoint == "query_page" and not app.extensions["known_module"](key):
            abort(404)
        if gateway:
            if request.method == "POST" and not g.is_admin:
                if request.form.get("data_access_mode", "official") != "official":
                    abort(403)
            g.gate = acquire(gateway.state)
            if g.gate is None:
                abort(503)
            resolve = ws.provision if request.method == "GET" and endpoint in {
                "home", "resources", "jobs_page", "query_page", "evidence_checklist"
            } else ws.lookup
            directory = resolve(gateway.root, g.actor.user_id)
            g.scope = ws.Scope(directory, g.actor, gateway.checker)
            g.scope_token = ws.current.set(g.scope)
            g.scope.check()

    @app.context_processor
    def identity():
        return dict(actor=g.get("actor"), is_admin=g.get("is_admin", False),
                    protected=bool(gateway), can_run=can_run,
                    csrf_token=session.get("csrf", ""),
                    usermgr_origin=gateway.manager if gateway else None)

    @app.errorhandler(ws.WorkspaceError)
    def unsafe_workspace(error):
        return "Workspace unavailable. Ask the operator to verify storage.", 503

    @app.errorhandler(ws.AccessLost)
    def access_lost(error):
        session.clear()
        return "Access expired. Reload to continue.", 403

    @app.after_request
    def finish(response):
        scope = g.get("scope")
        if gateway and g.get("actor"):
            try:
                if scope:
                    scope.check()
                elif gateway.checker.is_active(g.actor) is not True:
                    raise ws.AccessLost
            except Exception:
                response.close()
                session.clear()
                response = app.response_class("Access expired. Reload to continue.", status=403)
            if scope and response.is_streamed and request.method != "HEAD":
                source = response.response
                gate = g.pop("gate")
                response.response = ClosingIterator(
                    _guarded(source, scope), [getattr(source, "close", lambda: None), gate.close]
                )
        response.headers.update({
            "Cache-Control": "private, no-store", "Referrer-Policy": "same-origin",
            "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
            "X-OSINT-Access": mode,
            "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                       "base-uri 'none'; object-src 'none'; frame-ancestors 'none'; "
                                       "form-action 'self'; img-src 'self' data:",
        })
        return response

    @app.teardown_request
    def release(error):
        if (token := g.pop("scope_token", None)) is not None:
            ws.current.reset(token)
        if (gate := g.pop("gate", None)) is not None:
            gate.close()
