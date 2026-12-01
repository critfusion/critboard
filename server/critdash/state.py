"""In-memory snapshot store shared by collectors, the SSE broadcaster, and /api/snapshot."""

from __future__ import annotations

import asyncio
import json
import re
import struct
import time
import zlib
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _json_stringify(item: Any) -> str:
    """Compact JSON with lone surrogates escaped, as in JSON.stringify."""
    text = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
    return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m.group()):04x}", text)


def _canon(item: Any) -> str:
    """Digest encoding shared with delta.js: sorted JSON, with numbers as
    # plus big-endian IEEE-754 binary64 hex. This avoids Python/JS decimal
    formatting differences (including 0.0, exponents and negative zero).
    Object keys sort by UTF-16 code units, like JavaScript. Wire JSON is
    unchanged; this encoding is only for comparison and resync digests."""
    if isinstance(item, bool) or item is None:
        return json.dumps(item)
    if isinstance(item, (int, float)):
        value = 0.0 if item == 0 else float(item)  # -0.0 -> +0.0, as JS does
        return "#" + struct.pack(">d", value).hex()
    if isinstance(item, list):
        return "[" + ",".join(_canon(v) for v in item) + "]"
    if isinstance(item, dict):
        keys = sorted(item, key=lambda k: k.encode("utf-16-be", errors="surrogatepass"))
        return "{" + ",".join(_canon(k) + ":" + _canon(item[k]) for k in keys) + "}"
    return _json_stringify(item)


def _composite_key(item: dict, *fields: str) -> str:
    # A JSON array is unambiguous even when a field contains a separator.
    values = [item.get(f, "" if f == "host" else None) for f in fields]
    return _json_stringify(values)


def list_digest(canon: list[str]) -> str:
    return f"{zlib.crc32(chr(10).join(canon).encode('utf-8')):08x}"


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


EMPTY_SOURCE_HEALTH = {
    "ok": False,
    "last_ok": None,
    "last_run": None,
    "duration_ms": 0.0,
    "error": None,
    "stale": True,
    "reason_code": None,
    "detail": None,
    "remedy": None,
    "optional": False,
}


CLOSE_FRAME = ("close", None)


def empty_snapshot(host: str) -> dict[str, Any]:
    return {
        "generated_at": now_iso(),
        "host": host,
        "uptime_s": 0,
        "sources": {},
        "hosts": [],
        "beads": {
            "stats": {}, "items": [],
            "lanes": {"ready": [], "in_progress": [], "blocked": [], "review": []},
        },
        "agents": [],
        "worktrees": [],
        "usage": {
            "totals": {},
            "by_model": [],
            "by_project": [],
            "by_agent": [],
            "by_host": [],
            "timeline": [],
            "burn": {
                "usd_per_hour_1h": 0.0, "usd_per_hour_24h": 0.0,
                "projected_month_usd": 0.0, "tokens_per_min_5m": 0.0,
            },
            "cache_hit_ratio_today": 0.0,
            "budget": {
                "monthly_usd": 0.0, "spent_mtd_usd": 0.0, "pct": 0.0,
                "projected_month_usd": 0.0,
            },
        },
        "dispatch": {"routes": [], "paused_all": False, "recent": []},
        "system": {},
        "events": [],
        "version": {"build": None, "started_at": None},
        "update": {
            "repo": None, "branch": None, "current": None, "latest": None, "behind": None,
            "update_available": False, "checked_at": None, "last_error": None,
            "enabled": True, "auto_apply": False,
        },
        "analytics": {
            "errors": {
                "window": "7d", "top_errors": [], "by_tool": [], "trouble_files": [],
                "api_errors": [], "total_errors": 0, "truncated": False,
            },
            "tools": {
                "window": "7d", "usage": [],
                "decisions": {"accepted": 0, "rejected": 0, "total": 0}, "truncated": False,
            },
            "subagents": {
                "window": "7d", "sessions": [],
                "totals": {"main_cost_usd": 0.0, "sidechain_cost_usd": 0.0, "sidechain_share": 0.0},
                "truncated": False,
            },
            "productivity": {
                "commits_7d": 0, "commits_30d": 0, "lines_added_7d": 0, "lines_removed_7d": 0,
                "files_changed_7d": 0, "by_repo": [], "truncated": False,
            },
        },
    }


class SnapshotStore:
    """Holds the current snapshot in memory and fans out patches to SSE subscribers.

    Not thread-safe across OS threads by design -- everything here runs on the
    single asyncio event loop (collectors are async, FastAPI handlers are async).
    """

    def __init__(self, host: str):
        self.host = host
        self.start_time = time.monotonic()
        self.snapshot: dict[str, Any] = empty_snapshot(host)
        self._subscribers: set[asyncio.Queue] = set()
        self._settings_provider: Callable[[], dict] | None = None
        self.closed = False
        # path -> hash of the JSON last published for it. A collector tick
        # that produced identical content sends no patch (clients already
        # hold that value). Hashing the JSON, not comparing objects, so a
        # collector that mutates and re-returns one dict is still seen.
        self._published: dict[str, int] = {}
        # Child keys clients hold, independent of hash/list cache invalidation.
        # A client may connect before the first publish and hold these defaults.
        # An absent root means its client shape is unknown: replace it next time.
        self._children: dict[str, set[str]] = {
            root: set(value) for root, value in self.snapshot.items() if isinstance(value, dict)
        }
        # Counts every patch sent. Patch events carry it, so a client can see
        # a gap; the resync event carries it, so a client that is current
        # needs no full snapshot.
        self.seq = 0
        # Root -> {subkey (empty for a root list): wire-key function}.
        self._delta_lists = {
            "beads": {"items": lambda i: i["id"]},
            "worktrees": {"": lambda i: _composite_key(i, "host", "path")},
            "agents": {"": lambda i: _composite_key(i, "host", "id", "pane")},
            "usage": {
                "by_agent": lambda i: _composite_key(i, "agent_id", "window"),
                "by_project": lambda i: _composite_key(i, "project", "window"),
            },
        }
        # path -> (ids in order, canonical JSON per item) of the list clients hold
        self._lists: dict[str, tuple[list[str], list[str]]] = {}

    def close(self) -> None:
        """Server is shutting down: wake every SSE stream so it ends. An open
        stream keeps uvicorn from finishing its own shutdown."""
        self.closed = True
        for q in self._subscribers:
            self._end_stream(q)

    @staticmethod
    def _end_stream(q: asyncio.Queue) -> None:
        """Make the stream that reads `q` end after the frames it holds. A
        full queue loses its newest wait for room, not the wake-up."""
        while q.full():
            q.get_nowait()
        q.put_nowait(CLOSE_FRAME)

    def set_settings_provider(self, provider: Callable[[], dict]) -> None:
        """Register the callable main.py uses to compute the "settings"
        block (timezone, bead_reply_enabled, etc. -- derived from config,
        which this store knows nothing about). aux_rev() hashes it into the
        resync event."""
        self._settings_provider = provider

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def _publish(self, event: str, data: Any) -> None:
        dead = []
        for q in self._subscribers:
            try:
                q.put_nowait((event, data))
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            # A client that cannot keep up is dropped. End its stream too:
            # left open it would get no more frames and never recover. The
            # browser reconnects and gets a full snapshot.
            self._subscribers.discard(q)
            while not q.empty():
                q.get_nowait()
            q.put_nowait(CLOSE_FRAME)

    def _forget_published_root(self, root: str) -> None:
        # Silent writes are snapshot-visible. Old streams and new snapshots can
        # now differ, so no remembered baseline under this root is safe to use.
        for cache in (self._published, self._lists):
            for path in [p for p in cache if p == root or p.startswith(root + ".")]:
                del cache[path]
        self._children.pop(root, None)

    def _publish_patch(self, path: str, value: Any) -> None:
        root, _, child = path.partition(".")
        if child and root not in self._children:
            path, value, child = root, self.snapshot[root], ""
        digest = hash(json.dumps(value))
        if self._published.get(path) == digest:
            return
        # a patch to "a" or "a.b" makes every other remembered hash under
        # root "a" untrustworthy: the client's copy no longer matches it
        for other in [k for k in self._published if k.split(".")[0] == root]:
            del self._published[other]
        # Only overlapping paths invalidate a list; a sibling (usage.burn)
        # leaves the held lists and their resync digests intact.
        for other in [k for k in self._lists
                      if k == path or k.startswith(path + ".") or path.startswith(k + ".")]:
            del self._lists[other]
        self._published[path] = digest
        if child:
            self._children.setdefault(root, set()).add(child.split(".")[0])
        else:
            self._children[root] = set(value) if isinstance(value, dict) else set()
        self.seq += 1
        self._publish("patch", {"paths": {path: value}, "seq": self.seq})

    def touch(self) -> None:
        self.snapshot["generated_at"] = now_iso()
        self.snapshot["uptime_s"] = int(time.monotonic() - self.start_time)

    def update_path(self, key: str, value: Any, publish: bool = True) -> None:
        """Replace a top-level snapshot key (e.g. 'agents', 'beads') and emit
        a patch event with the dotted path -> value."""
        self.snapshot[key] = value
        self.touch()
        if publish:
            lists = self._delta_lists.get(key, {})
            if ("" in lists and isinstance(value, list)) or (
                isinstance(value, dict) and any(isinstance(value.get(sub), list) for sub in lists)
            ):
                self._publish_split(key, value, lists)
            else:
                self._publish_patch(key, value)
        else:
            self._forget_published_root(key)

    def _publish_split(self, key: str, value: Any, lists: dict[str, Callable]) -> None:
        """One atomic patch: small siblings as paths, each large list as a
        keyed delta only when both sides are unique and the delta is smaller."""
        paths: dict[str, Any] = {}
        deltas: dict[str, Any] = {}
        parts = {"": value} if isinstance(value, list) else value
        children = set(value) if isinstance(value, dict) else set()
        replaced_root = key not in self._children or bool(self._children[key] - children)
        if replaced_root:
            # Ordinary path patches cannot delete a child. Replace the root
            # when its shape shrinks or is unknown after a silent write.
            self._publish_patch(key, value)
            # Rebuild the child hashes and list digests below. The next tick
            # must still see this shape if another child disappears.
        self._published.pop(key, None)
        for sub, items in parts.items():
            path = f"{key}.{sub}" if sub else key
            if sub not in lists or not isinstance(items, list):
                digest = hash(json.dumps(items))
                if path in self._lists or self._published.get(path) != digest:
                    paths[path] = items
                self._lists.pop(path, None)
                self._published[path] = digest
                continue
            self._published.pop(path, None)
            key_fn = lists[sub]
            ids = [key_fn(i) for i in items]
            canon = [_canon(i) for i in items]
            prev = self._lists.get(path)
            if prev == (ids, canon):
                continue
            if prev is not None and len(set(ids)) == len(ids) and len(set(prev[0])) == len(prev[0]):
                delta = self._item_delta(prev, ids, canon, items)
                if len(json.dumps(delta)) < len(json.dumps(items)):
                    deltas[path] = delta
                else:
                    paths[path] = items
            else:
                paths[path] = items
            self._lists[path] = (ids, canon)
        self._children[key] = children
        if replaced_root or (not paths and not deltas):
            return
        self.seq += 1
        msg: dict[str, Any] = {"paths": paths, "seq": self.seq}
        if deltas:
            msg["deltas"] = deltas
        self._publish("patch", msg)

    @staticmethod
    def _item_delta(prev, ids: list[str], canon: list[str], items: list) -> dict:
        old_ids, old_canon_list = prev
        old_canon = dict(zip(old_ids, old_canon_list, strict=True))
        new_canon = dict(zip(ids, canon, strict=True))
        by_id = dict(zip(ids, items, strict=True))
        upsert = [by_id[i] for i in ids if old_canon.get(i) != new_canon[i]]
        remove = [i for i in old_ids if i not in new_canon]
        # The client keeps its old order, minus removals, and appends new ids.
        expected = [i for i in old_ids if i in new_canon] + [i for i in ids if i not in old_canon]
        delta: dict[str, Any] = {"upsert": upsert, "remove": remove}
        if expected != ids:
            delta["order"] = ids
        return delta

    def list_digests(self) -> dict[str, str]:
        return {p: list_digest(canon) for p, (_ids, canon) in self._lists.items()}

    def update_nested(self, top_key: str, sub_key: str, value: Any, publish: bool = True) -> None:
        """Replace snapshot[top_key][sub_key] (e.g. usage.burn) and emit a
        dotted-path patch."""
        self.snapshot.setdefault(top_key, {})[sub_key] = value
        self.touch()
        if publish:
            self._publish_patch(f"{top_key}.{sub_key}", value)
        else:
            self._forget_published_root(top_key)

    def set_version(self, value: Any, publish: bool = True) -> None:
        """Like update_path but emits a dedicated `event: version` SSE frame
        (not wrapped in the generic `patch` envelope), per SPEC Task 3 --
        the frontend's reload banner listens for this event name directly."""
        self.snapshot["version"] = value
        self.touch()
        if publish:
            self._publish("version", value)
        else:
            self._forget_published_root("version")

    def update_sources(self, sources: dict) -> None:
        self.snapshot["sources"] = sources
        self.touch()
        self._publish_split("sources", sources, {})

    def full_snapshot(self) -> dict:
        self.touch()
        return self.snapshot

    def aux_rev(self) -> str:
        """Hash of the state a client gets only from a snapshot, not from a
        patch: the settings block and the version. A change here makes the
        resync event differ, so the client fetches a new snapshot."""
        settings = self._settings_provider() if self._settings_provider is not None else {}
        raw = json.dumps([settings, self.snapshot.get("version")], sort_keys=True)
        return f"{zlib.crc32(raw.encode()):08x}"

    def with_sync(self, body: dict) -> dict:
        """Add the sync fields to a snapshot body: the patch counter and the
        aux hash a later resync event is compared against."""
        body["seq"] = self.seq
        body["aux"] = self.aux_rev()
        return body

    def publish_resync(self) -> None:
        """Periodic (every 60s) event that holds only {seq, aux}. A client
        whose patch counter and aux hash match it keeps its state and
        re-renders (widgets retry failed fetches on that). Any other client
        fetches /api/snapshot. The full body is sent only on connect."""
        self._publish("resync", {"seq": self.seq, "aux": self.aux_rev(), "lists": self.list_digests()})

    def publish_ping(self) -> None:
        self._publish("ping", {})
