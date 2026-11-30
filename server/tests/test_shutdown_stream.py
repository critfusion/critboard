"""A stop signal ends open SSE streams at once: no graceful-timeout cancel,
no traceback, and the process exits well inside systemd's stop window."""

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from critdash import config as config_mod

SERVER_DIR = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "config"
    cfg.mkdir()
    sources = dict(config_mod.DEFAULT_SOURCES, db_path=str(tmp_path / "t.db"))
    (cfg / "sources.json").write_text(json.dumps(sources))
    (cfg / "sources.example.json").write_text(json.dumps(config_mod.DEFAULT_SOURCES))
    layout = {"version": 1, "title": "t", "grid": {"columns": 12, "row_height": 80, "gap": 14},
              "panels": [{"id": "a", "type": "stat_row", "title": "A", "x": 0, "y": 0, "w": 4, "h": 4}]}
    (cfg / "layout.json").write_text(json.dumps(layout))
    (cfg / "theme.json").write_text(json.dumps({"name": "t", "colors": {"bg": "#000000"}}))
    return cfg


def test_sigterm_with_an_sse_client_attached_stops_fast_and_clean(tmp_path):
    port = _free_port()
    log_path = tmp_path / "uvicorn.log"
    home = tmp_path / "home"  # collectors read ~: an empty one keeps the run fast and hermetic
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "CRITDASH_CONFIG_DIR": str(_write_config(tmp_path)),
           "PYTHONUNBUFFERED": "1"}
    for key in ("CRITDASH_BIND_HOST", "CRITDASH_BIND_PORT", "CRITDASH_DB_PATH"):
        env.pop(key, None)
    with open(log_path, "w") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "critdash.main:app", "--host", "127.0.0.1",
             "--port", str(port), "--timeout-graceful-shutdown", "3"],
            cwd=SERVER_DIR, env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(150):
            try:
                urllib.request.urlopen(f"{base}/api/healthz", timeout=1).read()
                break
            except OSError:
                time.sleep(0.1)
        else:
            raise AssertionError("server did not start:\n" + log_path.read_text())
        stream = urllib.request.urlopen(f"{base}/api/stream", timeout=5)
        assert stream.readline().startswith(b"event: snapshot")
        start = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=15)
        took = time.monotonic() - start
        out = log_path.read_text()
        assert "Traceback" not in out and "timeout graceful shutdown exceeded" not in out, out
        assert took < 2.5, f"stop took {took:.1f}s"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
