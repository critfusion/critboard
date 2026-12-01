"""Cross-language list deltas for root lists and multiple nested lists."""
import copy
import json
import subprocess
from pathlib import Path

import pytest

from critdash.state import SnapshotStore, _canon, list_digest

WEB = Path(__file__).resolve().parents[2] / "web"
PATHS = ("worktrees", "usage.by_agent", "usage.by_project", "agents")


def rows(path, n=40):
    if path == "agents":
        return [{"host": "node-a", "id": None, "pane": f"p{i}", "status": "idle",
                 "title": "a session with enough detail to make deltas smaller"} for i in range(n)]
    if path == "worktrees":
        return [{"host": "node-a", "path": f"/repos/demo-{i}", "dirty": 0,
                 "last_commit_msg": "a commit with enough detail to make deltas smaller"} for i in range(n)]
    field = "agent_id" if path.endswith("by_agent") else "project"
    return [{field: f"item-{i}", "window": "today", "total": 200, "cost_usd": 0.000001}
            for i in range(n)]


def publish(snap, path, items):
    root, _, sub = path.partition(".")
    snap.update_path(root, {sub: items} if sub else items)


def take(q):
    event, msg = q.get_nowait()
    assert event == "patch" and q.empty()
    return msg


def node(payload):
    result = subprocess.run(
        ["node", "--input-type=module", "-e", """
import {applyDeltas, digestsFor} from './js/delta.js';
import {setPath} from './js/utils.js';
let raw = ''; for await (const chunk of process.stdin) raw += chunk;
const {data, patch, paths} = JSON.parse(raw);
const ok = applyDeltas(data, patch?.deltas);
if (ok) for (const [path, value] of Object.entries(patch?.paths || {})) setPath(data, path, value);
console.log(JSON.stringify({ok, data, digests: digestsFor(data, paths)}));
"""], cwd=WEB, input=json.dumps(payload), text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("path", PATHS)
def test_unchanged_list_sends_nothing(path):
    snap = SnapshotStore("h")
    q = snap.subscribe()
    publish(snap, path, rows(path))
    take(q)
    publish(snap, path, rows(path))
    assert q.empty() and snap.seq == 1


@pytest.mark.parametrize("path", PATHS)
def test_one_changed_row_is_a_delta_and_round_trips(path):
    snap = SnapshotStore("h")
    q = snap.subscribe()
    before = rows(path)
    publish(snap, path, before)
    take(q)
    held = copy.deepcopy(snap.snapshot)
    after = copy.deepcopy(before)
    if path == "agents":
        after[3]["status"] = "working"
    else:
        after[3]["dirty" if path == "worktrees" else "total"] = 9
    publish(snap, path, after)
    msg = take(q)
    assert msg["paths"] == {}
    assert msg["deltas"] == {path: {"upsert": [after[3]], "remove": []}}
    out = node({"data": held, "patch": msg, "paths": [path]})
    assert out["ok"]
    root, _, sub = path.partition(".")
    assert (out["data"][root][sub] if sub else out["data"][root]) == after
    assert out["digests"] == snap.list_digests()


@pytest.mark.parametrize("path", PATHS)
def test_composite_remove_and_order_round_trip(path):
    snap = SnapshotStore("h")
    q = snap.subscribe()
    before = rows(path)
    # Delimiters and non-ASCII must not collide; the same path on two hosts differs.
    field = "host" if path in ("worktrees", "agents") else "window"
    before[0][field] = 'a,"é😀'
    before[1] = {**before[0], field: 'a,"é😀-other'}
    publish(snap, path, before)
    take(q)
    held = copy.deepcopy(snap.snapshot)
    after = [before[2], before[1], *before[3:]]
    publish(snap, path, after)
    msg = take(q)
    delta = msg["deltas"][path]
    assert len(delta["remove"]) == 1
    assert all(isinstance(key, str) for key in delta["remove"] + delta["order"])
    out = node({"data": held, "patch": msg, "paths": [path]})
    root, _, sub = path.partition(".")
    assert (out["data"][root][sub] if sub else out["data"][root]) == after
    assert out["digests"] == snap.list_digests()


@pytest.mark.parametrize("path", PATHS)
def test_surrogate_composite_keys_remove_and_order_round_trip(path):
    snap = SnapshotStore("h")
    q = snap.subscribe()
    before = rows(path)
    field = {"worktrees": "path", "agents": "pane", "usage.by_agent": "agent_id",
             "usage.by_project": "project"}[path]
    before[0][field] = "/repos/low-\udcff"
    before[1][field] = 'high-\ud800-"é😀'
    publish(snap, path, before)
    take(q)
    held = copy.deepcopy(snap.snapshot)
    after = [before[2], before[1], *before[3:]]
    publish(snap, path, after)
    patch = take(q)
    delta = patch["deltas"][path]
    assert "\\udcff" in delta["remove"][0]
    assert "\\ud800" in delta["order"][1]
    out = node({"data": held, "patch": patch, "paths": [path]})
    # applyDeltas builds the keys with the actual JS per-path key function;
    # both removal and order must match the Python keys exactly.
    assert out["ok"]
    root, _, sub = path.partition(".")
    assert (out["data"][root][sub] if sub else out["data"][root]) == after
    assert out["digests"] == snap.list_digests()


@pytest.mark.parametrize("path", PATHS)
def test_duplicate_on_either_side_falls_back_and_recovers(path):
    snap = SnapshotStore("h")
    q = snap.subscribe()
    unique = rows(path)
    duplicate = [*unique, {**unique[0], "extra": "duplicate"}]
    for items in (unique, duplicate, unique, duplicate):
        publish(snap, path, items)
        msg = take(q)
        assert msg["paths"][path] == items and "deltas" not in msg
        assert snap.list_digests() == {path: list_digest([_canon(i) for i in items])}
        publish(snap, path, items)
        assert q.empty()


@pytest.mark.parametrize("path", PATHS)
def test_large_delta_falls_back_to_whole_list(path):
    snap = SnapshotStore("h")
    q = snap.subscribe()
    publish(snap, path, rows(path))
    take(q)
    after = [{**r, "extra": "changed"} for r in rows(path)]
    publish(snap, path, after)
    msg = take(q)
    assert msg["paths"][path] == after and "deltas" not in msg


def test_multiple_lists_and_sibling_patch_keep_resync_digests():
    snap = SnapshotStore("h")
    q = snap.subscribe()
    usage = {p.split(".")[1]: rows(p) for p in PATHS[1:3]}
    snap.update_path("usage", {**usage, "burn": 1})
    take(q)
    held = copy.deepcopy(snap.snapshot)
    changed = {key: [{**r, "total": 99} if i == 5 else r for i, r in enumerate(rs)]
               for key, rs in usage.items()}
    snap.update_path("usage", {**changed, "burn": 2})
    msg = take(q)
    assert msg["paths"] == {"usage.burn": 2}
    assert set(msg["deltas"]) == set(PATHS[1:3])
    out = node({"data": held, "patch": msg, "paths": PATHS[1:3]})
    assert out["ok"] and out["digests"] == snap.list_digests()
    snap.update_nested("usage", "burn", 3)
    take(q)
    assert set(snap.list_digests()) == set(PATHS[1:3])
    snap.publish_resync()
    assert q.get_nowait()[1]["lists"] == out["digests"]


def test_resync_digest_matches_js_numbers_and_unicode_for_every_list():
    snap = SnapshotStore("h")
    for path in PATHS:
        items = rows(path)
        items[0]["numbers"] = [0.0, -0.0, 1.0, 0.000001, 1e-7, 1e20, 1e21, 5e-324,
                                0.30000000000000004, 2**53 - 1]
        items[0]["text"] = 'é😀\ud800'
        items[0]["nested"] = {"\ue000": 1, "😀": 2}
        root, _, sub = path.partition(".")
        if sub:
            snap.update_path(root, {**snap.snapshot[root], sub: items})
        else:
            snap.update_path(root, items)
    snap.update_path("beads", {"items": [{"id": "demo", "priority": 2}]})
    paths = [*PATHS, "beads.items"]
    out = node({"data": snap.snapshot, "paths": paths})
    assert set(snap.list_digests()) == set(paths)
    assert out["digests"] == snap.list_digests()


@pytest.mark.parametrize("root", ["sources", "usage"])
def test_consecutive_root_child_removals_converge(root):
    snap = SnapshotStore("h")
    q = snap.subscribe()
    held = {}
    parts = ({name: {"ok": True} for name in ("alpha", "beta", "gamma")}
             if root == "sources" else
             {"by_agent": rows("usage.by_agent"), "by_project": rows("usage.by_project"), "totals": {}})
    for count in (3, 2, 1):
        value = dict(list(parts.items())[:count])
        if root == "sources":
            snap.update_sources(value)
        else:
            snap.update_path(root, value)
        patch = take(q)
        out = node({"data": held, "patch": patch, "paths": list(snap.list_digests())})
        assert out["ok"]
        held = out["data"]
        assert held[root] == snap.snapshot[root] == value
        snap.publish_resync()
        event, resync = q.get_nowait()
        assert event == "resync" and resync["seq"] == patch["seq"]
        assert resync["lists"] == out["digests"]
        if root == "usage":
            assert set(resync["lists"]) == {f"usage.{k}" for k in value if k.startswith("by_")}
