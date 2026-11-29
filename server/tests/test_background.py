"""The background loops keep running after one bad tick."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from critdash import background


def _loop(name, snap):
    config = SimpleNamespace(sources={}, pricing_path=None, pricing={}, dashboard_root=None)
    loops = background.background_loops(config, MagicMock(), MagicMock(), snap, MagicMock(), MagicMock())
    return next(f for f in loops if f.__name__ == name)


@pytest.mark.asyncio
async def test_resync_loop_survives_a_publish_that_raises(monkeypatch):
    snap = MagicMock()
    snap.publish_resync.side_effect = [UnicodeEncodeError("utf-8", "x", 0, 1, "bad"), None, None]
    sleeps = []

    async def fake_sleep(_s):
        sleeps.append(1)
        if len(sleeps) > 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(background.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        await _loop("resync_loop", snap)()
    assert snap.publish_resync.call_count == 3  # the first one raised; the loop went on
