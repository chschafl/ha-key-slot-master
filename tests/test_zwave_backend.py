"""ZWaveLockBackend against a stand-in Z-Wave JS node."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.key_slot_master.zwave import (
    STATUS_AVAILABLE,
    STATUS_ENABLED,
    LockSlotState,
    LockUnavailableError,
    ZWaveLockBackend,
    code_used_event_type,
)

RESOLVE = "homeassistant.components.zwave_js.helpers.async_get_node_from_entity_id"


def _value(node_id: int, prop: str, slot: int, value):
    return SimpleNamespace(
        command_class=99,
        property_=prop,
        property_key=slot,
        value=value,
        metadata=SimpleNamespace(label=f"User Code ({slot})"),
        value_id=f"{node_id}-99-0-{prop}-{slot}",
    )


class FakeNode:
    def __init__(self, node_id: int = 7, slots: int = 5) -> None:
        self.node_id = node_id
        self.values = {}
        for slot in range(1, slots + 1):
            for prop, val in (("userIdStatus", STATUS_AVAILABLE), ("userCode", "")):
                v = _value(node_id, prop, slot, val)
                self.values[v.value_id] = v
        self.listeners = []
        self.async_invoke_cc_api = AsyncMock()

    def set_slot(self, slot: int, status: int, code: str) -> None:
        self.values[f"{self.node_id}-99-0-userIdStatus-{slot}"].value = status
        self.values[f"{self.node_id}-99-0-userCode-{slot}"].value = code

    def on(self, event, cb):
        assert event == "value updated"
        self.listeners.append(cb)
        return lambda: self.listeners.remove(cb)

    def emit(self, value) -> None:
        for cb in list(self.listeners):
            cb({"value": value})


@pytest.fixture
def lock_entry(hass: HomeAssistant) -> er.RegistryEntry:
    hass.config.components.add("zwave_js")
    return er.async_get(hass).async_get_or_create(
        "lock", "zwave_js", "home-7-98-0", suggested_object_id="backdoor_lock"
    )


async def test_reads_slot_from_value_cache(hass, lock_entry):
    node = FakeNode()
    node.set_slot(3, STATUS_ENABLED, "1234")
    backend = ZWaveLockBackend(hass, lock_entry.id, 3)
    with patch(RESOLVE, return_value=node):
        assert backend.read() == LockSlotState(STATUS_ENABLED, "1234")
        assert backend.max_slot() == 5
    assert node.async_invoke_cc_api.await_count == 0  # cache only, no radio


async def test_follows_entity_renames(hass, lock_entry):
    backend = ZWaveLockBackend(hass, lock_entry.id, 3)
    er.async_get(hass).async_update_entity(lock_entry.entity_id, new_entity_id="lock.front")
    assert backend.entity_id == "lock.front"


async def test_masked_and_empty_codes(hass):
    assert LockSlotState(STATUS_ENABLED, "****").masked
    assert LockSlotState(STATUS_ENABLED, None).masked
    assert not LockSlotState(STATUS_ENABLED, "1234").masked
    assert not LockSlotState(None, None).known


async def test_missing_slot_raises(hass, lock_entry):
    backend = ZWaveLockBackend(hass, lock_entry.id, 9)
    with patch(RESOLVE, return_value=FakeNode()), pytest.raises(LockUnavailableError):
        backend.read()


async def test_unresolvable_node_raises(hass, lock_entry):
    backend = ZWaveLockBackend(hass, lock_entry.id, 3)
    with patch(RESOLVE, side_effect=ValueError("not loaded")), pytest.raises(LockUnavailableError):
        backend.read()


async def test_deleted_lock_raises(hass, lock_entry):
    backend = ZWaveLockBackend(hass, lock_entry.id, 3)
    er.async_get(hass).async_remove(lock_entry.entity_id)
    with pytest.raises(LockUnavailableError):
        backend.read()


async def test_subscription_filters_to_this_slot(hass, lock_entry):
    node = FakeNode()
    backend = ZWaveLockBackend(hass, lock_entry.id, 3)
    calls = []
    with patch(RESOLVE, return_value=node):
        backend.async_ensure_node()
        unsub = backend.async_subscribe(lambda: calls.append(1))
        node.emit(node.values["7-99-0-userCode-3"])
        node.emit(node.values["7-99-0-userIdStatus-3"])
        node.emit(node.values["7-99-0-userCode-4"])  # other slot
        node.emit(SimpleNamespace(command_class=98, property_="currentMode", property_key=None))
        assert len(calls) == 2
        unsub()
        assert node.listeners == []


async def test_rebinds_after_zwave_reload(hass, lock_entry):
    old, new = FakeNode(), FakeNode()
    backend = ZWaveLockBackend(hass, lock_entry.id, 3)
    calls = []
    backend.async_subscribe(lambda: calls.append(1))
    with patch(RESOLVE, return_value=old):
        backend.async_ensure_node()
    with patch(RESOLVE, return_value=new):
        backend.async_ensure_node()
    assert old.listeners == [] and len(new.listeners) == 1
    new.emit(new.values["7-99-0-userCode-3"])
    assert calls == [1]


async def test_refresh_queries_the_lock(hass, lock_entry):
    node = FakeNode()
    backend = ZWaveLockBackend(hass, lock_entry.id, 3)
    with patch(RESOLVE, return_value=node):
        await backend.async_refresh()
    node.async_invoke_cc_api.assert_awaited_once_with(99, "get", 3, wait_for_result=True)


async def test_writes_use_zwave_js_services(hass, lock_entry):
    set_calls = async_mock_service(hass, "zwave_js", "set_lock_usercode")
    clear_calls = async_mock_service(hass, "zwave_js", "clear_lock_usercode")
    backend = ZWaveLockBackend(hass, lock_entry.id, 3)
    await backend.async_set_code("4711")
    await backend.async_clear()
    assert set_calls[0].data == {
        "entity_id": "lock.backdoor_lock",
        "code_slot": 3,
        "usercode": "4711",
    }
    assert clear_calls[0].data == {"entity_id": "lock.backdoor_lock", "code_slot": 3}


# ── Keypad use ────────────────────────────────────────────────────────


def _notification(device_id: str, event: int, parameters, **overrides) -> dict:
    """A zwave_js_notification event as Home Assistant fires it for a lock."""
    return {
        "domain": "zwave_js",
        "node_id": 7,
        "endpoint": 0,
        "device_id": device_id,
        "command_class": 113,
        "command_class_name": "Notification",
        "label": "Access Control",
        "type": 6,
        "event": event,
        "event_label": "Keypad unlock operation",
        "parameters": parameters,
        **overrides,
    }


@pytest.mark.parametrize(
    ("event", "parameters", "expected"),
    [
        (0x06, {"userId": 3}, "unlocked"),  # Keypad unlock operation
        (0x05, {"userId": 3}, "locked"),  # Keypad lock operation
        (0x22, {"user ID": 3}, "unlocked"),  # Unlock operation with User Code
        (0x21, {"user ID": 3}, "locked"),  # Lock operation with User Code
        (0x06, {"userId": "3"}, "unlocked"),
        (0x06, {"userId": 4}, None),  # another slot
        (0x06, {"userId": 0}, None),  # master code / one-touch locking
        (0x06, {}, None),
        (0x06, None, None),
        (0x06, {"userId": "abc"}, None),
        (0x04, None, None),  # RF unlock operation (from Home Assistant)
        (0x02, None, None),  # Manual unlock operation (thumb turn, key)
    ],
)
def test_code_used_event_type(event, parameters, expected):
    assert code_used_event_type(_notification("dev", event, parameters), 3) == expected


def test_code_used_ignores_other_notifications():
    other_type = _notification("dev", 0x06, {"userId": 3}, type=7)  # Home Security
    assert code_used_event_type(other_type, 3) is None
    entry_control = _notification("dev", 0x06, {"userId": 3}, command_class=111)
    assert code_used_event_type(entry_control, 3) is None


async def test_code_used_subscription(hass, lock_entry):
    zwave_entry = MockConfigEntry(domain="zwave_js")
    zwave_entry.add_to_hass(hass)
    devices = dr.async_get(hass)
    lock_device = devices.async_get_or_create(
        config_entry_id=zwave_entry.entry_id, identifiers={("zwave_js", "home-7")}
    )
    other_device = devices.async_get_or_create(
        config_entry_id=zwave_entry.entry_id, identifiers={("zwave_js", "home-8")}
    )
    er.async_get(hass).async_update_entity(lock_entry.entity_id, device_id=lock_device.id)

    backend = ZWaveLockBackend(hass, lock_entry.id, 3)
    used = []
    unsub = backend.async_subscribe_code_used(used.append)
    for device_id, event, parameters in (
        (lock_device.id, 0x06, {"userId": 3}),
        (lock_device.id, 0x06, {"userId": 4}),  # another slot on the same lock
        (other_device.id, 0x06, {"userId": 3}),  # slot 3 on another lock
        (lock_device.id, 0x05, {"userId": 3}),
    ):
        hass.bus.async_fire("zwave_js_notification", _notification(device_id, event, parameters))
    await hass.async_block_till_done()
    assert used == ["unlocked", "locked"]

    unsub()
    hass.bus.async_fire("zwave_js_notification", _notification(lock_device.id, 0x06, {"userId": 3}))
    await hass.async_block_till_done()
    assert used == ["unlocked", "locked"]


async def test_keypad_use_reaches_the_event_entity(hass, lock_entry):
    """End to end: a zwave_js_notification for slot 3 fires the slot's event entity."""
    from custom_components.key_slot_master.const import (
        CONF_LOCK_ENTITY_ID,
        CONF_LOCK_REGISTRY_ID,
        CONF_SLOT,
        DOMAIN,
    )

    zwave_entry = MockConfigEntry(domain="zwave_js")
    zwave_entry.add_to_hass(hass)
    lock_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=zwave_entry.entry_id, identifiers={("zwave_js", "home-7")}
    )
    er.async_get(hass).async_update_entity(lock_entry.entity_id, device_id=lock_device.id)
    node = FakeNode()
    node.set_slot(3, STATUS_ENABLED, "1234")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Backdoor slot 3",
        data={
            CONF_LOCK_ENTITY_ID: lock_entry.entity_id,
            CONF_LOCK_REGISTRY_ID: lock_entry.id,
            CONF_SLOT: 3,
        },
    )
    entry.add_to_hass(hass)
    with patch(RESOLVE, return_value=node):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert hass.states.get("event.backdoor_slot_3_code_used").state == "unknown"

        hass.bus.async_fire(
            "zwave_js_notification", _notification(lock_device.id, 6, {"userId": 3})
        )
        await hass.async_block_till_done()

    state = hass.states.get("event.backdoor_slot_3_code_used")
    assert state.state not in ("unknown", "unavailable")
    assert state.attributes["event_type"] == "unlocked"
