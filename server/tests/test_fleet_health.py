"""Invented fleet inputs; no machine-local data is used here."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from starlette.responses import JSONResponse

from critdash.collectors.fleet_health import FleetHealthCollector
from critdash.modules import module_config
from critdash.state import SnapshotStore

CHECK = 1793505600
STAMP = "2026-11-01T04:00:00Z"
OLD_STAMP = "2026-11-01T03:00:00Z"
SHA = "a" * 40
DIGEST = "b" * 64


def backup_row(**changes):
    return {"chain": "example-chain", "newest_epoch": CHECK - 36 * 3600,
            "newest_utc": "2026-10-30T16:00:00Z", "bytes": 100,
            "age_h": 36, "max_h": 24, "min_bytes": 10, "status": "STALE",
            "parked": False, **changes}


def write_backup(tmp_path, rows=None):
    path = tmp_path / "backups.json"
    path.write_text(json.dumps({"checked_utc": STAMP, "checked_epoch": CHECK,
                                "ok": False, "red": 1,
                                "rows": rows if rows is not None else [backup_row()]}))
    return path


def line(stamp=STAMP, service="example-service", state="OK", live=SHA):
    return f"{stamp}\t{service}\t{state}\tlive={live}\talerted={SHA}\t/path/to/private-detail\n"


def collector(tmp_path, **cfg):
    return FleetHealthCollector(config={
        "backup_freshness_path": str(tmp_path / "backups.json"),
        "deploy_drift_path": str(tmp_path / "deploy.tsv"), **cfg,
    })


async def test_backup_preserves_stable_timestamps_missing_and_parked(tmp_path):
    write_backup(tmp_path, [backup_row(), backup_row(chain="example-missing", newest_epoch=0,
                                                   status="MISSING", parked=True)])
    result = (await collector(tmp_path).collect())["fleet_health"]
    assert result["red_after_h"] == 36
    assert result["stale_after_h"] == 26
    assert result["backups"]["available"] is True
    assert result["backups"]["checked_epoch"] == CHECK
    assert result["backups"]["rows"] == [
        {"chain": "example-chain", "newest_epoch": CHECK - 36 * 3600,
         "status": "STALE", "parked": False},
        {"chain": "example-missing", "newest_epoch": 0, "status": "MISSING", "parked": True},
    ]


async def test_latest_tsv_block_and_image_digest(tmp_path):
    (tmp_path / "deploy.tsv").write_text(line(OLD_STAMP, "example-old", "ERROR") +
                                         line(live=DIGEST) + line(service="example-second", state="DRIFT"))
    section = (await collector(tmp_path).collect())["fleet_health"]["deploys"]
    assert section["available"] is True
    assert section["checked_epoch"] == CHECK
    assert [r["service"] for r in section["rows"]] == ["example-second", "example-service"]
    row = section["rows"][1]
    assert row["live_sha"] == DIGEST
    assert row["comparison"] == "last_deploy"
    assert row["checked_epoch"] == CHECK
    assert "private-detail" not in json.dumps(section)


@pytest.mark.parametrize("bad", ["malformed", line(state="bad-state"), line(live="not-a-sha"),
                                    line(stamp="invalid"), line().replace("live=", "other=")])
async def test_malformed_tsv_is_unavailable(tmp_path, bad):
    (tmp_path / "deploy.tsv").write_text(bad)
    section = (await collector(tmp_path).collect())["fleet_health"]["deploys"]
    assert section["available"] is False
    assert section["error"] == "no deploy checks"
    assert section["rows"] == []


async def test_tail_is_bounded_and_drops_partial_first_line(tmp_path):
    (tmp_path / "deploy.tsv").write_text("x" * 70000 + "\n" + line())
    section = (await collector(tmp_path).collect())["fleet_health"]["deploys"]
    assert section["available"] is True
    assert len(section["rows"]) == 1


@pytest.mark.parametrize("payload", [[], {}, {"checked_epoch": True, "rows": []},
    {"checked_epoch": CHECK, "rows": [backup_row(parked="false")]},
    {"checked_epoch": CHECK, "rows": [backup_row(newest_epoch=-1)]},
    {"checked_epoch": CHECK, "rows": [backup_row(status="wrong")]},
    {"checked_epoch": CHECK, "rows": [backup_row(chain=[])]},
])
async def test_malformed_backup_is_unavailable(tmp_path, payload):
    (tmp_path / "backups.json").write_text(json.dumps(payload))
    (tmp_path / "deploy.tsv").write_text(line())
    data = (await collector(tmp_path).collect())["fleet_health"]
    assert data["backups"]["available"] is False
    assert data["deploys"]["available"] is True


async def test_missing_unreadable_and_invalid_json_do_not_leak_paths(tmp_path, monkeypatch):
    c = collector(tmp_path)
    data = (await c.collect())["fleet_health"]
    assert data["backups"]["error"] == "file missing"
    assert data["deploys"]["error"] == "file missing"
    (tmp_path / "backups.json").write_text("{")
    assert (await c.collect())["fleet_health"]["backups"]["error"] == "malformed JSON"
    def denied(*args, **kwargs):
        raise PermissionError("/path/to/private-file")
    (tmp_path / "deploy.tsv").write_text(line())
    monkeypatch.setattr(os, "open", denied)
    data = (await c.collect())["fleet_health"]
    assert data["backups"]["error"] == "file unreadable"
    assert data["deploys"]["error"] == "file unreadable"
    assert "private-file" not in json.dumps(data)


def json_drift(**changes):
    return {"service": "example-service", "state": "OK", "live_sha": SHA,
            "alerted_sha": SHA, "main_sha": "c" * 40, "main_behind": True,
            "source": "/path/to/private-source", "checked_at": STAMP, **changes}


async def test_preferred_json_and_third_party_comparison(tmp_path):
    (tmp_path / "deploy.tsv").write_text("bad tsv")
    path = tmp_path / "deploy.json"
    path.write_text(json.dumps([json_drift(), json_drift(service="example-image", main_sha=None,
                                                       main_behind=False, live_sha=DIGEST)]))
    data = (await collector(tmp_path, deploy_drift_json_path=str(path)).collect())["fleet_health"]["deploys"]
    assert data["available"] is True
    assert data["checked_epoch"] == CHECK
    rows = {r["service"]: r for r in data["rows"]}
    assert rows["example-service"]["comparison"] == "main"
    assert rows["example-service"]["main_behind"] is True
    assert rows["example-image"]["comparison"] == "last_deploy"
    assert "source" not in rows["example-service"]


async def test_missing_json_falls_back_but_malformed_json_does_not(tmp_path):
    (tmp_path / "deploy.tsv").write_text(line())
    path = tmp_path / "deploy.json"
    c = collector(tmp_path, deploy_drift_json_path=str(path))
    assert (await c.collect())["fleet_health"]["deploys"]["available"] is True
    path.write_text("{")
    assert (await c.collect())["fleet_health"]["deploys"]["available"] is False
    path.write_text(json.dumps([json_drift(main_behind="true")]))
    assert (await c.collect())["fleet_health"]["deploys"]["available"] is False


async def test_unchanged_file_emits_no_patch(tmp_path):
    write_backup(tmp_path)
    (tmp_path / "deploy.tsv").write_text(line())
    c = collector(tmp_path)
    snap = SnapshotStore("example-host")
    q = snap.subscribe()
    first = (await c.collect())["fleet_health"]
    snap.update_path("fleet_health", first)
    assert q.get_nowait()[0] == "patch"
    snap.update_path("fleet_health", (await c.collect())["fleet_health"])
    assert q.empty()
    assert snap.seq == 1


@pytest.mark.parametrize("flag", [False, "true", 1, None])
def test_module_requires_boolean_true(flag):
    assert module_config({"modules": {"fleet_health": {"enabled": flag}}}, "fleet_health") is None


def test_module_is_known():
    assert module_config({"modules": {"fleet_health": {"enabled": True}}}, "fleet_health") is not None


@pytest.mark.parametrize("value", [None, "36", True, -1, float("nan"), float("inf"), 10 ** 400])
async def test_bad_thresholds_use_defaults(tmp_path, value):
    data = (await collector(tmp_path, red_after_h=value, stale_after_h=value).collect())["fleet_health"]
    assert data["red_after_h"] == 36
    assert data["stale_after_h"] == 26


async def test_unreadable_json_falls_back_to_tsv(tmp_path, monkeypatch):
    (tmp_path / "deploy.tsv").write_text(line())
    path = tmp_path / "deploy.json"
    path.write_text("[]")
    original = os.open
    def deny_json(file, *args, **kwargs):
        if Path(file) == path:
            raise PermissionError("private detail")
        return original(file, *args, **kwargs)
    monkeypatch.setattr(os, "open", deny_json)
    c = collector(tmp_path, deploy_drift_json_path=str(path))
    section = (await c.collect())["fleet_health"]["deploys"]
    assert section["available"] is True
    assert section["rows"][0]["comparison"] == "last_deploy"


async def test_deeply_nested_json_is_unavailable(tmp_path):
    (tmp_path / "backups.json").write_text("[" * 2000 + "]" * 2000)
    section = (await collector(tmp_path).collect())["fleet_health"]["backups"]
    assert section["available"] is False
    assert section["error"].startswith("malformed")


@pytest.mark.parametrize("flag", [False, "true", 1, None, True])
def test_collector_registration_is_opt_in(tmp_path, monkeypatch, tmp_store, flag):
    from critdash import wiring
    from critdash.config import Config
    from critdash.ctx import AppContext

    monkeypatch.setattr(wiring, "_wire_beads", lambda *args: (lambda: "", ""))
    monkeypatch.setattr(wiring, "_register_local_collectors", lambda *args, **kwargs: None)
    monkeypatch.setattr(wiring, "_register_analytics_collectors", lambda *args, **kwargs: None)
    config = Config(sources={"modules": {"fleet_health": {"enabled": flag}},
                             "collectors": {"dispatch": {"enabled": False}, "remote": {"enabled": False}}})
    wired = wiring.wire_collectors(config, tmp_store, AppContext(config=config, store=tmp_store),
                                   SnapshotStore("example-host"))
    assert ("fleet_health" in wired.scheduler._states) is (flag is True)
    if flag is True:
        assert wired.scheduler._states["fleet_health"].collector.interval_s == 60


@pytest.mark.parametrize("state", ["NO_RECORD", "FUTURE_STATE"])
@pytest.mark.parametrize("kind", ["tsv", "json"])
async def test_new_deploy_states_preserved(tmp_path, state, kind):
    path = tmp_path / f"deploy.{kind}"
    path.write_text(line(state=state) if kind == "tsv" else json.dumps([json_drift(state=state)]))
    cfg = {"deploy_drift_json_path": str(path)} if kind == "json" else {}
    section = (await collector(tmp_path, **cfg).collect())["fleet_health"]["deploys"]
    assert section["available"] is True
    assert section["rows"][0]["state"] == state


async def test_old_bad_state_cannot_hide_new_block(tmp_path):
    (tmp_path / "deploy.tsv").write_text(line(OLD_STAMP, state="bad-state") + line())
    section = (await collector(tmp_path).collect())["fleet_health"]["deploys"]
    assert section["available"] is True
    assert section["checked_epoch"] == CHECK
    assert len(section["rows"]) == 1


@pytest.mark.parametrize("bad", [line(state="bad-state"), line(live="broken"), "broken\n",
                                 line(stamp="invalid"), line(service=""), line()])
async def test_bad_tsv_row_cannot_hide_other_services(tmp_path, bad):
    (tmp_path / "deploy.tsv").write_text(line() + bad + line(service="example-second"))
    section = (await collector(tmp_path).collect())["fleet_health"]["deploys"]
    assert section["available"] is True
    assert {r["service"] for r in section["rows"]} == {"example-service", "example-second"}


async def test_bad_newest_block_does_not_revive_old_services(tmp_path):
    (tmp_path / "deploy.tsv").write_text(line(OLD_STAMP) + line(state="bad-state"))
    section = (await collector(tmp_path).collect())["fleet_health"]["deploys"]
    assert section["available"] is False
    assert section["rows"] == []


async def test_bad_json_row_cannot_hide_other_services(tmp_path):
    path = tmp_path / "deploy.json"
    path.write_text(json.dumps([json_drift(state="bad-state"), json_drift(service="example-second")]))
    c = collector(tmp_path, deploy_drift_json_path=str(path))
    section = (await c.collect())["fleet_health"]["deploys"]
    assert section["available"] is True
    assert [r["service"] for r in section["rows"]] == ["example-second"]


@pytest.mark.parametrize("field", ["service", "state", "live_sha", "alerted_sha", "main_sha",
                                  "checked_at", "source", "detail"])
async def test_surrogate_deploy_fields_cannot_break_snapshot(tmp_path, field):
    write_backup(tmp_path)
    bad = STAMP.replace("T", "\ud800") if field == "checked_at" else "example-\ud800"
    path = tmp_path / "deploy.json"
    path.write_text(json.dumps([json_drift(**{field: bad}), json_drift(service="example-good")]))
    c = collector(tmp_path, deploy_drift_json_path=str(path))
    snap = SnapshotStore("example-host")
    snap.update_path("fleet_health", (await c.collect())["fleet_health"])
    response = JSONResponse(snap.full_snapshot())
    payload = json.loads(response.body.decode("utf-8"))["fleet_health"]
    assert payload["backups"]["available"] is True
    assert [row["service"] for row in payload["deploys"]["rows"]] == ["example-good"]
    assert "source" not in payload["deploys"]["rows"][0]
    assert "detail" not in payload["deploys"]["rows"][0]


@pytest.mark.parametrize("field", ["chain", "status", "source", "detail"])
async def test_surrogate_backup_fields_cannot_break_snapshot(tmp_path, field):
    write_backup(tmp_path, [backup_row(**{field: "example-\udfff"})])
    (tmp_path / "deploy.tsv").write_text(line())
    snap = SnapshotStore("example-host")
    snap.update_path("fleet_health", (await collector(tmp_path).collect())["fleet_health"])
    response = JSONResponse(snap.full_snapshot())
    payload = json.loads(response.body.decode("utf-8"))["fleet_health"]
    assert payload["backups"]["available"] is False
    assert payload["deploys"]["available"] is True


async def test_valid_unicode_names_survive_transport(tmp_path):
    write_backup(tmp_path, [backup_row(chain="example-\u2603")])
    path = tmp_path / "deploy.json"
    path.write_text(json.dumps([json_drift(service="example-\U0001f600")]))
    snap = SnapshotStore("example-host")
    c = collector(tmp_path, deploy_drift_json_path=str(path))
    snap.update_path("fleet_health", (await c.collect())["fleet_health"])
    payload = json.loads(JSONResponse(snap.full_snapshot()).body)["fleet_health"]
    assert payload["backups"]["rows"][0]["chain"] == "example-\u2603"
    assert payload["deploys"]["rows"][0]["service"] == "example-\U0001f600"


@pytest.mark.parametrize("input_name,section", [("backups.json", "backups"), ("deploy.tsv", "deploys"),
                                               ("deploy.json", "deploys")])
@pytest.mark.parametrize("kind", ["fifo", "directory"])
def test_special_files_return_without_blocking(tmp_path, input_name, section, kind):
    write_backup(tmp_path)
    (tmp_path / "deploy.tsv").write_text(line())
    path = tmp_path / input_name
    path.unlink(missing_ok=True)
    if kind == "fifo":
        os.mkfifo(path)
    else:
        path.mkdir()
    cfg = collector(tmp_path).config
    if input_name == "deploy.json":
        cfg["deploy_drift_json_path"] = str(path)
    # A broken FIFO open must fail this test promptly, never hang the suite.
    script = ("import json, sys; from critdash.collectors.fleet_health import FleetHealthCollector; "
              "print(json.dumps(FleetHealthCollector(config=json.loads(sys.argv[1]))._collect_files()))")
    result = subprocess.run([sys.executable, "-c", script, json.dumps(cfg)],
                            capture_output=True, text=True, timeout=3, check=True)
    health = json.loads(result.stdout)["fleet_health"]
    assert health[section] == {"available": False, "error": "not a regular file", "rows": []}
    other = "deploys" if section == "backups" else "backups"
    assert health[other]["available"] is True


def test_special_file_is_rejected_before_open(tmp_path, monkeypatch):
    from critdash.collectors.fleet_health import _read_json, _read_section

    path = tmp_path / "example-directory"
    path.mkdir()
    def must_not_open(*args, **kwargs):
        pytest.fail("special files must not be opened")
    monkeypatch.setattr(os, "open", must_not_open)
    assert _read_section(_read_json, str(path))["error"] == "not a regular file"


def test_file_swapped_to_fifo_after_stat_does_not_block(tmp_path):
    path = write_backup(tmp_path)
    script = """
import json, os, sys
from critdash.collectors.fleet_health import _backups, _read_section
original_open = os.open
def swap_open(path, flags, *args, **kwargs):
    os.unlink(path)
    os.mkfifo(path)
    return original_open(path, flags, *args, **kwargs)
os.open = swap_open
print(json.dumps(_read_section(_backups, sys.argv[1])))
"""
    result = subprocess.run([sys.executable, "-c", script, str(path)],
                            capture_output=True, text=True, timeout=3, check=True)
    assert json.loads(result.stdout) == {"available": False, "error": "not a regular file", "rows": []}
