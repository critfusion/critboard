"""Clean shutdown: SSE streams end when the server stops, and child
processes die with their cancelled collector task."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from critdash.collectors import worktrees as wt_mod
from critdash.routes import snapshot as snapshot_routes
from critdash.state import SnapshotStore


def _stream_endpoint(snap):
    app = FastAPI()
    snapshot_routes.register(app, SimpleNamespace(config=SimpleNamespace(sources={}), snap=snap))
    return next(r.endpoint for r in app.routes if r.path == "/api/stream")


class _Req:
    async def is_disconnected(self):
        return False


@pytest.mark.asyncio
async def test_sse_generator_ends_when_the_store_closes(monkeypatch):
    monkeypatch.setattr(snapshot_routes, "_read_layout_timezone", lambda _c: "UTC")
    snap = SnapshotStore(host="h")
    body = (await _stream_endpoint(snap)(_Req())).body_iterator
    assert (await body.__anext__()).startswith("event: snapshot")
    assert len(snap._subscribers) == 1

    pending = asyncio.ensure_future(body.__anext__())  # parked on queue.get()
    await asyncio.sleep(0)
    snap.close()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(pending, timeout=2)
    assert snap._subscribers == set()  # the stream unsubscribed on its way out


@pytest.mark.asyncio
async def test_sse_generator_ends_even_when_the_queue_is_full(monkeypatch):
    monkeypatch.setattr(snapshot_routes, "_read_layout_timezone", lambda _c: "UTC")
    snap = SnapshotStore(host="h")
    body = (await _stream_endpoint(snap)(_Req())).body_iterator
    await body.__anext__()
    for _ in range(100):
        snap.publish_ping()  # a lagging client: queue at maxsize
    snap.close()
    with pytest.raises(StopAsyncIteration):
        for _ in range(200):
            await asyncio.wait_for(body.__anext__(), timeout=2)


@pytest.mark.asyncio
async def test_a_stream_opened_after_close_ends_after_its_first_frame(monkeypatch):
    monkeypatch.setattr(snapshot_routes, "_read_layout_timezone", lambda _c: "UTC")
    snap = SnapshotStore(host="h")
    snap.close()
    body = (await _stream_endpoint(snap)(_Req())).body_iterator
    await body.__anext__()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(body.__anext__(), timeout=2)


def test_lifespan_shutdown_closes_the_snapshot_store(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from critdash import config as config_mod
    from critdash import main as main_mod

    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "sources.json").write_text(
        '{"host": "t", "db_path": "%s", "repo_roots": [], "enabled": {}}' % (tmp_path / "t.db")
    )
    monkeypatch.setattr(config_mod, "CONFIG_DIR", cfg)
    monkeypatch.setenv("HOME", str(tmp_path))  # collectors scan an empty home, not the real one
    for key in ("CRITDASH_BIND_HOST", "CRITDASH_BIND_PORT", "CRITDASH_DB_PATH"):
        monkeypatch.delenv(key, raising=False)
    app = main_mod.build_app()
    with TestClient(app):
        assert app.state.snap.closed is False
    assert app.state.snap.closed is True


@pytest.mark.asyncio
async def test_cancelled_git_call_kills_its_child(tmp_path, monkeypatch):
    killed = []

    class FakeProc:
        returncode = None

        async def communicate(self):
            await asyncio.sleep(60)

        def kill(self):
            killed.append(True)

    async def fake_exec(*a, **k):
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    task = asyncio.ensure_future(wt_mod._git(str(tmp_path), ["status"], 30.0))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert killed == [True]


@pytest.mark.asyncio
async def test_cancel_still_propagates_when_the_child_already_exited(tmp_path, monkeypatch):
    # kill() on an exited child raises ProcessLookupError; that must not
    # replace the CancelledError, or the scheduler loop survives the stop.
    class ExitedProc:
        returncode = 0

        async def communicate(self):
            await asyncio.sleep(60)

        def kill(self):
            raise ProcessLookupError

    async def fake_exec(*a, **k):
        return ExitedProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    task = asyncio.ensure_future(wt_mod._git(str(tmp_path), ["status"], 30.0))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_checkpoint_loop_survives_a_failed_checkpoint(monkeypatch):
    import sqlite3

    from critdash import background

    calls = []

    class FakeStore:
        def checkpoint(self):
            calls.append(1)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")

    wiring = SimpleNamespace(scheduler=None, inactive_health={}, redetect_specs=[])
    config = SimpleNamespace(sources={})
    loops = background.background_loops(config, FakeStore(), None, None, wiring, None)
    loop = next(f for f in loops if f.__name__ == "checkpoint_loop")

    sleeps = []

    async def fake_sleep(_s):
        sleeps.append(1)
        if len(sleeps) > 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(background.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        await loop()
    assert len(calls) == 3  # the first failure did not end the loop
