import copy
import json

import pytest

from critdash.config import DASHBOARD_ROOT
from critdash.routes.config import _fleet_health_layout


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
