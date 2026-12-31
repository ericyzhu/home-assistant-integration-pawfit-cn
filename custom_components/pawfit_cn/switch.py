"""Pawfit Find/Light/Alarm switches, driven by the reported 10-minute timer."""

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import callback

from .const import DOMAIN
from .helpers import mode_remaining


class PawfitModeSwitch(SwitchEntity):
    mode = "find"
    mode_icon = "mdi:crosshairs-gps"
    _attr_has_entity_name = True

    def __init__(self, tracker, coordinator):
        self._coordinator = coordinator
        self._tracker_id = tracker["tracker_id"]
        self._attr_translation_key = f"{self.mode}_mode"
        self._attr_unique_id = f"{tracker['petId']}_{self.mode}_mode_switch"
        self._attr_icon = self.mode_icon
        self._attr_device_info = {
            "identifiers": {(DOMAIN, str(self._tracker_id))},
            "name": tracker["name"],
            "model": tracker.get("model", "Unknown"),
        }

    @property
    def available(self):
        return self._coordinator.tracker_available(self._tracker_id)

    @property
    def is_on(self):
        data = (self._coordinator.data or {}).get(str(self._tracker_id), {})
        return mode_remaining(data.get(f"{self.mode}_timer")) > 0

    async def async_turn_on(self, **kwargs):
        await self._coordinator.async_set_mode(self._tracker_id, self.mode, True)

    async def async_turn_off(self, **kwargs):
        await self._coordinator.async_set_mode(self._tracker_id, self.mode, False)

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(
            self._coordinator.async_add_listener(self._handle_coordinator_update)
        )

    @callback
    def _handle_coordinator_update(self):
        self.async_write_ha_state()


class PawfitFindModeSwitch(PawfitModeSwitch):
    mode = "find"


class PawfitLightModeSwitch(PawfitModeSwitch):
    mode = "light"
    mode_icon = "mdi:flashlight"


class PawfitAlarmModeSwitch(PawfitModeSwitch):
    mode = "alarm"
    mode_icon = "mdi:alarm-light"


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    entities = []
    for tracker in coordinator.trackers:
        entities.extend(
            cls(tracker, coordinator)
            for cls in (
                PawfitFindModeSwitch,
                PawfitLightModeSwitch,
                PawfitAlarmModeSwitch,
            )
        )
    async_add_entities(entities)
