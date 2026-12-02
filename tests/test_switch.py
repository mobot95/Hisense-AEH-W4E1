"""Switch setup and cleanup of retired entities."""

from types import SimpleNamespace

import pytest
from homeassistant.components.switch import SwitchEntityDescription

from custom_components.aeh_w4e1 import switch
from custom_components.aeh_w4e1.const import DOMAIN
from custom_components.aeh_w4e1.device import AehW4e1Device, DeviceConfig


@pytest.mark.parametrize("key,on_value", [("t_backlight", 0), ("t_display_power", 1), ("t_run_mode", 1)])
def test_switch_state_requires_a_property_value(key, on_value):
    entry = SimpleNamespace(entry_id="test-entry")
    device = AehW4e1Device(DeviceConfig("Test AC", "192.0.2.10", "SYNTHETIC_LAN_KEY", 1))
    entity = switch.AehW4e1Switch(entry, device, SwitchEntityDescription(key=key))

    assert entity.is_on is None
    assert entity.state is None
    device.handle_property_update({"seq_no": 1, "data": {"name": key, "value": on_value}})
    assert entity.is_on is True
    device.handle_property_update({"seq_no": 2, "data": {"name": key, "value": 1 - on_value}})
    assert entity.is_on is False


async def test_switch_setup_removes_only_the_retired_quiet_switch(monkeypatch):
    entry = SimpleNamespace(entry_id="test-entry")
    device = AehW4e1Device(DeviceConfig("Test AC", "192.0.2.10", "SYNTHETIC_LAN_KEY", 1))
    removed = []
    added = []
    old_quiet = SimpleNamespace(
        domain="switch", platform=DOMAIN, unique_id="old-key-t_fan_mute", entity_id="switch.renamed"
    )
    backlight = SimpleNamespace(
        domain="switch", platform=DOMAIN, unique_id="key-t_backlight", entity_id="switch.backlight"
    )

    def get_entries(config_entry_id):
        assert config_entry_id == entry.entry_id
        return [old_quiet, backlight]

    registry = SimpleNamespace(
        entities=SimpleNamespace(get_entries_for_config_entry_id=get_entries),
        async_remove=removed.append,
    )
    monkeypatch.setattr(switch, "async_get_device", lambda *_: device)
    monkeypatch.setattr(switch.er, "async_get", lambda _: registry)

    await switch.async_setup_entry(object(), entry, added.extend)

    assert removed == ["switch.renamed"]
    assert {entity.entity_description.key for entity in added} == {
        "t_backlight", "t_display_power", "t_run_mode"
    }
    assert all(not entity.entity_registry_enabled_default for entity in added)
