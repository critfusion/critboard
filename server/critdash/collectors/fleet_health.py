"""Read-only fleet health files; stable producer timestamps keep patches quiet."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import stat
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import BaseCollector

_TAIL_BYTES = 64 * 1024
_JSON_BYTES = 1024 * 1024
_STATE = re.compile(r"[A-Z][A-Z0-9_]*")
_BACKUP_STATES = {"OK", "STALE", "SMALL", "MISSING"}
_SHA = re.compile(r"(?:[0-9a-fA-F]{7,64}|-)")


class _Unavailable(ValueError):
    pass


def _unavailable(reason: str) -> dict:
    return {"available": False, "error": reason, "rows": []}


def _path(raw) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise _Unavailable("path not configured")
    try:
        return Path(raw).expanduser()
    except (RuntimeError, ValueError):
        raise _Unavailable("invalid path") from None


@contextmanager
def _open_regular(raw):
    path = _path(raw)
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise _Unavailable("not a regular file")
    # The path may change after stat. Nonblocking open bounds a FIFO race;
    # fstat checks the actual descriptor before any read or seek.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise _Unavailable("not a regular file")
        yield f


def _read_json(raw):
    with _open_regular(raw) as f:
        data = f.read(_JSON_BYTES + 1)
    if len(data) > _JSON_BYTES:
        raise _Unavailable("JSON exceeds size limit")
    try:
        return json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        raise _Unavailable("malformed JSON") from None


def _integer(value, *, positive=False) -> bool:
    return type(value) is int and value >= (1 if positive else 0) and value <= 253402300799


def _utf8(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def _safe_strings(row: dict) -> bool:
    # Include metadata that is deliberately not published (source/detail), so
    # future fields cannot accidentally carry a lone surrogate into a snapshot.
    return all(_utf8(value) for value in row.values() if isinstance(value, str))


def _name(value) -> bool:
    return _utf8(value) and bool(value.strip()) and len(value) <= 256


def _state(value) -> bool:
    return isinstance(value, str) and _STATE.fullmatch(value) is not None


def _sha(value) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _epoch(value) -> float:
    if not _utf8(value):
        raise ValueError("invalid timestamp")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("timestamp requires timezone")
    epoch = stamp.timestamp()
    if epoch <= 0:
        raise ValueError("invalid timestamp")
    return epoch


def _backups(raw) -> dict:
    data = _read_json(raw)
    if not isinstance(data, dict) or not _integer(data.get("checked_epoch"), positive=True):
        raise _Unavailable("malformed backup data")
    rows = data.get("rows")
    if not isinstance(rows, list):
        raise _Unavailable("malformed backup rows")
    result = []
    names = set()
    for row in rows:
        if (not isinstance(row, dict) or not _safe_strings(row) or not _name(row.get("chain"))
                or not _integer(row.get("newest_epoch"))
                or row.get("status") not in _BACKUP_STATES
                or type(row.get("parked")) is not bool or row["chain"] in names):
            raise _Unavailable("malformed backup row")
        names.add(row["chain"])
        result.append({key: row[key] for key in ("chain", "newest_epoch", "status", "parked")})
    return {"available": True, "checked_epoch": data["checked_epoch"], "rows": result}


def _deploy_section(rows: list[dict]) -> dict:
    if not rows:
        raise _Unavailable("no deploy checks")
    newest = max(row["checked_epoch"] for row in rows)
    return {"available": True, "checked_epoch": newest,
            "rows": sorted(rows, key=lambda row: row["service"])}


def _deploy_json(raw) -> dict:
    data = _read_json(raw)
    if not isinstance(data, list):
        raise _Unavailable("malformed deploy JSON")
    rows = []
    names = set()
    for row in data:
        if (not isinstance(row, dict) or not _safe_strings(row) or not _name(row.get("service"))
                or not _state(row.get("state")) or not _sha(row.get("live_sha"))
                or not _sha(row.get("alerted_sha"))
                or (row.get("main_sha") is not None and not _sha(row["main_sha"]))
                or type(row.get("main_behind")) is not bool or row["service"] in names):
            continue
        try:
            checked = _epoch(row.get("checked_at"))
        except (ValueError, OverflowError):
            continue
        names.add(row["service"])
        rows.append({
            "service": row["service"], "state": row["state"], "live_sha": row["live_sha"],
            "alerted_sha": row["alerted_sha"], "main_sha": row.get("main_sha"),
            "main_behind": row["main_behind"], "checked_epoch": checked,
            "comparison": "main" if row.get("main_sha") is not None else "last_deploy",
        })
    return _deploy_section(rows)


def _deploy_tsv(raw) -> dict:
    with _open_regular(raw) as f:
        size = f.seek(0, os.SEEK_END)
        start = max(0, size - _TAIL_BYTES)
        # Read one boundary byte so a complete line exactly at the tail boundary
        # is retained, while a clipped prefix (including UTF-8) is discarded.
        f.seek(max(0, start - 1))
        data = f.read(_TAIL_BYTES + (1 if start else 0))
    if start:
        boundary, data = data[:1], data[1:]
        if boundary != b"\n":
            data = data.partition(b"\n")[2]
    # Select the newest timestamp before inspecting row fields. Older bad
    # rows cannot hide current services, and bad current rows cannot revive old ones.
    candidates = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        parts = line.split("\t")
        try:
            checked = _epoch(parts[0])
        except (ValueError, OverflowError):
            continue
        candidates.append((checked, parts))
    latest = max((checked for checked, _ in candidates), default=0)
    rows = []
    names = set()
    for checked, parts in candidates:
        if checked != latest:
            continue
        if (len(parts) != 6 or not _name(parts[1]) or not _state(parts[2])
                or not parts[3].startswith("live=") or not _sha(parts[3][5:])
                or not parts[4].startswith("alerted=") or not _sha(parts[4][8:])
                or parts[1] in names):
            continue
        names.add(parts[1])
        rows.append({
            "service": parts[1], "state": parts[2], "live_sha": parts[3][5:],
            "alerted_sha": parts[4][8:], "main_sha": None, "main_behind": False,
            "checked_epoch": checked, "comparison": "last_deploy",
        })
    return _deploy_section(rows)


def _read_section(reader, raw) -> dict:
    try:
        return reader(raw)
    except FileNotFoundError:
        return _unavailable("file missing")
    except OSError:
        return _unavailable("file unreadable")
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        # Never forward OS errors, source lines, or paths to shared screens.
        return _unavailable(str(exc) if isinstance(exc, _Unavailable) else "malformed data")


def _hours(value, fallback: int) -> float:
    if type(value) not in (int, float) or value <= 0:
        return fallback
    try:
        return value if math.isfinite(value) else fallback
    except OverflowError:
        return fallback


class FleetHealthCollector(BaseCollector):
    name = "fleet_health"
    interval_s = 60.0

    def __init__(self, ctx=None, config: dict | None = None):
        super().__init__(ctx)
        self.config = dict(config or {})

    def _collect_files(self) -> dict:
        cfg = self.config
        deploys = None
        if cfg.get("deploy_drift_json_path"):
            try:
                deploys = _deploy_json(cfg["deploy_drift_json_path"])
            except OSError:
                pass  # Optional JSON not readable yet: keep using the TSV.
            except (ValueError, TypeError, KeyError, OverflowError) as exc:
                deploys = _unavailable(str(exc) if isinstance(exc, _Unavailable) else "malformed data")
        if deploys is None:
            deploys = _read_section(_deploy_tsv, cfg.get("deploy_drift_path"))
        return {"fleet_health": {
            "red_after_h": _hours(cfg.get("red_after_h"), 36),
            "stale_after_h": _hours(cfg.get("stale_after_h"), 26),
            "backups": _read_section(_backups, cfg.get("backup_freshness_path")),
            "deploys": deploys,
        }}

    async def collect(self) -> dict:
        return await asyncio.to_thread(self._collect_files)
