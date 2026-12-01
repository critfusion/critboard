"""Layout and theme documents, and settings-panel suggestions."""

from __future__ import annotations

import copy
import json
import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .. import quota
from .. import settings as settings_mod
from ..config import DASHBOARD_ROOT
from ..config_schema import validate_layout, validate_theme
from ..modules import KNOWN_MODULES, module_config
from . import Deps
from ._common import _atomic_write_json, _check_config_writes_allowed, _read_config_body, _safe_config_path

logger = logging.getLogger("critdash")


def _fleet_health_layout(layout: dict, sources: dict) -> dict:
    """Project an optional card without rewriting a user's saved layout."""
    result = copy.deepcopy(layout)
    panels = result.get("panels", [])
    if module_config(sources, "fleet_health") is None:
        result["panels"] = [p for p in panels if p.get("type") != "fleet_health"]
        return result
    if any(p.get("type") == "fleet_health" for p in panels):
        return result
    template = result.get("optional_panels", {}).get("fleet_health")
    if template is None:
        with (DASHBOARD_ROOT / "config/layout.example.json").open() as f:
            template = json.load(f)["optional_panels"]["fleet_health"]
    card = copy.deepcopy(template)
    columns = result.get("grid", {}).get("columns", 12)
    card["w"] = min(card["w"], columns)
    card["x"] = min(card["x"], columns - card["w"])
    # Keep existing desktop placements intact when upgrading a saved layout.
    card["y"] = max(card.get("y", 0), max((p.get("y", 0) + p.get("h", 1) for p in panels), default=0))
    used_ids = {p.get("id") for p in panels}
    while card["id"] in used_ids:
        card["id"] += "_module"
    result["panels"] = [*panels, card]
    return result


def register(app: FastAPI, d: Deps) -> None:
    config, snap = d.config, d.snap

    # The fixture harness (web/dev.html, index.html?fixture=1) fetches
    # config/layout.json and config/theme.json as static paths. web/config is
    # a symlink to ../config, which the StaticFiles mount below will not
    # follow, so these two paths are answered here instead. Only these two:
    # mounting config/ whole would also serve sources.json (hosts, paths).
    @app.get("/config/layout.json")
    @app.get("/api/config/layout")
    async def get_layout():
        if not config.layout_path.exists():
            raise HTTPException(status_code=404, detail="config/layout.json not found")
        with config.layout_path.open() as f:
            return JSONResponse(_fleet_health_layout(json.load(f), config.sources))

    @app.get("/config/theme.json")
    @app.get("/api/config/theme")
    async def get_theme():
        if not config.theme_path.exists():
            raise HTTPException(status_code=404, detail="config/theme.json not found")
        with config.theme_path.open() as f:
            return JSONResponse(json.load(f))

    @app.post("/api/config/layout")
    async def post_layout(request: Request):
        _check_config_writes_allowed(config)
        body = await _read_config_body(request)
        errors = validate_layout(body)
        # An empty projection may still have saved disabled panels. Defer
        # rejection until restoration; the complete document is validated below.
        if errors and not (isinstance(body, dict) and body.get("panels") == []):
            raise HTTPException(status_code=400, detail={"errors": errors})
        path = _safe_config_path(config.layout_path, config.config_dir)
        try:
            if path.exists():
                with path.open() as f:
                    stored = json.load(f)
                posted_ids = {p["id"] for p in body["panels"]}
                # GET may omit inactive modules. An unrelated Settings save
                # must not delete their saved geometry, visibility or options.
                # Each restored panel goes after its nearest stored predecessor
                # still present, so it keeps its place and user reorders win.
                stored_panels = stored.get("panels", [])
                for i, panel in enumerate(stored_panels):
                    kind = panel.get("type")
                    if (kind in KNOWN_MODULES and module_config(config.sources, kind) is None
                            and panel["id"] not in posted_ids):
                        ids = [p["id"] for p in body["panels"]]
                        at = next((ids.index(q["id"]) + 1 for q in reversed(stored_panels[:i])
                                   if q["id"] in ids), 0)
                        body["panels"].insert(at, panel)
            errors = validate_layout(body)
            if errors:
                raise HTTPException(status_code=400, detail={"errors": errors})
            _atomic_write_json(path, body)
        except (OSError, ValueError):
            # Never echo a filesystem path back to the browser (briefing's
            # security section) -- the real path/errno only goes to the log.
            logger.exception("failed to write config/layout.json")
            raise HTTPException(status_code=500, detail="failed to write layout config") from None
        return JSONResponse(body)

    @app.post("/api/config/theme")
    async def post_theme(request: Request):
        _check_config_writes_allowed(config)
        body = await _read_config_body(request)
        errors = validate_theme(body)
        if errors:
            raise HTTPException(status_code=400, detail={"errors": errors})
        path = _safe_config_path(config.theme_path, config.config_dir)
        try:
            _atomic_write_json(path, body)
        except OSError:
            logger.exception("failed to write config/theme.json")
            raise HTTPException(status_code=500, detail="failed to write theme config") from None
        return JSONResponse(body)

    @app.get("/api/settings/suggest")
    async def get_settings_suggest():
        beads_items = (snap.snapshot.get("beads") or {}).get("items") or []
        dispatch_routes = (snap.snapshot.get("dispatch") or {}).get("routes") or []
        worktrees = snap.snapshot.get("worktrees") or []
        human_labels = settings_mod.suggest_human_labels(beads_items, dispatch_routes, worktrees)
        tz_detected, tz_source = settings_mod.detect_timezone()
        return {
            "human_labels": human_labels,
            "timezone": {"detected": tz_detected, "source": tz_source},
            "quota_providers": quota.provider_availability_buckets(),
        }
