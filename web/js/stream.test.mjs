// Plain-node test for stream.js with a fake EventSource, fetch and clock.
// Run: node web/js/stream.test.mjs  (server/tests/test_sync_js.py runs it under pytest).

import assert from "node:assert/strict";
import { createStream } from "./stream.js";
import { beadAgeS, fmtDuration } from "./utils.js";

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

function rig({ hidden = false, fetchImpl } = {}) {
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
  const log = { full: [], patches: [], match: 0, conn: [], errors: 0, redraws: 0 };
  const stream = createStream({
    streamUrl: "/api/stream", snapshotUrl: "/api/snapshot", EventSource: FakeES, fetch: fakeFetch,
    ...clock, hidden: () => hidden, hasData: () => true,
    applyFull: (b) => log.full.push(b), applyPatch: (m) => log.patches.push(m.seq),
    onMatch: () => { log.match += 1; }, onVersion: () => {}, redrawBeads: () => { log.redraws += 1; },
    setConn: (c) => log.conn.push(c), onError: () => { log.errors += 1; },
  });
  return { stream, clock, sources, fetches, state, log };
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

console.log(`${passed} passed`);
