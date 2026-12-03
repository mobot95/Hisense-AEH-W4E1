"""Regression tests for sleep preset handling on bitmap-capable firmware.

The AEH-W4E1 (Smart-1 and friends) reports the aggregated `t_control_value`
bitmap for the main settings, but the sleep curve (`t_sleep`) is a separate
property: it must always be written to its own property, never as a bare
`t_control_value`. A bare `t_control_value` write makes the module echo a
non-bitmap value, which must be ignored rather than decoded.
"""

import time

from custom_components.aeh_w4e1.bitmap import SettingsBitmap
from custom_components.aeh_w4e1.device import AehW4e1Device, DeviceConfig


def _make_device() -> AehW4e1Device:
    config = DeviceConfig(
        name="Test AC",
        host="127.0.0.1",
        lanip_key="GT2V4DKATESTKEY0",
        lanip_key_id=4242,
    )
    device = AehW4e1Device(config)
    # Simulate a bitmap-capable module: the aggregated bitmap is known.
    device._properties["t_control_value"] = 3015232
    device.last_contact = time.monotonic()
    return device


def _poll_write(device: AehW4e1Device) -> tuple[str, int]:
    prop = device.handle_commands_request()["data"]["properties"][0]["property"]
    return prop["name"], prop["value"]


async def test_set_sleep_writes_t_sleep_property():
    device = _make_device()
    try:
        await device.set_preset("sleep_1")
        assert _poll_write(device) == ("t_sleep", 1)
        assert device.get_preset() == "sleep_1"
    finally:
        await device.stop()


async def test_clear_sleep_writes_t_sleep_zero():
    device = _make_device()
    device.handle_property_update({"seq_no": 1, "data": {"name": "t_sleep", "value": 3}})
    try:
        await device.set_preset("none")
        assert _poll_write(device) == ("t_sleep", 0)
        assert device.get_preset() == "none"
    finally:
        await device.stop()


async def test_non_bitmap_control_value_echo_is_ignored():
    device = _make_device()
    # A command echo with an invalid fan-speed field must not crash the
    # decoder nor overwrite the cached bitmap.
    invalid = SettingsBitmap(3015232).with_field("t_fan_speed", 2)
    device._apply_update("t_control_value", invalid.raw)
    assert device.get("t_control_value") == 3015232


def test_quiet_report_with_wire_speed_one_is_valid():
    device = _make_device()
    quiet_report = 808321603
    device.handle_property_update({"seq_no": 1, "data": {"name": "t_control_value", "value": quiet_report}})
    assert device.get("t_control_value") == quiet_report
    assert device.get_preset() == "quiet"
    assert device.get_fan_speed() == 5
