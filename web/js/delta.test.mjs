// Plain-node test for delta.js. Run: node web/js/delta.test.mjs
// (server/tests/test_sync_js.py runs it under pytest).

import assert from "node:assert/strict";
import { applyDeltas, applyItemsDelta, digestsFor, listDigest } from "./delta.js";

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
const b = (id, extra = {}) => ({ id, title: `t ${id}`, labels: [], ...extra });

test("upsert replaces in place and appends new ids", () => {
  const out = applyItemsDelta([b("a"), b("b"), b("c")], { upsert: [b("b", { title: "new" }), b("d")], remove: [] });
  assert.deepEqual(out.map((i) => i.id), ["a", "b", "c", "d"]);
  assert.equal(out[1].title, "new");
});

test("remove drops ids and keeps the order of the rest", () => {
  const out = applyItemsDelta([b("a"), b("b"), b("c")], { upsert: [], remove: ["b"] });
  assert.deepEqual(out.map((i) => i.id), ["a", "c"]);
});

test("order puts a new item in the middle", () => {
  const out = applyItemsDelta([b("a"), b("b")], { upsert: [b("x")], remove: [], order: ["a", "x", "b"] });
  assert.deepEqual(out.map((i) => i.id), ["a", "x", "b"]);
});

test("a delta that does not fit gives null, never a wrong list", () => {
  assert.equal(applyItemsDelta(undefined, { upsert: [], remove: [] }), null); // no base
  assert.equal(applyItemsDelta([b("a")], { upsert: [], remove: ["zzz"] }), null); // removed an id we never had
  assert.equal(applyItemsDelta([b("a")], { upsert: [], remove: [], order: ["a", "q"] }), null); // unknown id in order
  assert.equal(applyItemsDelta([b("a"), b("b")], { upsert: [], remove: [], order: ["a"] }), null); // wrong length
  assert.equal(applyItemsDelta([b("a")], { remove: [] }), null); // malformed
  // right length, but the order names an id the list does not hold
  assert.equal(applyItemsDelta([b("a"), b("b")], { upsert: [], remove: [], order: ["a", "q"] }), null);
});

test("the input list is not changed", () => {
  const base = [b("a"), b("b")];
  applyItemsDelta(base, { upsert: [b("a", { title: "n" })], remove: ["b"] });
  assert.deepEqual(base, [b("a"), b("b")]);
});

test("applyDeltas is all or nothing", () => {
  const data = { beads: { items: [b("a")] }, other: { items: [b("q")] } };
  const bad = { "beads.items": { upsert: [b("n")], remove: [] }, "other.items": { upsert: [], remove: ["nope"] } };
  assert.equal(applyDeltas(data, bad), false);
  assert.deepEqual(data.beads.items.map((i) => i.id), ["a"]); // the good one was not applied either
  assert.equal(applyDeltas(data, { "beads.items": { upsert: [b("n")], remove: [] } }), true);
  assert.deepEqual(data.beads.items.map((i) => i.id), ["a", "n"]);
  assert.equal(applyDeltas({}, { "beads.items": { upsert: [], remove: [] } }), false); // no base at all
});

test("listDigest ignores key order and differs on any change", () => {
  const x = [{ id: "a", t: "é", n: 1, l: ["p"], z: null }];
  const same = [{ z: null, l: ["p"], n: 1, t: "é", id: "a" }];
  assert.equal(listDigest(x), listDigest(same));
  assert.notEqual(listDigest(x), listDigest([{ ...x[0], n: 2 }]));
  assert.notEqual(listDigest([b("a"), b("b")]), listDigest([b("b"), b("a")]));
  assert.match(listDigest([]), /^[0-9a-f]{8}$/);
});

test("digestsFor gives null for a path that holds no list", () => {
  assert.deepEqual(digestsFor({ beads: {} }, ["beads.items"]), { "beads.items": null });
});

console.log(`${passed} passed`);
