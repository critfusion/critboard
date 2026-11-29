"""The server's list deltas and digests, replayed by the browser code
(web/js/delta.js) under node: same list, same digest. Uses real bead items
from the bd_list fixture plus a unicode title and null fields."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from critdash.collectors.beads import build_dependency_maps, transform_item
from critdash.state import SnapshotStore

WEB = Path(__file__).resolve().parent.parent.parent / "web"
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _items():
    raw = json.loads((FIXTURES / "bd_list.json").read_text())
    blocked_by, blocks = build_dependency_maps(raw)
    items = [transform_item(i, blocked_by, blocks) for i in raw]
    items[0]["title"] = "Zażółć gęślą jaźń \U0001f41d   \"quoted\" \\ back"
    items[1]["assignee"] = None
    items[2]["title"] = "lone surrogate \udc00 and \ud800x in a title"
    return items


def _wrap(items):
    return {"stats": {"open": len(items)}, "items": items, "lanes": {"ready": [i["id"] for i in items]}}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed on this host")
def test_browser_replay_matches_server_lists_and_digests(tmp_path):
    base = _items()
    # pad so a one-item delta is smaller than the list
    for n in range(60):
        extra = copy.deepcopy(base[0])
        extra["id"] = f"pad-{n}"
        base.append(extra)
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    snap.update_path("beads", _wrap(base))
    first = q.get_nowait()[1]
    initial = {"beads": {k.split(".", 1)[1]: v for k, v in first["paths"].items()}}

    states = []
    s1 = copy.deepcopy(base)
    s1[3]["labels"] = [*s1[3]["labels"], "new-label"]
    s1[3]["repo"] = "other"
    states.append(s1)
    s2 = [i for i in s1 if i["id"] != s1[5]["id"]] + [{**copy.deepcopy(base[2]), "id": "added-1"}]
    states.append(s2)
    s3 = s2[:10] + [{**copy.deepcopy(base[2]), "id": "inserted-mid"}] + s2[10:]
    states.append(s3)
    s4 = [s3[1], s3[0], *s3[2:]]
    states.append(s4)
    steps = []
    for items in states:
        snap.update_path("beads", _wrap(items))
        msg = q.get_nowait()[1]
        snap.publish_resync()
        lists = q.get_nowait()[1]["lists"]
        steps.append({"msg": msg, "items": items, "lists": lists})
    assert any("deltas" in s["msg"] for s in steps)
    assert any("order" in s["msg"].get("deltas", {}).get("beads.items", {}) for s in steps)
    out = tmp_path / "run.json"
    out.write_text(json.dumps({"initial": initial, "steps": steps}))
    result = subprocess.run(
        ["node", str(WEB / "js" / "delta_crosscheck.mjs"), str(out)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "4 steps passed" in result.stdout
