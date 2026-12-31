"""Pawfit Locate button; ordinary refreshes never switch to fast polling."""

from homeassistant.components.button import ButtonEntity

from .const import DOMAIN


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


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([PawfitLocateButton(coordinator, entry.entry_id)])
