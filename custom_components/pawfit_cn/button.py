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


class PawfitDawarichSyncButton(ButtonEntity):
    """Run a manual 7-day Pawfit track export to Dawarich."""

    _attr_icon = "mdi:cloud-upload"
    _attr_has_entity_name = True
    _attr_translation_key = "sync_dawarich"

    def __init__(self, coordinator, entry):
        self._coordinator = coordinator
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_sync_dawarich"

    def _manager(self):
        return (self.hass.data.get(DAWARICH_MANAGERS) or {}).get(self._entry.entry_id)

    @property
    def available(self):
        manager = self._manager()
        return bool(
            self._coordinator.last_update_success
            and manager is not None
            and manager.has_config
        )

    async def async_press(self):
        manager = self._manager()
        if manager is None or not manager.has_config:
            raise HomeAssistantError("Dawarich sync is not configured")
        now = dt_util.utcnow()
        await manager.async_manual_sync(
            now - timedelta(seconds=DAWARICH_MAX_RANGE_SECONDS), now
        )


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([PawfitDawarichSyncButton(coordinator, entry)])
