// Live-data glue: the EventSource, the fetch of /api/snapshot, the quiet-line
// watchdog and the 30 s bead redraw. No DOM and no globals: app.js passes in
// everything it needs, and stream.test.mjs passes in fakes.
//
// deps: streamUrl, snapshotUrl, EventSource, fetch, setTimeout, clearTimeout,
// setInterval, clearInterval, now(), hidden(), hasData(),
// applyFull(body), applyDeltas(deltas) (false when they do not fit), applyPatch(msg),
// listDigests(paths), onMatch(), onVersion(v), redrawBeads(),
// setConn(status), onError(err)

import { createSync } from "./sync.js";

const FETCH_TIMEOUT_MS = 10000;
const SILENCE_MS = 45000; // the server pings every 15 s
const WATCHDOG_EVERY_MS = 5000;
const BEAD_REDRAW_MS = 30000;
const RECONNECT_MAX_MS = 30000;
const FETCH_BACKOFF_FIRST_MS = 2000;
const FETCH_BACKOFF_MAX_MS = 60000;

export function createStream(d) {
  const sync = createSync();
  let es = null;
  let backoffMs = 1000;
  let attempt = 0;
  let generation = 0; // bumped by each connect frame; an older fetch is stale
  let fetchFailures = 0;
  let fetchBlockedUntil = 0;
  let lastEvent = 0;
  let watchdog = null;

  // AbortSignal.timeout is missing before Safari 16.
  function timeoutSignal(ms) {
    if (typeof AbortSignal.timeout === "function") return { signal: AbortSignal.timeout(ms), done() {} };
    const ac = new AbortController();
    const t = d.setTimeout(() => ac.abort(), ms);
    return { signal: ac.signal, done: () => d.clearTimeout(t) };
  }

  async function fetchSnapshot() {
    const { signal, done } = timeoutSignal(FETCH_TIMEOUT_MS);
    try {
      const res = await d.fetch(d.snapshotUrl, { cache: "no-store", signal });
      if (!res.ok) throw new Error(`${d.snapshotUrl} -> HTTP ${res.status}`);
      return await res.json();
    } finally {
      done();
    }
  }

  // Throws on failure. Used for the first load, a reconnect and the R key.
  async function loadSnapshot() {
    const gen = generation;
    const data = await fetchSnapshot();
    if (gen !== generation) return; // the stream sent a newer full body meanwhile
    d.applyFull(data);
    replayHeld(sync.snapshot(data));
  }

  // The patches that arrived while a snapshot was being fetched.
  function replayHeld(msgs) {
    for (const msg of msgs) handlePatch(msg);
  }

  // The sync object asked for a snapshot. After failures, wait before the
  // next try so a failing endpoint is not hit on every patch.
  async function resnapshot() {
    if (d.now() < fetchBlockedUntil) {
      sync.fetchFailed();
      return;
    }
    try {
      await loadSnapshot();
      fetchFailures = 0;
    } catch (e) {
      sync.fetchFailed();
      fetchFailures += 1;
      const wait = Math.min(FETCH_BACKOFF_MAX_MS, FETCH_BACKOFF_FIRST_MS * 2 ** (fetchFailures - 1));
      fetchBlockedUntil = d.now() + wait;
      if (d.onError) d.onError(e);
    }
  }

  function handlePatch(msg) {
    const action = sync.patch(msg);
    if (action === "skip" || action === "hold") return;
    if (action === "fetch") {
      resnapshot();
      return;
    }
    // Deltas first, all or nothing. One that does not fit what we hold (no
    // base list, an unknown id) changes nothing: fetch a snapshot instead.
    if (msg.deltas && d.applyDeltas(msg.deltas) === false) {
      sync.diverged();
      resnapshot();
      return;
    }
    d.applyPatch(msg);
  }

  // Do the big lists we hold hash to the digests the server sent?
  function listsMatch(lists) {
    const paths = Object.keys(lists || {});
    if (paths.length === 0 || !d.listDigests) return true;
    const mine = d.listDigests(paths);
    return paths.every((p) => mine[p] === lists[p]);
  }

  function handleResync(msg) {
    const action = sync.resync(msg, listsMatch(msg.lists));
    if (action === "fetch") resnapshot();
    else if (action === "match") d.onMatch();
  }

  function stopWatchdog() {
    if (watchdog !== null) d.clearInterval(watchdog);
    watchdog = null;
  }

  function dropStream() {
    stopWatchdog();
    if (es) es.close();
    es = null;
  }

  function scheduleReconnect() {
    attempt += 1;
    const delay = Math.min(RECONNECT_MAX_MS, backoffMs);
    backoffMs = Math.min(RECONNECT_MAX_MS, backoffMs * 2);
    d.setTimeout(async () => {
      if (attempt > 3) d.setConn("offline");
      try {
        await loadSnapshot();
      } catch (e) {
        // still down; keep backing off
      }
      connect();
    }, delay);
  }

  function lost() {
    d.setConn("reconnecting");
    dropStream();
    scheduleReconnect();
  }

  function connect() {
    try {
      es = new d.EventSource(d.streamUrl);
    } catch (e) {
      es = null;
      if (d.onError) d.onError(e);
      lost();
      return;
    }
    lastEvent = d.now();
    const on = (type, fn) =>
      es.addEventListener(type, (ev) => {
        lastEvent = d.now();
        try {
          fn(ev.data === undefined ? undefined : JSON.parse(ev.data));
        } catch (e) {
          if (d.onError) d.onError(e);
        }
      });
    on("open", () => d.setConn("live"));
    on("snapshot", (body) => {
      // The first frame, not "open", proves the server answers: a stream that
      // opens and then fails must keep backing off.
      backoffMs = 1000;
      attempt = 0;
      generation += 1;
      d.applyFull(body);
      sync.snapshot(body); // patches held for the old connection are dropped, not replayed
      d.setConn("live");
    });
    on("patch", handlePatch);
    on("resync", handleResync);
    on("version", (v) => d.onVersion(v));
    on("ping", () => d.setConn("live"));
    es.addEventListener("error", () => lost());
    // A phone tab that slept can hold a dead connection that never errors.
    stopWatchdog();
    watchdog = d.setInterval(() => {
      if (d.now() - lastEvent > SILENCE_MS) lost();
    }, WATCHDOG_EVERY_MS);
  }

  // Ages come from created_at in the browser, and an unchanged bead list
  // sends no patch: redraw the bead panels on the old 30 s patch cadence.
  function startBeadRedraw() {
    return d.setInterval(() => {
      if (!d.hidden() && d.hasData()) d.redrawBeads();
    }, BEAD_REDRAW_MS);
  }

  return { connect, loadSnapshot, startBeadRedraw, handlePatch, handleResync };
}
