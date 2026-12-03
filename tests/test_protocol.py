"""Focused regression tests for command conversion and device identity."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from custom_components.aeh_w4e1 import device as device_module
from custom_components.aeh_w4e1.ayla_cloud import APP_LABELS, SECRET_MAP
from custom_components.aeh_w4e1.bitmap import SettingsBitmap
from custom_components.aeh_w4e1.device import AehW4e1Device, DeviceConfig
from custom_components.aeh_w4e1.lan_server import LanServer
from custom_components.aeh_w4e1.protocol import AcWorkMode, PropertyError, convert_value


def _device(name: str, host: str, key_id: int) -> AehW4e1Device:
    return AehW4e1Device(
        DeviceConfig(
            name=name,
            host=host,
            lanip_key="GT2V4DKATESTKEY0",
            lanip_key_id=key_id,
        )
    )


def test_raw_command_enum_conversion():
    assert convert_value("t_power", "on") == 1
    assert convert_value("t_fan_speed", "LOW") == 6
    assert convert_value("t_work_mode", "cool") == 2
    assert convert_value("t_temp", "23.4") == 23


def test_invalid_command_value_has_domain_error():
    with pytest.raises(PropertyError, match="Invalid value"):
        convert_value("t_power", "definitely-not-a-state")
    with pytest.raises(PropertyError, match="Invalid value"):
        convert_value("t_temp", "warm")


def test_every_exposed_cloud_profile_has_secret_material():
    assert set(APP_LABELS) == set(SECRET_MAP)


def test_untrusted_ip_change_invalidates_binding():
    device = _device("Living room", "192.0.2.10", 1)
    device.last_contact = time.monotonic()
    device.available = True

    assert device.handle_peer_ip("192.0.2.20") is True
    assert device.config.host == "192.0.2.20"
    assert device.last_contact == 0
    assert device.available is False


@pytest.mark.parametrize("contact_at", [None, 3])
async def test_accepted_registrations_trigger_rediscovery_only_without_confirmation(
    monkeypatch, contact_at
):
    device = _device("Studio", "192.0.2.10", 1)
    interval = 0.01
    device.config.keepalive_interval = interval
    device.config.mac = "02:00:00:00:00:01"
    first_registration = None
    registrations = 0
    losses: list[float] = []

    class Accepted:
        status = 202

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    def request(*_args, **_kwargs):
        nonlocal first_registration, registrations
        if registrations >= device_module.MAX_FAILURES * 2:
            raise asyncio.CancelledError
        if first_registration is None:
            first_registration = time.monotonic()
        registrations += 1
        if registrations == contact_at:
            device.mark_authenticated_contact()
        return Accepted()

    monkeypatch.setattr(device, "queue_status_refresh", lambda: None)
    device._session = SimpleNamespace(request=request)
    device.set_callbacks(lambda *_: None, lambda *_: None, lambda: losses.append(time.monotonic()))

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(device._keepalive_loop(), timeout=3)

    if contact_at is None:
        assert first_registration is not None
        assert losses
        assert losses[0] - first_registration >= device_module.MAX_FAILURES * interval
        assert all(
            later - earlier >= device_module.REDISCOVERY_FAILURE_INTERVAL * interval
            for earlier, later in zip(losses, losses[1:])
        )
        assert not device.available
    else:
        assert losses == []
        assert device.available


def test_server_rebind_removes_stale_ip_and_unregisters_cleanly():
    authenticated_addresses: list[str] = []
    server = LanServer(
        0,
        callbacks={
            "ip_changed": lambda _device, ip: authenticated_addresses.append(ip),
        },
    )
    device = _device("Bedroom", "192.0.2.30", 2)
    server.register(device)

    # Rediscovery may learn the address before the module authenticates. The
    # later authenticated bind must still reach the persistence callback.
    device.handle_peer_ip("192.0.2.31")
    server._bind_ip(device, "192.0.2.31")
    assert "192.0.2.30" not in server._devices_by_ip
    assert server._devices_by_ip["192.0.2.31"] is device
    assert authenticated_addresses == ["192.0.2.31"]

    server.unregister(device)
    assert device not in server._devices_by_ip.values()
    assert server.device_count == 0


def test_authenticated_rebind_revokes_previous_devices_polling_address():
    server = LanServer(0)
    old = _device("Bedroom", "192.0.2.30", 2)
    new = _device("Studio", "192.0.2.40", 3)
    server.register(old)
    server.register(new)
    server._bind_ip(old, "192.0.2.30")
    old.mark_authenticated_contact()

    server._bind_ip(new, "192.0.2.30")

    assert old.command_peer is None
    assert not old.binding_is_trusted
    assert not old.available
    assert new.command_peer == "192.0.2.30"


async def test_bitmap_hvac_start_sets_mode_before_power():
    device = _device("Studio", "192.0.2.40", 3)
    initial = SettingsBitmap(0).with_field("t_work_mode", int(AcWorkMode.HEAT))
    device.last_contact = time.monotonic()
    device.handle_property_update({
        "seq_no": 1,
        "data": {"name": "t_control_value", "value": initial.with_field("t_power", 0).raw},
    })

    await device.set_hvac_mode(AcWorkMode.COOL)

    assert device.pending_command_count == 1
    first = device.handle_commands_request()["data"]["properties"][0]["property"]["value"]
    device.handle_property_update({"seq_no": 2, "data": {"name": "t_control_value", "value": first}})
    second = device.handle_commands_request()["data"]["properties"][0]["property"]["value"]
    assert SettingsBitmap(first).get("t_work_mode") == int(AcWorkMode.COOL)
    assert SettingsBitmap(first).get("t_power") == 0
    assert first & (1 << 8)
    assert not first & (1 << 5)
    assert SettingsBitmap(second).get("t_work_mode") == int(AcWorkMode.COOL)
    assert SettingsBitmap(second).get("t_power") == 1
    assert second & (1 << 5)
    assert not second & (1 << 8)
    await device.stop()


async def test_legacy_hvac_start_sets_mode_before_power():
    device = _device("Legacy", "192.0.2.41", 4)
    device.last_contact = time.monotonic()

    await device.set_hvac_mode(AcWorkMode.COOL)

    first = device.handle_commands_request()["data"]["properties"][0]["property"]
    device.handle_property_update({"seq_no": 1, "data": {"name": "t_work_mode", "value": 2}})
    second = device.handle_commands_request()["data"]["properties"][0]["property"]
    assert (first["name"], first["value"]) == ("t_work_mode", int(AcWorkMode.COOL))
    assert (second["name"], second["value"]) == ("t_power", 1)
    await device.stop()
