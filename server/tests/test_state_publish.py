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
    assert _drain(q) == [
        ("patch", {"paths": {"worktrees": [{"path": "/a", "dirty": 1}]}, "seq": 2})
    ]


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


def test_patches_carry_a_running_seq_and_a_skipped_duplicate_does_not_count():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    snap.update_path("a", 1)
    snap.update_path("a", 1)  # same content: no patch, no seq
    snap.update_path("b", 2)
    assert [d["seq"] for _e, d in _drain(q)] == [1, 2]


def test_resync_is_a_small_event_not_the_full_body():
    snap = SnapshotStore(host="h")
    snap.set_settings_provider(lambda: {"timezone": "UTC"})
    snap.update_path("worktrees", [{"path": "/a"}] * 1000)
    q = snap.subscribe()
    snap.publish_resync()
    [(event, data)] = _drain(q)
    assert event == "resync"
    assert set(data) == {"seq", "aux"}
    assert data["seq"] == 1


def test_resync_matches_the_snapshot_body_until_settings_or_version_change():
    settings = {"timezone": "UTC"}
    snap = SnapshotStore(host="h")
    snap.set_settings_provider(lambda: settings)
    snap.update_path("agents", [])
    q = snap.subscribe()
    body = snap.with_sync(dict(snap.full_snapshot()))
    snap.publish_resync()
    snap.publish_resync()
    first, second = (d for _e, d in _drain(q))
    assert (first["seq"], first["aux"]) == (body["seq"], body["aux"]) == (second["seq"], second["aux"])
    settings["timezone"] = "Asia/Tokyo"  # a layout save: patches never carry this
    snap.publish_resync()
    [(_e, changed)] = _drain(q)
    assert changed["aux"] != body["aux"]
    snap.set_version({"build": "x", "started_at": "t"}, publish=False)
    snap.publish_resync()
    [(_e, after_version)] = _drain(q)
    assert after_version["aux"] != changed["aux"]


def test_a_lagging_subscriber_is_ended_not_left_open_and_silent():
    # Its queue is full: the store drops it. The stream must end (the browser
    # then reconnects and gets a full snapshot) instead of idling forever.
    from critdash.state import CLOSE_FRAME

    snap = SnapshotStore(host="h")
    slow = snap.subscribe()
    fast = snap.subscribe()
    for i in range(slow.maxsize):
        snap.update_path("k", i)
        fast.get_nowait()  # the fast client keeps up
    snap.update_path("k", "overflow")
    assert slow not in snap._subscribers and fast in snap._subscribers
    assert slow.get_nowait() == CLOSE_FRAME
    assert slow.empty()
