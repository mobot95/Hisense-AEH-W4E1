"""Options flow regressions for optional network overrides."""

from ipaddress import ip_network
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import voluptuous as vol

import custom_components.aeh_w4e1 as integration
from custom_components.aeh_w4e1.config_flow import AehW4e1OptionsFlowHandler
from custom_components.aeh_w4e1.const import (
    CONF_KEEPALIVE_INTERVAL,
    CONF_LANIP_KEY,
    CONF_LANIP_KEY_ID,
    CONF_LOCAL_IP,
    CONF_REFRESH_INTERVAL,
    CONF_SCAN_NETWORK,
    CONF_SERVER_PORT,
)
from custom_components.aeh_w4e1.device import AehW4e1Device, DeviceConfig


@pytest.mark.parametrize("overrides", [{}, {CONF_LOCAL_IP: " ", CONF_SCAN_NETWORK: " "}])
async def test_options_can_clear_network_overrides(overrides):
    entry = SimpleNamespace(options={CONF_SCAN_NETWORK: "192.0.2.0/24"})
    flow = AehW4e1OptionsFlowHandler()
    flow.handler = "test-entry"
    flow.hass = SimpleNamespace(config_entries=SimpleNamespace(async_get_known_entry=lambda _: entry))

    form = await flow.async_step_init()
    schema = form["data_schema"]
    optional_fields = {key.schema for key in schema.schema if isinstance(key, vol.Optional)}
    assert {CONF_LOCAL_IP, CONF_SCAN_NETWORK} <= optional_fields

    submitted = schema({
        CONF_SERVER_PORT: 0,
        CONF_REFRESH_INTERVAL: 600,
        CONF_KEEPALIVE_INTERVAL: 10,
        **overrides,
    })
    result = await flow.async_step_init(submitted)

    assert result["type"] == "create_entry"
    assert result["data"][CONF_SCAN_NETWORK] == ""
    assert result["data"][CONF_LOCAL_IP] == ""
    assert flow.automatic_reload


async def test_persisting_an_authenticated_address_keeps_the_runtime(monkeypatch):
    entry = SimpleNamespace(
        entry_id="test-entry",
        options={},
        data={"host": "192.0.2.10", CONF_LANIP_KEY: "SYNTHETIC_LAN_KEY", CONF_LANIP_KEY_ID: 1},
    )
    listeners = []
    entry.add_update_listener = listeners.append
    entry.async_on_unload = lambda _remove: None
    persisted = []

    def update_entry(updated_entry, *, data):
        assert updated_entry is entry
        persisted.append(data["host"])

    hass = SimpleNamespace(
        data={},
        config_entries=SimpleNamespace(
            async_forward_entry_setups=AsyncMock(),
            async_get_entry=lambda _entry_id: entry,
            async_update_entry=update_entry,
        ),
    )
    server = SimpleNamespace(register=lambda _device: None)
    monkeypatch.setattr(integration, "_async_start_server", AsyncMock(return_value=(server, 8025)))
    monkeypatch.setattr(integration, "async_get_clientsession", lambda _hass: None)
    monkeypatch.setattr(integration, "async_dispatcher_send", lambda *_args: None)
    monkeypatch.setattr(AehW4e1Device, "start", AsyncMock())

    assert await integration.async_setup_entry(hass, entry)
    device = integration.async_get_device(hass, entry.entry_id)
    await device.send_command("t_temp", 23)
    device.handle_peer_ip("192.0.2.11", authenticated=True)
    integration._server_callbacks(hass)["ip_changed"](device, "192.0.2.11")

    assert persisted == ["192.0.2.11"]
    assert not listeners
    assert integration.async_get_device(hass, entry.entry_id) is device
    assert device.pending_command_count == 1


async def test_scan_result_cannot_replace_an_address_reconfirmed_during_the_scan(monkeypatch):
    device = AehW4e1Device(
        DeviceConfig("Test AC", "192.0.2.10", "SYNTHETIC_LAN_KEY", 1, mac="02:00:00:00:00:01")
    )
    hass = SimpleNamespace()
    monkeypatch.setattr(integration, "_scan_config", lambda _hass: ip_network("192.0.2.0/24"))
    monkeypatch.setattr(integration, "async_get_clientsession", lambda _hass: None)

    async def scan(*_args, **_kwargs):
        device.mark_authenticated_contact()
        return [SimpleNamespace(ip="192.0.2.11", mac=device.config.mac)]

    monkeypatch.setattr(integration, "scan_subnet", scan)
    await integration._async_rediscover(hass, device)

    assert device.config.host == "192.0.2.10"
    assert device.binding_is_trusted
