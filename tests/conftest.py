"""Never read a checkout's .env, queues or browser state during tests."""
import os
import tempfile
from pathlib import Path

_test_data = tempfile.TemporaryDirectory(prefix="osint-tests-")
root = Path(_test_data.name)
os.environ.update(
    OSINT_ACCESS_MODE="standalone",
    OSINT_DATA_DIR=str(root),
    OSINT_DB_PATH=str(root / "osint_cache.db"),
    OSINT_JOB_DB_PATH=str(root / "job_queue.sqlite"),
    OSINT_AUTOMATION_API_TOKEN="",
)
