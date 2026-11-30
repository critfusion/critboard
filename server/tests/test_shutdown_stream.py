"""A stop signal ends open SSE streams at once: no graceful-timeout cancel,
no traceback, and the process exits well inside systemd's stop window."""

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from critdash import config as config_mod
from critdash import main as main_mod

SERVER_DIR = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "config"
    cfg.mkdir()
    # No beads collector and no GitHub version check: the run makes no outside call.
    sources = dict(config_mod.DEFAULT_SOURCES, db_path=str(tmp_path / "t.db"),
                   update_check_enabled=False, collectors={"beads": {"enabled": False}})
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
    home = tmp_path / "home"  # collectors read ~: an empty one keeps the run fast
    home.mkdir()
    # A `bd` that only logs its calls. The test asserts it is never run.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    bd_log = tmp_path / "bd-calls.log"
    stub = bin_dir / "bd"
    stub.write_text(f'#!/bin/sh\necho "$@" >> {bd_log}\nexit 1\n')
    stub.chmod(0o755)
    # An allowlist, not os.environ: no BEADS_*, token or proxy variable gets in.
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(home),
           "CRITDASH_CONFIG_DIR": str(_write_config(tmp_path)), "PYTHONUNBUFFERED": "1"}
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
        # The update check runs once at startup: wait for its result, so an
        # outside call, if any, has been made (and logged) before we stop.
        for _ in range(150):
            snapshot = json.load(urllib.request.urlopen(f"{base}/api/snapshot", timeout=2))
            if (snapshot.get("update") or {}).get("enabled") is not None:
                break
            time.sleep(0.1)
        else:
            raise AssertionError("update check did not finish:\n" + log_path.read_text())
        stream = urllib.request.urlopen(f"{base}/api/stream", timeout=5)
        assert stream.readline().startswith(b"event: snapshot")
        start = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=15)
        took = time.monotonic() - start
        out = log_path.read_text()
        assert "Traceback" not in out and "timeout graceful shutdown exceeded" not in out, out
        assert took < 2.5, f"stop took {took:.1f}s"
        assert not bd_log.exists(), f"bd was called: {bd_log.read_text()}"
        assert "api.github.com" not in out, out
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_the_signal_handlers_are_restored_when_the_app_body_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(config_mod, "CONFIG_DIR", _write_config(tmp_path))
    # Stand-ins for uvicorn's handlers: the wrapper only replaces a callable one.
    originals = {sig: signal.signal(sig, lambda *_: None) for sig in (signal.SIGINT, signal.SIGTERM)}
    before = {sig: signal.getsignal(sig) for sig in originals}
    try:
        _run_failing_lifespan(before)
    finally:
        for sig, handler in originals.items():
            signal.signal(sig, handler)


def _run_failing_lifespan(before):

    async def run():
        app = main_mod.build_app()
        async with app.router.lifespan_context(app):
            assert signal.getsignal(signal.SIGTERM) is not before[signal.SIGTERM]
            raise RuntimeError("body failed")

    with pytest.raises(RuntimeError, match="body failed"):
        asyncio.run(run())
    assert {sig: signal.getsignal(sig) for sig in before} == before


def test_a_stop_signal_after_the_loop_closed_still_reaches_the_previous_handler(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(config_mod, "CONFIG_DIR", _write_config(tmp_path))
    seen = []
    original = signal.signal(signal.SIGTERM, lambda signum, frame: seen.append(signum))
    try:
        async def run():
            app = main_mod.build_app()
            async with app.router.lifespan_context(app):
                return signal.getsignal(signal.SIGTERM)

        wrapper = asyncio.run(run())  # the loop is closed when this returns
        wrapper(signal.SIGTERM, None)
    finally:
        signal.signal(signal.SIGTERM, original)
    assert seen == [signal.SIGTERM]
