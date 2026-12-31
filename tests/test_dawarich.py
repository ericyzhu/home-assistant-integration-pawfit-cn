"""Dawarich export: validation, options flow, backfill, auto + manual sync."""

import asyncio
import time
from datetime import timedelta

import aiohttp
import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pawfit_cn.const import (
    CONF_DAWARICH_API_KEY,
    CONF_DAWARICH_URL,
    DOMAIN,
)
from custom_components.pawfit_cn.exceptions import PawfitAuthenticationError
from custom_components.pawfit_cn.dawarich import (
    DawarichAuthError,
    DawarichConnectError,
    DawarichError,
    DawarichInvalidUrlError,
    _safe_error,
    async_push_locations,
    build_locations,
    normalize_dawarich_url,
)
from custom_components.pawfit_cn.helpers import gcj02_to_wgs84

DAWARICH_URL = "https://dawarich.example"
DAWARICH_MANAGERS = f"{DOMAIN}_dawarich_managers"
# A GCJ-02 point like the CN backend returns.
GCJ_LAT = 22.51307054734342
GCJ_LON = 113.9316037334092


def register_dawarich(
    aioclient_mock, *, health=200, me=200, get_points=200, post_points=200
):
    aioclient_mock.get(
        f"{DAWARICH_URL}/api/v1/health", json={"status": "ok"}, status=health
    )
    aioclient_mock.get(f"{DAWARICH_URL}/api/v1/users/me", json={"id": 1}, status=me)
    aioclient_mock.get(f"{DAWARICH_URL}/api/v1/points", json=[], status=get_points)
    aioclient_mock.post(
        f"{DAWARICH_URL}/api/v1/points", json={"data": []}, status=post_points
    )


def make_entry(options=None):
    return MockConfigEntry(
        domain=DOMAIN,
        title="Pawfit Account",
        data={
            "username": "spare@example.com",
            "password": "pw",
            "userId": "u1",
        },
        options=options or {},
    )


async def setup_with_dawarich(hass, pawfit, aioclient_mock, options=None):
    await hass.config.async_set_time_zone("Europe/London")
    register_dawarich(aioclient_mock)
    entry = make_entry(
        options
        if options is not None
        else {CONF_DAWARICH_URL: DAWARICH_URL, CONF_DAWARICH_API_KEY: "test-key"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def sample_point(update_time_ms):
    return {
        "latitude": GCJ_LAT,
        "longitude": GCJ_LON,
        "accuracy": 10.1,
        "LBSType": 2,
        "updateTime": update_time_ms,
        "id": 1,
    }


def posted_locations(aioclient_mock):
    out = []
    for method, url, data, headers in aioclient_mock.mock_calls:
        if method.lower() == "post" and str(url).endswith("/api/v1/points"):
            out.append((data, headers))
    return out


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://dawarich.example", "https://dawarich.example"),
        ("https://dawarich.example/", "https://dawarich.example"),
        ("https://dawarich.example/api/v1", "https://dawarich.example"),
        (" https://dawarich.example/api/v1/ ", "https://dawarich.example"),
        ("http://10.0.0.5:3000/sub/", "http://10.0.0.5:3000/sub"),
    ],
)
def test_normalize_dawarich_url(url, expected):
    assert normalize_dawarich_url(url) == expected


@pytest.mark.parametrize(
    "url", ["", "dawarich.example", "ftp://dawarich.example", "https://"]
)
def test_normalize_dawarich_url_rejects_bad_input(url):
    with pytest.raises(DawarichInvalidUrlError):
        normalize_dawarich_url(url)


async def test_validation_success_and_failures(hass, aioclient_mock):
    from custom_components.pawfit_cn.dawarich import async_validate_dawarich

    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    session = async_get_clientsession(hass)
    register_dawarich(aioclient_mock)
    assert (
        await async_validate_dawarich(session, DAWARICH_URL + "/api/v1", "k")
        == DAWARICH_URL
    )
    aioclient_mock.get(
        "https://unreachable.example/api/v1/health",
        exc=aiohttp.ClientConnectionError("down"),
    )
    with pytest.raises(DawarichConnectError):
        await async_validate_dawarich(session, "https://unreachable.example", "k")
    aioclient_mock.clear_requests()
    register_dawarich(aioclient_mock, me=401)
    with pytest.raises(DawarichAuthError):
        await async_validate_dawarich(session, DAWARICH_URL, "bad")
    aioclient_mock.clear_requests()
    register_dawarich(aioclient_mock, health=503)
    with pytest.raises(DawarichError):
        await async_validate_dawarich(session, DAWARICH_URL, "k")


def test_build_locations_mapping_filters_and_conversion():
    lat, lon = gcj02_to_wgs84(GCJ_LAT, GCJ_LON)
    points = [
        {
            "latitude": lat,
            "longitude": lon,
            "accuracy": 10.1,
            "update_time_ms": 1798700000123,
            "id": 5,
        },
        {"latitude": None, "longitude": 113.9, "update_time_ms": 1798700000000},
        {"latitude": 0.0, "longitude": 0.0, "update_time_ms": 1798700000000},
        {"latitude": lat, "longitude": lon, "update_time_ms": "bad"},
        {
            "latitude": lat,
            "longitude": lon,
            "update_time_ms": 1798700000000,
            "accuracy": True,
        },
        "junk",
    ]
    locations = build_locations(points, "1001")
    assert len(locations) == 2
    first = locations[0]
    assert first["type"] == "Feature"
    assert first["geometry"] == {"type": "Point", "coordinates": [lon, lat]}
    assert first["properties"] == {
        "timestamp": 1798700000,
        "device_id": "pawfit-cn-1001",
        "horizontal_accuracy": 10.1,
    }
    # Boolean accuracy is dropped, not stored as 1.0.
    assert "horizontal_accuracy" not in locations[1]["properties"]
    assert locations[1]["properties"]["timestamp"] == 1798700000


async def test_unconfigured_entry_makes_no_requests_and_service_errors(
    hass, pawfit, setup_entry
):
    await hass.async_block_till_done()
    assert pawfit.count("listcoordinatezip") == 0
    manager = hass.data[DAWARICH_MANAGERS][setup_entry.entry_id]
    assert manager.config is None
    with pytest.raises(HomeAssistantError, match="not configured"):
        await hass.services.async_call(
            DOMAIN, "sync_dawarich", {}, blocking=True, return_response=True
        )


async def test_options_flow_validates_and_saves(hass, aioclient_mock):
    entry = make_entry()
    entry.add_to_hass(hass)
    register_dawarich(aioclient_mock)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form" and result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_DAWARICH_URL: DAWARICH_URL + "/api/v1/",
            CONF_DAWARICH_API_KEY: "test-key",
        },
    )
    assert result["type"] == "create_entry"
    assert entry.options == {
        CONF_DAWARICH_URL: DAWARICH_URL,
        CONF_DAWARICH_API_KEY: "test-key",
    }


async def test_options_flow_rejects_bad_key_incomplete_and_empty_disables(
    hass, aioclient_mock
):
    entry = make_entry()
    entry.add_to_hass(hass)
    register_dawarich(aioclient_mock, me=401)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_DAWARICH_URL: DAWARICH_URL, CONF_DAWARICH_API_KEY: "bad"},
    )
    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_DAWARICH_URL: DAWARICH_URL, CONF_DAWARICH_API_KEY: ""},
    )
    assert result["errors"] == {"base": "incomplete"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_DAWARICH_URL: "not a url", CONF_DAWARICH_API_KEY: "k"},
    )
    assert result["errors"] == {"base": "invalid_url"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_DAWARICH_URL: "", CONF_DAWARICH_API_KEY: ""},
    )
    assert result["type"] == "create_entry"
    assert entry.options == {CONF_DAWARICH_URL: "", CONF_DAWARICH_API_KEY: ""}


async def test_options_flow_cannot_connect(hass, aioclient_mock):
    entry = make_entry()
    entry.add_to_hass(hass)
    aioclient_mock.get(
        f"{DAWARICH_URL}/api/v1/health", exc=aiohttp.ClientConnectionError("down")
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_DAWARICH_URL: DAWARICH_URL, CONF_DAWARICH_API_KEY: "k"},
    )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_initial_setup_backfills_seven_days_and_enables_auto_sync(
    hass, freezer, pawfit, aioclient_mock
):
    now_ms = int(time.time() * 1000)
    point_ms = now_ms - 3 * 3_600_000
    pawfit.zip_points["1001"] = [
        sample_point(point_ms),
        {"latitude": GCJ_LAT, "longitude": GCJ_LON, "updateTime": None},
    ]
    entry = await setup_with_dawarich(hass, pawfit, aioclient_mock)
    manager = hass.data[DAWARICH_MANAGERS][entry.entry_id]

    queries_1001 = [q for q in pawfit.coordinate_queries if q["tracker"] == "1001"]
    queries_1002 = [q for q in pawfit.coordinate_queries if q["tracker"] == "1002"]
    assert len(queries_1001) == len(queries_1002) == 8  # 7 x 24h backfill + 1h auto
    assert all(q["sign"] == "TOM-SIGN" for q in queries_1001)
    assert all(q["sign"] == "GIN-SIGN" for q in queries_1002)
    starts = sorted(int(q["start"]) for q in queries_1001)
    ends = sorted(int(q["end"]) for q in queries_1001)
    # Backfill covers [now - 7 days, now] in contiguous 24 h chunks.
    assert abs(ends[-1] - now_ms) < 5_000
    assert abs((ends[-1] - starts[0]) - 7 * 24 * 3_600_000) < 5_000
    assert manager._state["backfill_done"] is True
    assert manager._state["last_error"] is None

    posted = posted_locations(aioclient_mock)
    assert len(posted) == 1
    data, headers = posted[0]
    assert headers["Authorization"] == "Bearer test-key"
    locations = data["locations"]
    assert len(locations) == 1
    w_lat, w_lng = gcj02_to_wgs84(GCJ_LAT, GCJ_LON)
    props = locations[0]["properties"]
    assert locations[0]["geometry"]["coordinates"] == pytest.approx([w_lng, w_lat])
    assert props["timestamp"] == point_ms // 1000
    assert props["device_id"] == "pawfit-cn-1001"
    assert props["horizontal_accuracy"] == 10.1

    # 15 minutes later only the rolling 1-hour window is requested.
    pawfit.coordinate_queries.clear()
    aioclient_mock.mock_calls.clear()
    freezer.tick(15 * 60)
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    window_queries = [q for q in pawfit.coordinate_queries if q["tracker"] == "1001"]
    assert len(window_queries) == 1
    later_ms = int(time.time() * 1000)
    assert int(window_queries[0]["end"]) - int(window_queries[0]["start"]) == 3_600_000
    assert abs(int(window_queries[0]["end"]) - later_ms) < 5_000


async def test_backfill_resumes_after_failure(hass, freezer, pawfit, aioclient_mock):
    pawfit.fail_coordinates = True
    entry = await setup_with_dawarich(hass, pawfit, aioclient_mock)
    manager = hass.data[DAWARICH_MANAGERS][entry.entry_id]
    assert manager._state["backfill_done"] is False
    assert manager._state["backfill_cursor"] == manager._state["backfill_start"]
    assert manager._state["last_error"] is not None
    first_queries = len(pawfit.coordinate_queries)
    assert first_queries > 0
    pawfit.fail_coordinates = False
    pawfit.coordinate_queries.clear()
    freezer.tick(15 * 60)
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert manager._state["backfill_done"] is True
    assert len([q for q in pawfit.coordinate_queries if q["tracker"] == "1001"]) >= 8


async def test_manual_sync_range_and_validation(hass, freezer, pawfit, aioclient_mock):
    now_ms = int(time.time() * 1000)
    pawfit.zip_points["1001"] = [sample_point(now_ms - 7_200_000)]
    await setup_with_dawarich(hass, pawfit, aioclient_mock)
    pawfit.coordinate_queries.clear()
    aioclient_mock.mock_calls.clear()
    now = dt_util.utcnow()
    result = await hass.services.async_call(
        DOMAIN,
        "sync_dawarich",
        {"start": (now - timedelta(days=1)).isoformat(), "end": now.isoformat()},
        blocking=True,
        return_response=True,
    )
    assert result["trackers"] == 2
    assert result["fetched"] == 1
    assert result["pushed"] == 1
    assert len([q for q in pawfit.coordinate_queries if q["tracker"] == "1001"]) == 1
    assert len(posted_locations(aioclient_mock)) == 1

    # No fields: default range is now - 7 days .. now.
    pawfit.coordinate_queries.clear()
    result = await hass.services.async_call(
        DOMAIN, "sync_dawarich", {}, blocking=True, return_response=True
    )
    assert result["trackers"] == 2
    q = [q for q in pawfit.coordinate_queries if q["tracker"] == "1001"][0]
    assert int(q["end"]) - int(q["start"]) <= 7 * 24 * 3_600_000

    # Older than 7 days or longer than 7 days is rejected.
    with pytest.raises(HomeAssistantError, match="7 days"):
        await hass.services.async_call(
            DOMAIN,
            "sync_dawarich",
            {
                "start": (now - timedelta(days=7, minutes=1)).isoformat(),
                "end": now.isoformat(),
            },
            blocking=True,
            return_response=True,
        )
    with pytest.raises(HomeAssistantError, match="before end"):
        await hass.services.async_call(
            DOMAIN,
            "sync_dawarich",
            {"start": now.isoformat(), "end": (now - timedelta(hours=1)).isoformat()},
            blocking=True,
            return_response=True,
        )


async def test_auth_rejection_pauses_auto_sync(hass, freezer, pawfit, aioclient_mock):
    now_ms = int(time.time() * 1000)
    pawfit.zip_points["1001"] = [sample_point(now_ms - 60_000)]
    register_dawarich(aioclient_mock, post_points=401)
    await hass.config.async_set_time_zone("Europe/London")
    entry = make_entry(
        options={CONF_DAWARICH_URL: DAWARICH_URL, CONF_DAWARICH_API_KEY: "bad"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    manager = hass.data[DAWARICH_MANAGERS][entry.entry_id]
    assert manager._auth_paused is True
    assert "rejected" in manager._state["last_error"]
    queries = len(pawfit.coordinate_queries)
    freezer.tick(15 * 60)
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(pawfit.coordinate_queries) == queries


async def test_manual_sync_auth_error_surfaces(hass, freezer, pawfit, aioclient_mock):
    now_ms = int(time.time() * 1000)
    pawfit.zip_points["1001"] = [sample_point(now_ms - 60_000)]
    entry = await setup_with_dawarich(hass, pawfit, aioclient_mock)
    # Swap the POST mock for a rejecting one.
    for mock in aioclient_mock._mocks:
        if mock.method.lower() == "post":
            mock.status = 401
    now = dt_util.utcnow()
    with pytest.raises(HomeAssistantError, match="rejected the API key"):
        await hass.services.async_call(
            DOMAIN,
            "sync_dawarich",
            {"start": (now - timedelta(hours=1)).isoformat(), "end": now.isoformat()},
            blocking=True,
            return_response=True,
        )
    manager = hass.data[DAWARICH_MANAGERS][entry.entry_id]
    assert manager._auth_paused is True


async def test_validation_endpoint_status_errors(hass, aioclient_mock):
    from homeassistant.helpers.aiohttp_client import async_get_clientsession
    from custom_components.pawfit_cn.dawarich import async_validate_dawarich

    session = async_get_clientsession(hass)
    aioclient_mock.get(f"{DAWARICH_URL}/api/v1/health", json={"status": "ok"})
    aioclient_mock.get(f"{DAWARICH_URL}/api/v1/users/me", json={}, status=500)
    with pytest.raises(DawarichError):
        await async_validate_dawarich(session, DAWARICH_URL, "k")
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{DAWARICH_URL}/api/v1/health", json={"status": "ok"})
    aioclient_mock.get(f"{DAWARICH_URL}/api/v1/users/me", json={})
    aioclient_mock.get(f"{DAWARICH_URL}/api/v1/points", json=[], status=401)
    with pytest.raises(DawarichAuthError):
        await async_validate_dawarich(session, DAWARICH_URL, "k")
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{DAWARICH_URL}/api/v1/health", json={"status": "ok"})
    aioclient_mock.get(f"{DAWARICH_URL}/api/v1/users/me", json={})
    aioclient_mock.get(f"{DAWARICH_URL}/api/v1/points", json=[], status=500)
    with pytest.raises(DawarichError):
        await async_validate_dawarich(session, DAWARICH_URL, "k")


def test_build_locations_bad_values_are_dropped():
    good = {
        "latitude": 22.5,
        "longitude": 113.9,
        "update_time_ms": 1_798_700_000_000,
    }
    points = [
        {"latitude": "bad", "longitude": 113.9, "update_time_ms": 1},
        {"latitude": 91.0, "longitude": 113.9, "update_time_ms": 1},
        {**good, "update_time_ms": None},
        {**good, "update_time_ms": True},
        {**good, "update_time_ms": -5},
        {**good, "update_time_ms": 500},
        {**good, "accuracy": "bad"},
        {**good, "accuracy": 10_000_001},
        good,
    ]
    locations = build_locations(points, "1001")
    assert len(locations) == 3
    assert all("horizontal_accuracy" not in loc["properties"] for loc in locations)
    assert locations[-1]["geometry"]["coordinates"] == [113.9, 22.5]


async def test_push_locations_http_and_connection_errors(hass, aioclient_mock):
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    session = async_get_clientsession(hass)
    locations = build_locations(
        [{"latitude": 22.5, "longitude": 113.9, "update_time_ms": 1_798_700_000_000}],
        "1001",
    )
    aioclient_mock.post(f"{DAWARICH_URL}/api/v1/points", json={}, status=500)
    with pytest.raises(DawarichError):
        await async_push_locations(session, DAWARICH_URL, "k", locations)
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        f"{DAWARICH_URL}/api/v1/points", exc=aiohttp.ClientConnectionError("down")
    )
    with pytest.raises(DawarichConnectError):
        await async_push_locations(session, DAWARICH_URL, "k", locations)


@pytest.mark.parametrize(
    "err,expected",
    [
        (DawarichAuthError("x"), "Dawarich rejected the API key"),
        (DawarichConnectError("x"), "Cannot connect to Dawarich"),
        (DawarichInvalidUrlError("x"), "Dawarich returned an unexpected response"),
        (PawfitAuthenticationError("x"), "Pawfit rejected the credentials"),
        (ValueError("x"), "Dawarich sync failed"),
    ],
)
def test_safe_error_messages(err, expected):
    assert _safe_error(err) == expected


async def test_tick_records_failure_and_unexpected_errors(
    hass, freezer, pawfit, aioclient_mock, monkeypatch
):
    entry = await setup_with_dawarich(hass, pawfit, aioclient_mock)
    manager = hass.data[DAWARICH_MANAGERS][entry.entry_id]
    await manager._record_result(
        {"ok": False, "fetched": 0, "pushed": 0, "error": None}
    )
    assert manager._state["last_error"] == "Dawarich sync failed"
    manager._state["backfill_done"] = False

    async def boom(cfg, now):
        raise RuntimeError("boom")

    monkeypatch.setattr(manager, "_async_backfill", boom)
    await manager._async_tick()
    assert manager._state["last_error"] == "Dawarich sync failed"


async def test_auto_sync_expands_window_after_a_gap(
    hass, freezer, pawfit, aioclient_mock
):
    entry = await setup_with_dawarich(hass, pawfit, aioclient_mock)
    assert entry.entry_id in hass.data[DAWARICH_MANAGERS]
    pawfit.coordinate_queries.clear()
    freezer.tick(3 * 3600)
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    queries = [q for q in pawfit.coordinate_queries if q["tracker"] == "1001"]
    assert queries
    assert any(int(q["end"]) - int(q["start"]) > 2 * 3600 * 1000 for q in queries)


async def test_manual_sync_failure_and_unloading_branches(
    hass, freezer, pawfit, aioclient_mock, monkeypatch
):
    entry = await setup_with_dawarich(hass, pawfit, aioclient_mock)
    manager = hass.data[DAWARICH_MANAGERS][entry.entry_id]
    now = dt_util.utcnow()

    async def failing(cfg, start, end, retries=1):
        return {"ok": False, "fetched": 0, "pushed": 0, "error": "boom"}

    monkeypatch.setattr(manager, "_async_sync_range", failing)
    with pytest.raises(HomeAssistantError, match="boom"):
        await manager.async_manual_sync(now - timedelta(hours=1), now)
    manager._stopped = True
    with pytest.raises(HomeAssistantError, match="unloading"):
        await manager.async_manual_sync(now - timedelta(hours=1), now)
    manager._stopped = False


async def test_manual_sync_unconfigured_manager(hass, setup_entry):
    manager = hass.data[DAWARICH_MANAGERS][setup_entry.entry_id]
    now = dt_util.utcnow()
    with pytest.raises(HomeAssistantError, match="not configured"):
        await manager.async_manual_sync(now, now)


async def test_shutdown_cancels_running_tick(
    hass, freezer, pawfit, aioclient_mock, monkeypatch
):
    entry = await setup_with_dawarich(hass, pawfit, aioclient_mock)
    manager = hass.data[DAWARICH_MANAGERS][entry.entry_id]
    started = asyncio.Event()

    async def hang(cfg, now):
        started.set()
        await asyncio.sleep(3600)
        return True

    monkeypatch.setattr(manager, "_async_backfill", hang)
    manager._state["backfill_done"] = False
    manager._schedule_tick()
    await started.wait()
    manager._schedule_tick()  # already running: ignored
    await manager.async_shutdown()
    assert manager._tick_task is None
    manager._schedule_tick()  # stopped: ignored


async def test_service_naive_and_future_times(hass, freezer, pawfit, aioclient_mock):
    now_ms = int(time.time() * 1000)
    pawfit.zip_points["1001"] = [sample_point(now_ms - 60_000)]
    entry = await setup_with_dawarich(hass, pawfit, aioclient_mock)
    pawfit.coordinate_queries.clear()
    now = dt_util.utcnow()
    # Naive datetimes are treated as HA local time; a future end is clamped.
    result = await hass.services.async_call(
        DOMAIN,
        "sync_dawarich",
        {
            "start": (now - timedelta(hours=1)).replace(tzinfo=None).isoformat(),
            "end": (now + timedelta(hours=2)).replace(tzinfo=None).isoformat(),
        },
        blocking=True,
        return_response=True,
    )
    assert result["trackers"] == 2
    q = [q for q in pawfit.coordinate_queries if q["tracker"] == "1001"][-1]
    assert abs(int(q["end"]) - int(time.time() * 1000)) < 60_000
    # Without return_response the handler returns None.
    await hass.services.async_call(
        DOMAIN,
        "sync_dawarich",
        {"start": (now - timedelta(hours=1)).isoformat(), "end": now.isoformat()},
        blocking=True,
    )
    manager = hass.data[DAWARICH_MANAGERS][entry.entry_id]
    assert manager.config is not None


async def test_options_update_reloads_entry(hass, freezer, pawfit, aioclient_mock):
    entry = await setup_with_dawarich(hass, pawfit, aioclient_mock)
    old_manager = hass.data[DAWARICH_MANAGERS][entry.entry_id]
    hass.config_entries.async_update_entry(
        entry,
        options={
            CONF_DAWARICH_URL: DAWARICH_URL,
            CONF_DAWARICH_API_KEY: "new-key",
        },
    )
    await hass.async_block_till_done()
    new_manager = hass.data[DAWARICH_MANAGERS][entry.entry_id]
    assert new_manager is not old_manager
    assert new_manager.config == (DAWARICH_URL, "new-key")


async def test_options_flow_invalid_response(hass, aioclient_mock):
    entry = make_entry()
    entry.add_to_hass(hass)
    aioclient_mock.get(f"{DAWARICH_URL}/api/v1/health", json={"status": "ok"})
    aioclient_mock.get(f"{DAWARICH_URL}/api/v1/users/me", json={"id": 1})
    aioclient_mock.get(f"{DAWARICH_URL}/api/v1/points", json=[], status=500)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_DAWARICH_URL: DAWARICH_URL, CONF_DAWARICH_API_KEY: "k"},
    )
    assert result["errors"] == {"base": "invalid_response"}


async def _sync_button_entity_id(hass):
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    entries = [
        entry
        for entry in registry.entities.values()
        if entry.platform == DOMAIN and entry.unique_id.endswith("_sync_dawarich")
    ]
    assert len(entries) == 1
    return entries[0].entity_id


async def test_sync_button_unavailable_when_not_configured(hass, setup_entry):
    entity_id = await _sync_button_entity_id(hass)
    assert hass.states.get(entity_id).state == "unavailable"


async def test_sync_button_runs_manual_sync(hass, freezer, pawfit, aioclient_mock):
    now_ms = int(time.time() * 1000)
    pawfit.zip_points["1001"] = [sample_point(now_ms - 60_000)]
    entry = await setup_with_dawarich(hass, pawfit, aioclient_mock)
    entity_id = await _sync_button_entity_id(hass)
    state = hass.states.get(entity_id)
    assert state.state != "unavailable"
    pawfit.coordinate_queries.clear()
    aioclient_mock.mock_calls.clear()
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id}, blocking=True
    )
    await hass.async_block_till_done()
    assert [q for q in pawfit.coordinate_queries if q["tracker"] == "1001"]
    assert posted_locations(aioclient_mock)
    assert entry.entry_id in hass.data[DAWARICH_MANAGERS]
