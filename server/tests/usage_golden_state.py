"""Shared builder for the usage-rollups golden fixture.

Constructs one fixed database state (invented data: NULL session/project
keys, sidechain rows, costs engineered to land on 6-decimal rounding ties,
remote/kimi/provider rows across every window boundary) so the checked-in
expected JSON -- generated once from base's `_compute_rollups()` -- can be
replayed by `test_usage_golden_rollups` on any future code. Keep this
builder append-only: changing it invalidates the checked-in fixture, which
must then be regenerated from the pre-change code.
"""

import math
from datetime import UTC, datetime
from pathlib import Path

from critdash.store import Store

NOW = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)


def _tie_pair(boundary: str) -> tuple[float, float]:
    """Doubles straddling a 6-decimal rounding boundary: the first flips its
    Python round(..., 6) under +1 ulp, the second under -1 ulp. The golden
    fixture must be able to see a one-ulp shift of a SQL SUM in EITHER
    direction, so a summation-order or compensated-summation change cannot
    hide (probe: golden_sens.py)."""
    b = float(boundary)
    cands = [b]
    c = b
    for _ in range(3):
        c = math.nextafter(c, -math.inf)
        cands.append(c)
    c = b
    for _ in range(3):
        c = math.nextafter(c, math.inf)
        cands.append(c)
    up = next(c for c in cands if round(math.nextafter(c, math.inf), 6) != round(c, 6))
    down = next(c for c in cands if round(math.nextafter(c, -math.inf), 6) != round(c, 6))
    return up, down

PRICING = {
    "models": {
        "claude-opus-5": {"input": 3.33, "output": 17.77, "cache_write_5m": 4.44,
                          "cache_write_1h": 6.66, "cache_read": 0.11},
        "claude-sonnet-5": {"input": 1.11, "output": 5.55, "cache_write_5m": 1.35,
                            "cache_write_1h": 2.22, "cache_read": 0.07},
        "default": {"input": 1.11, "output": 5.55, "cache_write_5m": 1.35,
                    "cache_write_1h": 2.22, "cache_read": 0.07},
    },
    "fast_mode": {},
    "monthly_budget_usd": 2000.0,
    "codex_models": {
        "gpt-5-codex": {"input": 2.5, "output": 10.1, "cache_read": 0.5, "cache_write": 2.5},
    },
}


def _ts(days_ago: float, hour: int, minute: int = 0, second: int = 0) -> str:
    from datetime import timedelta

    t = NOW - timedelta(days=days_ago)
    return t.replace(hour=hour, minute=minute, second=second, microsecond=0).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )


def build_store(tmp_path) -> Store:
    """The one fixed golden state. Insertion order is part of the fixture:
    same order here, same rows, same golden JSON."""
    store = Store(Path(tmp_path) / "golden.db")

    rows = []
    n = 0

    def add(ts, session, project, model, inp, out, cr, w5, w1, sidechain=0, agent=None, host=None,
            cost=None):
        nonlocal n
        n += 1
        row = dict(
            message_id=f"g{n:03d}", ts=ts, session_id=session, project=project,
            project_path=f"/{project}" if project else None, model=model,
            input=inp, output=out, cache_read=cr, cache_write_5m=w5, cache_write_1h=w1,
            speed=None, is_sidechain=sidechain, web_searches=0, cost_usd=0.0,
        )
        if agent:
            row["agent_id"] = agent
        if host:
            row["host"] = host
        if cost is not None:
            row["_fixed_cost"] = cost
        rows.append(row)

    # Token counts step through values whose per-row costs sit near 6-decimal
    # rounding boundaries at these rates, so a changed summation order shows.
    for i, ts in enumerate([
        _ts(0, 6, 15), _ts(0, 9, 30), _ts(0, 11, 59),
        _ts(2, 8, 0), _ts(3, 12, 30), _ts(6, 23, 45),
        _ts(10, 7, 15), _ts(20, 18, 20), _ts(29, 3, 5),
        _ts(35, 14, 40), _ts(60, 10, 10),
    ]):
        add(ts, f"s{i % 3 + 1}", f"p{i % 2 + 1}", "claude-opus-5",
            1111 + 37 * i, 2222 + 91 * i, 33333 + 137 * i, 444 + 11 * i, 555 + 13 * i)
    # NULL keys, a subagent, an alien-host row, a same-ts pair.
    add(_ts(1, 10, 0), None, None, "claude-sonnet-5", 733, 1888, 9001, 101, 202)
    add(_ts(1, 10, 0), "s9", "p1", "claude-sonnet-5", 733, 1888, 9001, 101, 202)
    add(_ts(4, 9, 0), "s1", "p2", "claude-opus-5", 100, 20, 5, 3, 7, sidechain=1, agent="agt-1")
    add(_ts(5, 9, 0), "s4", "p2", "claude-opus-5", 50, 10, 3, 1, 2, host="other-host")
    # Rows just inside/outside the 7d and 30d trailing edges.
    add(_ts(7, 11, 59, 59), "s2", "p1", "claude-opus-5", 999, 111, 22222, 33, 44)
    add(_ts(7, 12, 0, 1), "s2", "p1", "claude-opus-5", 998, 112, 22221, 34, 45)
    add(_ts(30, 11, 59, 59), "s3", "p2", "claude-sonnet-5", 512, 256, 12345, 21, 31)
    add(_ts(30, 12, 0, 1), "s3", "p2", "claude-sonnet-5", 511, 257, 12344, 22, 32)
    from critdash.pricing import compute_cost_usd

    # Single-row models whose by_model cost sums sit one ulp below/above a
    # 6-decimal rounding boundary: golden_sens.py must see a diff for BOTH
    # the +1 ulp and the -1 ulp summation shift on these.
    up_cost, down_cost = _tie_pair("0.1234565")
    add(_ts(0, 10, 30), "s-tie", "p1", "claude-tie-up", 3, 3, 3, 1, 1, cost=up_cost)
    add(_ts(0, 10, 31), "s-tie", "p2", "claude-tie-down", 3, 3, 3, 1, 1, cost=down_cost)

    priced = []
    for r in rows:
        r["cost_usd"] = r.pop("_fixed_cost") if "_fixed_cost" in r else compute_cost_usd(
            PRICING, r["model"], r["input"], r["output"], r["cache_read"],
            r["cache_write_5m"], r["cache_write_1h"],
        )
        priced.append(r)
    store.insert_usage_events(priced)

    store.upsert_remote_usage_buckets([
        dict(host="host-b", hour=_ts(0, 7)[:13], model="claude-opus-5", project="p1",
             input=1000, output=500, cache_read=25000, cache_write_5m=100, cache_write_1h=200,
             messages=4),
        dict(host="host-b", hour=_ts(5, 9)[:13], model="claude-sonnet-5", project="p-remote",
             input=800, output=400, cache_read=12000, cache_write_5m=50, cache_write_1h=90,
             messages=3),
        dict(host="host-c", hour=_ts(40, 12)[:13], model="claude-opus-5", project="p2",
             input=100, output=900, cache_read=0, cache_write_5m=0, cache_write_1h=0,
             messages=2),
    ])
    store.insert_kimi_turn_events([
        dict(host="localhost", session_id="ks1", ts=_ts(0, 8), ts_ms=1,
             model="kimi-for-coding", tokens=208, project="p1"),
        dict(host="localhost", session_id="ks2", ts=_ts(9, 8), ts_ms=1,
             model="kimi-for-coding", tokens=999, project=None),
    ])
    store.upsert_remote_kimi_usage_buckets([
        dict(host="host-b", day=_ts(2, 0)[:10], model="kimi-for-coding", tokens=3210, turns=7),
    ])
    store.insert_provider_usage_events([
        dict(provider="codex", host="localhost", session_id="cs1", event_key="e1",
             ts=_ts(0, 9), model="gpt-5-codex", project="p1",
             input=5000, output=2000, cache_read=1000, cache_write=500),
        dict(provider="grok", host="localhost", session_id="gs1", event_key="e2",
             ts=_ts(1, 9), model="grok-code", project="p2",
             input=7000, output=3000, cache_read=0, cache_write=0),
    ])
    store.upsert_remote_provider_usage_buckets([
        dict(host="host-b", provider="codex", hour=_ts(3, 10)[:13], model="gpt-5-codex",
             input=400, output=600, cache_read=100, cache_write=50, messages=2),
        dict(host="host-b", provider="grok", hour=_ts(3, 10)[:13], model="grok-code",
             input=900, output=450, cache_read=0, cache_write=0, messages=3),
    ])
    return store
