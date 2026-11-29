"""SnapshotStore sends a patch only when a path's content changed."""

from critdash.state import SnapshotStore


def _drain(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


def test_identical_update_sends_no_patch_and_a_change_does():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    snap.update_path("worktrees", [{"path": "/a", "dirty": 0}])
    snap.update_path("worktrees", [{"path": "/a", "dirty": 0}])
    assert len(_drain(q)) == 1
    snap.update_path("worktrees", [{"path": "/a", "dirty": 1}])
    assert _drain(q) == [("patch", {"paths": {"worktrees": [{"path": "/a", "dirty": 1}]}})]


def test_a_collector_that_mutates_and_returns_the_same_object_is_still_published():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    state = {"n": 1}
    snap.update_path("k", state)
    state["n"] = 2
    snap.update_path("k", state)
    assert len(_drain(q)) == 2


def test_nested_patch_forgets_the_parent_hash():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    snap.update_path("usage", {"burn": 1})
    snap.update_nested("usage", "burn", 2)
    snap.update_path("usage", {"burn": 1})  # the client now holds burn=2: must resend
    assert len(_drain(q)) == 3
