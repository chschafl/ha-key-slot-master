"""Fires when the lock reports that this slot's PIN was used at the keypad."""

from __future__ import annotations

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import KeySlotConfigEntry
from .const import CODE_USED_EVENT_TYPES
from .entity import KeySlotEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KeySlotConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([KeySlotCodeUsed(entry.runtime_data, entry.title, "code_used")])


class KeySlotCodeUsed(KeySlotEntity, EventEntity):
    """``unlocked`` / ``locked`` each time the lock reports this slot's PIN.

    This is what the lock says happened, so it fires whatever the slot's
    desired state is, and only for reports that name the slot. Codes used
    while Home Assistant was not running are not replayed.
    """

    _attr_event_types = CODE_USED_EVENT_TYPES

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.backend.async_subscribe_code_used(self._handle_code_used)
        )

    @callback
    def _handle_code_used(self, event_type: str) -> None:
        self._trigger_event(event_type)
        self.async_write_ha_state()
