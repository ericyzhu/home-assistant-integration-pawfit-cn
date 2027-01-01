"""The Pawfit integration."""

import logging
from datetime import timedelta

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .pawfit_api import PawfitApiClient
from .device_tracker import PawfitDataUpdateCoordinator
from .dawarich import DawarichSyncManager, migrate_legacy_options
from .const import (
    DAWARICH_MANAGERS,
    DAWARICH_MAX_RANGE_SECONDS,
    DOMAIN,
    SERVICE_SYNC_DAWARICH,
    VERSION,
)
from .exceptions import PawfitAuthenticationError, PawfitError


_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
SERVICE_SYNC_DAWARICH_SCHEMA = vol.Schema(
    {
        vol.Optional("start"): cv.datetime,
        vol.Optional("end"): cv.datetime,
    }
)


async def _async_handle_sync_dawarich(call):
    """Sync an explicit (at most 7-day) range to Dawarich."""
    managers = call.hass.data.get(DAWARICH_MANAGERS) or {}
    manager = next((m for m in managers.values() if m.has_config), None)
    if manager is None:
        raise HomeAssistantError("Dawarich sync is not configured")
    now = dt_util.utcnow()
    end = call.data.get("end") or now
    start = call.data.get("start") or (
        end - timedelta(seconds=DAWARICH_MAX_RANGE_SECONDS)
    )
    if start.tzinfo is None:
        start = start.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    if end.tzinfo is None:
        end = end.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    start = dt_util.as_utc(start)
    end = dt_util.as_utc(end)
    if end > now:
        end = now
    if start >= end:
        raise HomeAssistantError("Start time must be before end time")
    if start < now - timedelta(seconds=DAWARICH_MAX_RANGE_SECONDS):
        raise HomeAssistantError(
            "Dawarich only provides track data for the last 7 days"
        )
    result = await manager.async_manual_sync(start, end)
    if getattr(call, "return_response", False):
        return result
    return None


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when its options (e.g. Dawarich settings) change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Pawfit from a config entry."""
    # Consume the flow's authenticated client exactly once. Tokens remain in
    # memory only; ordinary restarts/reloads create a fresh client and log in.
    pending = hass.data.pop(f"{DOMAIN}_pending_client", None)
    handoff_reason = "absent" if pending is None else "mismatch"
    if (
        pending is not None
        and pending[0] == {k: entry.data[k] for k in ("username", "password")}
        and pending[1] == str(entry.data.get("userId"))
    ):
        handoff_reason = "reused"
        client = pending[2]
        client.set_auth_context("entry_setup")
        client.log_session_reused()
    else:
        client = PawfitApiClient(
            entry.data["username"],
            entry.data["password"],
            async_get_clientsession(hass),
            now_fn=dt_util.now,
            auth_context="entry_setup",
        )

    _LOGGER.info(
        "Pawfit diagnostic: stage=session_handoff outcome=%s client=%s version=%s",
        handoff_reason,
        client.diagnostic_id,
        VERSION,
    )

    # Get trackers and create coordinator
    try:
        trackers = await client.async_get_trackers()
    except PawfitAuthenticationError:
        raise ConfigEntryAuthFailed("Pawfit credentials were rejected") from None
    except PawfitError:
        raise ConfigEntryNotReady("Pawfit account data is unavailable") from None
    if not trackers:
        raise ConfigEntryNotReady("No trackers were returned by Pawfit")
    coordinator = PawfitDataUpdateCoordinator(hass, client, trackers)

    # Start the coordinator to begin polling
    await coordinator.async_config_entry_first_refresh()

    # Shared-account records (listpetinvitee) carry no model; the location
    # records do ("model": "TR42"), so backfill it before the platforms read it.
    data = coordinator.data if isinstance(coordinator.data, dict) else {}
    for tracker in trackers:
        record = data.get(str(tracker["tracker_id"]))
        raw = record.get("_raw") if isinstance(record, dict) else None
        model = raw.get("model") if isinstance(raw, dict) else None
        if isinstance(model, str) and tracker.get("model") in (None, "Unknown"):
            tracker["model"] = model

    # Store coordinator in hass.data for platforms to use
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    # Old account-level Dawarich options apply once to the devices present now.
    migrate_legacy_options(hass, entry, trackers)

    # Create the sync manager before platforms so entities can see it.
    manager = DawarichSyncManager(hass, entry, coordinator)
    hass.data.setdefault(DAWARICH_MANAGERS, {})[entry.entry_id] = manager
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    # Forward the config entry setup to multiple platforms
    try:
        await hass.config_entries.async_forward_entry_setups(
            entry, ["device_tracker", "binary_sensor", "sensor", "switch", "button"]
        )
    except Exception:
        (hass.data.get(DAWARICH_MANAGERS) or {}).pop(entry.entry_id, None)
        await manager.async_shutdown()
        await coordinator.async_shutdown()
        hass.data[DOMAIN].pop(entry.entry_id, None)
        raise

    _cleanup_legacy_entities(hass, entry)
    await manager.async_start()
    return True


def _cleanup_legacy_entities(hass, entry):
    """Drop removed Locate entities and the old account-level device."""
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    entity_registry = er.async_get(hass)
    locate = entity_registry.async_get_entity_id(
        "button", DOMAIN, f"{entry.entry_id}_locate"
    )
    if locate:
        entity_registry.async_remove(locate)

    locating = entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{entry.entry_id}_locating"
    )
    if locating:
        entity_registry.async_remove(locating)

    sync = entity_registry.async_get_entity_id(
        "button", DOMAIN, f"{entry.entry_id}_sync_dawarich"
    )
    if sync:
        sync_entry = entity_registry.async_get(sync)
        if sync_entry is not None and sync_entry.device_id:
            entity_registry.async_update_entity(sync, device_id=None)

    device_registry = dr.async_get(hass)
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    if device is not None and not er.async_entries_for_device(
        entity_registry, device.id
    ):
        device_registry.async_remove_device(device.id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(
        entry, ["device_tracker", "binary_sensor", "sensor", "switch", "button"]
    )
    if unload_ok:
        manager = (hass.data.get(DAWARICH_MANAGERS) or {}).pop(entry.entry_id, None)
        if manager is not None:
            await manager.async_shutdown()
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_shutdown()
    return unload_ok


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the Pawfit integration (empty for UI-only)."""
    if not hass.services.has_service(DOMAIN, SERVICE_SYNC_DAWARICH):
        hass.services.async_register(
            DOMAIN,
            SERVICE_SYNC_DAWARICH,
            _async_handle_sync_dawarich,
            schema=SERVICE_SYNC_DAWARICH_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    return True
