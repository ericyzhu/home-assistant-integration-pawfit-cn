"""Invalid hardware payloads must not break entities or expose invalid values."""

import time
from datetime import datetime

import pytest
from homeassistant.exceptions import HomeAssistantError
from custom_components.pawfit_cn.const import DOMAIN
from custom_components.pawfit_cn.helpers import battery_code, mode_remaining
from custom_components.pawfit_cn.device_tracker import PawfitDeviceTracker, fix_time
from custom_components.pawfit_cn.sensor import (
    PawfitSensor,
    PawfitTimerSensor,
    PawfitTimestampSensor,
)
from custom_components.pawfit_cn.binary_sensor import PawfitChargingSensor
from .conftest import advance
from .test_rate_limit import entity_id, press, locate_entities, set_mode


@pytest.mark.parametrize(
    "value", [None, True, "bad", float("inf"), time.time() * 1000 + 10**9]
)
def test_invalid_mode_timer_is_off(value):
    assert mode_remaining(value) == 0


@pytest.mark.parametrize("value", [True, 1.5, "bad", float("inf")])
def test_invalid_battery_code_is_unknown(value):
    assert battery_code(value) is None


@pytest.mark.parametrize("data", [{}, {"_raw": {}}, {"_raw": {"state": {}}}])
def test_missing_fix_shapes_are_unknown(data):
    assert fix_time(data) is None


async def test_missing_entity_data_is_safe(hass, setup_entry):
    coordinator = hass.data[DOMAIN][setup_entry.entry_id]
    tracker = coordinator.trackers[0]
    entities = [
        PawfitSensor(tracker, coordinator, "battery", "Battery"),
        PawfitTimestampSensor(tracker, coordinator, "last_update", "Last seen"),
        PawfitTimerSensor(tracker, coordinator, "find_timer", "Timer"),
        PawfitChargingSensor(tracker, coordinator),
    ]
    coordinator.data = None
    assert all(not entity.available for entity in entities)
    assert entities[0].native_value is None
    assert entities[1].native_value is None
    assert entities[2].native_value is None
    assert entities[2].extra_state_attributes == {}
    assert entities[3].is_on is None
    device = PawfitDeviceTracker(tracker, coordinator)
    device._update_attrs()
    assert device.extra_state_attributes["last_seen"] is None
    assert device.icon == "mdi:map-marker-question"
    assert device.charging is None


@pytest.mark.parametrize("mode", ["find", "light", "alarm"])
async def test_controls_switch_and_rejected_command_does_not_change_state(
    hass, pawfit, setup_entry, mode
):
    switch = entity_id(hass, "switch", f"11_{mode}_mode_switch")
    sensor = entity_id(hass, "binary_sensor", f"11_{mode}_mode_active")
    await set_mode(hass, switch, True)
    assert hass.states.get(switch).state == "on"
    assert hass.states.get(sensor).state == "on"
    pawfit.fail_stop.add("1001")
    with pytest.raises(HomeAssistantError, match="rejected"):
        await set_mode(hass, switch, False)
    assert hass.states.get(sensor).state == "on"
    pawfit.fail_stop.clear()
    await set_mode(hass, switch, False)
    assert hass.states.get(switch).state == "off"
    assert hass.states.get(sensor).state == "off"


async def test_locate_all_start_failures_and_repeated_press(hass, pawfit, setup_entry):
    button, locating = locate_entities(hass, setup_entry)
    pawfit.fail_start.update(("1001", "1002"))
    with pytest.raises(HomeAssistantError, match="could not start"):
        await press(hass, button)
    assert hass.states.get(locating).state == "off"
    assert "Could not start Find" in hass.states.get(locating).attributes["last_result"]
    pawfit.fail_start.clear()
    await press(hass, button)
    count = pawfit.count("starttracking")
    await press(hass, button)
    assert pawfit.count("starttracking") == count


async def test_cleanup_attempts_are_bounded_and_new_locate_is_blocked(
    hass, freezer, pawfit, setup_entry
):
    pawfit.fail_stop.add("1001")
    button, locating = locate_entities(hass, setup_entry)
    await press(hass, button)
    await advance(hass, freezer, 300, step=5)
    # Tom's three attempts plus Ginger's successful stop.
    assert pawfit.count("stoptracking") == 4
    assert hass.states.get(locating).attributes["cleanup_pending"] == ["Tom"]
    with pytest.raises(HomeAssistantError, match="cleanup is pending"):
        await press(hass, button)


def test_entity_names_are_translated_in_every_language_file():
    """strings.json and all translations must expose the same entity keys."""
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "custom_components" / "pawfit_cn"
    english = json.loads((root / "translations" / "en.json").read_text("utf-8"))
    chinese = json.loads((root / "translations" / "zh-Hans.json").read_text("utf-8"))
    assert json.loads((root / "strings.json").read_text("utf-8")) == english
    for platform, keys in english["entity"].items():
        assert set(keys) == set(chinese["entity"][platform])
        assert all(v["name"] for v in chinese["entity"][platform].values())
    assert chinese["entity"]["button"]["locate"]["name"] == "Pawfit 定位"
    assert chinese["entity"]["button"]["sync_dawarich"]["name"] == "同步到 Dawarich"
    assert chinese["entity"]["binary_sensor"]["locating"]["name"] == "Pawfit 定位中"
    assert chinese["entity"]["switch"]["find_mode"]["name"] == "紧跟"
    assert chinese["entity"]["switch"]["light_mode"]["name"] == "灯光"
    assert chinese["entity"]["switch"]["alarm_mode"]["name"] == "响铃"
    assert (
        chinese["entity"]["sensor"]["api_requests_today"]["name"]
        == "Pawfit API 今日请求次数"
    )


async def test_mode_timer_sensor_reports_end_time(hass, freezer, pawfit, setup_entry):
    sensor = entity_id(hass, "sensor", "11_find_timer_countdown")
    assert hass.states.get(sensor).state == "unknown"
    switch = entity_id(hass, "switch", "11_find_mode_switch")
    await set_mode(hass, switch, True)
    state = hass.states.get(sensor)
    ends = datetime.fromisoformat(state.state)
    assert abs(ends.timestamp() - (time.time() + 600)) < 5
    assert state.attributes["timer_start_timestamp"] == int(time.time() * 1000)
