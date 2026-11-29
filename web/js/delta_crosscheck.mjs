// Replays the patches a Python SnapshotStore produced (a JSON file given as
// argv[2]) the way the browser does, and checks that the list we end with and
// its digest equal the server's. Run by server/tests/test_delta_js.py.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { applyDeltas, digestsFor } from "./delta.js";
import { setPath } from "./utils.js";

const run = JSON.parse(readFileSync(process.argv[2], "utf8"));
const data = structuredClone(run.initial);
let steps = 0;
for (const step of run.steps) {
  assert.equal(applyDeltas(data, step.msg.deltas), true);
  for (const [path, value] of Object.entries(step.msg.paths)) setPath(data, path, value);
  assert.deepEqual(data.beads.items, step.items, `list after step ${steps}`);
  assert.deepEqual(digestsFor(data, Object.keys(step.lists)), step.lists, `digest after step ${steps}`);
  steps += 1;
}
console.log(`${steps} steps passed`);
