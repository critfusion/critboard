import copy
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from critdash.config import DASHBOARD_ROOT, Config
from critdash.modules import KNOWN_MODULES
from critdash.routes.config import _fleet_health_layout, register


@pytest.mark.parametrize('enabled', [False, 'true', 1, None])
def test_disabled_card_absent(enabled):
    layout = {'panels': [{'id': 'health', 'type': 'fleet_health'}, {'id': 'other'}]}
    result = _fleet_health_layout(layout, {'modules': {'fleet_health': {'enabled': enabled}}})
    assert result['panels'] == [{'id': 'other'}]


def test_enabled_adds_template_to_existing_layout_without_mutating_it():
    layout = {'panels': [{'id': 'other', 'y': 80, 'h': 5}]}
    original = copy.deepcopy(layout)
    result = _fleet_health_layout(layout, {'modules': {'fleet_health': {'enabled': True}}})
    assert layout == original
    card = result['panels'][-1]
    assert card['type'] == 'fleet_health'
    assert card['y'] >= 85
    assert card['title'] == 'Fleet health'
    assert card['mobile']['order'] == 1.5


def test_custom_hidden_card_preserved_without_duplicates():
    layout = {'panels': [{'id': 'custom', 'type': 'fleet_health', 'hidden': True}]}
    assert _fleet_health_layout(layout, {'modules': {'fleet_health': {'enabled': True}}}) == layout


def test_layout_template_is_data_and_can_be_customized():
    layout = json.loads((DASHBOARD_ROOT / 'config/layout.example.json').read_text())
    layout['optional_panels']['fleet_health']['title'] = 'Custom health'
    result = _fleet_health_layout(layout, {'modules': {'fleet_health': {'enabled': True}}})
    assert result['panels'][-1]['title'] == 'Custom health'


def test_injected_card_fits_narrow_custom_grid():
    from critdash.config_schema import validate_layout

    layout = {"version": 1, "grid": {"columns": 4, "row_height": 80, "gap": 14},
              "panels": [{"id": "other", "type": "stat_row", "x": 0, "y": 0, "w": 4, "h": 2}]}
    result = _fleet_health_layout(layout, {"modules": {"fleet_health": {"enabled": True}}})
    assert validate_layout(result) == []
    assert result["panels"][-1]["w"] == 4


@pytest.fixture
def layout_api(tmp_path):
    config = Config(config_dir=tmp_path, sources={"allow_config_writes": True})
    app = FastAPI()
    register(app, SimpleNamespace(config=config, snap=None))
    with TestClient(app) as client:
        yield client, config


def saved_layout(module="fleet_health"):
    return {"version": 1, "title": "Example board",
            "grid": {"columns": 12, "row_height": 80, "gap": 14},
            "panels": [
                {"id": "other", "type": "stat_row", "x": 0, "y": 0, "w": 4, "h": 2},
                {"id": "custom-health", "type": module, "title": "Custom status", "hidden": True,
                 "x": 2, "y": 6, "w": 5, "h": 3, "mobile": {"order": 7}, "options": {"custom": True}},
            ]}


@pytest.mark.parametrize("module", KNOWN_MODULES)
def test_disabled_panel_survives_unrelated_save(layout_api, module):
    client, config = layout_api
    config.sources["modules"] = {module: {"enabled": True}}
    original = saved_layout(module)
    assert client.post("/api/config/layout", json=original).status_code == 200
    config.sources["modules"][module]["enabled"] = False
    posted = client.get("/api/config/layout").json()
    if module == "fleet_health":
        assert all(p["type"] != module for p in posted["panels"])
    # Other modules may gain filtered panels too: the writer must preserve them.
    posted["panels"] = [p for p in posted["panels"] if p["type"] != module]
    posted["title"] = "Edited title"
    assert client.post("/api/config/layout", json=posted).status_code == 200
    stored = json.loads(config.layout_path.read_text())
    assert stored["title"] == "Edited title"
    assert stored["panels"] == original["panels"]
    config.sources["modules"][module]["enabled"] = True
    restored = client.get("/api/config/layout").json()
    assert restored["panels"] == original["panels"]


def test_disabled_panel_merge_by_id_does_not_duplicate(layout_api):
    client, config = layout_api
    doc = saved_layout()
    assert client.post("/api/config/layout", json=doc).status_code == 200
    doc["panels"][-1]["title"] = "Explicit edit"
    assert client.post("/api/config/layout", json=doc).status_code == 200
    assert json.loads(config.layout_path.read_text()) == doc


def test_merged_disabled_panel_must_still_fit_grid(layout_api):
    client, config = layout_api
    doc = saved_layout()
    assert client.post("/api/config/layout", json=doc).status_code == 200
    edited = client.get("/api/config/layout").json()
    edited["grid"]["columns"] = 4
    assert client.post("/api/config/layout", json=edited).status_code == 400
    assert json.loads(config.layout_path.read_text()) == doc


def test_only_disabled_panel_survives_unrelated_save(layout_api):
    client, config = layout_api
    config.sources["modules"] = {"fleet_health": {"enabled": True}}
    doc = saved_layout()
    doc["panels"] = doc["panels"][1:]
    assert client.post("/api/config/layout", json=doc).status_code == 200
    config.sources["modules"]["fleet_health"]["enabled"] = False
    edited = client.get("/api/config/layout").json()
    assert edited["panels"] == []
    edited["title"] = "Edited title"
    assert client.post("/api/config/layout", json=edited).status_code == 200
    config.sources["modules"]["fleet_health"]["enabled"] = True
    restored = client.get("/api/config/layout").json()
    assert restored["title"] == "Edited title"
    assert restored["panels"] == doc["panels"]


def test_empty_layout_without_recoverable_panels_is_rejected(layout_api):
    client, config = layout_api
    doc = saved_layout()
    doc["panels"] = []
    assert client.post("/api/config/layout", json=doc).status_code == 400
    assert not config.layout_path.exists()


def _order_case(layout_api, stored_ids, enabled_order):
    client, config = layout_api
    config.sources["modules"] = {"fleet_health": {"enabled": True}}
    doc = saved_layout()
    base = {"type": "stat_row", "x": 0, "y": 0, "w": 4, "h": 2}
    health = doc["panels"][1]
    doc["panels"] = [health if i == "custom-health" else {"id": i, **base, "y": 10 + n * 2}
                     for n, i in enumerate(stored_ids)]
    assert client.post("/api/config/layout", json=doc).status_code == 200
    config.sources["modules"]["fleet_health"]["enabled"] = False
    edited = client.get("/api/config/layout").json()
    by_id = {p["id"]: p for p in edited["panels"]}
    edited["panels"] = [by_id[i] for i in enabled_order]
    edited["title"] = "Edited title"
    assert client.post("/api/config/layout", json=edited).status_code == 200
    return [p["id"] for p in json.loads(config.layout_path.read_text())["panels"]]


def test_disabled_panel_keeps_position_at_start(layout_api):
    got = _order_case(layout_api, ["custom-health", "a", "b"], ["a", "b"])
    assert got == ["custom-health", "a", "b"]


def test_disabled_panel_keeps_position_in_middle(layout_api):
    got = _order_case(layout_api, ["a", "b", "custom-health", "c"], ["a", "b", "c"])
    assert got == ["a", "b", "custom-health", "c"]


def test_disabled_panel_save_respects_user_reorder(layout_api):
    got = _order_case(layout_api, ["a", "custom-health", "b", "c"], ["c", "a", "b"])
    assert got == ["c", "a", "custom-health", "b"]
