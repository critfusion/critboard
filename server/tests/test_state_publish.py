"""SnapshotStore sends a patch only when a path's content changed."""

import json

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
    assert set(data) == {"seq", "aux", "lists"}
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


# -- id-keyed list deltas (beads.items) -------------------------------------


def _bead(i, **kw):
    return {"id": f"b{i:04d}", "title": f"bead number {i} with a title of some length", "status": "open",
            "labels": ["x"], "repo": "demo", **kw}


def _beads(n, changes=None):
    changes = changes or {}
    items = [_bead(i, **changes.get(i, {})) for i in range(n)]
    return {"stats": {"open": n}, "items": items, "lanes": {"ready": [i["id"] for i in items]}}


def _apply(held, msg):
    """What the browser does with a patch: paths replace, deltas edit the list."""
    for path, value in msg["paths"].items():
        root, _, sub = path.partition(".")
        if sub:
            if not isinstance(held.get(root), dict):
                held[root] = {}
            held[root][sub] = value
        else:
            held[root] = value
    for path, d in msg.get("deltas", {}).items():
        root, _, sub = path.partition(".")
        items = [i for i in held[root][sub] if i["id"] not in set(d["remove"])]
        pos = {i["id"]: n for n, i in enumerate(items)}
        for u in d["upsert"]:
            if u["id"] in pos:
                items[pos[u["id"]]] = u
            else:
                pos[u["id"]] = len(items)
                items.append(u)
        if "order" in d:
            assert len(d["order"]) == len(items), "delta.js rejects an order of the wrong length"
            by = {i["id"]: i for i in items}
            items = [by[i] for i in d["order"]]
        held[root][sub] = items


def _patches(q):
    return [d for _e, d in _drain(q)]


def test_first_beads_publish_sends_each_part_whole():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    snap.update_path("beads", _beads(50))
    [msg] = _patches(q)
    assert set(msg["paths"]) == {"beads.stats", "beads.items", "beads.lanes"}
    assert "deltas" not in msg


def test_one_changed_bead_sends_a_delta_and_the_client_list_equals_the_full_list():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    held = {}
    snap.update_path("beads", _beads(300))
    _apply(held, _patches(q)[0])
    new = _beads(300, {7: {"labels": ["x", "y"], "repo": "other"}})
    snap.update_path("beads", new)
    [msg] = _patches(q)
    assert msg["paths"] == {}  # stats and lanes did not change
    assert msg["deltas"]["beads.items"]["upsert"] == [new["items"][7]]
    assert msg["deltas"]["beads.items"]["remove"] == []
    assert "order" not in msg["deltas"]["beads.items"]
    assert len(json.dumps(msg)) < len(json.dumps(new["items"])) / 20
    _apply(held, msg)
    assert held["beads"]["items"] == new["items"]


def test_added_and_removed_beads_are_a_delta_and_order_is_kept():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    held = {}
    snap.update_path("beads", _beads(300))
    _apply(held, _patches(q)[0])
    base = _beads(300)["items"]
    new_items = [i for n, i in enumerate(base) if n not in (3, 100)] + [_bead(900), _bead(901)]
    snap.update_path("beads", {**_beads(300), "items": new_items})
    [msg] = _patches(q)
    d = msg["deltas"]["beads.items"]
    assert d["remove"] == ["b0003", "b0100"]
    assert [u["id"] for u in d["upsert"]] == ["b0900", "b0901"]
    assert "order" not in d  # new ones went to the end, the rest kept their places
    _apply(held, msg)
    assert held["beads"]["items"] == new_items


def test_a_new_bead_inserted_in_the_middle_sends_the_order():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    held = {}
    snap.update_path("beads", _beads(300))
    _apply(held, _patches(q)[0])
    items = _beads(300)["items"]
    new_items = items[:10] + [_bead(950)] + items[10:]
    snap.update_path("beads", {**_beads(300), "items": new_items})
    [msg] = _patches(q)
    assert msg["deltas"]["beads.items"]["order"] == [i["id"] for i in new_items]
    _apply(held, msg)
    assert held["beads"]["items"] == new_items


def test_a_reordered_list_with_no_content_change_is_still_published():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    held = {}
    snap.update_path("beads", _beads(300))
    _apply(held, _patches(q)[0])
    items = _beads(300)["items"]
    swapped = [items[1], items[0], *items[2:]]
    snap.update_path("beads", {**_beads(300), "items": swapped})
    [msg] = _patches(q)
    _apply(held, msg)
    assert held["beads"]["items"] == swapped


def test_unchanged_beads_send_nothing_and_stats_alone_is_a_plain_path_patch():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    snap.update_path("beads", _beads(50))
    _drain(q)
    snap.update_path("beads", _beads(50))
    assert _drain(q) == []
    changed = _beads(50)
    changed["stats"] = {"open": 49}
    snap.update_path("beads", changed)
    [msg] = _patches(q)
    assert msg["paths"] == {"beads.stats": {"open": 49}} and "deltas" not in msg


def test_a_delta_that_is_not_smaller_than_the_list_sends_the_whole_list():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    snap.update_path("beads", _beads(3))
    _drain(q)
    new = _beads(3, {0: {"status": "closed"}, 1: {"status": "closed"}, 2: {"status": "closed"}})
    snap.update_path("beads", new)
    [msg] = _patches(q)
    assert msg["paths"]["beads.items"] == new["items"] and "deltas" not in msg


def test_resync_carries_a_digest_of_the_list_clients_hold():
    from critdash.state import _canon, list_digest

    snap = SnapshotStore(host="h")
    snap.update_path("beads", _beads(40))
    q = snap.subscribe()
    snap.publish_resync()
    [data] = _patches(q)
    want = list_digest([_canon(i) for i in _beads(40)["items"]])
    assert data["lists"] == {"beads.items": want}
    snap.update_path("beads", _beads(40, {5: {"repo": "moved"}}))
    _drain(q)
    snap.publish_resync()
    [after] = _patches(q)
    assert after["lists"]["beads.items"] != want


def test_duplicate_ids_fall_back_to_whole_list_patches():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    dup = {"stats": {}, "lanes": {}, "items": [_bead(1), _bead(1)]}
    snap.update_path("beads", dup)
    snap.update_path("beads", dup)
    assert len(_drain(q)) == 1
    snap.update_path("beads", {**dup, "items": [_bead(1), _bead(1, title="x")]})
    [(_e, msg)] = _drain(q)
    assert "beads.items" in msg["paths"]


def test_a_list_with_a_duplicate_id_then_clean_then_duplicate_again_reaches_the_client():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    held = {}
    dup = {"stats": {}, "lanes": {}, "items": [_bead(1), _bead(1, title="second copy"), _bead(2)]}
    clean = {"stats": {}, "lanes": {}, "items": [_bead(1), _bead(2)]}
    for state in (dup, clean, dup):
        snap.update_path("beads", state)
        for msg in _patches(q):
            _apply(held, msg)
        assert held["beads"]["items"] == state["items"]
    snap.publish_resync()
    [data] = _patches(q)
    from critdash.state import _canon, list_digest

    assert data["lists"] == {"beads.items": list_digest([_canon(i) for i in dup["items"]])}


def test_a_unique_list_after_a_duplicate_one_is_sent_whole_not_as_a_delta():
    # The held list has a duplicate id: a delta keyed by id cannot fit it.
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    held = {}
    dup = _beads(300)
    dup["items"] = [*dup["items"], _bead(5, title="second copy")]
    snap.update_path("beads", dup)
    _apply(held, _patches(q)[0])
    clean = _beads(300)
    snap.update_path("beads", clean)
    [msg] = _patches(q)
    assert "deltas" not in msg
    assert "beads.items" in msg["paths"]
    _apply(held, msg)
    assert held["beads"]["items"] == clean["items"]


def test_whole_value_and_split_publishes_clear_each_others_state():
    from critdash.state import _canon, list_digest

    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    held = {}
    states = [{"items": None}, {"items": [_bead(1)]}, {"items": None}, {"items": [_bead(1)]}]
    for state in states:
        snap.update_path("beads", state)
        for msg in _patches(q):
            _apply(held, msg)
        assert held["beads"] == state
        snap.publish_resync()
        [data] = _patches(q)
        want = {"beads.items": list_digest([_canon(i) for i in state["items"]])} if state["items"] else {}
        assert data["lists"] == want


def test_a_nested_list_patch_then_a_split_then_the_same_nested_patch_is_not_skipped():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    held = {}
    snap.update_nested("beads", "items", None)
    snap.update_path("beads", {"items": [_bead(1)]})
    snap.update_nested("beads", "items", None)
    for msg in _patches(q):
        _apply(held, msg)
    assert held["beads"]["items"] is None


def test_an_unchanged_duplicate_id_list_sends_nothing():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    dup = {"stats": {}, "lanes": {}, "items": [_bead(1), _bead(1)]}
    snap.update_path("beads", dup)
    snap.update_path("beads", dup)
    assert len(_drain(q)) == 1


def test_every_split_patch_gets_the_next_seq_and_the_resync_reports_it():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    snap.update_path("beads", _beads(300))  # whole parts
    snap.update_path("beads", _beads(300, {1: {"repo": "a"}}))  # delta
    snap.update_path("beads", _beads(300, {1: {"repo": "b"}}))  # delta
    msgs = _patches(q)
    assert [m["seq"] for m in msgs] == [1, 2, 3]
    assert "deltas" in msgs[1] and "deltas" in msgs[2]
    assert snap.seq == 3
    snap.publish_resync()
    [data] = _patches(q)
    assert data["seq"] == 3


def test_a_lone_surrogate_in_a_title_does_not_break_the_digest():
    from critdash.state import _canon, list_digest

    item = {"id": "a", "title": "bad \udc00 and \ud800x"}
    assert "\\udc00" in _canon(item)  # escaped like JSON.stringify does, so it encodes
    assert len(list_digest([_canon(item)])) == 8
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    snap.update_path("beads", {"stats": {}, "lanes": {}, "items": [item]})
    snap.publish_resync()  # must not raise
    assert _patches(q)[-1]["lists"]["beads.items"]


def test_source_health_only_sends_changed_collectors():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    health = {name: {"ok": True, "last_run": "first"} for name in ("agents", "usage", "worktrees")}
    snap.update_sources(health)
    first = take_source_patch(q)
    assert set(first["paths"]) == {"sources.agents", "sources.usage", "sources.worktrees"}
    snap.update_sources(health)
    assert q.empty()
    health["agents"]["last_run"] = "second"
    snap.update_sources(health)
    assert take_source_patch(q)["paths"] == {"sources.agents": health["agents"]}


def take_source_patch(q):
    event, patch = q.get_nowait()
    assert event == "patch" and q.empty()
    return patch


def test_split_root_removal_sends_whole_value_then_resumes_splitting():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    snap.update_sources({"agents": {"ok": True}, "usage": {"ok": True}})
    take_source_patch(q)
    snap.update_sources({"agents": {"ok": True}})
    assert take_source_patch(q)["paths"] == {"sources": {"agents": {"ok": True}}}
    snap.update_sources({"agents": {"ok": False}})
    assert take_source_patch(q)["paths"] == {"sources.agents": {"ok": False}}


def test_split_list_removal_does_not_leave_a_stale_client_list():
    snap = SnapshotStore(host="h")
    q = snap.subscribe()
    snap.update_path("usage", {"by_agent": [{"agent_id": "a", "window": "today"}],
                               "by_project": [{"project": "demo", "window": "today"}]})
    take_source_patch(q)
    remaining = {"by_agent": [{"agent_id": "a", "window": "today"}]}
    snap.update_path("usage", remaining)
    assert take_source_patch(q)["paths"] == {"usage": remaining}
    assert "usage.by_project" not in snap.list_digests()


def test_silent_whole_write_forgets_even_an_identical_root_hash():
    snap = SnapshotStore("h")
    snap.update_path("custom", {"burn": 1})
    q = snap.subscribe()
    snap.update_path("custom", {"retired": 99}, publish=False)
    assert q.empty()
    snap.update_path("custom", {"burn": 1})
    assert _drain(q) == [("patch", {"paths": {"custom": {"burn": 1}}, "seq": 2})]


def test_silent_version_write_invalidates_generic_patch_baseline():
    snap = SnapshotStore("h")
    snap.update_path("version", {"build": "old"})
    q = snap.subscribe()
    before_aux = snap.aux_rev()
    snap.set_version({"build": "new", "retired": 99}, publish=False)
    assert q.empty() and snap.aux_rev() != before_aux
    snap.update_path("version", {"build": "old"})
    assert _drain(q) == [("patch", {"paths": {"version": {"build": "old"}}, "seq": 2})]
