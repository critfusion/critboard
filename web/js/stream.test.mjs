// Plain-node test for stream.js with a fake EventSource, fetch and clock.
// Run: node web/js/stream.test.mjs  (server/tests/test_sync_js.py runs it under pytest).

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { createStream } from "./stream.js";
import { beadAgeS, fmtDuration, setPath } from "./utils.js";
import { applyDeltas, digestsFor } from "./delta.js";

let passed = 0;
async function test(name, fn) {
  try {
    await fn();
    passed += 1;
  } catch (err) {
    console.error(`FAIL: ${name}`);
    throw err;
  }
}
const tick = () => new Promise((r) => setImmediate(r));

function rig({ hidden = false, fetchImpl, ES } = {}) {
  let nowMs = Date.parse("2026-11-28T12:00:00Z");
  const timers = [];
  const clock = {
    now: () => nowMs,
    setInterval: (fn, ms) => { const t = { fn, ms, next: nowMs + ms, every: true }; timers.push(t); return t; },
    clearInterval: (t) => { const i = timers.indexOf(t); if (i >= 0) timers.splice(i, 1); },
    setTimeout: (fn, ms) => { const t = { fn, ms, next: nowMs + ms, every: false }; timers.push(t); return t; },
    clearTimeout: (t) => clock.clearInterval(t),
    advance(ms) {
      const end = nowMs + ms;
      for (;;) {
        const due = timers.filter((t) => t.next <= end).sort((a, b) => a.next - b.next)[0];
        if (!due) break;
        nowMs = due.next;
        if (due.every) due.next += due.ms; else timers.splice(timers.indexOf(due), 1);
        due.fn();
      }
      nowMs = end;
    },
  };
  const sources = [];
  class FakeES {
    constructor(url) { this.url = url; this.l = {}; this.closed = false; sources.push(this); }
    addEventListener(t, fn) { (this.l[t] ||= []).push(fn); }
    close() { this.closed = true; }
    emit(t, data) { for (const fn of this.l[t] || []) fn({ data: data === undefined ? undefined : JSON.stringify(data) }); }
  }
  const fetches = [];
  const state = { next: { ok: true, body: { seq: 0, aux: "a" } }, hold: null };
  const fakeFetch = fetchImpl || (async (url, opts) => {
    fetches.push({ url, opts });
    if (state.hold) await state.hold;
    const n = state.next;
    return { ok: n.ok, status: n.ok ? 200 : 500, json: async () => n.body };
  });
  const data = { cur: {} };
  const log = { full: [], patches: [], match: 0, conn: [], errors: 0, redraws: 0 };
  const stream = createStream({
    streamUrl: "/api/stream", snapshotUrl: "/api/snapshot", EventSource: ES || FakeES, fetch: fakeFetch,
    ...clock, hidden: () => hidden, hasData: () => true,
    applyFull: (b) => { log.full.push(b); data.cur = b; },
    applyDeltas: (dl) => applyDeltas(data.cur, dl),
    applyPatch: (m) => {
      log.patches.push(m.seq);
      for (const [path, value] of Object.entries(m.paths || {})) setPath(data.cur, path, value);
    },
    listDigests: (paths) => digestsFor(data.cur, paths),
    onMatch: () => { log.match += 1; }, onVersion: () => {}, redrawBeads: () => { log.redraws += 1; },
    setConn: (c) => log.conn.push(c), onError: () => { log.errors += 1; },
  });
  return { stream, clock, sources, fetches, state, log, data, timers };
}

await test("a gap causes exactly one /api/snapshot fetch; held patches replay after it", async () => {
  const r = rig();
  r.stream.connect();
  const es = r.sources[0];
  es.emit("snapshot", { seq: 5, aux: "a" });
  let release;
  r.state.hold = new Promise((res) => { release = res; });
  r.state.next = { ok: true, body: { seq: 8, aux: "a" } };
  es.emit("patch", { seq: 8, paths: {} }); // 6 and 7 never arrived
  es.emit("patch", { seq: 9, paths: {} }); // arrives while the fetch runs
  es.emit("patch", { seq: 10, paths: {} });
  await tick();
  assert.equal(r.fetches.length, 1);
  assert.equal(r.fetches[0].url, "/api/snapshot");
  assert.deepEqual(r.log.patches, []); // nothing applied out of order
  release();
  await tick(); await tick();
  assert.equal(r.fetches.length, 1);
  assert.deepEqual(r.log.patches, [9, 10]); // 8 is inside the snapshot; 9 and 10 replay
  assert.equal(r.log.full.length, 2); // the connect frame and the fetched body
});

await test("the fetch carries an abort signal", async () => {
  const r = rig();
  r.stream.connect();
  r.sources[0].emit("snapshot", { seq: 1, aux: "a" });
  r.sources[0].emit("resync", { seq: 2, aux: "a" });
  await tick();
  assert.ok(r.fetches[0].opts.signal instanceof AbortSignal);
});

await test("resync: a current client keeps its state, a behind client fetches", async () => {
  const r = rig();
  r.stream.connect();
  const es = r.sources[0];
  es.emit("snapshot", { seq: 5, aux: "a" });
  es.emit("resync", { seq: 5, aux: "a" });
  await tick();
  assert.equal(r.log.match, 1);
  assert.equal(r.fetches.length, 0);
  r.state.next = { ok: true, body: { seq: 6, aux: "a" } };
  es.emit("resync", { seq: 6, aux: "a" });
  await tick(); await tick();
  assert.equal(r.fetches.length, 1);
  assert.equal(r.log.match, 1);
});

await test("a failing endpoint is not refetched on every patch (backoff)", async () => {
  const r = rig();
  r.stream.connect();
  const es = r.sources[0];
  es.emit("snapshot", { seq: 1, aux: "a" });
  r.state.next = { ok: false, body: null };
  es.emit("patch", { seq: 5, paths: {} });
  await tick(); await tick();
  assert.equal(r.fetches.length, 1);
  assert.equal(r.log.errors, 1);
  for (let i = 6; i < 12; i++) { es.emit("patch", { seq: i, paths: {} }); await tick(); await tick(); }
  assert.equal(r.fetches.length, 1); // blocked for the first backoff
  r.clock.advance(2500);
  es.emit("patch", { seq: 12, paths: {} });
  await tick(); await tick();
  assert.equal(r.fetches.length, 2);
  r.clock.advance(2500); // the second wait is longer (4 s)
  es.emit("patch", { seq: 13, paths: {} });
  await tick(); await tick();
  assert.equal(r.fetches.length, 2);
  r.clock.advance(2000);
  es.emit("patch", { seq: 14, paths: {} });
  await tick(); await tick();
  assert.equal(r.fetches.length, 3);
});

await test("a reconnect frame discards patches held for the old connection", async () => {
  const r = rig();
  r.stream.connect();
  const es = r.sources[0];
  es.emit("snapshot", { seq: 50, aux: "a" });
  let release;
  r.state.hold = new Promise((res) => { release = res; });
  r.state.next = { ok: true, body: { seq: 60, aux: "a" } };
  es.emit("patch", { seq: 55, paths: {} }); // gap: fetch starts
  es.emit("patch", { seq: 56, paths: {} }); // held
  await tick();
  // the server restarted; the new stream starts again from a low seq
  es.emit("snapshot", { seq: 2, aux: "b" });
  release();
  await tick(); await tick();
  assert.deepEqual(r.log.patches, []); // 56 is never replayed
  assert.equal(r.fetches.length, 1); // and does not start a second fetch
  assert.equal(r.log.full.length, 2); // the stale fetched body (seq 60) was not applied
  assert.deepEqual(r.log.full.map((b) => b.seq), [50, 2]);
  es.emit("patch", { seq: 3, paths: {} });
  assert.deepEqual(r.log.patches, [3]);
});

await test("a bead age label changes after a 30 s timer advance, not before", async () => {
  const r = rig();
  const bead = { created_at: "2026-11-28T11:55:00Z" };
  const label = { text: "" };
  const draw = () => { label.text = fmtDuration(beadAgeS(bead, r.clock.now())); };
  const s = createStream({
    streamUrl: "/s", snapshotUrl: "/n", EventSource: function () {}, fetch: async () => {},
    ...r.clock, hidden: () => false, hasData: () => true, redrawBeads: draw,
    applyFull() {}, applyPatch() {}, onMatch() {}, onVersion() {}, setConn() {},
  });
  draw();
  const first = label.text;
  s.startBeadRedraw();
  r.clock.advance(29000);
  assert.equal(label.text, first);
  r.clock.advance(1500);
  assert.notEqual(label.text, first);
  assert.equal(label.text, fmtDuration(beadAgeS(bead, r.clock.now())));
});

await test("the bead redraw skips a hidden tab", async () => {
  const r = rig({ hidden: true });
  r.stream.startBeadRedraw();
  r.clock.advance(65000);
  assert.equal(r.log.redraws, 0);
});

await test("a quiet line reconnects after about 45 s; pings keep it open", async () => {
  const r = rig();
  r.stream.connect();
  for (let i = 0; i < 8; i++) { // 80 s of pings every 10 s
    r.clock.advance(10000);
    r.sources[0].emit("ping", {});
  }
  assert.equal(r.sources.length, 1);
  assert.equal(r.sources[0].closed, false);
  r.clock.advance(50000); // silence
  assert.equal(r.sources[0].closed, true);
  assert.ok(r.log.conn.includes("reconnecting"));
  r.clock.advance(1500); // reconnect timer fires; snapshot fetch, then a new stream
  await tick(); await tick();
  assert.equal(r.sources.length, 2);
  assert.equal(r.fetches.length, 1);
});

const bead = (id, extra = {}) => ({ id, title: `t ${id}`, ...extra });

await test("a delta applies to the held list; the result equals the full list", async () => {
  const r = rig();
  r.stream.connect();
  const es = r.sources[0];
  es.emit("snapshot", { seq: 1, aux: "a", beads: { items: [bead("a"), bead("b")] } });
  es.emit("patch", { seq: 2, paths: {}, deltas: { "beads.items": { upsert: [bead("b", { title: "new" }), bead("c")], remove: ["a"] } } });
  assert.deepEqual(r.data.cur.beads.items, [bead("b", { title: "new" }), bead("c")]);
  assert.equal(r.fetches.length, 0);
});

await test("a delta with no base list (or a removed id we never had) fetches once and never shows a wrong list", async () => {
  const r = rig();
  r.stream.connect();
  const es = r.sources[0];
  es.emit("snapshot", { seq: 1, aux: "a", beads: { items: [bead("a")] } });
  r.state.next = { ok: true, body: { seq: 3, aux: "a", beads: { items: [bead("a"), bead("z")] } } };
  es.emit("patch", { seq: 2, paths: {}, deltas: { "beads.items": { upsert: [], remove: ["ghost"] } } });
  es.emit("patch", { seq: 3, paths: {}, deltas: { "beads.items": { upsert: [bead("z")], remove: [] } } }); // held
  assert.deepEqual(r.data.cur.beads.items, [bead("a")]); // not changed by the bad delta
  assert.deepEqual(r.log.patches, []); // seq 2 did not fit: its paths are not applied
  await tick(); await tick();
  assert.equal(r.fetches.length, 1);
  assert.deepEqual(r.data.cur.beads.items, [bead("a"), bead("z")]); // the fetched list
  const empty = rig();
  empty.stream.connect();
  empty.sources[0].emit("snapshot", { seq: 1, aux: "a" }); // no beads at all
  empty.sources[0].emit("patch", { seq: 2, paths: {}, deltas: { "beads.items": { upsert: [bead("a")], remove: [] } } });
  await tick(); await tick();
  assert.equal(empty.fetches.length, 1);
});

await test("a delta that arrives after a seq gap fetches and is not applied", async () => {
  const r = rig();
  r.stream.connect();
  const es = r.sources[0];
  es.emit("snapshot", { seq: 1, aux: "a", beads: { items: [bead("a")] } });
  r.state.next = { ok: true, body: { seq: 4, aux: "a", beads: { items: [bead("a"), bead("q")] } } };
  es.emit("patch", { seq: 4, paths: {}, deltas: { "beads.items": { upsert: [bead("q")], remove: [] } } }); // 2, 3 lost
  await tick(); await tick();
  assert.equal(r.fetches.length, 1);
  assert.deepEqual(r.data.cur.beads.items.map((i) => i.id), ["a", "q"]); // q once, not twice
});

await test("a resync whose list digest differs fetches; one that matches does not", async () => {
  const r = rig();
  r.stream.connect();
  const es = r.sources[0];
  const items = [bead("a"), bead("b")];
  es.emit("snapshot", { seq: 5, aux: "a", beads: { items } });
  es.emit("resync", { seq: 5, aux: "a", lists: digestsFor({ beads: { items } }, ["beads.items"]) });
  await tick();
  assert.equal(r.log.match, 1);
  assert.equal(r.fetches.length, 0);
  r.state.next = { ok: true, body: { seq: 5, aux: "a", beads: { items: [bead("a"), bead("b", { title: "x" })] } } };
  es.emit("resync", { seq: 5, aux: "a", lists: { "beads.items": "00000000" } }); // same seq, content differs
  await tick(); await tick();
  assert.equal(r.fetches.length, 1);
  assert.equal(r.log.match, 1);
});

await test("a lost stream stops the quiet-line watchdog until the next connect", async () => {
  const r = rig();
  r.stream.connect();
  r.sources[0].emit("snapshot", { seq: 1, aux: "a" });
  assert.equal(r.timers.filter((t) => t.every).length, 1);
  r.sources[0].l.error[0]();
  assert.equal(r.sources[0].closed, true);
  assert.equal(r.timers.filter((t) => t.every).length, 0);
  r.clock.advance(1500);
  await tick(); await tick();
  assert.equal(r.sources.length, 2);
  assert.equal(r.timers.filter((t) => t.every).length, 1);
});

await test("the reconnect delay resets on the first snapshot, not on open", async () => {
  const r = rig();
  r.stream.connect();
  const delays = [];
  for (let i = 0; i < 4; i++) { // the stream opens, then fails: no snapshot frame ever arrives
    const es = r.sources[r.sources.length - 1];
    es.emit("open");
    const before = r.timers.filter((t) => !t.every).length;
    es.l.error[0]();
    const t = r.timers.filter((t2) => !t2.every).slice(-1)[0];
    delays.push(t.ms);
    r.clock.advance(t.ms + 10);
    await tick(); await tick();
  }
  assert.deepEqual(delays, [1000, 2000, 4000, 8000]);
  const es = r.sources[r.sources.length - 1];
  es.emit("open");
  es.emit("snapshot", { seq: 1, aux: "a" }); // now the server has answered
  es.l.error[0]();
  assert.equal(r.timers.filter((t) => !t.every).slice(-1)[0].ms, 1000);
});

await test("without AbortSignal.timeout the fetch still gets a signal that aborts after 10 s", async () => {
  const saved = AbortSignal.timeout;
  AbortSignal.timeout = undefined;
  try {
    let seen;
    const r = rig({ fetchImpl: async (url, opts) => { seen = opts.signal; return new Promise(() => {}); } });
    r.stream.connect();
    r.sources[0].emit("snapshot", { seq: 1, aux: "a" });
    r.sources[0].emit("resync", { seq: 2, aux: "a" });
    await tick();
    assert.ok(seen instanceof AbortSignal);
    assert.equal(seen.aborted, false);
    r.clock.advance(9000);
    assert.equal(seen.aborted, false);
    r.clock.advance(1500);
    assert.equal(seen.aborted, true);
  } finally {
    AbortSignal.timeout = saved;
  }
});

await test("a throwing EventSource constructor schedules a reconnect instead of crashing", async () => {
  let calls = 0;
  const Throwing = function () { calls += 1; if (calls === 1) throw new Error("no EventSource"); this.l = {}; this.addEventListener = (t, f) => { (this.l[t] ||= []).push(f); }; this.close = () => {}; };
  const r = rig({ ES: Throwing });
  r.stream.connect(); // must not throw
  assert.equal(r.log.errors, 1);
  assert.ok(r.log.conn.includes("reconnecting"));
  r.clock.advance(1500);
  await tick(); await tick();
  assert.equal(calls, 2);
});

await test("a delta that does not fit while the fetch is backed off: the next resync still fetches", async () => {
  const r = rig();
  r.stream.connect();
  const es = r.sources[0];
  es.emit("snapshot", { seq: 1, aux: "a", beads: { items: [bead("a")] } });
  r.state.next = { ok: false, body: null };
  es.emit("patch", { seq: 2, paths: { "beads.stats": { open: 9 } }, deltas: { "beads.items": { upsert: [], remove: ["ghost"] } } });
  await tick(); await tick();
  assert.equal(r.fetches.length, 1);
  assert.deepEqual(r.log.patches, []); // the patch that did not fit is not applied
  es.emit("resync", { seq: 2, aux: "a" }); // backed off: no fetch yet, and it must not count as a match
  await tick(); await tick();
  assert.equal(r.fetches.length, 1);
  assert.equal(r.log.match, 0);
  r.state.next = { ok: true, body: { seq: 2, aux: "a", beads: { items: [bead("a"), bead("n")] } } };
  r.clock.advance(2500);
  es.emit("resync", { seq: 2, aux: "a" });
  await tick(); await tick();
  assert.equal(r.fetches.length, 2);
  assert.deepEqual(r.data.cur.beads.items.map((i) => i.id), ["a", "n"]);
});

await test("mixed root and usage deltas render once and match every resync digest", async () => {
  const r = rig(); r.stream.connect(); const es = r.sources[0];
  const body = {seq: 1, aux: "a", worktrees: [{host: "a", path: "/repo", dirty: 0}, {host: "b", path: "/repo", dirty: 0}],
    usage: {by_agent: [{agent_id: "a", window: "today", total: 0}],
      by_project: [{project: "demo", window: "today", cost_usd: 0.0}]}};
  es.emit("snapshot", body);
  const changed = {host: "a", path: "/repo", dirty: 3};
  es.emit("patch", {seq: 2, paths: {}, deltas: {
    worktrees: {upsert: [changed], remove: []},
    "usage.by_agent": {upsert: [{agent_id: "a", window: "today", total: 5}], remove: []},
    "usage.by_project": {upsert: [{project: "demo", window: "today", cost_usd: 1e-6}], remove: []},
  }});
  assert.deepEqual(r.data.cur.worktrees, [changed, {host: "b", path: "/repo", dirty: 0}]);
  assert.deepEqual(r.log.patches, [2]);
  const paths = ["worktrees", "usage.by_agent", "usage.by_project"];
  es.emit("resync", {seq: 2, aux: "a", lists: digestsFor(r.data.cur, paths)});
  await tick(); assert.equal(r.fetches.length, 0); assert.equal(r.log.match, 1);
  const before = structuredClone(r.data.cur);
  es.emit("patch", {seq: 3, paths: {"usage.burn": {total: 999}}, deltas: {
    worktrees: {upsert: [{...changed, dirty: 8}], remove: []},
    "usage.by_agent": {upsert: [], remove: [JSON.stringify(["ghost", "today"])]},
  }});
  assert.deepEqual(r.data.cur, before);
  assert.deepEqual(r.log.patches, [2]);
  await tick(); assert.equal(r.fetches.length, 1);
});

await test("consecutive root-child removals from the server converge without a refetch", async () => {
  // Generate real wire messages: hand-written patches would conceal a server regression.
  const result = spawnSync(process.env.PYTHON || "python3", ["-c", `
import copy, json
from critdash.state import SnapshotStore
out = []
for root, parts in (
    ("sources", {name: {"ok": True} for name in ("alpha", "beta", "gamma")}),
    ("usage", {"by_agent": [{"agent_id": "a", "window": "today"}],
               "by_project": [{"project": "p", "window": "today"}], "totals": {}}),
):
    store = SnapshotStore("h")
    queue = store.subscribe()
    steps = []
    for count in (3, 2, 1):
        value = dict(list(parts.items())[:count])
        if root == "sources": store.update_sources(value)
        else: store.update_path(root, value)
        patch = queue.get_nowait()[1]
        store.publish_resync()
        steps.append({"value": copy.deepcopy(value), "patch": patch, "resync": queue.get_nowait()[1]})
    out.append({"root": root, "steps": steps})
print(json.dumps(out))
`], { cwd: fileURLToPath(new URL("../../server", import.meta.url)), encoding: "utf8", timeout: 20000 });
  assert.equal(result.status, 0, result.stderr || String(result.error));
  for (const {root, steps} of JSON.parse(result.stdout)) {
    const r = rig(); r.stream.connect(); const es = r.sources[0];
    es.emit("snapshot", {seq: 0, aux: steps[0].resync.aux, [root]: {}});
    for (const [index, {value, patch, resync}] of steps.entries()) {
      es.emit("patch", patch);
      assert.deepEqual(r.data.cur[root], value);
      es.emit("resync", resync);
      await tick();
      assert.equal(r.log.match, index + 1);
      assert.equal(r.fetches.length, 0);
    }
  }
});

await test("a sibling patch then removal from the server converges and resyncs", async () => {
  const result = spawnSync(process.env.PYTHON || "python3", ["-c", `
import copy, json
from critdash.state import SnapshotStore
out = []
for root in ("usage", "sources"):
    store = SnapshotStore("h")
    value = {"burn": 1, "budget": 2}
    if root == "usage": value["by_agent"] = [{"agent_id": "demo", "window": "today"}]
    else: value["alpha"] = {"ok": True}
    def publish(value):
        if root == "sources": store.update_sources(value)
        else: store.update_path(root, value)
    publish(value)
    initial = copy.deepcopy(store.with_sync(dict(store.full_snapshot())))
    queue = store.subscribe()
    store.update_nested(root, "burn", 3)
    publish({k: v for k, v in store.snapshot[root].items() if k != "budget"})
    store.publish_resync()
    events = []
    while not queue.empty(): events.append(queue.get_nowait())
    out.append({"root": root, "initial": initial, "events": events,
                "expected": store.snapshot[root]})
print(json.dumps(out))
`], { cwd: fileURLToPath(new URL("../../server", import.meta.url)), encoding: "utf8", timeout: 20000 });
  assert.equal(result.status, 0, result.stderr || String(result.error));
  for (const {root, initial, events, expected} of JSON.parse(result.stdout)) {
    const r = rig(); r.stream.connect(); const es = r.sources[0];
    es.emit("snapshot", initial);
    for (const [event, data] of events) es.emit(event, data);
    await tick();
    assert.deepEqual(r.data.cur[root], expected);
    assert.equal(r.log.match, 1);
    assert.equal(r.fetches.length, 0);
  }
});

await test("old and late snapshot clients converge after silent writes without a refetch", async () => {
  const result = spawnSync(process.env.PYTHON || "python3", ["-c", `
import copy, json
from critdash.state import SnapshotStore
out = []
for root in ("usage", "sources"):
    for silent in ("nested", "whole"):
        store = SnapshotStore("h")
        value = {"burn": 1}
        if root == "usage": value["by_agent"] = [{"agent_id": "demo", "window": "today"}]
        store.update_path(root, copy.deepcopy(value))
        early = copy.deepcopy(store.with_sync(dict(store.full_snapshot())))
        if silent == "nested": store.update_nested(root, "retired", 99, publish=False)
        else: store.update_path(root, {**copy.deepcopy(value), "retired": 99}, publish=False)
        late = copy.deepcopy(store.with_sync(dict(store.full_snapshot())))
        queue = store.subscribe()
        value["burn"] = 2
        if root == "sources": store.update_sources(value)
        else: store.update_path(root, value)
        store.publish_resync()
        events = []
        while not queue.empty(): events.append(queue.get_nowait())
        out.append({"root": root, "early": early, "late": late, "events": events,
                    "expected": store.snapshot[root]})
print(json.dumps(out))
`], { cwd: fileURLToPath(new URL("../../server", import.meta.url)), encoding: "utf8", timeout: 20000 });
  assert.equal(result.status, 0, result.stderr || String(result.error));
  for (const {root, early, late, events, expected} of JSON.parse(result.stdout)) {
    for (const snapshot of [early, late]) {
      const r = rig(); r.stream.connect(); const es = r.sources[0];
      es.emit("snapshot", snapshot);
      for (const [event, data] of events) {
        es.emit(event, data);
        assert.deepEqual(r.data.cur[root], expected);
      }
      await tick();
      assert.equal(r.log.match, 1);
      assert.equal(r.fetches.length, 0);
    }
  }
});

console.log(`${passed} passed`);
