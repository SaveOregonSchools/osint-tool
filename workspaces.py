"""Private storage for verified UserMgr identities. Never search by username."""
from __future__ import annotations

import argparse
import os
import re
import secrets
import sqlite3
import stat
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from uuid import UUID


class WorkspaceError(RuntimeError):
    """Inconsistent storage must be reconciled by the operator."""


class AccessLost(RuntimeError):
    """Stop work on the first failed or unavailable session check."""


def _uuid(uid: str) -> str:
    try:
        if isinstance(uid, str) and UUID(uid).int and str(UUID(uid)) == uid:
            return uid
    except ValueError:
        pass
    raise WorkspaceError("Invalid owner UUID.")


def _ordinary(path: Path, *, directory=False, private=True):
    info = path.lstat()
    kind = stat.S_ISDIR(info.st_mode) if directory else (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    if (not kind or path.resolve() != path.absolute()
            or (private and os.name == "posix" and info.st_mode & 0o077)):
        raise WorkspaceError("Unsafe workspace path or permissions.")


def initialize(root: Path):
    """Offline, explicit initialization. A missing registry is never rebuilt at startup."""
    if not root.is_absolute() or root.resolve() != root:
        raise WorkspaceError("Use an absolute, unlinked path.")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _ordinary(root, directory=True)
    if any(root.iterdir()):
        raise WorkspaceError("Initialize only a fresh empty workspace store.")
    (root / "users").mkdir(mode=0o700)
    index = root / "owners.sqlite"
    index.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(index)) as db, db:
        db.executescript("""
            CREATE TABLE owners (user_id TEXT PRIMARY KEY NOT NULL, stamp TEXT UNIQUE NOT NULL);
            CREATE TABLE enrollments (user_id TEXT PRIMARY KEY NOT NULL, stamp TEXT UNIQUE NOT NULL);
            CREATE TRIGGER enrolled AFTER INSERT ON owners BEGIN
              INSERT INTO enrollments VALUES (new.user_id, new.stamp);
            END;
            CREATE TRIGGER permanent BEFORE DELETE ON enrollments BEGIN
              SELECT RAISE(ABORT, 'Permanent workspace history');
            END;
            CREATE TRIGGER immutable BEFORE UPDATE ON enrollments BEGIN
              SELECT RAISE(ABORT, 'Permanent workspace history');
            END;
        """)


@contextmanager
def _registry(root: Path, *, write=False):
    index = root / "owners.sqlite"
    try:
        _ordinary(root, directory=True)
        _ordinary(root / "users", directory=True)
        _ordinary(index)
        mode = "rw" if write else "ro"
        with closing(sqlite3.connect(index.as_uri() + "?mode=" + mode, uri=True, timeout=10)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
    except (sqlite3.Error, OSError) as exc:
        raise WorkspaceError("Workspace registry or files unavailable.") from exc


def _verified(db, root, uid, *, create=False):
    path = root / "users" / _uuid(uid)
    marker = path / ".owner"
    current = db.execute("SELECT stamp FROM owners WHERE user_id=?", (uid,)).fetchone()
    prior = db.execute("SELECT stamp FROM enrollments WHERE user_id=?", (uid,)).fetchone()
    if not current and not prior and create and not os.path.lexists(path):
        # Never remove a partial directory on failure. An interrupted enrollment
        # must be reconciled explicitly, even if SQLite rolled back.
        stamp = secrets.token_hex(32)
        path.mkdir(mode=0o700)
        marker.touch(mode=0o600, exist_ok=False)
        marker.write_text(uid + ":" + stamp, encoding="ascii")
        db.execute("INSERT INTO owners VALUES (?,?)", (uid, stamp))
        return _verified(db, root, uid)
    if not current or prior != current or not re.fullmatch("[a-f0-9]{64}", str(current[0])):
        raise WorkspaceError("Unknown or inconsistent workspace mapping.")
    _ordinary(path, directory=True)
    _ordinary(marker)
    if marker.read_bytes() != (uid + ":" + current[0]).encode("ascii"):
        raise WorkspaceError("Workspace identity mismatch.")
    return path


def provision(root: Path, user_id: str) -> Path:
    with _registry(root, write=True) as db:
        return _verified(db, root, user_id, create=True)


def lookup(root: Path, user_id: str) -> Path:
    with _registry(root) as db:
        return _verified(db, root, user_id)


def audit(root: Path) -> list[Path]:
    # A new directory becomes visible just before enrollment commits. Serialize
    # full scans with creators so the worker cannot mistake it for an orphan.
    with _registry(root, write=True) as db:
        ids = {row[0] for row in db.execute("SELECT user_id FROM enrollments UNION SELECT user_id FROM owners")}
        if ids != {p.name for p in (root / "users").iterdir()}:
            raise WorkspaceError("Unreconciled workspace directories.")
        return [_verified(db, root, uid) for uid in sorted(ids)]


@dataclass
class Scope:
    directory: Path
    actor: Any
    checker: Any
    denied: bool = False
    due: float = 0.0

    def check(self, *, force=True):
        if not self.denied and (force or monotonic() >= self.due):
            try:
                if (self.actor.user_id == self.directory.name
                        and self.checker.is_active(self.actor) is True
                        and lookup(self.directory.parent.parent, self.actor.user_id) == self.directory):
                    self.due = monotonic() + 1
                    return
            except Exception:
                pass
            self.denied = True
        if self.denied:
            raise AccessLost("Authorization expired or unavailable.")


current: ContextVar[Scope | None] = ContextVar("workspace", default=None)


@contextmanager
def using(scope):
    token = current.set(scope)
    try:
        yield
    finally:
        current.reset(token)


def checkpoint(*, force=True):
    scope = current.get()
    if scope:
        scope.check(force=force)


def wait(seconds):
    """Recheck long provider backoffs and browser waits without renewing login."""
    while current.get() and seconds > 1:
        checkpoint(force=False)
        sleep(1)
        seconds -= 1
    sleep(seconds)
    checkpoint(force=False)


DEFAULT_DATA = Path(os.environ.get("OSINT_DATA_DIR") or Path(__file__).resolve().parent / "data").resolve()


def check_standalone_store():
    """Do not serve a protected tree through an unrestricted desktop launcher."""
    paths = [DEFAULT_DATA]
    for key in ("OSINT_DB_PATH", "OSINT_JOB_DB_PATH", "INSTALOADER_SESSION_DIR"):
        if os.environ.get(key):
            paths.append(Path(os.environ[key]).resolve())
    for path in paths:
        for parent in (path, *path.parents):
            if (parent / ".owner").is_file() or (parent / "owners.sqlite").is_file():
                raise WorkspaceError("Keep standalone data separate from protected workspaces.")


def private_path(relative: str, standalone: Path | None = None) -> Path:
    """Resolve paths when used, never when the shared plugin module is imported."""
    scope = current.get()
    if scope is None:
        if os.environ.get("OSINT_ACCESS_MODE") == "usermgr":
            raise WorkspaceError("Missing workspace context.")
        return standalone if standalone is not None else DEFAULT_DATA / relative
    path = scope.directory / relative
    if not path.is_relative_to(scope.directory) or path.resolve() != path:
        raise WorkspaceError("Path escapes the workspace.")
    if os.path.lexists(path) and not path.is_dir():
        _ordinary(path, private=False)
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("initialize", "audit"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    if args.command == "initialize":
        initialize(args.root)
    print(f"Verified {len(audit(args.root))} private workspace(s).")
