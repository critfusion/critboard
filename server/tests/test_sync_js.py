"""web/js/sync.js (resync decisions), web/js/stream.js (stream glue, with a fake
EventSource, fetch and clock) and the browser-side bead age are pinned by the
web/js/*.test.mjs files under plain node, the same way test_nav.py runs its file."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parent.parent.parent / "web"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed on this host")
@pytest.mark.parametrize("name", ["sync.test.mjs", "stream.test.mjs", "delta.test.mjs"])
def test_node_test_passes(name):
    result = subprocess.run(
        ["node", str(WEB / "js" / name)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "passed" in result.stdout
