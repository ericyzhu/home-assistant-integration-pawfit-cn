"""Pawfit Locate and Dawarich sync buttons; ordinary refreshes never poll faster."""

from datetime import timedelta

from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .const import (
    DAWARICH_MANAGERS,
    DAWARICH_MAX_RANGE_SECONDS,
    DOMAIN,
)


class PawfitLocateButton(ButtonEntity):
    _attr_icon = "mdi:crosshairs-gps"
    _attr_has_entity_name = True
    _attr_translation_key = "locate"

    def __init__(self, coordinator, entry_id):
        self._coordinator = coordinator
        self._attr_unique_id = f"{entry_id}_locate"

    @property
    def available(self):
        return self._coordinator.last_update_success

    async def async_press(self):
        await self._coordinator.async_locate()

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(
            self._coordinator.async_add_listener(self.async_write_ha_state)
        )


class PawfitDawarichSyncButton(ButtonEntity):
    """Run a manual 7-day Pawfit track export to Dawarich."""

    _attr_icon = "mdi:cloud-upload"
    _attr_has_entity_name = True
    _attr_translation_key = "sync_dawarich"

    def __init__(self, coordinator, entry):
        self._coordinator = coordinator
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_sync_dawarich"
        tracker = coordinator.trackers[0] if coordinator.trackers else None
        if isinstance(tracker, dict):
            self._attr_device_info = {
                "identifiers": {(DOMAIN, str(tracker["tracker_id"]))},
                "name": tracker.get("name") or str(tracker["tracker_id"]),
                "model": tracker.get("model", "Unknown"),
            }

    def _manager(self):
        return (self.hass.data.get(DAWARICH_MANAGERS) or {}).get(self._entry.entry_id)

    @property
    def available(self):
        manager = self._manager()
        return bool(
            self._coordinator.last_update_success
            and manager is not None
            and manager.config is not None
        )

    async def async_press(self):
        manager = self._manager()
        if manager is None or manager.config is None:
            raise HomeAssistantError("Dawarich sync is not configured")
        now = dt_util.utcnow()
        await manager.async_manual_sync(
            now - timedelta(seconds=DAWARICH_MAX_RANGE_SECONDS), now
        )


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            PawfitLocateButton(coordinator, entry.entry_id),
            PawfitDawarichSyncButton(coordinator, entry),
        ]
    )
