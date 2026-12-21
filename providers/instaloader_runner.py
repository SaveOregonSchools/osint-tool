from __future__ import annotations

import json
import os
import pathlib
import subprocess
import re

import workspaces as ws
from typing import Any, Iterator


def _enabled() -> bool:
    return os.getenv("ALLOW_UNOFFICIAL_SCRAPERS", "false").strip().lower() in {"1", "true", "yes", "on"}


def run_instaloader_profile(profile: str, output_dir: str, comments: bool, max_posts: int | None = None, fast_update: bool = True) -> subprocess.CompletedProcess[str]:
    if not _enabled():
        raise RuntimeError("Instaloader is disabled. Set ALLOW_UNOFFICIAL_SCRAPERS=true to enable unofficial local tools.")

    cmd = [
        "instaloader",
        "--dirname-pattern",
        str(pathlib.Path(output_dir) / "{profile}"),
        "--no-compress-json",
        "--metadata-json",
    ]
    if fast_update:
        cmd.append("--fast-update")
    if comments:
        cmd.append("--comments")
    if max_posts:
        cmd += ["--count", str(max_posts)]

    session_dir = os.getenv("INSTALOADER_SESSION_DIR")
    if ws.current.get():
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,99}", profile):
            raise ValueError("Use a public profile name or shortcode.")
        session_dir = str(ws.private_path("private_sessions"))
        ws.private_path("private_sessions/instagram.session")
    if session_dir:
        cmd += ["--sessionfile", str(pathlib.Path(session_dir) / "instagram.session")]

    cmd.append(profile)
    if not ws.current.get():
        return subprocess.run(cmd, capture_output=True, text=True, check=False)
    ws.checkpoint()
    with subprocess.Popen(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            while True:
                try:
                    output, errors = process.communicate(timeout=2)
                    ws.checkpoint()
                    return subprocess.CompletedProcess(cmd, process.returncode, output, errors)
                except subprocess.TimeoutExpired:
                    ws.checkpoint()
        finally:
            if process.poll() is None:
                process.kill()


def iter_instaloader_json(output_dir: str) -> Iterator[dict[str, Any]]:
    root = pathlib.Path(output_dir)
    if not root.exists():
        return
    for path in root.rglob("*.json"):
        if path.name.endswith("_comments.json"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            data["_json_path"] = str(path)
            yield data
