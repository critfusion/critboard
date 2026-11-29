// Stream sync state. The server numbers every patch (seq) and sends a small
// resync event {seq, aux} each minute instead of the full snapshot. This
// object decides what the client does with each event. Pure logic, no DOM.

export function createSync() {
  let seq = null;
  let aux = null;
  let fetching = false;
  let held = [];
  return {
    // A full body arrived (stream connect or /api/snapshot). Returns the
    // patches held during the fetch; feed each one back through patch(). A
    // connect frame is a new connection (a restarted server counts seq from
    // zero again): the caller drops the returned patches instead.
    snapshot(body) {
      seq = typeof body.seq === "number" ? body.seq : null;
      aux = body.aux ?? null;
      fetching = false;
      const pending = held;
      held = [];
      return pending;
    },
    // "apply" | "skip" | "hold" | "fetch"
    patch(msg) {
      if (seq === null || typeof msg.seq !== "number") return "apply"; // server without seq
      if (fetching) {
        held.push(msg);
        return "hold";
      }
      if (msg.seq <= seq) return "skip"; // already inside the last snapshot
      if (msg.seq === seq + 1) {
        seq = msg.seq;
        return "apply";
      }
      fetching = true; // a patch was lost
      held = [msg];
      return "fetch";
    },
    // The patch just counted did not fit the data (a delta with no base): the
    // caller fetches a snapshot. Later patches are held until it arrives. The
    // counter is invalidated too, so if that fetch is blocked, the next patch
    // or resync fetches again instead of trusting a seq that includes it.
    diverged() {
      fetching = true;
      held = [];
      seq = -1;
    },
    // "match" | "hold" | "fetch". `listsOk` is false when the lists the
    // client holds do not hash to the digests in the event.
    resync(msg, listsOk = true) {
      if (fetching) return "hold";
      if (seq !== null && msg.seq === seq && msg.aux === aux && listsOk) return "match";
      fetching = true;
      held = [];
      return "fetch";
    },
    // The fetch failed: allow the next event to try again.
    fetchFailed() {
      fetching = false;
      held = [];
    },
  };
}
