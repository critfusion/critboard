// Plain-node test for sync.js. Run: node web/js/sync.test.mjs
// (server/tests/test_sync_js.py runs it under pytest).

import assert from "node:assert/strict";
import { createSync } from "./sync.js";
import { beadAgeS, fmtDuration } from "./utils.js";

let passed = 0;
function test(name, fn) {
  try {
    fn();
    passed += 1;
  } catch (err) {
    console.error(`FAIL: ${name}`);
    throw err;
  }
}

test("resync with the same seq and aux keeps state", () => {
  const s = createSync();
  s.snapshot({ seq: 5, aux: "a" });
  assert.equal(s.resync({ seq: 5, aux: "a" }), "match");
});

test("resync with a different seq or aux asks for a snapshot", () => {
  const s = createSync();
  s.snapshot({ seq: 5, aux: "a" });
  assert.equal(s.resync({ seq: 6, aux: "a" }), "fetch");
  const t = createSync();
  t.snapshot({ seq: 5, aux: "a" });
  assert.equal(t.resync({ seq: 5, aux: "b" }), "fetch");
});

test("in-order patches apply, old ones skip", () => {
  const s = createSync();
  s.snapshot({ seq: 5, aux: "a" });
  assert.equal(s.patch({ seq: 5 }), "skip");
  assert.equal(s.patch({ seq: 6 }), "apply");
  assert.equal(s.patch({ seq: 7 }), "apply");
  assert.equal(s.resync({ seq: 7, aux: "a" }), "match");
});

test("a gap asks for a snapshot, holds later patches, replays the newer ones", () => {
  const s = createSync();
  s.snapshot({ seq: 5, aux: "a" });
  assert.equal(s.patch({ seq: 8 }), "fetch");
  assert.equal(s.patch({ seq: 9 }), "hold");
  const held = s.snapshot({ seq: 8, aux: "a" });
  assert.deepEqual(held.map((m) => m.seq), [8, 9]);
  assert.deepEqual(held.map((m) => s.patch(m)), ["skip", "apply"]);
});

test("after diverged(), a blocked fetch leaves seq stale so the next event fetches", () => {
  const s = createSync();
  s.snapshot({ seq: 5, aux: "a" });
  assert.equal(s.patch({ seq: 6 }), "apply"); // seq moves before applyPatch says it did not fit
  s.diverged();
  assert.equal(s.patch({ seq: 7 }), "hold");
  s.fetchFailed(); // the refetch was blocked by backoff
  assert.equal(s.resync({ seq: 6, aux: "a" }), "fetch"); // not "match": patch 6 was lost
  s.fetchFailed();
  assert.equal(s.patch({ seq: 7 }), "fetch");
});

test("a failed fetch lets the next resync try again", () => {
  const s = createSync();
  s.snapshot({ seq: 5, aux: "a" });
  assert.equal(s.resync({ seq: 6, aux: "a" }), "fetch");
  assert.equal(s.resync({ seq: 6, aux: "a" }), "hold");
  s.fetchFailed();
  assert.equal(s.resync({ seq: 6, aux: "a" }), "fetch");
});

test("a server without seq: patches apply, resync never matches", () => {
  const s = createSync();
  s.snapshot({});
  assert.equal(s.patch({ paths: {} }), "apply");
  assert.equal(s.resync({}), "fetch");
});

// ---- bead age is computed in the browser from created_at ----
test("beadAgeS counts from created_at", () => {
  const now = Date.parse("2026-11-28T12:00:00Z");
  assert.equal(beadAgeS({ created_at: "2026-11-28T11:58:30Z" }, now), 90);
  assert.equal(fmtDuration(beadAgeS({ created_at: "2026-11-27T09:00:00Z" }, now)), "1d 3h");
});

test("beadAgeS grows with the clock and is null without a usable created_at", () => {
  const b = { created_at: "2026-11-28T12:00:00Z" };
  const t0 = Date.parse("2026-11-28T12:01:00Z");
  assert.equal(beadAgeS(b, t0 + 30000) - beadAgeS(b, t0), 30);
  assert.equal(beadAgeS({}, t0), null);
  assert.equal(beadAgeS({ created_at: "junk" }, t0), null);
  assert.equal(beadAgeS({ created_at: "2026-11-28T12:05:00Z" }, t0), 0); // clock skew: never negative
});

console.log(`${passed} passed`);
