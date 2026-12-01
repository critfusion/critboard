// Keyed list deltas. The server sends {upsert: [items], remove: [ids],
// order?: [ids]} for a big list such as beads.items. Pure logic, no DOM.
// canonical() and listDigest() build the same strings as state.py's _canon()
// and list_digest(), so a resync event can check the list the client holds.

import { get, setPath } from "./utils.js";

// Apply a delta to a list. Returns the new list, or null when the delta does
// not fit the list we hold (no base list, a removed id we never had, an
// order that names an unknown id). The caller then fetches a snapshot.
const itemKeys = {
  "beads.items": (i) => i.id,
  agents: (i) => JSON.stringify([i.host === undefined ? "" : i.host, i.id ?? null, i.pane ?? null]),
  worktrees: (i) => JSON.stringify([i.host === undefined ? "" : i.host, i.path ?? null]),
  "usage.by_agent": (i) => JSON.stringify([i.agent_id ?? null, i.window ?? null]),
  "usage.by_project": (i) => JSON.stringify([i.project ?? null, i.window ?? null]),
};

export function applyItemsDelta(list, delta, key = itemKeys["beads.items"]) {
  if (!Array.isArray(list) || !delta || !Array.isArray(delta.upsert) || !Array.isArray(delta.remove)) return null;
  if ([...list, ...delta.upsert].some((i) => !i || typeof i !== "object")) return null;
  const ids = list.map(key), upsertIds = delta.upsert.map(key);
  if ([...ids, ...upsertIds, ...delta.remove].some((id) => typeof id !== "string")) return null;
  const gone = new Set(delta.remove);
  const have = new Set(ids);
  if (have.size !== ids.length || new Set(upsertIds).size !== upsertIds.length || gone.size !== delta.remove.length) return null;
  for (const id of gone) if (!have.has(id)) return null;
  const out = list.filter((i) => !gone.has(key(i)));
  const pos = new Map(out.map((i, n) => [key(i), n]));
  for (const item of delta.upsert) {
    const id = key(item);
    if (gone.has(id)) return null;
    if (pos.has(id)) {
      out[pos.get(id)] = item;
    } else {
      pos.set(id, out.length);
      out.push(item);
    }
  }
  if (delta.order) {
    if (!Array.isArray(delta.order) || delta.order.length !== out.length || new Set(delta.order).size !== out.length) return null;
    const byId = new Map(out.map((i) => [key(i), i]));
    const ordered = delta.order.map((id) => byId.get(id));
    if (ordered.some((i) => i === undefined)) return null;
    return ordered;
  }
  return out;
}

// Apply every delta in a patch message to `data`. All or nothing: returns
// false, and changes nothing, when any delta does not fit.
export function applyDeltas(data, deltas) {
  const next = {};
  for (const [path, delta] of Object.entries(deltas || {})) {
    const key = itemKeys[path];
    if (!key) return false;
    const list = applyItemsDelta(get(data, path), delta, key);
    if (list === null) return false;
    next[path] = list;
  }
  for (const [path, list] of Object.entries(next)) setPath(data, path, list);
  return true;
}

function canonical(v) {
  if (typeof v === "number") {
    const bytes = new Uint8Array(8);
    new DataView(bytes.buffer).setFloat64(0, v === 0 ? 0 : v);
    return "#" + Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  }
  if (Array.isArray(v)) return "[" + v.map(canonical).join(",") + "]";
  if (v !== null && typeof v === "object") {
    return "{" + Object.keys(v).sort().map((k) => JSON.stringify(k) + ":" + canonical(v[k])).join(",") + "}";
  }
  return JSON.stringify(v);
}

let crcTable = null;
function crc32(bytes) {
  if (!crcTable) {
    crcTable = new Uint32Array(256);
    for (let n = 0; n < 256; n++) {
      let c = n;
      for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
      crcTable[n] = c >>> 0;
    }
  }
  let c = 0xffffffff;
  for (const b of bytes) c = crcTable[(c ^ b) & 0xff] ^ (c >>> 8);
  return ((c ^ 0xffffffff) >>> 0).toString(16).padStart(8, "0");
}

export function listDigest(list) {
  return crc32(new TextEncoder().encode(list.map(canonical).join("\n")));
}

// {path: digest} for the paths a resync event names. A missing or non-list
// value gives null, which never equals a server digest.
export function digestsFor(data, paths) {
  const out = {};
  for (const p of paths) {
    const v = get(data, p);
    out[p] = Array.isArray(v) ? listDigest(v) : null;
  }
  return out;
}
