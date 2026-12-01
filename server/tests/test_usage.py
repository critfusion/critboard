import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from critdash.collectors.usage import (
    UsageCollector,
    extract_usage_row,
    parse_jsonl_bytes,
    project_name_from_dir,
)
from critdash.store import Store, zero_fill_daily, zero_fill_hourly


def _rate(input_, output, cw5m, cw1h, cache_read):
    return {
        "input": input_, "output": output,
        "cache_write_5m": cw5m, "cache_write_1h": cw1h, "cache_read": cache_read,
    }


PRICING = {
    "models": {
        "claude-opus-5": _rate(5.0, 25.0, 6.25, 10.0, 0.50),
        "default": _rate(3.0, 15.0, 3.75, 6.0, 0.30),
    },
    "fast_mode": {},
    "monthly_budget_usd": 2000,
}


def _simple_pricing():
    return {
        "models": {"default": _rate(3.0, 15.0, 3.75, 6.0, 0.3)},
        "fast_mode": {}, "monthly_budget_usd": 2000.0,
    }


def test_parse_jsonl_bytes_skips_malformed(fixtures_dir):
    data = (fixtures_dir / "usage_malformed.jsonl").read_bytes()
    docs = parse_jsonl_bytes(data)
    assert docs == []  # malformed line must not raise, just be skipped


def test_parse_jsonl_bytes_empty_file(fixtures_dir):
    data = (fixtures_dir / "usage_empty.jsonl").read_bytes()
    assert parse_jsonl_bytes(data) == []


def test_parse_jsonl_bytes_mixed(fixtures_dir):
    data = (fixtures_dir / "usage_mixed.jsonl").read_bytes()
    docs = parse_jsonl_bytes(data)
    # real + synthetic parse fine; the malformed line in the mix is dropped
    assert len(docs) == 2


def test_assistant_row_extracted(fixtures_dir):
    line = (fixtures_dir / "usage_assistant_single.jsonl").read_bytes()
    doc = json.loads(line)
    row = extract_usage_row(doc, "demo-app", "/home/user/work/demo-app", PRICING)
    assert row is not None
    assert row["model"] == "claude-opus-5"
    assert row["message_id"] == "msg_synthetic_0001"
    assert row["input"] == 2
    assert row["output"] == 449
    assert row["cache_read"] == 23978
    assert row["cache_write_5m"] == 0
    assert row["cache_write_1h"] == 29923
    assert row["speed"] == "standard"
    assert row["cost_usd"] > 0
    assert row["is_sidechain"] == 0
    rate = PRICING["models"]["claude-opus-5"]
    expected = (2 / 1e6 * rate["input"]) + (449 / 1e6 * rate["output"]) + (
        23978 / 1e6 * rate["cache_read"]
    ) + (29923 / 1e6 * rate["cache_write_1h"])
    assert abs(row["cost_usd"] - expected) < 1e-9


def test_synthetic_row_skipped(fixtures_dir):
    line = (fixtures_dir / "usage_synthetic.jsonl").read_bytes()
    doc = json.loads(line)
    assert doc["message"]["model"] == "<synthetic>"
    row = extract_usage_row(doc, "demo-app", "/home/user/work/demo-app", PRICING)
    assert row is None


def test_malformed_json_line_does_not_raise(fixtures_dir):
    data = (fixtures_dir / "usage_malformed.jsonl").read_bytes()
    # the collector-level contract: parse_jsonl_bytes must swallow the error
    docs = parse_jsonl_bytes(data)
    for doc in docs:
        extract_usage_row(doc, "p", "/p", PRICING)  # should never raise


def test_non_assistant_type_skipped():
    doc = {"type": "user", "message": {"model": "claude-opus-5", "usage": {}}}
    assert extract_usage_row(doc, "p", "/p", PRICING) is None


def test_missing_usage_skipped():
    doc = {"type": "assistant", "message": {"model": "claude-opus-5", "id": "msg_1"}, "timestamp": "t"}
    assert extract_usage_row(doc, "p", "/p", PRICING) is None


def test_project_name_from_dir_simple(tmp_path, monkeypatch):
    # no filesystem match -> naive '-' -> '/' decode. The repo name here is
    # deliberately hyphen-free (unlike "demo-app" elsewhere in this file) --
    # naive decode splits on every '-', so a hyphenated name would come back
    # wrong here on purpose; test_project_name_from_dir_hyphenated_repo below
    # covers the greedy-match case that DOES preserve internal hyphens.
    name, path = project_name_from_dir("-home-user-work-democli")
    assert name == "democli"
    assert path == "/home/user/work/democli"


def test_project_name_from_dir_hyphenated_repo(tmp_path):
    # simulate a real repo dir with a hyphen in its own name, and confirm the
    # greedy longest-existing-dir match finds it instead of splitting on every '-'
    (tmp_path / "srv" / "demo" / "repos" / "example-multi-word-repo").mkdir(parents=True)
    import critdash.collectors.usage as usage_mod

    usage_mod._PROJECT_DIR_CACHE.clear()
    orig_isdir = usage_mod.os.path.isdir

    def fake_isdir(p):
        # redirect absolute-looking probes into tmp_path
        if p.startswith("/"):
            return orig_isdir(str(tmp_path) + p)
        return orig_isdir(p)

    usage_mod.os.path.isdir = fake_isdir
    try:
        name, path = project_name_from_dir("-srv-demo-repos-example-multi-word-repo")
    finally:
        usage_mod.os.path.isdir = orig_isdir
    assert name == "example-multi-word-repo"
    assert path == "/srv/demo/repos/example-multi-word-repo"


def test_dedupe_by_message_id(tmp_store):
    ts = "2026-09-18T12:00:00Z"
    row = dict(
        message_id="msg_dupe", ts=ts, session_id="s1", project="p", project_path="/p",
        model="claude-opus-5", input=10, output=10, cache_read=0, cache_write_5m=0,
        cache_write_1h=0, speed=None, is_sidechain=0, web_searches=0, cost_usd=0.001,
    )
    inserted1 = tmp_store.insert_usage_events([row, row])  # same id twice in one batch
    inserted2 = tmp_store.insert_usage_events([row])  # again in a later batch
    assert inserted1 == 1
    assert inserted2 == 0
    totals = tmp_store.usage_totals()
    assert totals["messages"] == 1


# Note: the collector-level "5h rate-limit block" reconstruction (formerly
# store.current_usage_block_start()/BLOCK_DURATION, and the quota.py card row
# it fed) was removed entirely -- it was a local ccusage-style reconstruction
# across every provider/host mixed together, presented as if it were the
# account's real rate-limit window, which it cannot be.


# -- usage.budget -------------------------------------------------------


def _row_now(message_id: str, cost_usd: float) -> dict:
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return dict(
        message_id=message_id, ts=ts, session_id="s1", project="p", project_path="/p",
        model="claude-opus-5", input=1, output=1, cache_read=0, cache_write_5m=0,
        cache_write_1h=0, speed=None, is_sidechain=0, web_searches=0, cost_usd=cost_usd,
    )


@pytest.mark.usefixtures("fixed_usage_clock")
def test_budget_math(tmp_store):
    tmp_store.insert_usage_events([_row_now("b1", 12.5), _row_now("b2", 8.05)])
    collector = UsageCollector(store=tmp_store, pricing={
        "models": {"default": _rate(3.0, 15.0, 3.75, 6.0, 0.3)},
        "fast_mode": {}, "monthly_budget_usd": 2000.0,
    })
    data = collector._compute_rollups()
    budget = data["budget"]
    assert budget["monthly_usd"] == 2000.0
    assert budget["spent_mtd_usd"] == pytest.approx(20.55, abs=1e-6)
    assert budget["pct"] == round(20.55 / 2000.0, 4)  # budget.pct is rounded to 4dp
    # budget.projected_month_usd is spent-to-date plus the rest of the month
    # at the current rate -- a different, independent computation from
    # burn.projected_month_usd (a naive full-month extrapolation).
    assert budget["projected_month_usd"] >= budget["spent_mtd_usd"]


# -- usage.budget.projected_month_usd (month-end projection fix) --------


def _rollups_with_mtd_and_recent_burn(tmp_store, mtd_cost_usd: float, recent_cost_usd: float,
                                       monthly_budget_usd: float = 2000.0):
    """Insert `mtd_cost_usd` spread across the start of the current UTC month
    (old enough to be outside the 24h burn window) plus `recent_cost_usd`
    within the last hour (inside the 24h burn window), then compute rollups."""
    now = datetime.now(UTC)
    month_start = datetime(now.year, now.month, 1, tzinfo=UTC)
    old_ts = max(month_start, now - timedelta(hours=30))
    rows = []
    if mtd_cost_usd:
        rows.append(dict(
            message_id="mtd1", ts=old_ts.strftime("%Y-%m-%dT%H:%M:%SZ"), session_id="s1",
            project="p", project_path="/p", model="claude-opus-5", input=1, output=1,
            cache_read=0, cache_write_5m=0, cache_write_1h=0, speed=None, is_sidechain=0,
            web_searches=0, cost_usd=mtd_cost_usd,
        ))
    if recent_cost_usd:
        recent_ts = now - timedelta(minutes=5)
        rows.append(dict(
            message_id="recent1", ts=recent_ts.strftime("%Y-%m-%dT%H:%M:%SZ"), session_id="s1",
            project="p", project_path="/p", model="claude-opus-5", input=1, output=1,
            cache_read=0, cache_write_5m=0, cache_write_1h=0, speed=None, is_sidechain=0,
            web_searches=0, cost_usd=recent_cost_usd,
        ))
    if rows:
        tmp_store.insert_usage_events(rows)
    collector = UsageCollector(store=tmp_store, pricing={
        "models": {"default": _rate(3.0, 15.0, 3.75, 6.0, 0.3)},
        "fast_mode": {}, "monthly_budget_usd": monthly_budget_usd,
    })
    return collector._compute_rollups()


@pytest.mark.usefixtures("fixed_usage_clock")
def test_budget_projection_always_gte_spent_mtd(tmp_store):
    # normal mid-month case: some MTD spend, some recent burn
    data = _rollups_with_mtd_and_recent_burn(tmp_store, mtd_cost_usd=50.0, recent_cost_usd=2.0)
    budget = data["budget"]
    assert budget["projected_month_usd"] >= budget["spent_mtd_usd"]


def test_budget_projection_converges_to_spent_when_month_effectively_over(tmp_store, monkeypatch):
    # freeze "now" to the last few seconds of the month so hours_remaining ~ 0
    import critdash.collectors.usage as usage_mod

    fake_now = datetime(2026, 9, 30, 23, 59, 59, tzinfo=UTC)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fake_now

    monkeypatch.setattr(usage_mod, "datetime", _FixedDatetime)

    row = dict(
        message_id="eom1", ts="2026-09-30T20:00:00Z", session_id="s1", project="p",
        project_path="/p", model="claude-opus-5", input=1, output=1, cache_read=0,
        cache_write_5m=0, cache_write_1h=0, speed=None, is_sidechain=0, web_searches=0,
        cost_usd=100.0,
    )
    tmp_store.insert_usage_events([row])
    collector = UsageCollector(store=tmp_store, pricing={
        "models": {"default": _rate(3.0, 15.0, 3.75, 6.0, 0.3)},
        "fast_mode": {}, "monthly_budget_usd": 2000.0,
    })
    data = collector._compute_rollups()
    budget = data["budget"]
    # ~1 second left in the month: projection must be within rounding of spend
    assert budget["projected_month_usd"] == pytest.approx(budget["spent_mtd_usd"], abs=0.01)


@pytest.mark.usefixtures("fixed_usage_clock")
def test_budget_projection_zero_burn_equals_spent_mtd(tmp_store):
    # MTD spend happened >24h ago (outside the burn window) -> zero recent
    # burn rate -> nothing to extrapolate, projection collapses to actual spend
    data = _rollups_with_mtd_and_recent_burn(tmp_store, mtd_cost_usd=50.0, recent_cost_usd=0.0)
    budget = data["budget"]
    assert data["burn"]["usd_per_hour_24h"] == 0.0
    assert budget["spent_mtd_usd"] == pytest.approx(50.0, abs=1e-6)
    assert budget["projected_month_usd"] == pytest.approx(50.0, abs=1e-6)


@pytest.mark.usefixtures("fixed_usage_clock")
def test_budget_projection_exceeds_mtd_for_high_spend_low_recent_burn(tmp_store):
    # this is the old-bug scenario: heavy spend earlier in the month, quiet
    # recently -> naive burn.projected_month_usd can fall below spent_mtd_usd,
    # but budget.projected_month_usd must not.
    data = _rollups_with_mtd_and_recent_burn(tmp_store, mtd_cost_usd=4156.57, recent_cost_usd=0.01)
    budget = data["budget"]
    assert budget["spent_mtd_usd"] == pytest.approx(4156.58, abs=1e-6)
    # Nov 15 noon -> Dec 1 midnight is 372 hours at 0.01 / 24 USD per hour.
    assert budget["projected_month_usd"] == pytest.approx(4156.735, abs=1e-6)
    # reproduces the reported bug: naive burn projection was below MTD actual
    assert data["burn"]["projected_month_usd"] < budget["spent_mtd_usd"]


def test_budget_pct_zero_when_monthly_budget_is_zero(tmp_store):
    tmp_store.insert_usage_events([_row_now("b1", 5.0)])
    collector = UsageCollector(store=tmp_store, pricing={
        "models": {"default": _rate(3.0, 15.0, 3.75, 6.0, 0.3)},
        "fast_mode": {}, "monthly_budget_usd": 0,
    })
    data = collector._compute_rollups()
    assert data["budget"]["pct"] == 0.0  # must not raise ZeroDivisionError


# -- historical re-costing (store.recost_all) -----------------------------


def test_recost_all_rewrites_cost_from_stored_token_columns(tmp_store):
    # simulate a row ingested under a stale/wrong pricing table
    row = dict(
        message_id="stale1", ts="2026-09-18T00:00:00Z", session_id="s1", project="p",
        project_path="/p", model="claude-opus-5", input=1_000_000, output=1_000_000,
        cache_read=0, cache_write_5m=0, cache_write_1h=0, speed=None,
        is_sidechain=0, web_searches=0, cost_usd=999.0,
    )
    tmp_store.insert_usage_events([row])

    def cost_fn(model, inp, out, cache_read, cw5m, cw1h, speed):
        assert model == "claude-opus-5"
        return inp / 1_000_000 * 5.0 + out / 1_000_000 * 25.0  # corrected opus rate

    updated = tmp_store.recost_all(cost_fn)
    assert updated == 1
    totals = tmp_store.usage_totals()
    assert round(totals["cost_usd"], 2) == 30.0  # not the stale 999.0


def _opus_row(mid, cost):
    return dict(
        message_id=mid, ts="2026-09-18T00:00:00Z", session_id="s1", project="p",
        project_path="/p", model="claude-opus-5", input=1_000_000, output=1_000_000,
        cache_read=0, cache_write_5m=0, cache_write_1h=0, speed=None,
        is_sidechain=0, web_searches=0, cost_usd=cost,
    )


def test_recost_with_unchanged_pricing_writes_zero_rows(tmp_store):
    def cost_fn(model, inp, out, cache_read, cw5m, cw1h, speed):
        return inp / 1_000_000 * 5.0 + out / 1_000_000 * 25.0

    tmp_store.insert_usage_events([_opus_row("a", 30.0), _opus_row("b", 999.0)])
    assert tmp_store.recost_all(cost_fn) == 1  # only the stale row
    before = tmp_store._conn.total_changes
    assert tmp_store.recost_all(cost_fn) == 0
    assert tmp_store._conn.total_changes == before
    assert not tmp_store._conn.in_transaction  # nothing left open to pin a snapshot


def test_recost_reads_every_chunk(tmp_store, monkeypatch):
    import critdash.store as store_mod

    monkeypatch.setattr(store_mod, "_RECOST_CHUNK", 2)
    tmp_store.insert_usage_events([_opus_row(f"m{i}", 1.0) for i in range(5)])
    assert tmp_store.recost_all(lambda *a: 30.0) == 5


def test_checkpoint_truncates_the_wal_and_limit_is_set(tmp_store):
    assert tmp_store._conn.execute("PRAGMA journal_size_limit").fetchone()[0] == 64 * 1024 * 1024
    tmp_store.insert_usage_events([_opus_row(f"m{i}", 1.0) for i in range(50)])
    wal = tmp_store.db_path.with_name(tmp_store.db_path.name + "-wal")
    assert wal.stat().st_size > 0
    busy, _frames, _done = tmp_store.checkpoint()
    assert busy == 0
    assert wal.stat().st_size == 0


# -- store.zero_fill_hourly / zero_fill_daily (pure function unit tests) ----


def test_zero_fill_hourly_dense_length_and_boundaries():
    end = datetime(2026, 9, 18, 15, 30, tzinfo=UTC)  # mid-hour; must floor to :00
    out = zero_fill_hourly([], end, 5)
    assert [p["t"] for p in out] == [
        "2026-09-18T11:00:00Z", "2026-09-18T12:00:00Z", "2026-09-18T13:00:00Z",
        "2026-09-18T14:00:00Z", "2026-09-18T15:00:00Z",
    ]
    for p in out:
        assert (p["input"], p["output"], p["cache_read"], p["cache_write"], p["cost_usd"], p["messages"]) == \
            (0, 0, 0, 0, 0.0, 0)


def test_zero_fill_hourly_preserves_real_rows_and_fills_gaps():
    end = datetime(2026, 9, 18, 3, 0, tzinfo=UTC)
    rows = [
        {"bucket": "2026-09-18T01:00:00Z", "input": 5, "output": 7, "cache_read": 1,
         "cache_write": 2, "cost_usd": 0.5, "messages": 3},
    ]
    out = zero_fill_hourly(rows, end, 4)  # 00:00, 01:00, 02:00, 03:00
    assert [p["t"] for p in out] == [
        "2026-09-18T00:00:00Z", "2026-09-18T01:00:00Z", "2026-09-18T02:00:00Z", "2026-09-18T03:00:00Z",
    ]
    assert out[0]["input"] == 0  # filled gap
    assert out[1] == {"t": "2026-09-18T01:00:00Z", "input": 5, "output": 7, "cache_read": 1,
                       "cache_write": 2, "cost_usd": 0.5, "messages": 3}
    assert out[2]["input"] == 0  # filled gap


def test_zero_fill_daily_dense_length_and_boundaries():
    end = datetime(2026, 9, 18, 23, 0, tzinfo=UTC)
    out = zero_fill_daily([], end, 7)
    assert [p["t"] for p in out] == [
        "2026-09-12", "2026-09-13", "2026-09-14", "2026-09-15",
        "2026-09-16", "2026-09-17", "2026-09-18",
    ]


def test_zero_fill_empty_dataset_never_returns_empty_list():
    assert len(zero_fill_hourly([], datetime.now(UTC), 24)) == 24
    assert len(zero_fill_daily([], datetime.now(UTC), 7)) == 7


# -- usage.timeline zero-fill (Fix 1: sparse hours must not compress away) --


@pytest.mark.usefixtures("fixed_usage_clock")
def test_timeline_sparse_dataset_is_fully_dense_48h(tmp_store):
    now = datetime.now(UTC)
    # only 3 hours have data, scattered across the 48h window -- the fleet
    # was genuinely idle in between (per SPEC this must render as flat zero,
    # not be compressed into a 3-point line).
    for i, hours_ago in enumerate([47, 24, 0]):
        ts = (now - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        tmp_store.insert_usage_events([dict(
            message_id=f"sparse{i}", ts=ts, session_id="s1", project="p", project_path="/p",
            model="claude-opus-5", input=10, output=10, cache_read=0, cache_write_5m=0,
            cache_write_1h=0, speed=None, is_sidechain=0, web_searches=0, cost_usd=0.01,
        )])
    collector = UsageCollector(store=tmp_store, pricing={
        "models": {"default": _rate(3.0, 15.0, 3.75, 6.0, 0.3)},
        "fast_mode": {}, "monthly_budget_usd": 2000.0,
    })
    timeline = collector._compute_rollups()["timeline"]
    assert len(timeline) == 48
    # contiguous, no gaps or duplicates: each bucket exactly 1h after the last
    ts_list = [datetime.fromisoformat(p["t"].replace("Z", "+00:00")) for p in timeline]
    assert ts_list == sorted(ts_list)
    assert len(set(ts_list)) == 48
    for a, b in zip(ts_list, ts_list[1:], strict=False):
        assert (b - a) == timedelta(hours=1)
    # every bucket carries the full zero-row shape even when it has no data
    nonzero_buckets = [p for p in timeline if p["input"] or p["output"] or p["cost_usd"]]
    assert len(nonzero_buckets) == 3
    for p in timeline:
        for key in ("input", "output", "cache_read", "cache_write", "cost_usd", "messages"):
            assert key in p


def test_timeline_empty_dataset_yields_dense_zero_buckets_not_empty_list(tmp_store):
    collector = UsageCollector(store=tmp_store, pricing={
        "models": {"default": _rate(3.0, 15.0, 3.75, 6.0, 0.3)},
        "fast_mode": {}, "monthly_budget_usd": 2000.0,
    })
    timeline = collector._compute_rollups()["timeline"]
    assert len(timeline) == 48
    for p in timeline:
        assert p["input"] == 0
        assert p["output"] == 0
        assert p["cache_read"] == 0
        assert p["cache_write"] == 0
        assert p["cost_usd"] == 0
        assert p["messages"] == 0


def test_timeline_no_store_still_yields_48_zero_buckets():
    # defensive default path (no persistence layer at all) must uphold the
    # same "always 48 contiguous buckets" contract as the normal path
    collector = UsageCollector(store=None, pricing={
        "models": {"default": _rate(3.0, 15.0, 3.75, 6.0, 0.3)},
        "fast_mode": {}, "monthly_budget_usd": 2000.0,
    })
    timeline = collector._compute_rollups()["timeline"]
    assert len(timeline) == 48


@pytest.mark.usefixtures("fixed_usage_clock")
def test_timeline_ends_at_current_hour(tmp_store):
    collector = UsageCollector(store=tmp_store, pricing={
        "models": {"default": _rate(3.0, 15.0, 3.75, 6.0, 0.3)},
        "fast_mode": {}, "monthly_budget_usd": 2000.0,
    })
    timeline = collector._compute_rollups()["timeline"]
    last = datetime.fromisoformat(timeline[-1]["t"].replace("Z", "+00:00"))
    current_hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    assert last == current_hour


def test_recost_all_passes_stored_speed_through(tmp_store):
    row = dict(
        message_id="fastrow", ts="2026-09-18T00:00:00Z", session_id="s1", project="p",
        project_path="/p", model="claude-opus-5", input=1_000_000, output=0,
        cache_read=0, cache_write_5m=0, cache_write_1h=0, speed="fast",
        is_sidechain=0, web_searches=0, cost_usd=0.0,
    )
    tmp_store.insert_usage_events([row])
    seen_speeds = []

    def cost_fn(model, inp, out, cache_read, cw5m, cw1h, speed):
        seen_speeds.append(speed)
        return 1.0

    tmp_store.recost_all(cost_fn)
    assert seen_speeds == ["fast"]


# -- multi-host: host column, composite dedupe, remote buckets, union rollup -


def _local_row(message_id, host="localhost", model="claude-opus-5", output=10, cost=1.0, ts=None):
    return dict(
        message_id=message_id, ts=ts or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        session_id="s1", project="p", project_path="/p", model=model, input=0, output=output,
        cache_read=0, cache_write_5m=0, cache_write_1h=0, speed=None, is_sidechain=0,
        web_searches=0, cost_usd=cost, host=host,
    )


def test_host_column_defaults_to_localhost_for_untagged_rows(tmp_store):
    # a caller that doesn't set "host" (every pre-existing call site in this
    # test file) must land as 'localhost', not raise or leave it null.
    row = dict(
        message_id="untagged", ts="2026-09-18T00:00:00Z", session_id="s1", project="p",
        project_path="/p", model="claude-opus-5", input=1, output=1, cache_read=0,
        cache_write_5m=0, cache_write_1h=0, speed=None, is_sidechain=0, web_searches=0, cost_usd=0.1,
    )
    tmp_store.insert_usage_events([row])
    assert tmp_store.usage_totals(host="localhost")["messages"] == 1
    assert tmp_store.usage_totals(host="host-b")["messages"] == 0


def test_dedupe_key_is_host_plus_message_id_not_message_id_alone(tmp_store):
    # two DISTINCT hosts legitimately sharing a message_id must both be kept
    # -- this is the SPEC requirement that dedupe becomes (host, message_id).
    inserted_a = tmp_store.insert_usage_events([_local_row("shared-id", host="localhost")])
    inserted_b = tmp_store.insert_usage_events([_local_row("shared-id", host="host-b")])
    assert inserted_a == 1
    assert inserted_b == 1
    assert tmp_store.usage_totals()["messages"] == 2
    # but the SAME host repeating the SAME message_id is still deduped
    inserted_c = tmp_store.insert_usage_events([_local_row("shared-id", host="localhost")])
    assert inserted_c == 0


def test_host_column_migration_on_pre_existing_db(tmp_path):
    import sqlite3

    from critdash.store import Store

    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE usage_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message_id TEXT UNIQUE NOT NULL,
            ts TEXT NOT NULL, session_id TEXT, project TEXT, project_path TEXT, model TEXT,
            input INTEGER NOT NULL DEFAULT 0, output INTEGER NOT NULL DEFAULT 0,
            cache_read INTEGER NOT NULL DEFAULT 0, cache_write_5m INTEGER NOT NULL DEFAULT 0,
            cache_write_1h INTEGER NOT NULL DEFAULT 0, is_sidechain INTEGER NOT NULL DEFAULT 0,
            web_searches INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0.0
        )
    """)  # a schema from before both the `speed` and `host` migrations existed
    conn.execute(
        "INSERT INTO usage_events (message_id, ts, cost_usd) VALUES ('old1', '2026-09-01T00:00:00Z', 2.5)"
    )
    conn.commit()
    conn.close()

    store = Store(db_path)
    try:
        cols = {r["name"] for r in store._conn.execute("PRAGMA table_info(usage_events)")}
        assert "host" in cols
        assert "speed" in cols
        row = store._conn.execute("SELECT host FROM usage_events WHERE message_id = 'old1'").fetchone()
        assert row["host"] == "localhost"  # pre-existing rows backfilled to the local default
        assert store.usage_totals(host="localhost")["cost_usd"] == 2.5
    finally:
        store.close()


def test_remote_usage_grouped_rejects_unknown_group_column(tmp_store):
    with pytest.raises(ValueError):
        tmp_store.remote_usage_grouped(("bogus",))


def test_upsert_remote_usage_buckets_replaces_not_accumulates(tmp_store):
    bucket = dict(host="host-b", hour="2026-09-18T12", model="claude-opus-5", project="p",
                   input=10, output=20, cache_read=0, cache_write_5m=0, cache_write_1h=0, messages=1)
    tmp_store.upsert_remote_usage_buckets([bucket])
    updated = {**bucket, "output": 999, "messages": 5}
    tmp_store.upsert_remote_usage_buckets([updated])
    rows = tmp_store.remote_usage_grouped(("host",), host="host-b")
    assert rows[0]["output"] == 999  # replaced, not 20 + 999
    assert rows[0]["messages"] == 5


@pytest.mark.usefixtures("fixed_usage_clock")
def test_by_host_rollup_includes_host_with_zero_today_usage(tmp_store):
    """Bug 1 regression at the rollup layer: a host with usage entirely in
    the past (nothing in the current hour) has a legitimate tokens_today of
    0, but must still appear in usage.by_host for windows that cover its
    history ("7d"/"30d"/"all") -- zero-today must never be conflated with
    zero-ever."""
    old_hour = "2026-06-01T09"
    tmp_store.upsert_remote_usage_buckets([dict(
        host="host-c", hour=old_hour, model="claude-sonnet-4-6", project="sample-project",
        input=5, output=100, cache_read=0, cache_write_5m=0, cache_write_1h=0, messages=3,
    )])

    pricing = {
        "models": {"default": _rate(3.0, 15.0, 3.75, 6.0, 0.30)},
        "fast_mode": {}, "monthly_budget_usd": 2000,
    }
    collector = UsageCollector(store=tmp_store, pricing=pricing, host="localhost")
    rollups = collector._compute_rollups()

    by_host_today = {r["host"]: r for r in rollups["by_host"] if r["window"] == "today"}
    assert "host-c" not in by_host_today  # correct: no activity today

    by_host_all = {r["host"]: r for r in rollups["by_host"] if r["window"] == "all"}
    assert by_host_all["host-c"]["total"] == 105  # 5 + 100, present in the all-time window


@pytest.mark.usefixtures("fixed_usage_clock")
def test_union_rollup_combines_local_and_remote_without_double_counting(tmp_store):
    now = datetime.now(UTC)
    ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    hour = now.strftime("%Y-%m-%dT%H")

    tmp_store.insert_usage_events([_local_row("local1", host="localhost", model="claude-opus-5",
                                               output=100, cost=1.0, ts=ts)])
    tmp_store.upsert_remote_usage_buckets([dict(
        host="host-b", hour=hour, model="claude-opus-5", project="p",
        input=0, output=200, cache_read=0, cache_write_5m=0, cache_write_1h=0, messages=1,
    )])

    pricing = {
        "models": {
            "claude-opus-5": _rate(5.0, 25.0, 6.25, 10.0, 0.50),
            "default": _rate(3.0, 15.0, 3.75, 6.0, 0.30),
        },
        "fast_mode": {}, "monthly_budget_usd": 2000,
    }
    collector = UsageCollector(store=tmp_store, pricing=pricing, host="localhost")
    rollups = collector._compute_rollups()

    today_totals = rollups["totals"]["today"]
    assert today_totals["output"] == 300  # 100 local + 200 remote, not doubled
    assert today_totals["messages"] == 2

    by_model_today = {r["model"]: r for r in rollups["by_model"] if r["window"] == "today"}
    assert by_model_today["claude-opus-5"]["output"] == 300
    expected_remote_cost = 200 / 1e6 * 25.0  # remote costed centrally at claude-opus-5's output rate
    assert abs(by_model_today["claude-opus-5"]["cost_usd"] - (1.0 + expected_remote_cost)) < 1e-9

    by_host_today = {r["host"]: r for r in rollups["by_host"] if r["window"] == "today"}
    assert by_host_today["localhost"]["total"] == 100
    assert by_host_today["host-b"]["total"] == 200
    assert abs(by_host_today["host-b"]["cost_usd"] - expected_remote_cost) < 1e-9

    timeline_row = next(r for r in rollups["timeline"] if r["t"][:13] == hour)
    assert timeline_row["output"] == 300


# -- usage.by_provider (Kimi, briefing 2026-09-18) ----------------------------


def test_by_provider_kimi_cost_is_null_not_zero(tmp_store):
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    tmp_store.insert_kimi_turn_events([
        {"host": "localhost", "session_id": "session_k1", "ts": ts, "ts_ms": 1, "model": "kimi-for-coding",
         "tokens": 208, "project": "testrepo"},
    ])
    collector = UsageCollector(store=tmp_store, pricing=_simple_pricing())
    rollups = collector._compute_rollups()
    by_provider_all = {r["window"]: r for r in rollups["by_provider"] if r["provider"] == "kimi"}["all"]
    assert by_provider_all["tokens"] == 208
    assert by_provider_all["messages"] == 1
    # None (null), not 0.0 -- Kimi bills by subscription quota, not per
    # token; 0.0 would claim "free", which is a different, false claim.
    assert by_provider_all["cost_usd"] is None
    assert type(by_provider_all["cost_usd"]) is not float


def test_by_provider_claude_row_matches_existing_totals_exactly(tmp_store):
    tmp_store.insert_usage_events([_row_now("c1", 12.5)])
    tmp_store.insert_kimi_turn_events([
        {"host": "localhost", "session_id": "session_k1",
         "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "ts_ms": 1,
         "model": "kimi-for-coding", "tokens": 999, "project": "testrepo"},
    ])
    collector = UsageCollector(store=tmp_store, pricing=_simple_pricing())
    rollups = collector._compute_rollups()
    claude_all = {r["window"]: r for r in rollups["by_provider"] if r["provider"] == "claude"}["all"]
    totals_all = rollups["totals"]["all"]
    assert claude_all["tokens"] == totals_all["total"]
    assert claude_all["messages"] == totals_all["messages"]
    assert claude_all["cost_usd"] == totals_all["cost_usd"]


def test_by_provider_present_for_every_window(tmp_store):
    collector = UsageCollector(store=tmp_store, pricing=_simple_pricing())
    rollups = collector._compute_rollups()
    windows = {r["window"] for r in rollups["by_provider"]}
    assert windows == {"today", "7d", "30d", "all"}
    providers = {r["provider"] for r in rollups["by_provider"]}
    assert providers == {"claude", "kimi", "codex", "grok", "cursor"}


# -- regression: adding Kimi data must not change a single Claude figure -----


@pytest.mark.usefixtures("fixed_usage_clock")
def test_kimi_data_present_does_not_change_claude_totals(tmp_store):
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    tmp_store.insert_usage_events([_row_now("c1", 12.5), _row_now("c2", 8.05)])
    collector = UsageCollector(store=tmp_store, pricing=_simple_pricing())
    before = collector._compute_rollups()

    tmp_store.insert_kimi_turn_events([
        {"host": "localhost", "session_id": "session_k1", "ts": ts, "ts_ms": 1,
         "model": "kimi-for-coding", "tokens": 500000, "project": "testrepo"},
    ])
    tmp_store.insert_kimi_error_events([
        {"host": "localhost", "session_id": "session_k1", "ts": ts, "ts_ms": 1,
         "kind": "quota_exceeded", "code": "provider.auth_error", "example": "403 ..."},
    ])
    after = collector._compute_rollups()

    for window in ("today", "7d", "30d", "all"):
        assert before["totals"][window] == after["totals"][window], window
    assert before["by_model"] == after["by_model"]
    assert before["by_project"] == after["by_project"]
    assert before["by_agent"] == after["by_agent"]
    assert before["by_host"] == after["by_host"]
    assert before["burn"] == after["burn"]
    assert before["budget"] == after["budget"]


# -- subagent transcripts, local-midnight "today" (q733.12) -------------------
# Synthetic fixtures; every "now" is injected, nothing reads the wall clock.

PARENT = "11111111-aaaa-bbbb-cccc-000000000001"
PROJ_DIR = "-home-user-work-demo"


def _assistant_line(mid, ts, session=PARENT, agent=None, sidechain=False, output=10):
    doc = {
        "type": "assistant", "timestamp": ts, "sessionId": session, "isSidechain": sidechain,
        "message": {"id": mid, "model": "claude-opus-5", "usage": {
            "input_tokens": 100, "output_tokens": output,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
        }},
    }
    if agent:
        doc["agentId"] = agent
    return json.dumps(doc)


def _make_tree(tmp_path, main_lines=(), subagents=None):
    """<root>/<proj>/<PARENT>.jsonl plus <root>/<proj>/<PARENT>/subagents/agent-<id>.jsonl"""
    proj = tmp_path / PROJ_DIR
    proj.mkdir(parents=True, exist_ok=True)
    (proj / f"{PARENT}.jsonl").write_text("\n".join(main_lines) + ("\n" if main_lines else ""))
    for agent_id, lines in (subagents or {}).items():
        d = proj / PARENT / "subagents"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"agent-{agent_id}.jsonl").write_text("\n".join(lines) + "\n")
    return str(tmp_path / "*" / "*.jsonl")


def _usage_collector(tmp_store, glob_, ctx=None, now=None):
    c = UsageCollector(ctx=ctx, projects_glob=glob_, store=tmp_store, pricing=_simple_pricing())
    if now is not None:
        c._now = lambda: now
    return c


def _rows(store, where="1=1"):
    return store._conn.execute(f"SELECT * FROM usage_events WHERE {where} ORDER BY message_id").fetchall()


@pytest.mark.asyncio
async def test_subagent_file_ingested_under_parent_session_with_sidechain_flag(tmp_path, tmp_store):
    glob_ = _make_tree(
        tmp_path,
        main_lines=[_assistant_line("m-main", "2026-10-01T10:00:00.000Z")],
        subagents={"aaa111": [
            _assistant_line("m-sub1", "2026-10-01T10:01:00.000Z", agent="aaa111", sidechain=True),
            _assistant_line("m-sub2", "2026-10-01T10:02:00.000Z", agent="aaa111", sidechain=True, output=20),
        ]},
    )
    result = await _usage_collector(tmp_store, glob_).collect()
    assert result["_inserted"] == 3
    sub = _rows(tmp_store, "is_sidechain = 1")
    assert [r["message_id"] for r in sub] == ["m-sub1", "m-sub2"]
    assert {r["session_id"] for r in sub} == {PARENT}
    assert {r["agent_id"] for r in sub} == {"aaa111"}
    assert {r["project"] for r in sub} == {"demo"}  # not "subagents" / the session dir
    assert sub[1]["cost_usd"] == pytest.approx((100 * 3.0 + 20 * 15.0) / 1_000_000)
    main = _rows(tmp_store, "is_sidechain = 0")
    assert [r["message_id"] for r in main] == ["m-main"]
    assert main[0]["agent_id"] is None


@pytest.mark.asyncio
async def test_subagent_agent_id_falls_back_to_file_name(tmp_path, tmp_store):
    glob_ = _make_tree(tmp_path, subagents={"bbb222": [
        _assistant_line("m-sub1", "2026-10-01T10:01:00.000Z", sidechain=False),  # no agentId, no flag
    ]})
    await _usage_collector(tmp_store, glob_).collect()
    row = _rows(tmp_store)[0]
    assert row["agent_id"] == "bbb222"
    assert row["is_sidechain"] == 1


@pytest.mark.asyncio
async def test_subagent_rescan_dedupes_and_picks_up_appended_lines(tmp_path, tmp_store):
    lines = [_assistant_line("m-sub1", "2026-10-01T10:01:00.000Z", agent="aaa111", sidechain=True)]
    glob_ = _make_tree(tmp_path, subagents={"aaa111": lines + lines})  # same message id twice
    c = _usage_collector(tmp_store, glob_)
    assert (await c.collect())["_inserted"] == 1
    assert (await c.collect())["_inserted"] == 0  # offset cached, nothing re-read
    f = tmp_path / PROJ_DIR / PARENT / "subagents" / "agent-aaa111.jsonl"
    with f.open("a") as fh:
        fh.write(_assistant_line("m-sub2", "2026-10-01T10:05:00.000Z", agent="aaa111", sidechain=True) + "\n")
    assert (await c.collect())["_inserted"] == 1
    # a fresh collector over the same store (restart): the stored offset means no re-read
    assert (await _usage_collector(tmp_store, glob_).collect())["_inserted"] == 0
    assert len(_rows(tmp_store)) == 2


@pytest.mark.asyncio
async def test_first_run_backfills_every_subagent_file(tmp_path, tmp_store):
    subs = {
        f"agent{i}": [
            _assistant_line(f"m-{i}-{j}", f"2026-09-2{j}T10:00:00.000Z", agent=f"agent{i}", sidechain=True)
            for j in range(3)
        ]
        for i in range(5)
    }
    glob_ = _make_tree(tmp_path, subagents=subs)
    result = await _usage_collector(tmp_store, glob_).collect()
    assert result["_inserted"] == 15
    assert len({r["agent_id"] for r in _rows(tmp_store)}) == 5


@pytest.mark.asyncio
async def test_collect_ingests_off_the_event_loop_thread(tmp_path, tmp_store):
    glob_ = _make_tree(tmp_path, main_lines=[_assistant_line("m1", "2026-10-01T10:00:00.000Z")])
    c = _usage_collector(tmp_store, glob_)
    seen = []
    real = c._ingest
    c._ingest = lambda: (seen.append(threading.current_thread()), real())[1]
    await c.collect()
    assert seen and seen[0] is not threading.main_thread()


def _ctx(tmp_path, tz=None):
    layout = tmp_path / "layout.json"
    layout.write_text(json.dumps({"timezone": tz} if tz is not None else {}))
    return SimpleNamespace(
        config=SimpleNamespace(layout_path=layout), pricing=_simple_pricing(), usage_by_session={},
    )


@pytest.mark.asyncio
async def test_subagents_active_counts_distinct_subagents_in_last_5_minutes(tmp_path, tmp_store):
    now = datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    main = [_assistant_line("m-main", "2026-10-01T11:59:00.000Z")]
    glob_ = _make_tree(tmp_path, main_lines=main, subagents={
        "aaa111": [  # three messages, one subagent
            _assistant_line(f"a{i}", f"2026-10-01T11:5{i}:30.000Z", agent="aaa111", sidechain=True)
            for i in (6, 7, 8)
        ],
        "bbb222": [_assistant_line("b1", "2026-10-01T11:58:00.000Z", agent="bbb222", sidechain=True)],
        "ccc333": [_assistant_line("c1", "2026-10-01T11:40:00.000Z", agent="ccc333", sidechain=True)],  # idle
    })
    ctx = _ctx(tmp_path)
    await _usage_collector(tmp_store, glob_, ctx=ctx, now=now).collect()
    assert ctx.usage_by_session[PARENT]["subagents_active"] == 2


@pytest.mark.asyncio
async def test_subagent_cost_counts_in_totals_and_session_cost(tmp_path, tmp_store):
    now = datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    glob_ = _make_tree(
        tmp_path,
        main_lines=[_assistant_line("m-main", "2026-10-01T11:00:00.000Z")],
        subagents={"aaa111": [
            _assistant_line("a1", "2026-10-01T11:30:00.000Z", agent="aaa111", sidechain=True),
        ]},
    )
    ctx = _ctx(tmp_path)
    result = await _usage_collector(tmp_store, glob_, ctx=ctx, now=now).collect()
    assert result["usage"]["totals"]["today"]["messages"] == 2
    assert ctx.usage_by_session[PARENT]["msg_count_today"] == 2


def test_store_migrates_agent_id_column(tmp_path):
    import sqlite3

    from critdash.store import Store

    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE usage_events (id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT NOT NULL UNIQUE,"
        " ts TEXT NOT NULL, session_id TEXT, project TEXT, project_path TEXT, model TEXT,"
        " input INTEGER NOT NULL DEFAULT 0, output INTEGER NOT NULL DEFAULT 0,"
        " cache_read INTEGER NOT NULL DEFAULT 0, cache_write_5m INTEGER NOT NULL DEFAULT 0,"
        " cache_write_1h INTEGER NOT NULL DEFAULT 0, speed TEXT, is_sidechain INTEGER NOT NULL DEFAULT 0,"
        " web_searches INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0.0)"
    )
    conn.execute("INSERT INTO usage_events (message_id, ts) VALUES ('old', '2026-09-01T00:00:00Z')")
    conn.commit()
    conn.close()
    s = Store(db)
    cols = {r["name"] for r in s._conn.execute("PRAGMA table_info(usage_events)")}
    assert "agent_id" in cols
    assert s.insert_usage_events([_row_now("new", 1.0)]) == 1
    s.close()


# -- "today" starts at local midnight in the layout timezone --------------------

EVENING_NY = datetime(2026, 10, 2, 0, 47, 0, tzinfo=UTC)  # 20:47 EDT on Oct 1


def test_today_window_is_local_midnight_when_utc_is_already_tomorrow(tmp_path, tmp_store):
    c = _usage_collector(tmp_store, "x", ctx=_ctx(tmp_path, "America/New_York"), now=EVENING_NY)
    assert c._windows()["today"] == "2026-10-01T04:00:00Z"


@pytest.mark.parametrize("now,expected", [
    # US spring-forward 2026-03-08: midnight is still EST (UTC-5), the day is 23h long
    (datetime(2026, 3, 8, 18, 0, tzinfo=UTC), "2026-03-08T05:00:00Z"),
    # the day after: EDT (UTC-4)
    (datetime(2026, 3, 9, 18, 0, tzinfo=UTC), "2026-03-09T04:00:00Z"),
    # US fall-back 2026-11-01: midnight is still EDT (UTC-4), the day is 25h long
    (datetime(2026, 11, 1, 18, 0, tzinfo=UTC), "2026-11-01T04:00:00Z"),
    # 03:00 UTC on Nov 2 is still Nov 1 local (EST): same local day
    (datetime(2026, 11, 2, 3, 0, tzinfo=UTC), "2026-11-01T04:00:00Z"),
])
def test_today_window_dst_transition_days(tmp_path, tmp_store, now, expected):
    c = _usage_collector(tmp_store, "x", ctx=_ctx(tmp_path, "America/New_York"), now=now)
    assert c._windows()["today"] == expected


@pytest.mark.parametrize("tz", ["Not/AZone", "", None, 5])
def test_today_window_invalid_or_missing_timezone_falls_back_to_utc(tmp_path, tmp_store, tz):
    c = _usage_collector(tmp_store, "x", ctx=_ctx(tmp_path, tz), now=EVENING_NY)
    assert c._windows()["today"] == "2026-10-02T00:00:00Z"


def test_today_window_without_ctx_is_utc(tmp_store):
    c = _usage_collector(tmp_store, "x", now=EVENING_NY)
    assert c._windows()["today"] == "2026-10-02T00:00:00Z"


def test_unreadable_layout_falls_back_to_utc(tmp_path, tmp_store):
    ctx = SimpleNamespace(config=SimpleNamespace(layout_path=tmp_path / "missing.json"), pricing={})
    c = _usage_collector(tmp_store, "x", ctx=ctx, now=EVENING_NY)
    assert c._windows()["today"] == "2026-10-02T00:00:00Z"


@pytest.mark.asyncio
async def test_evening_usage_counts_today_in_local_zone_everywhere(tmp_path, tmp_store):
    # 22:00Z Oct 1 = 18:00 EDT Oct 1; "now" is 00:47Z Oct 2 = 20:47 EDT Oct 1
    glob_ = _make_tree(tmp_path, main_lines=[
        _assistant_line("m-early", "2026-10-01T03:00:00.000Z"),  # 23:00 EDT Sep 30: not today
        _assistant_line("m-eve", "2026-10-01T22:00:00.000Z"),
    ])
    ctx = _ctx(tmp_path, "America/New_York")
    result = await _usage_collector(tmp_store, glob_, ctx=ctx, now=EVENING_NY).collect()
    usage = result["usage"]
    assert usage["totals"]["today"]["messages"] == 1
    assert usage["cache_hit_ratio_today"] == 0.0
    assert ctx.usage_by_session[PARENT]["msg_count_today"] == 1
    assert ctx.usage_by_session[PARENT]["tokens_today"]["input"] == 100
    # UTC config: nothing before Oct 2 00:00Z counts
    ctx_utc = _ctx(tmp_path, "UTC")
    result = await _usage_collector(tmp_store, glob_, ctx=ctx_utc, now=EVENING_NY).collect()
    assert result["usage"]["totals"]["today"]["messages"] == 0
    assert ctx_utc.usage_by_session[PARENT]["msg_count_today"] == 0


def test_last_activity_and_model_ignore_subagent_rows(tmp_store):
    main = _row_now("m-main", 1.0)
    main.update(session_id="s1", model="claude-opus-5", ts="2026-10-01T10:00:00.000Z")
    sub = _row_now("m-sub", 1.0)
    sub.update(session_id="s1", model="claude-sonnet-5", ts="2026-10-01T11:00:00.000Z",
               is_sidechain=1, agent_id="aaa111")
    tmp_store.insert_usage_events([main, sub])
    (row,) = tmp_store.usage_last_activity_by_session()
    assert row["model"] == "claude-opus-5"
    assert row["ts"] == "2026-10-01T10:00:00.000Z"


# -- q733.13 follow-ups --------------------------------------------------------


@pytest.mark.asyncio
async def test_collect_rollups_and_ctx_map_run_off_the_event_loop_thread(tmp_path, tmp_store):
    glob_ = _make_tree(tmp_path, main_lines=[_assistant_line("m1", "2026-10-01T10:00:00.000Z")])
    c = _usage_collector(tmp_store, glob_, ctx=_ctx(tmp_path))
    seen = {}
    for name in ("_compute_rollups", "_update_ctx_session_map"):
        real = getattr(c, name)

        def spy(real=real, name=name):
            seen.setdefault(name, threading.current_thread())
            return real()

        setattr(c, name, spy)
    await c.collect()
    assert set(seen) == {"_compute_rollups", "_update_ctx_session_map"}
    assert all(t is not threading.main_thread() for t in seen.values())


@pytest.mark.asyncio
async def test_collect_keeps_the_event_loop_responsive_while_rollups_run(tmp_path, tmp_store):
    import asyncio
    import time

    glob_ = _make_tree(tmp_path, main_lines=[_assistant_line("m1", "2026-10-01T10:00:00.000Z")])
    c = _usage_collector(tmp_store, glob_, ctx=_ctx(tmp_path))
    real = c._compute_rollups
    c._compute_rollups = lambda: (time.sleep(0.3), real())[1]  # a slow table scan
    lags = []

    async def probe():
        while True:
            t = time.perf_counter()
            await asyncio.sleep(0.01)
            lags.append(time.perf_counter() - t - 0.01)

    task = asyncio.create_task(probe())
    await c.collect()
    task.cancel()
    assert max(lags) < 0.1  # 0.3 s on the loop thread would show up as ~0.3


@pytest.mark.asyncio
async def test_ingest_rows_and_offsets_commit_together(tmp_path, tmp_store, monkeypatch):
    """Crash safety: rows and their offsets share one transaction. A failure
    on the offset write rolls the rows back too, so the offset can never sit
    past rows that were not stored, and the rerun loses nothing."""
    lines = [_assistant_line("m1", "2026-10-01T10:00:00.000Z"),
             _assistant_line("m2", "2026-10-01T10:01:00.000Z")]
    glob_ = _make_tree(tmp_path, main_lines=lines)
    path = str(tmp_path / PROJ_DIR / f"{PARENT}.jsonl")

    with monkeypatch.context() as m:
        m.setattr(type(tmp_store), "_OFFSET_UPSERT", "INSERT INTO no_such_table VALUES (?, ?, ?, ?)")
        with pytest.raises(sqlite3.OperationalError):
            await _usage_collector(tmp_store, glob_).collect()
    assert len(_rows(tmp_store)) == 0  # rolled back with the failed offset write
    assert tmp_store.get_offset(path) is None

    result = await _usage_collector(tmp_store, glob_).collect()
    assert result["_inserted"] == 2
    assert len(_rows(tmp_store)) == 2
    assert tmp_store.get_offset(path) is not None


@pytest.mark.asyncio
async def test_failed_insert_leaves_offset_unset_and_rerun_loses_nothing(tmp_path, tmp_store, monkeypatch):
    lines = [_assistant_line("m1", "2026-10-01T10:00:00.000Z"),
             _assistant_line("m2", "2026-10-01T10:01:00.000Z")]
    glob_ = _make_tree(tmp_path, main_lines=lines)
    path = str(tmp_path / PROJ_DIR / f"{PARENT}.jsonl")

    def boom(*a, **k):
        raise RuntimeError("stop")

    with monkeypatch.context() as m:
        m.setattr(tmp_store, "apply_ingest", boom)
        with pytest.raises(RuntimeError):
            await _usage_collector(tmp_store, glob_).collect()
    assert tmp_store.get_offset(path) is None
    assert (await _usage_collector(tmp_store, glob_).collect())["_inserted"] == 2
    assert len(_rows(tmp_store)) == 2


def _count_statements(store):
    seen: list[str] = []
    store._conn.set_trace_callback(lambda sql: seen.append(sql.split(None, 1)[0].upper()))
    return seen


@pytest.mark.asyncio
async def test_unchanged_files_cause_zero_writes_per_tick(tmp_path, tmp_store):
    glob_ = _make_tree(tmp_path, main_lines=[_assistant_line("m1", "2026-10-01T10:00:00.000Z")])
    c = _usage_collector(tmp_store, glob_)
    assert (await c.collect())["_inserted"] == 1
    seen = _count_statements(tmp_store)
    changes_before = tmp_store._conn.total_changes
    assert (await c.collect())["_inserted"] == 0
    writes = [k for k in seen if k in ("INSERT", "UPDATE", "DELETE", "COMMIT", "BEGIN")]
    assert writes == []
    assert tmp_store._conn.total_changes == changes_before


@pytest.mark.asyncio
async def test_one_transaction_per_tick_for_many_files(tmp_path, tmp_store):
    proj = tmp_path / PROJ_DIR
    proj.mkdir(parents=True)
    for i in range(6):
        (proj / f"sess-{i}.jsonl").write_text(
            _assistant_line(f"m{i}", "2026-10-01T10:00:00.000Z") + "\n"
        )
    seen = _count_statements(tmp_store)
    c = _usage_collector(tmp_store, str(tmp_path / "*" / "*.jsonl"))
    assert (await c.collect())["_inserted"] == 6
    assert seen.count("COMMIT") == 1


# Asia/Kolkata is UTC+05:30: local midnight 2026-10-02 is 2026-10-01T18:30:00Z,
# which is not an hour boundary.
_IST_NOW = datetime(2026, 10, 2, 10, 0, 0, tzinfo=UTC)


def _remote_bucket(hour, output=100, host="host-b"):
    return {"host": host, "hour": hour, "model": "claude-opus-5", "project": "p", "input": 0,
            "output": output, "cache_read": 0, "cache_write_5m": 0, "cache_write_1h": 0, "messages": 1}


@pytest.mark.asyncio
async def test_remote_hourly_today_window_is_exact_for_a_half_hour_zone(tmp_path, tmp_store):
    tmp_store.upsert_remote_usage_buckets([
        _remote_bucket("2026-10-01T17", 1),  # before local midnight
        _remote_bucket("2026-10-01T18", 10),  # starts 18:00Z, 30 min before local midnight: excluded
        _remote_bucket("2026-10-01T19", 100),  # first whole hour inside local today
        _remote_bucket("2026-10-02T05", 1000),
    ])
    ctx = _ctx(tmp_path, tz="Asia/Kolkata")
    c = _usage_collector(tmp_store, _make_tree(tmp_path), ctx=ctx, now=_IST_NOW)
    usage = (await c.collect())["usage"]
    assert usage["totals"]["today"]["output"] == 1100


def test_remote_usage_grouped_whole_hour_since_keeps_its_own_hour(tmp_store):
    tmp_store.upsert_remote_usage_buckets(
        [_remote_bucket("2026-10-01T18", 10), _remote_bucket("2026-10-01T17", 1)]
    )
    rows = tmp_store.remote_usage_grouped(("model",), since_iso="2026-10-01T18:00:00Z")
    assert rows[0]["output"] == 10


@pytest.mark.parametrize("since,kimi_days,expected", [
    ("2026-10-01T18:30:00Z", {"2026-10-01": 1, "2026-10-02": 10}, 10),  # +05:30: day 10-01 is mostly before
    ("2026-10-02T05:00:00Z", {"2026-10-01": 1, "2026-10-02": 10}, 10),  # -05:00: day 10-02 is mostly inside
    ("2026-10-02T00:00:00Z", {"2026-10-01": 1, "2026-10-02": 10}, 10),  # UTC: exact
    ("2026-10-01T11:00:00Z", {"2026-10-01": 1, "2026-10-02": 10}, 11),  # +13:00: 10-01 is 13h inside
    ("2026-10-01T12:00:00Z", {"2026-10-01": 1, "2026-10-02": 10}, 11),  # boundary: exactly half inside counts
    ("2026-10-01T12:00:01Z", {"2026-10-01": 1, "2026-10-02": 10}, 10),  # one second under half does not
])
def test_remote_kimi_day_bucket_counts_when_most_of_it_is_in_window(tmp_store, since, kimi_days, expected):
    tmp_store.upsert_remote_kimi_usage_buckets([
        {"host": "host-b", "day": d, "model": "kimi", "tokens": t, "turns": 1} for d, t in kimi_days.items()
    ])
    assert tmp_store.remote_kimi_usage_totals(since)["tokens"] == expected


@pytest.mark.asyncio
async def test_idle_tick_reuses_rollups_and_a_change_rebuilds_them(tmp_path, tmp_store):
    now = datetime(2026, 10, 1, 12, 0, 30, tzinfo=UTC)
    glob_ = _make_tree(tmp_path, main_lines=[_assistant_line("m1", "2026-10-01T10:00:00.000Z")])
    c = _usage_collector(tmp_store, glob_, now=now)
    first = (await c.collect())["usage"]
    assert first["totals"]["all"]["messages"] == 1

    seen: list[str] = []
    tmp_store._conn.set_trace_callback(seen.append)
    again = (await c.collect())["usage"]
    assert again == first
    assert [q for q in seen if "usage_events" in q and "SUM" in q] == []  # no table scan on an idle tick

    # a new message in the transcript changes the store: rollups rebuild
    path = tmp_path / PROJ_DIR / f"{PARENT}.jsonl"
    with path.open("a") as f:
        f.write(_assistant_line("m2", "2026-10-01T10:05:00.000Z") + "\n")
    seen.clear()
    third = (await c.collect())["usage"]
    assert third["totals"]["all"]["messages"] == 2
    assert [q for q in seen if "usage_events" in q and "SUM" in q]

    # the minute rolls over with no data change: time-relative windows rebuild
    seen.clear()
    c._now = lambda: now + timedelta(minutes=1)
    await c.collect()
    assert [q for q in seen if "usage_events" in q and "SUM" in q]


@pytest.mark.asyncio
async def test_ingest_reads_in_small_blocks_and_flushes_mid_file(tmp_path, tmp_store, monkeypatch):
    import critdash.collectors.usage as usage_mod

    monkeypatch.setattr(usage_mod, "_READ_BLOCK_BYTES", 64)  # each line spans several blocks
    monkeypatch.setattr(usage_mod, "_INGEST_BATCH_ROWS", 2)  # flush inside the file
    lines = [_assistant_line(f"m{i}", f"2026-10-01T10:0{i}:00.000Z") for i in range(5)]
    glob_ = _make_tree(tmp_path, main_lines=lines)
    path = tmp_path / PROJ_DIR / f"{PARENT}.jsonl"
    with path.open("a") as f:
        f.write(_assistant_line("m5", "2026-10-01T10:05:00.000Z")[:40])  # no newline yet: partial line

    calls = []
    real = tmp_store.apply_ingest
    monkeypatch.setattr(tmp_store, "apply_ingest", lambda r, o: (calls.append(len(r)), real(r, o))[1])
    assert (await _usage_collector(tmp_store, glob_).collect())["_inserted"] == 5
    assert len(calls) >= 3  # mid-file flushes, then the closing one
    complete = len("\n".join(lines).encode()) + 1
    assert tmp_store.get_offset(str(path))[1] == complete  # stops before the partial line

    with path.open("a") as f:
        f.write(_assistant_line("m5", "2026-10-01T10:05:00.000Z")[40:] + "\n")
    assert (await _usage_collector(tmp_store, glob_).collect())["_inserted"] == 1
    assert len(_rows(tmp_store)) == 6


@pytest.mark.asyncio
async def test_a_failure_after_a_mid_file_flush_resumes_without_loss_or_duplicates(
    tmp_path, tmp_store, monkeypatch
):
    import critdash.collectors.usage as usage_mod

    monkeypatch.setattr(usage_mod, "_READ_BLOCK_BYTES", 64)
    monkeypatch.setattr(usage_mod, "_INGEST_BATCH_ROWS", 2)
    lines = [_assistant_line(f"m{i}", f"2026-10-01T10:0{i}:00.000Z") for i in range(6)]
    glob_ = _make_tree(tmp_path, main_lines=lines)
    path = str(tmp_path / PROJ_DIR / f"{PARENT}.jsonl")

    real = tmp_store.apply_ingest
    n = {"calls": 0}

    def flaky(rows, offsets):
        n["calls"] += 1
        if n["calls"] == 2:
            raise RuntimeError("stop")
        return real(rows, offsets)

    with monkeypatch.context() as m:
        m.setattr(tmp_store, "apply_ingest", flaky)
        with pytest.raises(RuntimeError):
            await _usage_collector(tmp_store, glob_).collect()
    stored = len(_rows(tmp_store))
    assert 0 < stored < 6  # the first flush landed, with an offset that covers exactly those rows
    assert tmp_store.get_offset(path)[1] > 0
    await _usage_collector(tmp_store, glob_).collect()
    assert len(_rows(tmp_store)) == 6


def test_set_offset_with_unchanged_values_writes_nothing(tmp_store):
    tmp_store.set_offset("/p", 7, 100, 1.5)
    before = tmp_store._conn.total_changes
    seen: list[str] = []
    tmp_store._conn.set_trace_callback(seen.append)
    tmp_store.set_offset("/p", 7, 100, 1.5)
    assert tmp_store._conn.total_changes == before
    assert not [q for q in seen if q.split(None, 1)[0].upper() in ("BEGIN", "COMMIT", "INSERT")]
    tmp_store._conn.set_trace_callback(None)
    tmp_store.set_offset("/p", 7, 120, 1.5)  # a real change still lands
    assert tmp_store.get_offset("/p") == (7, 120, 1.5)


@pytest.mark.asyncio
async def test_one_bad_file_does_not_drop_the_other_files_rows(tmp_path, tmp_store, monkeypatch, caplog):
    import critdash.collectors.usage as usage_mod

    glob_ = _make_tree(tmp_path, main_lines=[_assistant_line("m1", "2026-10-01T10:00:00.000Z")])
    proj = tmp_path / PROJ_DIR
    good = _assistant_line("m2", "2026-10-01T10:01:00.000Z")
    (proj / "aaa-array.jsonl").write_text(f"[]\n[1, 2]\n{good}\n")
    unreadable = proj / "zzz-unreadable.jsonl"
    unreadable.write_text(_assistant_line("m3", "2026-10-01T10:02:00.000Z") + "\n")

    real_open = open

    def flaky_open(path, *a, **k):
        if str(path) == str(unreadable):
            raise PermissionError("denied")
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", flaky_open)
    c = _usage_collector(tmp_store, glob_)
    with caplog.at_level("WARNING", logger=usage_mod.logger.name):
        assert (await c.collect())["_inserted"] == 2  # m1 and m2: non-object lines skipped
        await c.collect()
        await c.collect()
    assert sorted(r["message_id"] for r in _rows(tmp_store)) == ["m1", "m2"]
    assert [r.getMessage() for r in caplog.records if "zzz-unreadable" in r.getMessage()].__len__() == 1


@pytest.mark.asyncio
async def test_a_malformed_line_skips_only_itself(tmp_path, tmp_store):
    bad = json.dumps({"type": "assistant", "timestamp": "2026-10-01T10:01:00Z", "message": "x"})
    lines = [
        _assistant_line("m1", "2026-10-01T10:00:00.000Z"), bad,
        _assistant_line("m2", "2026-10-01T10:02:00.000Z"),
    ]
    glob_ = _make_tree(tmp_path, main_lines=lines)
    path = tmp_path / PROJ_DIR / f"{PARENT}.jsonl"
    assert (await _usage_collector(tmp_store, glob_).collect())["_inserted"] == 2
    assert sorted(r["message_id"] for r in _rows(tmp_store)) == ["m1", "m2"]
    assert tmp_store.get_offset(str(path))[1] == path.stat().st_size  # offset moved past the bad line


@pytest.mark.asyncio
async def test_a_read_failure_after_parsed_rows_drops_only_that_files_unflushed_rows(
    tmp_path, tmp_store, monkeypatch
):
    import critdash.collectors.usage as usage_mod

    monkeypatch.setattr(usage_mod, "_READ_BLOCK_BYTES", 64)
    lines = [_assistant_line(f"m{i}", f"2026-10-01T10:0{i}:00.000Z") for i in range(3)]
    glob_ = _make_tree(tmp_path, main_lines=lines)
    proj = tmp_path / PROJ_DIR
    bad = proj / "zzz.jsonl"
    zlines = [_assistant_line(f"z{i}", f"2026-10-01T11:0{i}:00.000Z") for i in range(3)]
    bad.write_text("\n".join(zlines) + "\n")

    real_open = open

    def flaky_open(path, mode="r", *a, **k):
        fh = real_open(path, mode, *a, **k)
        if str(path) == str(bad):
            real_read = fh.read
            calls = []

            def read(n=-1):
                calls.append(1)
                if len(calls) > 8:  # fails after several blocks were parsed into rows
                    raise OSError("io error")
                return real_read(n)

            fh.read = read
        return fh

    monkeypatch.setattr("builtins.open", flaky_open)
    await _usage_collector(tmp_store, glob_).collect()
    ids = sorted(r["message_id"] for r in _rows(tmp_store))
    assert ids == ["m0", "m1", "m2"]  # the failing file left no partial rows
    assert tmp_store.get_offset(str(bad)) is None


def test_concurrent_processes_can_open_one_new_database(tmp_path):
    """SQLite does not call the busy handler for the first switch to WAL, so
    processes opening one fresh file at the same moment used to fail with
    "database is locked" (13 of 40 opens). Store retries the switch."""
    import subprocess
    import sys
    import time
    from pathlib import Path

    server_dir = Path(__file__).resolve().parents[1]
    code = (
        "import sys, time\n"
        "from critdash.store import Store\n"
        "while time.time() < float(sys.argv[2]): pass\n"
        "Store(sys.argv[1])\n"
    )
    failures = []
    for round_ in range(5):
        db = tmp_path / f"r{round_}" / "x.db"
        go = time.time() + 1.5  # every process opens at the same instant
        procs = [
            subprocess.Popen([sys.executable, "-c", code, str(db), str(go)], cwd=server_dir,
                             stderr=subprocess.PIPE, text=True)
            for _ in range(8)
        ]
        for p in procs:
            _, err = p.communicate(timeout=60)
            if p.returncode != 0:
                failures.append(err.strip().splitlines()[-1])
    assert failures == []



@pytest.mark.asyncio
async def test_rollups_rebuild_at_most_once_per_interval_even_when_rows_keep_landing(tmp_path, tmp_store):
    now = datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    glob_ = _make_tree(tmp_path, main_lines=[_assistant_line("m1", "2026-10-01T10:00:00.000Z")])
    path = tmp_path / PROJ_DIR / f"{PARENT}.jsonl"
    c = _usage_collector(tmp_store, glob_, now=now)
    c.rollup_interval_s = 60.0
    mono = {"t": 1000.0}
    c._monotonic = lambda: mono["t"]
    assert (await c.collect())["usage"]["totals"]["all"]["messages"] == 1

    seen: list[str] = []
    tmp_store._conn.set_trace_callback(seen.append)

    def scans():
        return [q for q in seen if "usage_events" in q and "SUM" in q]

    for i in range(2, 5):  # a new row every 10 s tick, inside the interval
        with path.open("a") as f:
            f.write(_assistant_line(f"m{i}", f"2026-10-01T10:0{i}:00.000Z") + "\n")
        mono["t"] += 10
        out = await c.collect()
        assert out["_inserted"] == 1  # ingest still runs every tick
        assert out["usage"]["totals"]["all"]["messages"] == 1  # last rollup is published
    assert scans() == []

    mono["t"] += 31  # 61 s since the rebuild: rebuild with every row
    assert (await c.collect())["usage"]["totals"]["all"]["messages"] == 4
    assert scans()

    # a wall-clock step backwards must not freeze the rollups: only the
    # monotonic clock times the throttle
    with path.open("a") as f:
        f.write(_assistant_line("m5", "2026-10-01T10:09:00.000Z") + "\n")
    c._now = lambda: now - timedelta(hours=3)
    mono["t"] += 61
    assert (await c.collect())["usage"]["totals"]["all"]["messages"] == 5

    # a local-day rollover rebuilds at once, even inside the interval
    c._now = lambda: datetime(2026, 10, 1, 23, 59, 30, tzinfo=UTC)
    mono["t"] += 61
    await c.collect()
    with path.open("a") as f:
        f.write(_assistant_line("m9", "2026-10-02T00:00:05.000Z") + "\n")
    c._now = lambda: datetime(2026, 10, 2, 0, 0, 10, tzinfo=UTC)
    mono["t"] += 10
    seen.clear()
    await c.collect()
    assert scans()


@pytest.mark.asyncio
async def test_session_map_rebuilds_every_tick_while_rollups_are_throttled(tmp_path, tmp_store):
    now = datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    glob_ = _make_tree(tmp_path, main_lines=[_assistant_line("m1", "2026-10-01T10:00:00.000Z")])
    path = tmp_path / PROJ_DIR / f"{PARENT}.jsonl"
    ctx = _ctx(tmp_path)
    c = _usage_collector(tmp_store, glob_, ctx=ctx, now=now)
    c.rollup_interval_s = 60.0
    c._monotonic = lambda: 1000.0
    await c.collect()
    assert ctx.usage_by_session[PARENT]["msg_count_today"] == 1

    with path.open("a") as f:
        f.write(_assistant_line("m2", "2026-10-01T11:00:00.000Z") + "\n")
    out = await c.collect()  # same instant: the heavy rollups are throttled
    assert out["usage"]["totals"]["all"]["messages"] == 1
    card = ctx.usage_by_session[PARENT]
    assert card["msg_count_today"] == 2
    assert card["last_activity"] == "2026-10-01T11:00:00.000Z"


@pytest.mark.asyncio
async def test_a_session_idle_for_days_keeps_last_activity_and_model(tmp_path, tmp_store):
    now = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)
    glob_ = _make_tree(tmp_path, main_lines=[
        _assistant_line("old", "2026-10-07T10:00:00.000Z", session="old-session"),  # 3 days idle
        _assistant_line("new", "2026-10-10T11:00:00.000Z"),
    ])
    ctx = _ctx(tmp_path)
    c = _usage_collector(tmp_store, glob_, ctx=ctx, now=now)
    seen: list[str] = []
    tmp_store._conn.set_trace_callback(seen.append)
    await c.collect()
    old = ctx.usage_by_session["old-session"]
    assert old["last_activity"] == "2026-10-07T10:00:00.000Z"
    assert old["last_model"] == "claude-opus-5"
    assert old["tokens_today"]["total"] == 0 and old["msg_count_today"] == 0
    assert old["cost_today_usd"] == 0.0 and old["subagents_active"] == 0
    assert ctx.usage_by_session[PARENT]["msg_count_today"] == 1  # the bounded result still wins

    # the unbounded last-activity scan runs only in the throttled rebuild
    seen.clear()
    await c.collect()
    await c.collect()
    unbounded = [q for q in seen if "ROW_NUMBER" in q and "ts >=" not in q]
    assert unbounded == []



@pytest.mark.asyncio
async def test_rows_before_resets_after_a_mid_file_flush(tmp_path, tmp_store, monkeypatch):
    """A failure after a mid-file flush must drop ALL of that file's unflushed
    rows, not just the ones past an index measured before the flush."""
    import glob as glob_mod

    import critdash.collectors.usage as usage_mod

    monkeypatch.setattr(usage_mod, "_READ_BLOCK_BYTES", 64)
    monkeypatch.setattr(usage_mod, "_INGEST_BATCH_ROWS", 2)
    real_glob = glob_mod.glob
    monkeypatch.setattr(usage_mod.glob, "glob", lambda pat: sorted(real_glob(pat)))  # file A, then B

    proj = tmp_path / PROJ_DIR
    glob_ = _make_tree(tmp_path)
    (proj / "a.jsonl").write_text(_assistant_line("a0", "2026-10-01T10:00:00.000Z") + "\n")
    b_lines = [_assistant_line(f"b{i}", f"2026-10-01T11:0{i}:00.000Z") + "\n" for i in range(2)]
    bad = proj / "b.jsonl"
    bad.write_text("".join(b_lines) + "partial-line-without-newline")
    through_b1 = len("".join(b_lines).encode())

    real_open = open

    def flaky_open(path, mode="r", *a, **k):
        fh = real_open(path, mode, *a, **k)
        if str(path) == str(bad):
            real_read = fh.read
            got = [0]

            def read(n=-1):
                if got[0] >= through_b1:  # b1 is parsed; the next read fails
                    raise OSError("io error")
                data = real_read(n)
                got[0] += len(data)
                return data

            fh.read = read
        return fh

    monkeypatch.setattr("builtins.open", flaky_open)
    await _usage_collector(tmp_store, glob_).collect()
    stored_b = sorted(r["message_id"] for r in _rows(tmp_store) if r["message_id"].startswith("b"))
    offset_b = tmp_store.get_offset(str(bad))
    # b0 was flushed with an offset that covers it; b1 was not, so it must be gone
    assert stored_b == ["b0"]
    assert offset_b is not None and offset_b[1] == len(b_lines[0].encode())


def test_session_queries_use_the_ts_index_not_a_full_scan(tmp_store):
    """Without INDEXED BY the planner walks the whole table through the
    session index for these GROUP BY queries, even for a one-day range."""
    tmp_store.insert_usage_events([_opus_row("a", 1.0)])
    seen: list[str] = []
    tmp_store._conn.set_trace_callback(seen.append)
    since = "2026-09-17T00:00:00Z"
    tmp_store.usage_by_session(since)
    tmp_store.usage_category_by_session(since)
    tmp_store.usage_last_activity_by_session(since)
    tmp_store.usage_sidechain_recent_counts(since)
    tmp_store._conn.set_trace_callback(None)
    queries = [q for q in seen if q.lstrip().upper().startswith("SELECT") and "usage_events" in q]
    assert len(queries) == 4
    for q in queries:
        plan = " ".join(r[3] for r in tmp_store._conn.execute("EXPLAIN QUERY PLAN " + q))
        assert "idx_usage_events_ts" in plan, plan


@pytest.mark.asyncio
async def test_a_wall_clock_step_back_cannot_freeze_the_rollups(tmp_path, tmp_store, monkeypatch):
    import critdash.collectors.usage as usage_mod

    mono = {"t": 5000.0}
    # the module's own clock, so the real _monotonic() is what is under test
    monkeypatch.setattr(usage_mod, "time", SimpleNamespace(monotonic=lambda: mono["t"]))
    now = datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    glob_ = _make_tree(tmp_path, main_lines=[_assistant_line("m1", "2026-10-01T10:00:00.000Z")])
    path = tmp_path / PROJ_DIR / f"{PARENT}.jsonl"
    c = _usage_collector(tmp_store, glob_, now=now)
    c.rollup_interval_s = 60.0
    await c.collect()

    c._now = lambda: now - timedelta(hours=1)  # the wall clock steps back; monotonic keeps going
    with path.open("a") as f:
        f.write(_assistant_line("m2", "2026-10-01T10:05:00.000Z") + "\n")
    mono["t"] += 30
    assert (await c.collect())["usage"]["totals"]["all"]["messages"] == 1  # inside the interval
    mono["t"] += 31
    assert (await c.collect())["usage"]["totals"]["all"]["messages"] == 2  # interval over: rebuilt


# -- r2: skip-rebuild key, incremental last-activity map, golden fixture -----
#
# The rollups stay byte-identical to base: every published cost still comes
# from a SQL SUM inside the unchanged _compute_rollups. What changed is when
# the rebuild runs (a skip key that offset-only ingests and deduped inserts
# do not trip) and how the all-time last-activity map is maintained (merged
# from rows above an id watermark -- max semantics, exact by construction).


def _rebuild_aggregate_calls(store, monkeypatch):
    """Count calls to the aggregate queries a rebuild issues (not the
    per-tick ctx session map queries)."""
    calls = {"n": 0}
    for name in (
        "usage_totals", "usage_by_model", "usage_by_project",
        "remote_usage_grouped", "kimi_usage_totals", "remote_kimi_usage_totals",
        "provider_usage_grouped", "usage_timeline_hourly",
    ):
        real = getattr(store, name)

        def counted(*args, real=real, **kwargs):
            calls["n"] += 1
            return real(*args, **kwargs)

        monkeypatch.setattr(store, name, counted)
    return calls


def test_golden_rollups_match_checked_in_fixture(tmp_path):
    """Anchors _compute_rollups to base: the fixture was generated from base
    583223c on this exact state (invented data with NULL session/project
    keys, sidechain and alien-host rows, costs engineered onto 6-decimal
    rounding ties, remote/kimi/provider rows across every window boundary).
    Any drift in the compute path -- summation order, rounding, group
    ordering, window math -- flips a byte here."""
    import usage_golden_state as golden

    store = golden.build_store(tmp_path)
    collector = UsageCollector(store=store, pricing=golden.PRICING, host="localhost")
    collector._now = lambda: golden.NOW
    got = json.dumps(collector._compute_rollups(), sort_keys=True)
    fixture = Path(__file__).parent / "fixtures" / "usage_rollups_golden.json"
    want = json.dumps(json.loads(fixture.read_text()), sort_keys=True)
    assert got == want


@pytest.mark.asyncio
async def test_skip_key_unchanged_tick_makes_no_rebuild_calls(tmp_path, tmp_store, monkeypatch):
    now = datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    glob_ = _make_tree(tmp_path, main_lines=[_assistant_line("m1", "2026-10-01T10:00:00.000Z")])
    c = _usage_collector(tmp_store, glob_, now=now)
    c.rollup_interval_s = 60.0
    assert (await c.collect())["usage"]["totals"]["all"]["messages"] == 1

    calls = _rebuild_aggregate_calls(tmp_store, monkeypatch)
    again = (await c.collect())["usage"]  # nothing changed, same minute
    assert calls["n"] == 0
    assert again["totals"]["all"]["messages"] == 1


@pytest.mark.asyncio
async def test_offset_only_ingest_causes_no_rebuild(tmp_path, tmp_store, monkeypatch):
    """An ingest that only moves file offsets (a user/tool line, an mtime
    touch) commits no usage rows: the watermark and every table revision
    stay put, so the skip key is unchanged and no rebuild is owed -- not
    even after the throttle interval has expired. (Review finding 2.)"""
    now = datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    glob_ = _make_tree(tmp_path, main_lines=[_assistant_line("m1", "2026-10-01T10:00:00.000Z")])
    c = _usage_collector(tmp_store, glob_, now=now)
    c.rollup_interval_s = 60.0
    mono = {"t": 1000.0}
    c._monotonic = lambda: mono["t"]
    assert (await c.collect())["usage"]["totals"]["all"]["messages"] == 1

    # what _ingest does for a file whose new bytes produced no usage rows:
    # rows empty, one offset moved, in one transaction
    tmp_store.apply_ingest([], [(str(tmp_path / "proj" / "f.jsonl"), 7, 120, 1700000000.0)])
    calls = _rebuild_aggregate_calls(tmp_store, monkeypatch)
    mono["t"] += 61  # throttle interval expired; key is what must gate this
    out = await c.collect()
    assert calls["n"] == 0
    assert c.rebuild_count == 1
    assert out["usage"]["totals"]["all"]["messages"] == 1


@pytest.mark.asyncio
async def test_new_row_rebuilds_and_matches_fresh(tmp_path, tmp_store, monkeypatch):
    now = datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    glob_ = _make_tree(tmp_path, main_lines=[_assistant_line("m1", "2026-10-01T10:00:00.000Z")])
    path = tmp_path / PROJ_DIR / f"{PARENT}.jsonl"
    c = _usage_collector(tmp_store, glob_, now=now)
    c.rollup_interval_s = 60.0
    mono = {"t": 1000.0}
    c._monotonic = lambda: mono["t"]
    await c.collect()

    calls = _rebuild_aggregate_calls(tmp_store, monkeypatch)
    with path.open("a") as f:
        f.write(_assistant_line("m2", "2026-10-01T10:05:00.000Z") + "\n")
    mono_then = c._rollup_at
    mono["t"] += 61  # the watermark moved: a rebuild is owed once the interval allows
    out = await c.collect()
    assert calls["n"] > 0
    assert c.rebuild_count == 2
    assert c._rollup_at > mono_then
    ref = UsageCollector(store=tmp_store, pricing=_simple_pricing())
    ref._now = lambda: now
    assert out["usage"] == ref._compute_rollups()


@pytest.mark.asyncio
async def test_recost_rebuilds_the_publish(tmp_store, monkeypatch):
    """recost_all is the only in-place UPDATE of usage_events; its revision
    bump must move the skip key even though the id watermark does not."""
    tmp_store.insert_usage_events([_opus_row("r1", 1.0)])
    c = UsageCollector(store=tmp_store, pricing=_simple_pricing())
    c.rollup_interval_s = 60.0
    c._now = lambda: datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    first = c._rollup_and_update_ctx()
    assert first["totals"]["all"]["cost_usd"] != 0.5

    n = tmp_store.recost_all(lambda *a: 0.5)
    assert n == 1
    mono = {"t": c._rollup_at + 61}  # interval expired: the revision bump must rebuild
    c._monotonic = lambda: mono["t"]
    calls = _rebuild_aggregate_calls(tmp_store, monkeypatch)
    out = c._rollup_and_update_ctx()
    assert calls["n"] > 0
    assert out["totals"]["all"]["cost_usd"] == 0.5
    ref = UsageCollector(store=tmp_store, pricing=_simple_pricing())
    ref._now = lambda: datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    assert out == ref._compute_rollups()


@pytest.mark.asyncio
async def test_remote_upsert_rebuilds_the_publish(tmp_store, monkeypatch):
    now = datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    c = UsageCollector(store=tmp_store, pricing=_simple_pricing())
    c.rollup_interval_s = 60.0
    c._now = lambda: now
    c._rollup_and_update_ctx()

    tmp_store.upsert_remote_usage_buckets([dict(
        host="host-b", hour="2026-10-01T10", model="claude-opus-5", project="p",
        input=0, output=100, cache_read=0, cache_write_5m=0, cache_write_1h=0, messages=1,
    )])
    mono = {"t": c._rollup_at + 61}  # interval expired: the remote revision must rebuild
    c._monotonic = lambda: mono["t"]
    calls = _rebuild_aggregate_calls(tmp_store, monkeypatch)
    out = c._rollup_and_update_ctx()
    assert calls["n"] > 0
    assert out["totals"]["all"]["output"] == 100
    ref = UsageCollector(store=tmp_store, pricing=_simple_pricing())
    ref._now = lambda: now
    assert out == ref._compute_rollups()


@pytest.mark.asyncio
async def test_day_rollover_and_minute_flip_rebuild(tmp_path, tmp_store, monkeypatch):
    now = datetime(2026, 10, 1, 23, 59, 30, tzinfo=UTC)
    glob_ = _make_tree(tmp_path, main_lines=[_assistant_line("m1", "2026-10-01T23:00:00.000Z")])
    c = _usage_collector(tmp_store, glob_, now=now)
    c.rollup_interval_s = 60.0
    mono = {"t": 1000.0}
    c._monotonic = lambda: mono["t"]
    await c.collect()

    calls = _rebuild_aggregate_calls(tmp_store, monkeypatch)
    # a local-day rollover rebuilds at once, even inside the interval
    c._now = lambda: datetime(2026, 10, 2, 0, 0, 10, tzinfo=UTC)
    out = await c.collect()
    assert calls["n"] > 0
    assert out["usage"]["totals"]["today"]["messages"] == 0

    # a minute flip with the interval expired rebuilds too
    calls["n"] = 0
    c._now = lambda: datetime(2026, 10, 2, 0, 1, 15, tzinfo=UTC)
    mono["t"] += 61
    await c.collect()
    assert calls["n"] > 0


@pytest.mark.asyncio
async def test_pricing_reload_rebuilds_the_publish(tmp_path, tmp_store, monkeypatch):
    """A hot pricing reload changes remote/provider costing and budget
    figures; the pricing fingerprint in the skip key must catch it."""
    now = datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    glob_ = _make_tree(tmp_path, main_lines=[_assistant_line("m1", "2026-10-01T10:00:00.000Z")])
    c = _usage_collector(tmp_store, glob_, now=now)
    c.rollup_interval_s = 0.0  # no throttle: the key alone must gate
    await c.collect()

    calls = _rebuild_aggregate_calls(tmp_store, monkeypatch)
    c._pricing = {**_simple_pricing(), "monthly_budget_usd": 123.0}
    out = await c.collect()
    assert calls["n"] > 0
    assert out["usage"]["budget"]["monthly_usd"] == 123.0


@pytest.mark.asyncio
async def test_incremental_last_activity_map_matches_full_scan(tmp_path, tmp_store):
    """The all-time last-activity map is the one incrementally maintained
    aggregate: cold start does the single unbounded scan, later rebuilds
    merge rows above the id watermark. Max semantics make it exact for any
    arrival order -- including backfills, exact-ts ties (the first-folded row
    wins, matching the ROW_NUMBER scan) and sidechain rows (never mapped)."""
    now = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)
    proj = tmp_path / PROJ_DIR
    glob_ = _make_tree(tmp_path, main_lines=[
        _assistant_line("t1", "2026-10-01T10:00:00.000Z", session="s-tie"),
        _assistant_line("tm", "2026-10-05T10:00:00.000Z", session="s-mid"),
    ])
    c = _usage_collector(tmp_store, glob_, now=now)
    await c.collect()

    def full_scan():
        return {
            r["session_id"]: (r["ts"], r["model"])
            for r in tmp_store.usage_last_activity_by_session()
        }

    assert c._last_activity_all == full_scan()
    # the unbounded ROW_NUMBER scan must never run again after cold start
    unbounded = []

    def trace(q):
        if "ROW_NUMBER" in q and "ts >=" not in q:
            unbounded.append(q)

    tmp_store._conn.set_trace_callback(trace)
    try:
        inserts = [
            _assistant_line("t3", "2026-10-02T09:00:00.000Z", session="s-backfill"),
            _assistant_line("t4", "2026-10-10T11:00:00.000Z", session="s-tie"),
            json.dumps({**json.loads(_assistant_line("t5", "2026-10-10T11:00:00.000Z", session="s-tie")),
                        "message": {"id": "t5", "model": "claude-haiku-5", "usage": {
                            "input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0,
                            "cache_creation_input_tokens": 0}}}),
            _assistant_line("t6", "2026-10-10T11:30:00.000Z", session="s-new", sidechain=True),
            _assistant_line("t7", "2026-10-10T11:45:00.000Z", session="s-another"),
            # NULL is not a session id on either side (finding 4). A '' id
            # cannot ride the ingest path: extract_usage_row's `or` collapses
            # it to NULL, so insert it directly, after cold start.
            _assistant_line("t9", "2026-10-10T11:55:00.000Z", session=None),
        ]
        with (proj / f"{PARENT}.jsonl").open("a") as f:
            for line in inserts:
                f.write(line + "\n")
        tmp_store.insert_usage_events([dict(
            message_id="t8", ts="2026-10-10T11:50:00.000Z", session_id="",
            project="p", project_path="/p", model="claude-haiku-5",
            input=1, output=1, cache_read=0, cache_write_5m=0, cache_write_1h=0,
            speed=None, is_sidechain=0, web_searches=0, cost_usd=0.001,
        )])
        await c.collect()
        await c.collect()  # idle tick: still no unbounded scan
    finally:
        tmp_store._conn.set_trace_callback(None)
    assert unbounded == []
    assert "" in c._last_activity_all  # the merge kept the empty id
    assert c._last_activity_all == full_scan()


def test_rebuild_plans_use_the_ts_index_not_a_full_scan(tmp_store):
    """The two plan fixes: with a `since` bound the planner walked the whole
    table through the project/host index for these. EXPLAIN must show the ts
    index for every since-bounded aggregate."""
    tmp_store.insert_usage_events([_opus_row("a", 1.0)])
    seen: list[str] = []
    tmp_store._conn.set_trace_callback(seen.append)
    since = "2026-09-17T00:00:00Z"
    tmp_store.usage_by_project(since)
    tmp_store.usage_totals(since)
    tmp_store.usage_totals(since, host="some-host")
    tmp_store._conn.set_trace_callback(None)
    queries = [q for q in seen if q.lstrip().upper().startswith("SELECT") and "usage_events" in q]
    assert len(queries) == 3
    for q in queries:
        plan = " ".join(r[3] for r in tmp_store._conn.execute("EXPLAIN QUERY PLAN " + q))
        assert "idx_usage_events_ts" in plan, plan


# -- r3: finer time key, satellite revisions, watermark guards ---------------


def _burn_scenario(tmp_path, interval_s: float, mono_delta: float, wall_delta_s: int) -> float:
    """The r3 probe scenarios as a unit: one row at 11:00:30 (inside the 1h
    burn window at 12:00:05), an offset-only write, then a tick whose clock
    advanced by wall_delta_s. Returns the published burn.usd_per_hour_1h."""
    store = Store(tmp_path / f"s{interval_s}-{mono_delta}.db")
    store.insert_usage_events([dict(
        message_id="a", ts="2026-10-10T11:00:30.000Z", session_id="s", project="p",
        project_path="/p", model="m", input=1000, output=1000, cache_read=0,
        cache_write_5m=0, cache_write_1h=0, speed=None, is_sidechain=0,
        web_searches=0, cost_usd=0.5,
    )])
    pricing = {"models": {"default": _rate(3.0, 15.0, 3.75, 6.0, 0.3)}, "fast_mode": {}}
    c = UsageCollector(store=store, pricing=pricing, rollup_interval_s=interval_s)
    mono = {"t": 100.0}
    c._monotonic = lambda: mono["t"]
    start = datetime(2026, 10, 10, 12, 0, 5, tzinfo=UTC)
    c._now = lambda: start
    assert c._rollup_and_update_ctx()["burn"]["usd_per_hour_1h"] == 0.5  # cold
    store.apply_ingest([], [("/x.jsonl", 1, 10, 1.0)])  # offset-only write
    mono["t"] += mono_delta
    c._now = lambda: start + timedelta(seconds=wall_delta_s)
    return c._rollup_and_update_ctx()["burn"]["usd_per_hour_1h"]


def test_skip_key_time_bucket_matches_base_at_any_interval(tmp_path):
    """Finding 1, probes interval0/clockstep: the key's time bucket is the
    throttle interval, so a wall slide the throttle would have allowed a
    rebuild for is never skipped; and a wall clock behind its monotonic
    prediction rebuilds once the interval expires. Values match base at
    interval 0, 10 and 60."""
    # slide: +35 s wall. Interval 0/10 rebuild (row left the 1h window);
    # interval 60 is still inside the throttle and must stay cached.
    assert _burn_scenario(tmp_path, 0.0, 35, 35) == 0.0
    assert _burn_scenario(tmp_path, 10.0, 35, 35) == 0.0
    assert _burn_scenario(tmp_path, 60.0, 35, 35) == 0.5
    # clockstep: monotonic +70 with the wall only +45 (behind its predicted
    # position by 25 s). All intervals rebuild; base does too (its
    # change_count moved and the interval expired).
    assert _burn_scenario(tmp_path, 0.0, 70, 45) == 0.0
    assert _burn_scenario(tmp_path, 10.0, 70, 45) == 0.0
    assert _burn_scenario(tmp_path, 60.0, 70, 45) == 0.0
    # and a wall step back INSIDE the throttle stays cached (base's
    # monotonic gate -- the force only applies once the interval expires)
    assert _burn_scenario(tmp_path, 60.0, 30, -3600) == 0.5


@pytest.mark.asyncio
async def test_kimi_turn_insert_rebuilds_the_publish(tmp_store, monkeypatch):
    """kimi_turn_events revisions gate the rebuild; without this bump a Kimi
    ingest would never reach the panels (review finding 3)."""
    ts = "2026-10-01T10:00:00Z"
    tmp_store.insert_kimi_turn_events([
        {"host": "localhost", "session_id": "k1", "ts": ts, "ts_ms": 1,
         "model": "kimi-for-coding", "tokens": 208, "project": "p"},
    ])
    c = UsageCollector(store=tmp_store, pricing=_simple_pricing())
    c.rollup_interval_s = 60.0
    c._now = lambda: datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    c._rollup_and_update_ctx()

    tmp_store.insert_kimi_turn_events([
        {"host": "localhost", "session_id": "k2", "ts": ts, "ts_ms": 2,
         "model": "kimi-for-coding", "tokens": 999, "project": "p"},
    ])
    c._monotonic = lambda: c._rollup_at + 61
    calls = _rebuild_aggregate_calls(tmp_store, monkeypatch)
    out = c._rollup_and_update_ctx()
    assert calls["n"] > 0
    kimi = {r["window"]: r for r in out["by_provider"] if r["provider"] == "kimi"}
    assert kimi["all"]["tokens"] == 208 + 999


@pytest.mark.asyncio
async def test_provider_usage_insert_rebuilds_the_publish(tmp_store, monkeypatch):
    tmp_store.insert_provider_usage_events([
        dict(provider="codex", host="localhost", session_id="c1", event_key="e1",
             ts="2026-10-01T10:00:00Z", model="gpt-5-codex", project="p",
             input=100, output=50, cache_read=10, cache_write=5),
    ])
    c = UsageCollector(store=tmp_store, pricing=_simple_pricing())
    c.rollup_interval_s = 60.0
    c._now = lambda: datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    c._rollup_and_update_ctx()

    tmp_store.insert_provider_usage_events([
        dict(provider="codex", host="localhost", session_id="c2", event_key="e2",
             ts="2026-10-01T10:05:00Z", model="gpt-5-codex", project="p",
             input=300, output=150, cache_read=30, cache_write=15),
    ])
    c._monotonic = lambda: c._rollup_at + 61
    calls = _rebuild_aggregate_calls(tmp_store, monkeypatch)
    out = c._rollup_and_update_ctx()
    assert calls["n"] > 0
    codex = {r["window"]: r for r in out["by_provider"] if r["provider"] == "codex"}
    assert codex["all"]["tokens"] == (100 + 50 + 10 + 5) + (300 + 150 + 30 + 15)


@pytest.mark.asyncio
async def test_remote_provider_upsert_rebuilds_the_publish(tmp_store, monkeypatch):
    c = UsageCollector(store=tmp_store, pricing=_simple_pricing())
    c.rollup_interval_s = 60.0
    now = datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    c._now = lambda: now
    c._rollup_and_update_ctx()

    tmp_store.upsert_remote_provider_usage_buckets([
        dict(host="host-b", provider="codex", hour="2026-10-01T10", model="gpt-5-codex",
             input=400, output=600, cache_read=100, cache_write=50, messages=2),
    ])
    c._monotonic = lambda: c._rollup_at + 61
    calls = _rebuild_aggregate_calls(tmp_store, monkeypatch)
    out = c._rollup_and_update_ctx()
    assert calls["n"] > 0
    codex = {r["window"]: r for r in out["by_provider"] if r["provider"] == "codex"}
    assert codex["all"]["messages"] == 2


@pytest.mark.asyncio
async def test_activity_watermark_advances_and_rescans_on_drop(tmp_store, monkeypatch):
    """The incremental map merges rows above the id watermark: the fetch must
    receive the ADVANCED watermark on every rebuild, and a watermark that
    moves backwards (a replaced database) must re-run the full scan instead
    of merging against a foreign id space (review finding 3)."""
    base = dict(project="p", project_path="/p", model="m", input=1, output=1,
                cache_read=0, cache_write_5m=0, cache_write_1h=0, speed=None,
                is_sidechain=0, web_searches=0, cost_usd=0.001)

    def ins(mid, ts):
        tmp_store.insert_usage_events([dict(base, message_id=mid, ts=ts, session_id=mid)])

    ins("w1", "2026-10-01T10:00:00.000Z")
    c = UsageCollector(store=tmp_store, pricing=_simple_pricing())
    c.rollup_interval_s = 0.0
    now = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)
    c._now = lambda: now
    c._rollup_and_update_ctx()  # cold: full scan, watermark = current max id
    cold_max = tmp_store.usage_rollup_key_data()[0]

    seen: list[int] = []
    real = tmp_store.usage_activity_after
    monkeypatch.setattr(tmp_store, "usage_activity_after",
                        lambda w: (seen.append(w), real(w))[1])

    ins("w2", "2026-10-10T10:00:00.000Z")
    c._rollup_and_update_ctx()
    assert seen == [cold_max]

    mid_max = tmp_store.usage_rollup_key_data()[0]
    ins("w3", "2026-10-10T10:30:00.000Z")
    c._rollup_and_update_ctx()
    assert seen == [cold_max, mid_max] and mid_max > cold_max

    # a watermark that drops (database swapped under the collector) must
    # re-run the unbounded scan rather than merge a foreign id space
    real_key_data = tmp_store.usage_rollup_key_data
    monkeypatch.setattr(tmp_store, "usage_rollup_key_data",
                        lambda: (0, *real_key_data()[1:]))
    unbounded: list[str] = []
    tmp_store._conn.set_trace_callback(unbounded.append)
    try:
        c._rollup_and_update_ctx()
    finally:
        tmp_store._conn.set_trace_callback(None)
    assert any("ROW_NUMBER" in q for q in unbounded)
    assert c._last_activity_all == {
        r["session_id"]: (r["ts"], r["model"])
        for r in tmp_store.usage_last_activity_by_session()
    }
