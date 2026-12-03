"""Climate-entity state and command tests."""

import asyncio
import time
from types import SimpleNamespace

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.const import UnitOfTemperature

from custom_components.aeh_w4e1 import device as device_module
from custom_components.aeh_w4e1.bitmap import SettingsBitmap
from custom_components.aeh_w4e1.climate import AehW4e1Climate
from custom_components.aeh_w4e1.const import CONF_TEMP_UNIT
from custom_components.aeh_w4e1.device import AehW4e1Device, DeviceConfig
from custom_components.aeh_w4e1.protocol import AcWorkMode, FanSpeed, Power, Quiet


def _climate(temp_unit: str = "C") -> tuple[AehW4e1Climate, AehW4e1Device]:
    device = AehW4e1Device(
        DeviceConfig(
            name="Test AC",
            host="192.0.2.10",
            lanip_key="GT2V4DKATESTKEY0",
            lanip_key_id=1,
            temp_unit=temp_unit,
        )
    )
    entry = SimpleNamespace(entry_id="test-entry", data={CONF_TEMP_UNIT: temp_unit})
    return AehW4e1Climate(entry, device), device


def test_climate_uses_native_temperature_api():
    climate, device = _climate()
    device._properties["t_temp"] = 23
    device._properties["f_temp_in"] = 22.5

    assert climate.native_temperature_unit == UnitOfTemperature.CELSIUS
    assert climate.native_target_temperature == 23.0
    assert climate.native_current_temperature == 22.5
    assert "target_temperature" not in AehW4e1Climate.__dict__
    assert "current_temperature" not in AehW4e1Climate.__dict__


def test_climate_fahrenheit_range_and_unknown_temperatures():
    climate, _device = _climate("F")

    assert climate.native_temperature_unit == UnitOfTemperature.FAHRENHEIT
    assert climate.native_target_temperature is None
    assert climate.native_current_temperature is None
    assert climate.min_temp == 61
    assert climate.max_temp == 86


def _prime_hvac(device: AehW4e1Device, *, bitmap: bool, mode: AcWorkMode) -> None:
    device.last_contact = time.monotonic()
    if bitmap:
        value = SettingsBitmap(0).with_field("t_work_mode", mode).with_field("t_power", Power.OFF)
        _report_hvac(device, "t_control_value", value.raw, seq=0)
    else:
        _report_hvac(device, "t_work_mode", mode, seq=0)
        _report_hvac(device, "t_power", Power.OFF, seq=0)


def _report_hvac(device: AehW4e1Device, name: str, value: int, *, seq: int) -> None:
    device.handle_property_update({"seq_no": seq, "data": {"name": name, "value": value}})


@pytest.mark.parametrize("bitmap", [True, False])
async def test_quiet_is_available_as_a_preset_without_a_quiet_report(bitmap):
    climate, device = _climate()
    assert "quiet" in climate.preset_modes
    _prime_hvac(device, bitmap=bitmap, mode=AcWorkMode.HEAT)
    assert climate.fan_modes[:2] == ["auto", "lower"]
    if bitmap:
        control = SettingsBitmap(device.get("t_control_value"))
        control = control.with_field("t_fan_speed", FanSpeed.HIGH)
        _report_hvac(device, "t_control_value", control.raw, seq=1)
    else:
        _report_hvac(device, "t_fan_speed", FanSpeed.HIGH, seq=1)

    assert "quiet" in climate.preset_modes
    assert "quiet" not in climate.fan_modes
    assert climate.fan_mode == "high"

    await climate.async_set_preset_mode("quiet")
    assert climate.preset_mode == "quiet"
    assert climate.fan_mode == "lower"
    prop = device.handle_commands_request()["data"]["properties"][0]["property"]
    if bitmap:
        assert prop["name"] == "t_control_value"
        assert prop["value"] & (1 << 28)
        assert SettingsBitmap(prop["value"]).get("t_fan_mute") == Quiet.ON
        quiet = SettingsBitmap(prop["value"]).with_field("t_fan_speed", 1).raw
        _report_hvac(device, "t_control_value", quiet, seq=2)
    else:
        assert (prop["name"], prop["value"]) == ("t_fan_mute", Quiet.ON)
        _report_hvac(device, "t_fan_mute", Quiet.ON, seq=2)

    await climate.async_set_fan_mode("lower")
    assert climate.preset_mode == "quiet"
    assert climate.fan_mode == "lower"
    speed = device.handle_commands_request()["data"]["properties"][0]["property"]
    if bitmap:
        assert speed["value"] & 1
        assert not speed["value"] & (1 << 28)
        assert SettingsBitmap(speed["value"]).get("t_fan_speed") == FanSpeed.LOWER
    else:
        assert (speed["name"], speed["value"]) == ("t_fan_speed", FanSpeed.LOWER)

    await climate.async_set_preset_mode("none")
    assert climate.preset_mode == "none"
    mute = device.handle_commands_request()["data"]["properties"][0]["property"]
    if bitmap:
        assert mute["value"] & (1 << 28)
        assert SettingsBitmap(mute["value"]).get("t_fan_mute") == Quiet.OFF
    else:
        assert (mute["name"], mute["value"]) == ("t_fan_mute", Quiet.OFF)
    await device.stop()


async def test_eco_to_quiet_waits_for_the_device_and_keeps_quiet_visible():
    climate, device = _climate()
    _prime_hvac(device, bitmap=True, mode=AcWorkMode.HEAT)
    eco = SettingsBitmap(device.get("t_control_value")).with_field("t_eco", 1)
    eco = eco.with_field("t_fan_speed", FanSpeed.HIGH)
    _report_hvac(device, "t_control_value", eco.raw, seq=1)

    await climate.async_set_preset_mode("quiet")
    assert climate.preset_mode == "quiet"
    assert climate.fan_mode == "lower"
    device.handle_commands_request()  # Eco OFF.
    assert "properties" not in device.handle_commands_request()["data"]

    eco_off = eco.with_field("t_eco", 0)
    _report_hvac(device, "t_control_value", eco_off.raw, seq=2)
    assert climate.preset_mode == "quiet"
    write = device.handle_commands_request()["data"]["properties"][0]["property"]
    assert SettingsBitmap(write["value"]).get("t_fan_mute") == Quiet.ON

    quiet = eco_off.with_field("t_fan_mute", Quiet.ON).with_field("t_fan_speed", 1)
    _report_hvac(device, "t_control_value", quiet.raw, seq=3)
    assert device.pending_command_count == 0
    assert climate.preset_mode == "quiet"
    assert climate.fan_mode == "lower"

    _report_hvac(device, "t_control_value", eco_off.raw, seq=4)
    assert climate.preset_mode == "none"
    assert climate.fan_mode == "high"


async def test_switching_sleep_curves_ignores_a_stale_off_report():
    climate, device = _climate()
    _prime_hvac(device, bitmap=False, mode=AcWorkMode.HEAT)
    _report_hvac(device, "t_sleep", 1, seq=1)

    await climate.async_set_preset_mode("sleep_2")
    assert climate.preset_mode == "sleep_2"
    write = device.handle_commands_request()["data"]["properties"][0]["property"]
    assert (write["name"], write["value"]) == ("t_sleep", 2)
    _report_hvac(device, "t_sleep", 0, seq=2)
    assert climate.preset_mode == "sleep_2"
    _report_hvac(device, "t_sleep", 2, seq=3)
    assert device.pending_command_count == 0
    _report_hvac(device, "t_sleep", 0, seq=4)
    assert climate.preset_mode == "none"


async def test_temperature_does_not_wait_for_sleep_confirmation():
    climate, device = _climate()
    _prime_hvac(device, bitmap=False, mode=AcWorkMode.HEAT)
    try:
        await climate.async_set_preset_mode("sleep_1")
        device.handle_commands_request()  # Set the sleep curve.
        await climate.async_set_temperature(temperature=23)
        command = device.handle_commands_request()["data"]["cmds"][0]["cmd"]
        assert command["resource"] == "property.json?name=t_sleep"
        write = device.handle_commands_request()["data"]["properties"][0]["property"]
        assert (write["name"], write["value"]) == ("t_temp", 23)
        assert climate.preset_mode == "sleep_1"
    finally:
        await device.stop()


@pytest.mark.parametrize("delivered", [False, True])
async def test_none_supersedes_a_raw_eco_write(delivered):
    climate, device = _climate()
    _prime_hvac(device, bitmap=False, mode=AcWorkMode.HEAT)
    _report_hvac(device, "t_eco", 0, seq=1)
    try:
        await device.send_command("t_eco", "ON")
        assert climate.preset_mode == "eco"
        if delivered:
            write = device.handle_commands_request()["data"]["properties"][0]["property"]
            assert (write["name"], write["value"]) == ("t_eco", 1)

        await climate.async_set_preset_mode("none")
        assert climate.preset_mode == "none"
        result = device.handle_commands_request()["data"]
        if delivered:
            write = result["properties"][0]["property"]
            assert (write["name"], write["value"]) == ("t_eco", 0)
            _report_hvac(device, "t_eco", 0, seq=2)
        else:
            assert result == {}
        assert device.pending_command_count == 0
    finally:
        await device.stop()


async def test_raw_quiet_write_leaves_other_preset_properties_alone():
    climate, device = _climate()
    _prime_hvac(device, bitmap=False, mode=AcWorkMode.HEAT)
    _report_hvac(device, "t_eco", 1, seq=1)
    try:
        await device.send_command("t_fan_mute", "ON")
        assert climate.preset_mode == "quiet"
        write = device.handle_commands_request()["data"]["properties"][0]["property"]
        assert (write["name"], write["value"]) == ("t_fan_mute", 1)
        _report_hvac(device, "t_fan_mute", 1, seq=2)
        assert device.handle_commands_request()["data"] == {}
        assert device.get("t_eco") == 1
    finally:
        await device.stop()


async def test_two_raw_preset_properties_are_delivered_in_order():
    _, device = _climate()
    _prime_hvac(device, bitmap=False, mode=AcWorkMode.HEAT)
    try:
        await device.send_command("t_eco", "ON")
        await device.send_command("t_fan_mute", "ON")
        for seq, property_name in enumerate(("t_eco", "t_fan_mute"), 1):
            write = device.handle_commands_request()["data"]["properties"][0]["property"]
            assert (write["name"], write["value"]) == (property_name, 1)
            _report_hvac(device, property_name, 1, seq=seq)
        assert device.pending_command_count == 0
    finally:
        await device.stop()


async def test_unconfirmed_raw_preset_write_preserves_the_next_property():
    _, device = _climate()
    _prime_hvac(device, bitmap=False, mode=AcWorkMode.HEAT)
    try:
        await device.send_command("t_eco", "ON")
        await device.send_command("t_fan_mute", "ON")
        write = device.handle_commands_request()["data"]["properties"][0]["property"]
        assert (write["name"], write["value"]) == ("t_eco", 1)

        device._expire_preset_write()

        write = device.handle_commands_request()["data"]["properties"][0]["property"]
        assert (write["name"], write["value"]) == ("t_fan_mute", 1)
        _report_hvac(device, "t_fan_mute", 1, seq=1)
        assert device.pending_command_count == 0
    finally:
        await device.stop()


async def test_quiet_selection_clears_an_eco_flag_that_is_also_active():
    climate, device = _climate()
    _prime_hvac(device, bitmap=False, mode=AcWorkMode.HEAT)
    _report_hvac(device, "t_fan_mute", Quiet.ON, seq=1)
    _report_hvac(device, "t_eco", 1, seq=2)
    assert climate.preset_mode == "quiet"

    await climate.async_set_preset_mode("quiet")
    write = device.handle_commands_request()["data"]["properties"][0]["property"]
    assert (write["name"], write["value"]) == ("t_eco", 0)
    _report_hvac(device, "t_eco", 0, seq=3)
    assert climate.preset_mode == "quiet"
    assert device.handle_commands_request()["data"] == {}


async def test_quiet_supersedes_an_unconfirmed_sleep_write():
    climate, device = _climate()
    _prime_hvac(device, bitmap=False, mode=AcWorkMode.HEAT)
    _report_hvac(device, "t_sleep", 0, seq=1)

    await climate.async_set_preset_mode("sleep_1")
    write = device.handle_commands_request()["data"]["properties"][0]["property"]
    assert (write["name"], write["value"]) == ("t_sleep", 1)
    _report_hvac(device, "t_sleep", 0, seq=2)

    await climate.async_set_preset_mode("quiet")
    assert climate.preset_mode == "quiet"
    write = device.handle_commands_request()["data"]["properties"][0]["property"]
    assert (write["name"], write["value"]) == ("t_sleep", 0)
    _report_hvac(device, "t_sleep", 1, seq=3)
    assert "properties" not in device.handle_commands_request()["data"]
    _report_hvac(device, "t_sleep", 0, seq=4)

    write = device.handle_commands_request()["data"]["properties"][0]["property"]
    assert (write["name"], write["value"]) == ("t_fan_mute", Quiet.ON)
    _report_hvac(device, "t_fan_mute", Quiet.ON, seq=5)
    assert climate.preset_mode == "quiet"
    assert device.handle_commands_request()["data"] == {}


@pytest.mark.parametrize("bitmap", [True, False])
async def test_hvac_start_keeps_dashboard_in_requested_mode(bitmap):
    climate, device = _climate()
    _prime_hvac(device, bitmap=bitmap, mode=AcWorkMode.COOL)
    modes = []
    device.set_callbacks(lambda *_: modes.append(climate.hvac_mode), lambda _: None)

    await climate.async_set_hvac_mode(HVACMode.HEAT)
    assert climate.hvac_mode == HVACMode.HEAT
    name = "t_control_value" if bitmap else "t_work_mode"
    off_heat = SettingsBitmap(0).with_field("t_work_mode", AcWorkMode.HEAT)
    mode_report = off_heat.raw if bitmap else int(AcWorkMode.HEAT)

    device.handle_commands_request()  # Set mode while the unit is still off.
    device.handle_property_update({"seq_no": 1, "data": {"name": name, "value": mode_report}})
    assert climate.hvac_mode == HVACMode.HEAT

    device.handle_commands_request()  # Power on.
    device.handle_property_update({"seq_no": 2, "data": {"name": name, "value": mode_report}})
    assert climate.hvac_mode == HVACMode.HEAT

    name = "t_control_value" if bitmap else "t_power"
    on_value = off_heat.with_field("t_power", Power.ON).raw if bitmap else int(Power.ON)
    device.handle_property_update({"seq_no": 3, "data": {"name": name, "value": on_value}})
    assert modes and set(modes) == {HVACMode.HEAT}

    # A later change made with the remote still updates the dashboard.
    off_value = off_heat.raw if bitmap else int(Power.OFF)
    device.handle_property_update({"seq_no": 4, "data": {"name": name, "value": off_value}})
    assert climate.hvac_mode == HVACMode.OFF


@pytest.mark.parametrize("bitmap", [True, False])
async def test_hvac_start_in_existing_mode_only_sends_power(bitmap):
    climate, device = _climate()
    _prime_hvac(device, bitmap=bitmap, mode=AcWorkMode.HEAT)

    await climate.async_set_hvac_mode(HVACMode.HEAT)

    assert climate.hvac_mode == HVACMode.HEAT
    assert device.pending_command_count == 1
    prop = device.handle_commands_request()["data"]["properties"][0]["property"]
    if bitmap:
        assert prop["name"] == "t_control_value"
        assert prop["value"] & (1 << 5)
        assert not prop["value"] & (1 << 8)
        assert SettingsBitmap(prop["value"]).get("t_power") == Power.ON
    else:
        assert (prop["name"], prop["value"]) == ("t_power", Power.ON)
    await device.stop()


async def test_unconfirmed_hvac_start_returns_to_reported_state(monkeypatch):
    monkeypatch.setattr(device_module, "HVAC_CONFIRMATION_TIMEOUT", 0)
    climate, device = _climate()
    _prime_hvac(device, bitmap=True, mode=AcWorkMode.HEAT)
    modes = []
    device.set_callbacks(lambda *_: modes.append(climate.hvac_mode), lambda _: None)

    await climate.async_set_hvac_mode(HVACMode.HEAT)
    device.handle_commands_request()  # The device polls the write without confirming it.
    assert climate.hvac_mode == HVACMode.HEAT
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert modes == [HVACMode.HEAT, HVACMode.OFF]
    assert climate.hvac_mode == HVACMode.OFF


async def test_fan_off_heat_waits_for_mode_before_sending_power():
    climate, device = _climate()
    _prime_hvac(device, bitmap=True, mode=AcWorkMode.FAN)
    fan_on = SettingsBitmap(device.get("t_control_value")).with_field("t_power", Power.ON)
    _report_hvac(device, "t_control_value", fan_on.raw, seq=1)

    await climate.async_set_hvac_mode(HVACMode.OFF)
    device.handle_commands_request()  # The module accepts OFF but gives no immediate echo.
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    assert climate.hvac_mode == HVACMode.HEAT
    verification = device.handle_commands_request()["data"]["cmds"][0]["cmd"]
    assert verification["resource"] == "property.json?name=t_control_value"
    assert device.handle_commands_request()["data"] == {}
    fan_off = fan_on.with_field("t_power", Power.OFF)
    _report_hvac(device, "t_control_value", fan_off.raw, seq=2)

    mode_write = device.handle_commands_request()["data"]["properties"][0]["property"]["value"]
    assert mode_write & (1 << 8)
    verification = device.handle_commands_request()["data"]["cmds"][0]["cmd"]
    assert verification["resource"] == "property.json?name=t_control_value"
    _report_hvac(device, "t_control_value", fan_off.raw, seq=3)  # The first read may be early.
    assert device.handle_commands_request()["data"] == {}

    heat_off = fan_off.with_field("t_work_mode", AcWorkMode.HEAT)
    _report_hvac(device, "t_control_value", heat_off.raw, seq=4)
    power_write = device.handle_commands_request()["data"]["properties"][0]["property"]["value"]
    assert power_write & (1 << 5)
    assert not power_write & (1 << 8)
    assert SettingsBitmap(power_write).get("t_power") == Power.ON
    assert climate.hvac_mode == HVACMode.HEAT
    await device.stop()


async def test_hvac_off_supersedes_a_pending_start():
    climate, device = _climate()
    _prime_hvac(device, bitmap=False, mode=AcWorkMode.HEAT)

    await climate.async_set_hvac_mode(HVACMode.HEAT)
    device.handle_commands_request()
    await climate.async_set_hvac_mode(HVACMode.OFF)
    device.handle_property_update({"seq_no": 1, "data": {"name": "t_power", "value": 1}})
    assert climate.hvac_mode == HVACMode.OFF

    device.handle_commands_request()
    device.handle_property_update({"seq_no": 2, "data": {"name": "t_power", "value": 0}})
    assert climate.hvac_mode == HVACMode.OFF
    device.handle_property_update({"seq_no": 3, "data": {"name": "t_power", "value": 1}})
    assert climate.hvac_mode == HVACMode.HEAT


async def test_latest_hvac_target_replaces_unsent_requests():
    climate, device = _climate()
    _prime_hvac(device, bitmap=False, mode=AcWorkMode.HEAT)

    await climate.async_set_hvac_mode(HVACMode.COOL)
    await climate.async_set_hvac_mode(HVACMode.OFF)
    await climate.async_set_hvac_mode(HVACMode.HEAT)

    assert climate.hvac_mode == HVACMode.HEAT
    prop = device.handle_commands_request()["data"]["properties"][0]["property"]
    assert (prop["name"], prop["value"]) == ("t_power", Power.ON)
    _report_hvac(device, "t_power", Power.ON, seq=1)
    assert device.handle_commands_request()["data"] == {}
    await device.stop()


async def test_unconfirmed_mode_never_sends_power(monkeypatch):
    monkeypatch.setattr(device_module, "HVAC_CONFIRMATION_TIMEOUT", 0)
    climate, device = _climate()
    _prime_hvac(device, bitmap=False, mode=AcWorkMode.FAN)

    await climate.async_set_hvac_mode(HVACMode.HEAT)
    prop = device.handle_commands_request()["data"]["properties"][0]["property"]
    assert prop["name"] == "t_work_mode"
    assert device.handle_commands_request()["data"]["cmds"]
    _report_hvac(device, "t_work_mode", AcWorkMode.FAN, seq=1)
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert climate.hvac_mode == HVACMode.OFF
    assert device.handle_commands_request()["data"] == {}
