"""Options flow regressions for optional network overrides."""

from types import SimpleNamespace

import pytest
import voluptuous as vol

from custom_components.aeh_w4e1.config_flow import AehW4e1OptionsFlowHandler
from custom_components.aeh_w4e1.const import (
    CONF_KEEPALIVE_INTERVAL,
    CONF_LOCAL_IP,
    CONF_REFRESH_INTERVAL,
    CONF_SCAN_NETWORK,
    CONF_SERVER_PORT,
)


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
