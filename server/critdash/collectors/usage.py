"""usage collector: incrementally tail ~/.claude/projects/*/*.jsonl (and the
subagent transcripts under */<session-id>/subagents/agent-*.jsonl) and roll up
cost/tokens.

Subagent transcripts: Claude Code writes each subagent's log at
<project>/<parent-session-id>/subagents/agent-<agentId>.jsonl. Its lines carry
isSidechain=true, sessionId = the PARENT session id, and agentId. They are
ingested here (under the parent session, is_sidechain=1, same message-id
dedupe and per-file offsets) and ONLY here: the agents/analytics collectors
glob "<dir>/*/*.jsonl", which never matches a subagent file, so a subagent
never becomes an agent/session record.

Per SPEC:
  - Only type == "assistant" lines with a real message.model (skip the literal
    "<synthetic>") and a non-null message.usage are counted.
  - Dedup on message.id (the same id can appear more than once in the log).
  - (path, inode, offset) tracked in SQLite so a restart doesn't re-read
    everything; first run does a full backfill.
  - Cost model per SPEC ## Cost model: input_tokens / cache_read_input_tokens /
    cache_creation_input_tokens each at pricing.json's rate for that model
    (longest-id-prefix match). Internally cache-creation tokens are stored split
    by TTL bucket (ephemeral_5m / ephemeral_1h from message.usage.cache_creation)
    for future flexibility, but costed at the single frozen `cache_write` rate
    from pricing.json -- SPEC's cost model has one cache_write rate, not two.
"""

from __future__ import annotations

import asyncio
import glob
import json
import logging
import os
from datetime import UTC, datetime, timedelta

from ..pricing import PRICED_PROVIDERS, compute_cost_usd, compute_provider_cost_usd
from ..store import zero_fill_hourly
from ..tzutil import ctx_tz_name, local_day_start_utc_iso
from . import BaseCollector

logger = logging.getLogger("critdash.collectors.usage")
_PROJECT_DIR_CACHE: dict[str, str] = {}
_INGEST_BATCH_ROWS = 5000
_READ_BLOCK_BYTES = 4 * 1024 * 1024
# The ctx session map covers sessions active in this window; the cards it feeds
# are for live sessions, and a bounded scan keeps the per-tick rebuild cheap.
_SESSION_RECENT_H = 48


def decode_project_dir(dirname: str) -> str:
    """Best-effort decode of a Claude project directory name back to a real
    filesystem path. Project dirs are formed by replacing '/' with '-', which
    is lossy when a path component itself contains '-' (e.g. a repo named
    demo-web). Greedily match the longest existing directory
    at each step so real hyphenated names resolve correctly when the path
    exists on disk; falls back to a naive '-' -> '/' replace otherwise."""
    if dirname in _PROJECT_DIR_CACHE:
        return _PROJECT_DIR_CACHE[dirname]
    tokens = dirname.split("-")
    if tokens and tokens[0] == "":
        tokens = tokens[1:]
    path = ""
    i = 0
    n = len(tokens)
    while i < n:
        matched = False
        for j in range(n, i, -1):
            candidate = "-".join(tokens[i:j])
            test_path = f"{path}/{candidate}"
            if os.path.isdir(test_path):
                path = test_path
                i = j
                matched = True
                break
        if not matched:
            path = f"{path}/{tokens[i]}"
            i += 1
    result = path or "/"
    _PROJECT_DIR_CACHE[dirname] = result
    return result


def project_name_from_dir(dirname: str) -> tuple[str, str]:
    full_path = decode_project_dir(dirname)
    name = os.path.basename(full_path.rstrip("/")) or dirname
    return name, full_path


def subagents_glob_for(projects_glob: str) -> str | None:
    """"<dir>/*/*.jsonl" -> "<dir>/*/*/subagents/*.jsonl" (None when the
    glob does not have that shape, e.g. a test pointing at one file)."""
    suffix = "/*/*.jsonl"
    if projects_glob.endswith(suffix):
        return projects_glob[: -len(suffix)] + "/*/*/subagents/*.jsonl"
    return None


def _is_subagent_path(path: str) -> bool:
    return os.path.basename(os.path.dirname(path)) == "subagents"


def parse_jsonl_bytes(data: bytes) -> list[dict]:
    """Parse complete lines from a byte blob. Malformed lines are skipped."""
    out = []
    for raw_line in data.split(b"\n"):
        line = raw_line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def extract_usage_row(doc: dict, project: str, project_path: str, pricing: dict) -> dict | None:
    if not isinstance(doc, dict) or doc.get("type") != "assistant":
        return None
    message = doc.get("message") or {}
    model = message.get("model")
    if not model or model == "<synthetic>":
        return None
    usage = message.get("usage")
    if usage is None:
        return None
    message_id = message.get("id")
    if not message_id:
        return None
    ts = doc.get("timestamp")
    if not ts:
        return None
    session_id = doc.get("sessionId") or doc.get("session_id")

    input_tokens = usage.get("input_tokens") or 0
    output_tokens = usage.get("output_tokens") or 0
    cache_read = usage.get("cache_read_input_tokens") or 0
    cache_creation = usage.get("cache_creation") or {}
    cw_5m = cache_creation.get("ephemeral_5m_input_tokens")
    cw_1h = cache_creation.get("ephemeral_1h_input_tokens")
    if cw_5m is None and cw_1h is None:
        cw_5m = usage.get("cache_creation_input_tokens") or 0
        cw_1h = 0
    else:
        cw_5m = cw_5m or 0
        cw_1h = cw_1h or 0

    web_searches = ((usage.get("server_tool_use") or {}).get("web_search_requests")) or 0
    is_sidechain = 1 if doc.get("isSidechain") else 0
    speed = usage.get("speed")

    cost = compute_cost_usd(
        pricing, model, input_tokens, output_tokens, cache_read, cw_5m, cw_1h, speed=speed
    )

    return {
        "message_id": message_id,
        "ts": ts,
        "session_id": session_id,
        "project": project,
        "project_path": project_path,
        "model": model,
        "input": input_tokens,
        "output": output_tokens,
        "cache_read": cache_read,
        "cache_write_5m": cw_5m,
        "cache_write_1h": cw_1h,
        "speed": speed,
        "is_sidechain": is_sidechain,
        "agent_id": doc.get("agentId") or None,
        "web_searches": web_searches,
        "cost_usd": cost,
    }


def _row_to_totals(row) -> dict:
    return {
        "input": row["input"],
        "output": row["output"],
        "cache_read": row["cache_read"],
        "cache_write": row["cache_write"],
        "total": row["input"] + row["output"] + row["cache_read"] + row["cache_write"],
        "cost_usd": round(row["cost_usd"], 6),
        "messages": row["messages"],
    }


def _remote_row_cost(pricing: dict, row) -> float:
    return compute_cost_usd(
        pricing, row["model"], row["input"], row["output"], row["cache_read"],
        row["cache_write_5m"], row["cache_write_1h"],
    )


def _merge_totals_with_remote(local_totals: dict, remote_model_rows, pricing: dict) -> dict:
    """local_totals is a _row_to_totals()-shaped dict (already has combined
    cache_write and stored cost_usd). remote_model_rows is
    store.remote_usage_grouped(("model",), since) -- token sums per model
    across every remote host in the window, with no cost yet (pricing is
    applied centrally here, not on the remote side -- see remote_probe.py)."""
    merged = dict(local_totals)
    remote_cost = 0.0
    for r in remote_model_rows:
        merged["input"] += r["input"]
        merged["output"] += r["output"]
        merged["cache_read"] += r["cache_read"]
        merged["cache_write"] += r["cache_write_5m"] + r["cache_write_1h"]
        merged["messages"] += r["messages"]
        remote_cost += _remote_row_cost(pricing, r)
    merged["total"] = merged["input"] + merged["output"] + merged["cache_read"] + merged["cache_write"]
    merged["cost_usd"] = round(local_totals["cost_usd"] + remote_cost, 6)
    return merged


def _merge_by_model(local_rows, remote_model_rows, pricing: dict) -> dict[str, dict]:
    acc: dict[str, dict] = {}
    for row in local_rows:
        acc[row["model"]] = {
            "input": row["input"], "output": row["output"], "cache_read": row["cache_read"],
            "cache_write": row["cache_write"], "cost_usd": round(row["cost_usd"], 6),
            "messages": row["messages"],
        }
    for r in remote_model_rows:
        a = acc.setdefault(r["model"], {
            "input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "cost_usd": 0.0, "messages": 0,
        })
        a["input"] += r["input"]
        a["output"] += r["output"]
        a["cache_read"] += r["cache_read"]
        a["cache_write"] += r["cache_write_5m"] + r["cache_write_1h"]
        a["messages"] += r["messages"]
        a["cost_usd"] = round(a["cost_usd"] + _remote_row_cost(pricing, r), 6)
    return acc


def _merge_by_project(local_rows, remote_project_model_rows, pricing: dict) -> dict[str, dict]:
    acc: dict[str, dict] = {}
    for row in local_rows:
        acc[row["project"]] = {
            "total": row["total"], "cost_usd": round(row["cost_usd"], 6), "messages": row["messages"],
        }
    for r in remote_project_model_rows:
        a = acc.setdefault(r["project"], {"total": 0, "cost_usd": 0.0, "messages": 0})
        a["total"] += r["input"] + r["output"] + r["cache_read"] + r["cache_write_5m"] + r["cache_write_1h"]
        a["messages"] += r["messages"]
        a["cost_usd"] = round(a["cost_usd"] + _remote_row_cost(pricing, r), 6)
    return acc


def _merge_timeline(local_timeline: list[dict], remote_hour_model_rows, pricing: dict) -> list[dict]:
    per_hour: dict[str, dict] = {}
    for r in remote_hour_model_rows:
        h = per_hour.setdefault(r["hour"], {
            "input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "cost_usd": 0.0, "messages": 0,
        })
        h["input"] += r["input"]
        h["output"] += r["output"]
        h["cache_read"] += r["cache_read"]
        h["cache_write"] += r["cache_write_5m"] + r["cache_write_1h"]
        h["messages"] += r["messages"]
        h["cost_usd"] = round(h["cost_usd"] + _remote_row_cost(pricing, r), 6)

    merged = []
    for row in local_timeline:
        add = per_hour.get(row["t"][:13])
        if add:
            row = dict(row)
            row["input"] += add["input"]
            row["output"] += add["output"]
            row["cache_read"] += add["cache_read"]
            row["cache_write"] += add["cache_write"]
            row["messages"] += add["messages"]
            row["cost_usd"] = round(row["cost_usd"] + add["cost_usd"], 6)
        merged.append(row)
    return merged


def _sorted_group_keys(keys):
    """The order GROUP BY emits: NULLs first, then ascending (SQLite's sorter
    ordering). The folded caches publish in this order so their output never
    depends on which plan the planner picked."""
    return sorted(keys, key=lambda k: (k is not None, k))


def _fold_totals(acc: dict, r) -> None:
    """Extend a usage_totals_raw()-shaped accumulator with one row. Token
    sums are integers (exact in any order); cost_usd only stays bitwise-equal
    to a full SQL SUM while rows are folded in scan order (the caller's
    _arrives_in_order rule)."""
    cw = r["cache_write_5m"] + r["cache_write_1h"]
    acc["input"] += r["input"]
    acc["output"] += r["output"]
    acc["cache_read"] += r["cache_read"]
    acc["cache_write"] += cw
    acc["total"] += r["input"] + r["output"] + r["cache_read"] + cw
    acc["cost_usd"] += r["cost_usd"]
    acc["messages"] += 1


def _fold_model(acc: dict, r) -> None:
    g = acc.get(r["model"])
    if g is None:
        g = acc[r["model"]] = {
            "input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
            "cost_usd": 0.0, "messages": 0,
        }
    g["input"] += r["input"]
    g["output"] += r["output"]
    g["cache_read"] += r["cache_read"]
    g["cache_write"] += r["cache_write_5m"] + r["cache_write_1h"]
    g["cost_usd"] += r["cost_usd"]
    g["messages"] += 1


def _fold_total_group(acc: dict, key, r) -> None:
    g = acc.get(key)
    if g is None:
        g = acc[key] = {"total": 0, "cost_usd": 0.0, "messages": 0}
    g["total"] += r["input"] + r["output"] + r["cache_read"] + r["cache_write_5m"] + r["cache_write_1h"]
    g["cost_usd"] += r["cost_usd"]
    g["messages"] += 1


def _by_host_rollup(pricing: dict, wname: str, local_host: str, local_totals: dict,
                    remote_host_rows) -> list[dict]:
    out = [{
        "host": local_host, "total": local_totals["total"],
        "cost_usd": round(local_totals["cost_usd"], 6), "messages": local_totals["messages"],
        "window": wname,
    }]

    per_host: dict[str, dict] = {}
    for r in remote_host_rows:
        h = per_host.setdefault(r["host"], {"total": 0, "cost_usd": 0.0, "messages": 0})
        h["total"] += r["input"] + r["output"] + r["cache_read"] + r["cache_write_5m"] + r["cache_write_1h"]
        h["messages"] += r["messages"]
        h["cost_usd"] = round(h["cost_usd"] + _remote_row_cost(pricing, r), 6)
    for host_name, v in per_host.items():
        out.append({"host": host_name, **v, "window": wname})
    return out


_CURSOR_UNKNOWN = {"provider": "cursor", "tokens": None, "messages": None, "cost_usd": None}


def _row_tokens(r) -> int:
    return r["input"] + r["output"] + r["cache_read"] + r["cache_write"]


def provider_cost_usd(pricing: dict, provider: str, rows) -> float | None:
    """Total dollars for rows shaped like Store.provider_usage_grouped (each
    carrying provider-model token sums), or None if ANY row with tokens has
    no known price -- a partial sum would read as a real, smaller number.
    A provider with no per-token billing (Grok) is None whatever its rows
    hold, including none. A PRICED provider (Codex) with no usage spent
    nothing: 0.0 is its documented contract, not unknown."""
    if provider not in PRICED_PROVIDERS:
        return None
    total = 0.0
    for r in rows:
        tokens = _row_tokens(r)
        cost = compute_provider_cost_usd(
            pricing, provider, r["model"], r["input"], r["output"], r["cache_read"], r["cache_write"],
        )
        if cost is None:
            if tokens:
                return None
            continue
        total += cost
    return round(total, 6)


def _provider_session_map(store, pricing: dict, since_iso: str, host: str) -> dict[str, dict]:
    """ctx.usage_by_session entries for Codex/Grok sessions (today). Same keys
    the Claude entries carry; cost_today_usd is None where unknown. Rows are
    grouped by (provider, session) and each group is priced with its own
    provider's rates. Cards look sessions up by id alone, so two providers
    sharing an id (not expected: ids are UUIDs) are merged with cost None --
    one card cannot honestly carry two providers' prices."""
    groups: dict[tuple[str, str], list] = {}
    for r in store.provider_usage_grouped(("provider", "session_id", "model"), since_iso, host=host):
        groups.setdefault((r["provider"], r["session_id"]), []).append(r)
    out: dict[str, dict] = {}
    for (provider, sid), rows in groups.items():
        cats = {k: sum(r[k] for r in rows) for k in ("input", "output", "cache_read", "cache_write")}
        newest = max(rows, key=lambda r: r["last_ts"])
        entry = {
            "last_activity": newest["last_ts"],
            "last_model": newest["model"],
            "tokens_today": {**cats, "total": sum(cats.values())},
            "cost_today_usd": provider_cost_usd(pricing, provider, rows),
            "msg_count_today": sum(r["messages"] for r in rows),
            "subagents_active": 0,
        }
        prev = out.get(sid)
        if prev is not None:
            for k in cats:
                entry["tokens_today"][k] += prev["tokens_today"][k]
            entry["tokens_today"]["total"] += prev["tokens_today"]["total"]
            entry["msg_count_today"] += prev["msg_count_today"]
            entry["cost_today_usd"] = None
            if prev["last_activity"] > entry["last_activity"]:
                entry["last_activity"], entry["last_model"] = prev["last_activity"], prev["last_model"]
        out[sid] = entry
    return out


class UsageCollector(BaseCollector):
    name = "usage"
    interval_s = 10.0

    def __init__(self, ctx=None, projects_glob: str = "~/.claude/projects/*/*.jsonl", store=None,
                 pricing: dict | None = None, host: str = "localhost",
                 subagents_glob: str | None = "auto", rollup_interval_s: float = 0.0):
        super().__init__(ctx)
        self.projects_glob = projects_glob
        if subagents_glob == "auto":
            subagents_glob = subagents_glob_for(projects_glob)
        self.subagents_glob = subagents_glob
        self.store = store
        self._pricing = pricing or {}
        self.host = host
        # Deprecated: rollups used to be time-throttled to one rebuild per
        # usage_rollup_interval_s, publishing a stale snapshot between
        # rebuilds. They are now maintained incrementally and published fresh
        # every tick, so the interval no longer applies; the argument stays
        # for wiring/config compatibility.
        self.rollup_interval_s = rollup_interval_s
        self._bad_paths: set[str] = set()  # paths already logged as unreadable
        self._last_activity_all: dict[str, tuple[str, str]] = {}  # sid -> (ts, model), all time
        self._rollup_cache: dict | None = None
        # Incremental rollup state (see _publish_incremental). The published
        # snapshot is a pure function of (DB state, clock); these caches make
        # it cheap to keep that invariant on every tick instead of throttling.
        self._last_id = 0        # usage_events id watermark already folded
        self._usage_rev = -1     # usage_events write revision seen (recost)
        self._win: dict[str, dict] = {}   # named window -> folded local pieces
        self._burn: dict[str, dict] = {}  # "1h"/"24h"/"5m" -> folded totals
        self._month: dict | None = None   # folded month-to-date totals
        self._timeline: dict | None = None  # {"since", "max_ts", "hours": {bucket: row}}
        self._remote_cache: dict = {}     # (grouping, since) -> (revision, rows)
        self._sat_cache: dict = {}        # (kind, since) -> (revision, value)

    def _current_pricing(self) -> dict:
        if self.ctx is not None and self.ctx.pricing:
            return self.ctx.pricing
        return self._pricing

    def _now(self) -> datetime:
        return datetime.now(UTC)

    def _tz_name(self) -> str:
        return ctx_tz_name(self.ctx)

    async def collect(self) -> dict:
        # File reads and offset writes run in a worker thread: the first run
        # backfills every transcript (hundreds of MB of subagent logs), and
        # doing that on the event loop would stall every other collector.
        # The store has its own lock and allows cross-thread use.
        inserted = await asyncio.to_thread(self._ingest)

        # Rollups and the ctx session map scan the whole usage_events table
        # (hundreds of ms once subagent rows are in), so they run off the
        # loop too. Every store read takes the store lock; the ctx write is
        # one attribute assignment of a freshly built dict.
        usage_data = await asyncio.to_thread(self._rollup_and_update_ctx)

        return {"usage": usage_data, "_inserted": inserted}

    def _rollup_and_update_ctx(self) -> dict:
        if self.store is None:
            return self._compute_rollups()
        # The rollups are maintained incrementally and published fresh every
        # tick. Every store read takes the store lock; the ctx write is one
        # attribute assignment of a freshly built dict.
        published = self._publish_incremental()
        # The session map feeds the agent cards: rebuild it every tick (its
        # queries are bounded to today and the recent window; the all-time
        # last-activity map it falls back to is folded from new rows).
        self._update_ctx_session_map()
        return published

    # -- incremental rollup maintenance -------------------------------------
    #
    # Contract: for the same DB state and clock, the published usage.* is
    # byte-for-byte what _compute_rollups() (a from-scratch compute) would
    # produce. _compute_rollups stays the untouched reference; the tick path
    # keeps cached per-window aggregates and:
    #   - folds new usage_events rows (fetched by id watermark) into every
    #     window they belong to. A fold is only legal while rows arrive in
    #     ts order within each window (newer than the folded max ts): the
    #     float sums then extend in exactly the fold order a full scan uses,
    #     bitwise. A backfilled row (older ts) makes the window refold.
    #   - refolds a sliding window (7d/30d) when the wall clock crosses a
    #     minute AND a row actually crossed the trailing edge (a one-range
    #     index probe). The `since` strings are minute-granular, so between
    #     crossings the window content only changes via inserts.
    #   - recomputes the cheap per-minute pieces (burn ranges, 48h timeline)
    #     at every minute crossing outright.
    #   - refolds everything when usage_events changed in place (recost).
    # Grouped outputs are emitted in GROUP BY order (NULLs first, then
    # ascending), which the fold preserves by construction.

    _REMOTE_GROUP_TABLE = {
        ("model",): "remote_usage_buckets",
        ("project", "model"): "remote_usage_buckets",
        ("host", "model"): "remote_usage_buckets",
        ("hour", "model"): "remote_usage_buckets",
    }
    _SAT_TABLES = {
        "kimi": "kimi_turn_events",
        "rkimi": "remote_kimi_usage_buckets",
        "provider_local": "provider_usage_events",
        "provider_remote": "remote_provider_usage_buckets",
    }

    def _reset_incremental(self) -> None:
        self._win = {}
        self._burn = {}
        self._month = None
        self._timeline = None
        self._last_activity_all = {}

    def _publish_incremental(self) -> dict:
        store = self.store
        now = self._now()
        windows = self._windows()
        since_48h = (now - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
        since_1h = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        since_24h = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        since_5m = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        month_start = now.strftime("%Y-%m-01T00:00:00Z")

        max_id, rev = store.usage_watermark()
        rows: list = []
        force = False
        if max_id < self._last_id:
            self._reset_incremental()  # a different database took the path over
        if rev != self._usage_rev and max_id == self._last_id:
            force = True  # in-place updates (recost): every cached fold is suspect
        if max_id != self._last_id:
            rows = store.usage_events_after(self._last_id)
        cold = not self._win
        if cold:
            # unbounded scan, and only ever here: once per process lifetime
            self._last_activity_all = {
                r["session_id"]: (r["ts"], r["model"])
                for r in store.usage_last_activity_by_session()
            }
        self._last_id, self._usage_rev = max_id, rev

        for wname, since in windows.items():
            self._sync_window(wname, since, rows, force)
        self._sync_burn("1h", since_1h, rows, force)
        self._sync_burn("24h", since_24h, rows, force)
        self._sync_burn("5m", since_5m, rows, force)
        self._sync_month(month_start, rows, force)
        self._sync_timeline(since_48h, rows, force)
        if rows:
            self._fold_activity(rows)

        published = self._assemble(
            self._current_pricing(), windows, now,
            self._win, self._burn, self._month, self._timeline,
            remote_lookup=self._remote_rows,
            kimi_lookup=lambda since: self._sat_value(
                "kimi", store.kimi_usage_totals, since),
            rkimi_lookup=lambda since: self._sat_value(
                "rkimi", store.remote_kimi_usage_totals, since),
            provider_lookup=self._provider_rows,
        )
        self._rollup_cache = published
        return published

    @staticmethod
    def _arrives_in_order(max_ts: str, rows) -> bool:
        """True when folding `rows` (id order) extends every fold in the order
        a full scan would use: nothing older than the folded max, and no
        intra-batch ts inversion."""
        if rows[0]["ts"] < max_ts:
            return False
        return all(rows[i]["ts"] <= rows[i + 1]["ts"] for i in range(len(rows) - 1))

    def _query_window_pieces(self, since: str | None) -> dict:
        """Fresh local aggregates for one window, shaped exactly like the
        folded cache (raw, unrounded sums; assembly rounds, as a full scan
        plus _row_to_totals/_merge_* would)."""
        store = self.store
        by_model: dict = {}
        for row in store.usage_by_model(since):
            by_model[row["model"]] = {
                "input": row["input"], "output": row["output"], "cache_read": row["cache_read"],
                "cache_write": row["cache_write"], "cost_usd": row["cost_usd"],
                "messages": row["messages"],
            }
        by_project: dict = {}
        for row in store.usage_by_project(since):
            by_project[row["project"]] = {
                "total": row["total"], "cost_usd": row["cost_usd"], "messages": row["messages"],
            }
        by_session: dict = {}
        for row in store.usage_by_session(since):
            by_session[row["session_id"]] = {
                "total": row["total"], "cost_usd": row["cost_usd"], "messages": row["messages"],
            }
        return {
            "since": since,
            "max_ts": store.usage_max_ts(since or "") or "",
            "totals": store.usage_totals_raw(since),
            "by_model": by_model,
            "by_project": by_project,
            "by_session": by_session,
            "host_totals": store.usage_totals_raw(since, host=self.host),
            "local_host": self.host,
        }

    def _fold_window_row(self, w: dict, r) -> None:
        _fold_totals(w["totals"], r)
        _fold_model(w["by_model"], r)
        _fold_total_group(w["by_project"], r["project"], r)
        _fold_total_group(w["by_session"], r["session_id"], r)
        if r["host"] == w["local_host"]:
            _fold_totals(w["host_totals"], r)

    def _sync_window(self, wname: str, since: str | None, rows, force: bool) -> None:
        w = self._win.get(wname)
        recomputed = False
        if w is None or force:
            w = self._query_window_pieces(since)
            recomputed = True
        elif since != w["since"]:
            if (wname in ("7d", "30d") and w["since"] is not None
                    and since > w["since"]
                    and not self.store.usage_range_has_rows(w["since"], since)):
                w["since"] = since  # minute crossed, nothing left the window
            else:
                w = self._query_window_pieces(since)
                recomputed = True
        if not recomputed and rows:
            relevant = [r for r in rows if since is None or r["ts"] >= since]
            if relevant:
                if self._arrives_in_order(w["max_ts"], relevant):
                    for r in relevant:
                        self._fold_window_row(w, r)
                    w["max_ts"] = relevant[-1]["ts"]
                else:
                    self._win[wname] = self._query_window_pieces(since)  # backfill: refold
                    return
        self._win[wname] = w

    def _sync_burn(self, key: str, since: str, rows, force: bool) -> None:
        b = self._burn.get(key)
        if b is None or force or b["since"] != since:
            b = {
                "since": since,
                "max_ts": self.store.usage_max_ts(since) or "",
                "row": self.store.usage_totals_raw(since),
            }
        elif rows:
            relevant = [r for r in rows if r["ts"] >= since]
            if relevant:
                if self._arrives_in_order(b["max_ts"], relevant):
                    for r in relevant:
                        _fold_totals(b["row"], r)
                    b["max_ts"] = relevant[-1]["ts"]
                else:
                    b = {
                        "since": since,
                        "max_ts": self.store.usage_max_ts(since) or "",
                        "row": self.store.usage_totals_raw(since),
                    }
        self._burn[key] = b

    def _sync_month(self, month_start: str, rows, force: bool) -> None:
        m = self._month
        if m is None or force or m["since"] != month_start:
            m = {
                "since": month_start,
                "max_ts": self.store.usage_max_ts(month_start) or "",
                "row": self.store.usage_totals_raw(month_start),
            }
        elif rows:
            relevant = [r for r in rows if r["ts"] >= month_start]
            if relevant:
                if self._arrives_in_order(m["max_ts"], relevant):
                    for r in relevant:
                        _fold_totals(m["row"], r)
                    m["max_ts"] = relevant[-1]["ts"]
                else:
                    m = {
                        "since": month_start,
                        "max_ts": self.store.usage_max_ts(month_start) or "",
                        "row": self.store.usage_totals_raw(month_start),
                    }
        self._month = m

    def _query_timeline(self, since: str) -> dict:
        hours: dict = {}
        for row in self.store.usage_timeline_hourly(since):
            hours[row["bucket"]] = {
                "bucket": row["bucket"], "input": row["input"], "output": row["output"],
                "cache_read": row["cache_read"], "cache_write": row["cache_write"],
                "cost_usd": row["cost_usd"], "messages": row["messages"],
            }
        return {
            "since": since,
            "max_ts": self.store.usage_max_ts(since) or "",
            "hours": hours,
        }

    def _sync_timeline(self, since: str, rows, force: bool) -> None:
        t = self._timeline
        if t is None or force or t["since"] != since:
            t = self._query_timeline(since)
        elif rows:
            relevant = [r for r in rows if r["ts"] >= since]
            if relevant:
                if not self._arrives_in_order(t["max_ts"], relevant):
                    self._timeline = self._query_timeline(since)
                    return
                for r in relevant:
                    bucket = r["ts"][:13] + ":00:00Z"
                    e = t["hours"].get(bucket)
                    if e is None:
                        e = t["hours"][bucket] = {
                            "bucket": bucket, "input": 0, "output": 0, "cache_read": 0,
                            "cache_write": 0, "cost_usd": 0.0, "messages": 0,
                        }
                    e["input"] += r["input"]
                    e["output"] += r["output"]
                    e["cache_read"] += r["cache_read"]
                    e["cache_write"] += r["cache_write_5m"] + r["cache_write_1h"]
                    e["cost_usd"] += r["cost_usd"]
                    e["messages"] += 1
                t["max_ts"] = relevant[-1]["ts"]
        self._timeline = t

    def _fold_activity(self, rows) -> None:
        """The all-time per-session last-activity map, merged from new rows
        only. Pure max semantics, so arrival order never matters; on an exact
        ts tie the already-folded row wins (matching the store scan)."""
        activity = self._last_activity_all
        for r in rows:
            sid = r["session_id"]
            if not sid or r["is_sidechain"]:
                continue
            cur = activity.get(sid)
            if cur is None or r["ts"] > cur[0]:
                activity[sid] = (r["ts"], r["model"])

    def _remote_rows(self, cols: tuple[str, ...], since: str | None) -> list:
        key = (cols, since)
        revision = self.store.table_revision(self._REMOTE_GROUP_TABLE[cols])
        entry = self._remote_cache.get(key)
        if entry is None or entry[0] != revision:
            entry = (revision, self.store.remote_usage_grouped(cols, since_iso=since))
            self._remote_cache[key] = entry
            if len(self._remote_cache) > 512:  # sinces rotate every minute
                self._remote_cache.clear()
        return entry[1]

    def _sat_value(self, kind: str, query, since: str | None):
        """A cached satellite aggregate (kimi totals, provider rows): reused
        while the underlying table's write revision is unchanged."""
        revision = self.store.table_revision(self._SAT_TABLES[kind])
        key = (kind, since)
        entry = self._sat_cache.get(key)
        if entry is None or entry[0] != revision:
            entry = (revision, query(since))
            self._sat_cache[key] = entry
            if len(self._sat_cache) > 512:
                self._sat_cache.clear()
        return entry[1]

    def _provider_rows(self, since: str | None) -> list:
        local = self._sat_value("provider_local", lambda s: self.store.provider_usage_grouped(
            ("provider", "model"), s), since)
        remote = self._sat_value("provider_remote", lambda s: self.store.provider_usage_grouped(
            ("provider", "model"), s, remote=True), since)
        return list(local) + list(remote)

    def _ingest(self) -> int:
        files = glob.glob(os.path.expanduser(self.projects_glob))
        if self.subagents_glob:
            files += glob.glob(os.path.expanduser(self.subagents_glob))
        pricing = self._current_pricing()
        if not self.store:
            return 0

        stored = self.store.all_offsets()
        new_rows: list[dict] = []
        new_offsets: list[tuple[str, int, int, float]] = []
        inserted = 0
        for path in files:
            try:
                st = os.stat(path)
            except OSError:
                continue
            inode = st.st_ino
            size = st.st_size
            prev = stored.get(path)
            offset = 0
            if prev is not None:
                prev_inode, prev_offset, prev_mtime = prev
                if prev_inode == inode and prev_offset <= size:
                    if prev_offset == size and prev_mtime == st.st_mtime:
                        continue  # unchanged since the last tick: no read, no write
                    offset = prev_offset
                # else: file replaced/rotated/truncated -> full re-read from 0

            if offset >= size:
                new_offsets.append((path, inode, size, st.st_mtime))
                continue

            rows_before = len(new_rows)
            flushing = False
            try:
                subagent = _is_subagent_path(path)
                # <project>/<session-id>/subagents/<file> vs <project>/<file>
                project_dir = os.path.dirname(os.path.dirname(path)) if subagent else os.path.dirname(path)
                dirname = os.path.basename(os.path.dirname(project_dir) if subagent else project_dir)
                project, project_path = project_name_from_dir(dirname)
                file_agent_id = None
                if subagent:
                    stem = os.path.basename(path)[: -len(".jsonl")]
                    file_agent_id = stem[len("agent-"):] if stem.startswith("agent-") else stem

                # Bounded reads: the first backfill meets transcripts of hundreds
                # of MB, and parsing one whole file into dicts at once peaked
                # at gigabytes. The offset only ever advances past a complete
                # line, and a flush commits the rows with the offset they cover.
                consumed = offset
                carry = b""
                with open(path, "rb") as f:
                    f.seek(offset)
                    while block := f.read(_READ_BLOCK_BYTES):
                        data = carry + block
                        last_nl = data.rfind(b"\n")
                        if last_nl == -1:
                            carry = data
                            continue
                        usable, carry = data[: last_nl + 1], data[last_nl + 1:]
                        consumed += len(usable)
                        for doc in parse_jsonl_bytes(usable):
                            try:
                                row = extract_usage_row(doc, project, project_path, pricing)
                            except Exception as exc:  # a malformed line skips only itself
                                if path not in self._bad_paths:
                                    self._bad_paths.add(path)
                                    logger.warning(
                                        "usage: skipping a malformed line in %s: %s: %s",
                                        path, type(exc).__name__, exc,
                                    )
                                continue
                            if row is not None:
                                row["host"] = self.host
                                if subagent:
                                    row["is_sidechain"] = 1
                                    row["agent_id"] = row["agent_id"] or file_agent_id
                                new_rows.append(row)
                        # One transaction per batch, not per file: rows land before
                        # their offsets in the same commit, so a stop mid-backfill
                        # re-reads the file instead of skipping its rows.
                        if len(new_rows) >= _INGEST_BATCH_ROWS:
                            new_offsets.append((path, inode, consumed, st.st_mtime))
                            flushing = True
                            inserted += self.store.apply_ingest(new_rows, new_offsets)
                            flushing = False
                            new_rows, new_offsets = [], []
                            rows_before = 0
                new_offsets.append((path, inode, consumed, st.st_mtime))
            except Exception as exc:  # one bad file must not drop the other files' rows
                if flushing:
                    raise  # a store failure is not this file's fault
                del new_rows[rows_before:]  # unflushed rows of this file; the offset did not move
                if path not in self._bad_paths:
                    self._bad_paths.add(path)
                    logger.warning("usage: skipping %s: %s: %s", path, type(exc).__name__, exc)
                continue

        inserted += self.store.apply_ingest(new_rows, new_offsets)
        return inserted

    def _windows(self) -> dict[str, str | None]:
        now = self._now()
        today_start = local_day_start_utc_iso(now, self._tz_name())
        return {
            "today": today_start,
            "7d": (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "30d": (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "all": None,
        }

    def _compute_rollups(self) -> dict:
        """A from-scratch compute over the whole usage_events table: the
        reference for the incremental publish and the cold path. Gathers raw
        per-window pieces, then assembles through the same _assemble() the
        incremental path uses."""
        pricing = self._current_pricing()
        if self.store is None:
            empty_budget = {
                "monthly_usd": pricing.get("monthly_budget_usd", 0.0),
                "spent_mtd_usd": 0.0, "pct": 0.0, "projected_month_usd": 0.0,
            }
            return {
                "totals": {}, "by_model": [], "by_project": [], "by_agent": [], "by_host": [],
                "by_provider": [],
                "timeline": zero_fill_hourly([], self._now(), 48),
                "burn": {}, "cache_hit_ratio_today": 0.0,
                "budget": empty_budget,
            }

        store = self.store
        windows = self._windows()
        now = self._now()
        since_48h = (now - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
        since_1h = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        since_24h = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        since_5m = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        month_start = now.strftime("%Y-%m-01T00:00:00Z")

        win = {wname: self._query_window_pieces(since) for wname, since in windows.items()}
        burn = {
            "1h": {"row": store.usage_totals_raw(since_1h)},
            "24h": {"row": store.usage_totals_raw(since_24h)},
            "5m": {"row": store.usage_totals_raw(since_5m)},
        }
        month = {"row": store.usage_totals_raw(month_start)}
        timeline = self._query_timeline(since_48h)

        return self._assemble(
            pricing, windows, now, win, burn, month, timeline,
            remote_lookup=lambda cols, since: store.remote_usage_grouped(cols, since_iso=since),
            kimi_lookup=store.kimi_usage_totals,
            rkimi_lookup=store.remote_kimi_usage_totals,
            provider_lookup=lambda since: list(store.provider_usage_grouped(("provider", "model"), since))
            + list(store.provider_usage_grouped(("provider", "model"), since, remote=True)),
        )

    def _assemble(self, pricing: dict, windows: dict, now: datetime, win: dict, burn: dict,
                  month: dict, timeline: dict, remote_lookup, kimi_lookup, rkimi_lookup,
                  provider_lookup) -> dict:
        """Build the published usage.* from per-window pieces (fresh or
        folded) plus remote/satellite aggregates. The construction -- merge
        order, rounding, group ordering -- is identical for the from-scratch
        and the incremental path; only where the pieces come from differs."""
        totals = {}
        by_model = []
        by_project = []
        by_agent = []
        by_host = []
        # Fleet-wide merge: totals/by_model/by_project/by_host/timeline below
        # combine this host's usage_events (per-message, cost already stored)
        # with every other host's remote_usage_buckets (pre-aggregated token
        # counts, costed here from the live pricing table -- see module
        # docstring). burn/cache_hit_ratio_today/budget stay LOCAL ONLY by
        # design: a monthly budget is a property of whichever Anthropic
        # account plan a given host's Claude Code session uses, so summing it
        # across hosts that may be on different accounts would conflate
        # numbers that don't actually add up to one thing. Reported
        # explicitly in the delivery report.
        for wname, since in windows.items():
            w = win[wname]
            remote_model_rows = remote_lookup(("model",), since)
            merged_totals = _merge_totals_with_remote(
                _row_to_totals(w["totals"]), remote_model_rows, pricing
            )
            totals[wname] = merged_totals

            local_model_rows = [
                {"model": k, **w["by_model"][k]} for k in _sorted_group_keys(w["by_model"])
            ]
            merged_by_model = _merge_by_model(local_model_rows, remote_model_rows, pricing)
            for model, agg in merged_by_model.items():
                by_model.append({"model": model, "window": wname, **agg})

            remote_project_rows = remote_lookup(("project", "model"), since)
            local_project_rows = [
                {"project": k, **w["by_project"][k]} for k in _sorted_group_keys(w["by_project"])
            ]
            merged_by_project = _merge_by_project(local_project_rows, remote_project_rows, pricing)
            for project, agg in merged_by_project.items():
                by_project.append({"project": project, "window": wname, **agg})

            for sid in _sorted_group_keys(w["by_session"]):
                row = w["by_session"][sid]
                by_agent.append({
                    "agent_id": sid, "window": wname,
                    "total": row["total"], "cost_usd": round(row["cost_usd"], 6),
                })

            remote_host_rows = remote_lookup(("host", "model"), since)
            by_host.extend(_by_host_rollup(
                pricing, wname, self.host, w["host_totals"], remote_host_rows
            ))

        since_48h = (now - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
        local_timeline = zero_fill_hourly(
            [timeline["hours"][k] for k in sorted(timeline["hours"])], now, 48
        )
        remote_timeline_rows = remote_lookup(("hour", "model"), since_48h)
        timeline_out = _merge_timeline(local_timeline, remote_timeline_rows, pricing)

        cost_1h = round(burn["1h"]["row"]["cost_usd"], 6)
        cost_24h = round(burn["24h"]["row"]["cost_usd"], 6)
        usd_per_hour_24h = cost_24h / 24.0
        tokens_5m = burn["5m"]["row"]["total"]

        burn_out = {
            "usd_per_hour_1h": round(cost_1h, 6),
            "usd_per_hour_24h": round(usd_per_hour_24h, 6),
            "projected_month_usd": round(usd_per_hour_24h * 24 * 30, 4),
            "tokens_per_min_5m": round(tokens_5m / 5.0, 2),
        }

        today_totals = win["today"]["totals"]
        denom = today_totals["input"] + today_totals["cache_read"]
        cache_hit_ratio_today = round(today_totals["cache_read"] / denom, 4) if denom else 0.0

        monthly_usd = pricing.get("monthly_budget_usd", 0.0)
        spent_mtd_usd = round(month["row"]["cost_usd"], 6)

        # Budget projection: actual spend so far this calendar month, plus the
        # remainder of the month extrapolated at the current 24h burn rate.
        # This must always be >= spent_mtd_usd (a month-end projection can
        # never be below actual spend already incurred), unlike
        # burn_out["projected_month_usd"] which is a naive full-month
        # extrapolation of the 24h rate and answers a different question.
        # Uses the same UTC calendar-month basis as spent_mtd_usd above, so
        # the two figures cannot disagree.
        if now.month == 12:
            next_month_start_dt = datetime(now.year + 1, 1, 1, tzinfo=UTC)
        else:
            next_month_start_dt = datetime(now.year, now.month + 1, 1, tzinfo=UTC)
        hours_remaining_in_month = max(0.0, (next_month_start_dt - now).total_seconds() / 3600.0)
        budget_projected_month_usd = max(
            spent_mtd_usd,
            spent_mtd_usd + usd_per_hour_24h * hours_remaining_in_month,
        )

        budget = {
            "monthly_usd": monthly_usd,
            "spent_mtd_usd": spent_mtd_usd,
            "pct": round(spent_mtd_usd / monthly_usd, 4) if monthly_usd else 0.0,
            "projected_month_usd": round(budget_projected_month_usd, 4),
        }

        by_provider = self._rollup_by_provider(
            pricing, windows, totals, kimi_lookup, rkimi_lookup, provider_lookup
        )

        return {
            "totals": totals,
            "by_model": by_model,
            "by_project": by_project,
            "by_agent": by_agent,
            "by_host": by_host,
            "by_provider": by_provider,
            "timeline": timeline_out,
            "burn": burn_out,
            "cache_hit_ratio_today": cache_hit_ratio_today,
            "budget": budget,
        }

    def _rollup_by_provider(self, pricing: dict, windows: dict[str, str | None], totals: dict,
                            kimi_lookup, rkimi_lookup, provider_lookup) -> list[dict]:
        """{provider, window, tokens, messages, cost_usd} rows -- `totals`
        (Claude's merged local+remote figures, computed above) is reused
        VERBATIM for the "claude" rows so this can never diverge from the
        existing totals it is presented alongside. Kimi's row is built from
        kimi_turn_events (this host's own ingestion) plus
        remote_kimi_usage_buckets (every other host's, once one grows a Kimi
        install -- see remote_probe.py). cost_usd is always None for Kimi:
        it bills by subscription quota, not per token -- see
        collectors/kimi.py's module docstring. Codex is priced per token from
        pricing.json (None while a model has no price) and Grok is tokens
        with cost None (collectors/provider_usage.py). Cursor keeps no local
        usage at all, so its row is entirely None -- unknown, not zero.
        kimi/rkimi/provider aggregates come through revision-checked lookups
        so an unchanged satellite table is not requeried every tick."""
        rows: list[dict] = []
        for wname, since in windows.items():
            claude_totals = totals[wname]
            rows.append({
                "provider": "claude", "window": wname,
                "tokens": claude_totals["total"], "messages": claude_totals["messages"],
                "cost_usd": claude_totals["cost_usd"],
            })
            local_kimi = kimi_lookup(since)
            remote_kimi = rkimi_lookup(since)
            rows.append({
                "provider": "kimi", "window": wname,
                "tokens": local_kimi["tokens"] + remote_kimi["tokens"],
                "messages": local_kimi["messages"] + remote_kimi["messages"],
                "cost_usd": None,
            })
            usage_rows = provider_lookup(since)
            for provider in ("codex", "grok"):
                mine = [r for r in usage_rows if r["provider"] == provider]
                rows.append({
                    "provider": provider, "window": wname,
                    "tokens": sum(_row_tokens(r) for r in mine),
                    "messages": sum(r["messages"] for r in mine),
                    "cost_usd": provider_cost_usd(pricing, provider, mine),
                })
            rows.append(_CURSOR_UNKNOWN | {"window": wname})
        return rows

    def _update_ctx_session_map(self) -> None:
        if self.ctx is None or self.store is None:
            return
        now = self._now()
        today_start = local_day_start_utc_iso(now, self._tz_name())
        since_5m = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

        today_by_session: dict[str, dict] = {}
        for row in self.store.usage_by_session(today_start):
            sid = row["session_id"]
            if not sid:
                continue
            today_by_session[sid] = row

        category_by_session = {
            r["session_id"]: {k: r[k] for k in ("input", "output", "cache_read", "cache_write")}
            for r in self.store.usage_category_by_session(today_start)
        }

        since_recent = (now - timedelta(hours=_SESSION_RECENT_H)).strftime("%Y-%m-%dT%H:%M:%SZ")
        last_activity_rows = self.store.usage_last_activity_by_session(since_recent)
        sidechain_rows = self.store.usage_sidechain_recent_counts(since_5m)
        sidechain_by_session = {r["session_id"]: r["n"] for r in sidechain_rows}

        session_map: dict[str, dict] = {}
        for r in last_activity_rows:
            sid = r["session_id"]
            cats = category_by_session.get(sid, {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0})
            total_today = today_by_session.get(sid)
            session_map[sid] = {
                "last_activity": r["ts"],
                "last_model": r["model"],
                "tokens_today": {**cats, "total": sum(cats.values())},
                "cost_today_usd": round(total_today["cost_usd"], 6) if total_today else 0.0,
                "msg_count_today": total_today["messages"] if total_today else 0,
                "subagents_active": sidechain_by_session.get(sid, 0),
            }
        # Sessions idle past the recent window keep their last activity and
        # model (a herdr card for a long-idle session still shows them) with
        # zero today-fields. The bounded result above always wins.
        for sid, (ts, model) in self._last_activity_all.items():
            if sid not in session_map:
                session_map[sid] = {
                    "last_activity": ts,
                    "last_model": model,
                    "tokens_today": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "total": 0},
                    "cost_today_usd": 0.0,
                    "msg_count_today": 0,
                    "subagents_active": 0,
                }
        session_map.update(_provider_session_map(self.store, self._current_pricing(), today_start, self.host))
        self.ctx.usage_by_session = session_map
