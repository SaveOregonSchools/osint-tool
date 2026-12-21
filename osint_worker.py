"""Single protected queue dispatcher. Never run a web-side worker in UserMgr mode."""
from __future__ import annotations

import os
import threading
import time

import access
import job_queue
import workspaces as ws


def dispatch(gateway):
    """At most one job per workspace per pass. Hold the shared lock through cleanup."""
    busy = False
    gate = access.acquire(gateway.state)
    if not gate:
        return False
    with gate:
        directories = ws.audit(gateway.root)
    for directory in directories:
        gate = access.acquire(gateway.state)
        if not gate:
            break
        with gate, ws.using(ws.Scope(directory, None, gateway.checker)):
            ws.lookup(gateway.root, directory.name)
            if ws.private_path("job_queue.sqlite").is_file():
                busy |= job_queue.run_pending_job_once()
    return busy


def main():
    if os.environ.get("OSINT_ACCESS_MODE") != "usermgr":
        raise SystemExit("The separate worker requires UserMgr.")
    from queries import social_media_archive  # Registers the reviewed job handler.
    gateway = access.Gateway(worker=True)
    heartbeat = gateway.state / "worker.heartbeat"
    ws._ordinary(heartbeat)

    def pulse():
        while True:
            os.utime(heartbeat)
            time.sleep(5)

    monitor = threading.Thread(target=pulse, daemon=True)
    monitor.start()
    while monitor.is_alive():
        if not dispatch(gateway):
            time.sleep(2)
    raise RuntimeError("Worker heartbeat unavailable.")


if __name__ == "__main__":
    main()
