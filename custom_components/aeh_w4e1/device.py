"""Runtime state machine for one AEH-W4E1 device.

In Ayla LAN mode the air conditioner connects *to us*: we register with the
module via `POST/PUT /local_reg.json` (keep-alive every ~10 s) and the module
then polls `/local_lan/commands.json` for commands and pushes encrypted
property updates to `/local_lan/property/datapoint.json`.

This module is intentionally free of Home Assistant imports so it can be
exercised standalone; the integration package wires its callbacks to the
dispatcher and the entity platforms. An external aiohttp session can be
injected (Home Assistant's shared session) or one is created internally.
"""

import asyncio
import heapq
import logging
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from .bitmap import BITMAP_PROPERTIES, SettingsBitmap
from .encryption import LanSession
from .protocol import (
    AC_PROPERTIES,
    PRESET_NONE,
    PRESET_PROPERTIES,
    PRESET_SETTINGS,
    AcWorkMode,
    AirFlow,
    FanSpeed,
    Power,
    PropertyError,
    build_read_command,
    build_write_command,
    convert_value,
    normalize_name,
)

_LOGGER = logging.getLogger(__name__)

# Command queue priorities: writes are dispatched before status polls.
PRIORITY_COMMAND = 10
PRIORITY_STATUS = 100

# Keep-alive retry behavior: up to 6 attempts with exponential backoff,
# then the device is considered unreachable and rediscovery may kick in.
MAX_FAILURES = 6
REDISCOVERY_FAILURE_INTERVAL = 6
BACKOFF_BASE = 1.6
BACKOFF_MAX = 10.0
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10, connect=5)

# How long a verified datapoint keeps an IP binding trustworthy for writes.
BINDING_TRUST_SECONDS = 900.0

# Delay before the first full status poll after startup (seconds).
FIRST_REFRESH_DELAY = 30.0

# Bound how long an HVAC write can wait for confirmation.
HVAC_CONFIRMATION_TIMEOUT = 20.0
SLEEP_CONFIRMATION_TIMEOUT = 90.0

# t_control_value echoes: bare values 0..4 are command echoes (not real
# bitmaps) and must never be stored as the cached bitmap. Real bitmaps
# always carry present-flag bits and are far larger.
SLEEP_COMMAND_MAX = 4


@dataclass(order=True)
class _Command:
    priority: int
    order: int
    payload: dict = field(compare=False)
    updater: Callable[[], None] | None = field(compare=False)


@dataclass
class _HvacTarget:
    power: Power | None
    mode: AcWorkMode | None
    order: int
    force: bool = False


@dataclass
class _PresetTarget:
    preset: str | None
    settings: dict[str, int]
    order: int
    unconfirmed: set[str]


@dataclass
class _ConfirmedWrite:
    name: str
    value: int
    timeout: asyncio.TimerHandle
    next_read: float = 0.0
    reported: int | None = None
    next_retry: float = float("inf")
    retries: int = 0


@dataclass
class DeviceConfig:
    name: str
    host: str
    lanip_key: str
    lanip_key_id: int
    temp_unit: str = "C"  # Unit the device reports t_temp/f_temp_in in.
    device_port: int = 80  # Port of the module's own HTTP server (local_reg).
    server_port: int = 0  # Port of our LAN server the module connects to.
    local_ip: str = ""  # IP we advertise to the module; empty = auto-detect.
    refresh_interval: float = 600.0
    keepalive_interval: float = 10.0
    mac: str = ""
    dsn: str = ""
    model: str = ""
    sw_version: str = ""


class AehW4e1Device:
    """State, command queue and LAN keep-alive loop for a single AC unit."""

    def __init__(self, config: DeviceConfig) -> None:
        self.config = config
        self.session = LanSession(config.lanip_key, config.lanip_key_id)
        self._on_update: Callable[[str, Any], None] = lambda name, value: None
        self._on_availability: Callable[[bool], None] = lambda available: None
        self._on_heartbeat: Callable[[], None] = lambda: None
        self._on_lost: Callable[[], None] = lambda: None

        self._properties: dict[str, Any] = {
            # Control-value capable models signal it by reporting the bitmap;
            # until then commands use the individual t_* properties.
            "t_control_value": None,
        }
        self._commands: list[_Command] = []
        self._command_order = 0
        self._command_seq_no = 0
        self._cmd_id = 0
        self._updates_seq_no = 0

        self.available = False
        self.last_contact = 0.0  # monotonic ts of last authenticated contact
        self._command_peer: str | None = None
        self._last_key_exchange = 0.0
        self._last_reg = 0.0
        self._rediscover_after: float | None = None
        self._local_ip = config.local_ip
        self._wake = asyncio.Event()
        self._hvac_target: _HvacTarget | None = None
        self._hvac_write: _ConfirmedWrite | None = None
        self._reported_hvac: dict[str, int] = {}
        self._preset_target: _PresetTarget | None = None
        self._preset_write: _ConfirmedWrite | None = None
        self._reported_presets: dict[str, int] = {}
        self._session: aiohttp.ClientSession | None = None
        self._owns_session = False
        self._tasks: list[asyncio.Task] = []

    # ------------------------------------------------------------------ setup

    @property
    def uses_control_value(self) -> bool:
        return self._properties.get("t_control_value") is not None

    @property
    def binding_is_trusted(self) -> bool:
        """Return whether a recent signed datapoint confirmed the current host."""
        return (
            self.last_contact > 0 and time.monotonic() - self.last_contact < BINDING_TRUST_SECONDS
        )

    @property
    def command_peer(self) -> str | None:
        """Return the address allowed to poll the current session."""
        return self._command_peer

    def set_callbacks(
        self,
        on_update: Callable[[str, Any], None],
        on_availability: Callable[[bool], None],
        on_lost: Callable[[], None] | None = None,
        on_heartbeat: Callable[[], None] | None = None,
    ) -> None:
        self._on_update = on_update
        self._on_availability = on_availability
        if on_lost is not None:
            self._on_lost = on_lost
        if on_heartbeat is not None:
            self._on_heartbeat = on_heartbeat

    async def start(self, session: aiohttp.ClientSession | None = None) -> None:
        """Start the runtime tasks, sharing an existing aiohttp session if given."""
        if session is not None:
            self._session = session
            self._owns_session = False
        else:
            self._session = aiohttp.ClientSession(timeout=REQUEST_TIMEOUT)
            self._owns_session = True
        if not self._local_ip:
            self._local_ip = await asyncio.to_thread(_detect_local_ip, self.config.host)
        self._tasks = [
            asyncio.create_task(self._keepalive_loop(), name=f"{self.config.name}-keepalive"),
            asyncio.create_task(self._refresh_loop(), name=f"{self.config.name}-refresh"),
        ]

    async def stop(self) -> None:
        self._cancel_hvac_transition()
        self._cancel_preset_transition()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        if self._session and self._owns_session:
            await self._session.close()
        self._session = None

    # -------------------------------------------------------- state accessors

    def get(self, name: str) -> Any:
        return self._properties.get(name)

    @property
    def properties_snapshot(self) -> dict[str, Any]:
        return dict(self._properties)

    @property
    def pending_command_count(self) -> int:
        return (
            len(self._commands)
            + int(self._hvac_target is not None)
            + int(self._preset_target is not None)
        )

    def get_preset(self) -> str:
        target = self._preset_target
        if target is not None and target.preset is not None:
            return target.preset
        requested = target.settings if target is not None else {}
        return next(
            (
                preset for preset, (name, value) in PRESET_SETTINGS.items()
                if requested.get(name, self.get(name)) == value
            ),
            PRESET_NONE,
        )

    def get_power(self) -> int:
        if self._hvac_target is not None and self._hvac_target.power is not None:
            return int(self._hvac_target.power)
        return self._cached_hvac_value("t_power")

    def get_work_mode(self) -> int:
        if self._hvac_target is not None and self._hvac_target.mode is not None:
            return int(self._hvac_target.mode)
        return self._cached_hvac_value("t_work_mode")

    def _cached_hvac_value(self, name: str) -> int:
        control = self.get("t_control_value")
        if control:
            return SettingsBitmap(control).get(name)
        return int(self.get(name) or 0)

    def get_temperature(self) -> int | None:
        control = self.get("t_control_value")
        if control:
            return SettingsBitmap(control).get("t_temp")
        return self.get("t_temp")

    def get_fan_speed(self) -> int:
        control = self.get("t_control_value")
        if control:
            return SettingsBitmap(control).get("t_fan_speed")
        return int(self.get("t_fan_speed") or 0)

    # ------------------------------------------------------- command queueing

    async def send_command(self, name: str, value) -> None:
        """Queue a property write.

        Models that use `t_control_value` expect the main settings encoded in
        the bitmap; properties outside the bitmap (t_sleep, t_temp_eight,
        t_backlight, ...) are always written to their own property.
        """
        prop = AC_PROPERTIES.get(name)
        if prop is None:
            raise PropertyError(f'Unknown property "{name}"')
        if prop.read_only:
            raise PropertyError(f'Cannot update read-only property "{name}"')

        typed_value = convert_value(name, value)
        if name == "t_power":
            self._set_hvac_target(Power(typed_value), None, force=True)
            return
        if name == "t_work_mode":
            self._set_hvac_target(None, AcWorkMode(typed_value), force=True)
            return
        if name in PRESET_PROPERTIES:
            self._set_preset_target(None, (name, typed_value))
            return
        if name == "t_control_value":
            self._cancel_hvac_transition()
            self._reported_hvac.clear()
            self._cancel_preset_transition()
            self._reported_presets.clear()
        use_bitmap = self.uses_control_value and name in BITMAP_PROPERTIES
        updater = self._make_optimistic_updater(name, typed_value, use_bitmap=use_bitmap)
        self._enqueue(PRIORITY_COMMAND, self._encode_write(name, typed_value), updater)
        # Apply the optimistic state immediately: the UI reflects the click
        # right away, and the module confirms/corrects via datapoint pushes
        # when it executes the command.
        updater()

    def _encode_write(self, name: str, value: int) -> dict:
        if self.uses_control_value and name in BITMAP_PROPERTIES:
            control = SettingsBitmap(self.get("t_control_value"))
            for field, reported in self._reported_hvac.items():
                control = control.with_field(field, reported)
            return build_write_command("t_control_value", control.with_field(name, value).raw)
        return build_write_command(name, value)

    def _make_optimistic_updater(
        self, name: str, typed_value: int, *, use_bitmap: bool
    ) -> Callable[[], None]:
        def updater() -> None:
            if use_bitmap:
                # Reapply only this field when the module polls. Other fields
                # may already contain a newer selection or device update.
                control = SettingsBitmap(self.get("t_control_value") or 0)
                self._apply_update("t_control_value", control.with_field(name, typed_value).raw)
            else:
                self._apply_update(name, typed_value)

        return updater

    def queue_status_refresh(self) -> None:
        """Queue GET commands for every property (device answers via datapoint)."""
        if len(self._commands) > 10:
            _LOGGER.debug(
                "%s: skipping status refresh, command queue is backed up", self.config.name
            )
            return
        for name in AC_PROPERTIES:
            self._enqueue(PRIORITY_STATUS, self._read_property(name), None)

    def _read_property(self, name: str) -> dict:
        command = build_read_command(name, self._cmd_id)
        self._cmd_id += 1
        return command

    def _enqueue(self, priority: int, payload: dict, updater: Callable[[], None] | None) -> None:
        heapq.heappush(self._commands, _Command(priority, self._command_order, payload, updater))
        self._command_order += 1
        # Wake the keep-alive loop so the module is notified right away.
        self._wake.set()

    # ------------------------------------------------------- high-level setters

    async def set_power(self, value: Power) -> None:
        self._set_hvac_target(value, None)

    async def set_temperature(self, value: int) -> None:
        await self.send_command("t_temp", int(value))

    async def set_work_mode(self, value: AcWorkMode) -> None:
        await self.send_command("t_work_mode", int(value))

    async def set_hvac_mode(self, value: AcWorkMode) -> None:
        """Select the mode and request power-on."""
        self._set_hvac_target(Power.ON, value)

    def _set_hvac_target(
        self, power: Power | None, mode: AcWorkMode | None, *, force: bool = False
    ) -> None:
        write = self._hvac_write
        if power == Power.OFF:
            self._cancel_preset_transition()
        if (
            power == Power.OFF
            and write is not None
            and (write.name, write.value) != ("t_power", Power.OFF)
        ):
            # OFF takes precedence over a start the module may still be processing.
            self._reported_hvac.pop(write.name, None)
            self._cancel_hvac_transition()
            force = True
        self._hvac_target = _HvacTarget(power, mode, self._command_order, force)
        self._command_order += 1
        self._advance_hvac_transition()
        self._on_update("t_power", self.get_power())

    def _next_hvac_write(self) -> tuple[str, int] | None:
        """Plan one write using only the device's reported power and mode."""
        target = self._hvac_target
        if target is None:
            return None
        if target.mode is not None and (
            target.force or self._reported_hvac.get("t_work_mode") != target.mode
        ):
            return "t_work_mode", int(target.mode)
        if target.power is not None and (
            target.force or self._reported_hvac.get("t_power") != target.power
        ):
            return "t_power", int(target.power)
        return None

    def _advance_hvac_transition(self) -> None:
        # A newer request replaces the target, but the firmware can still be
        # processing the last write. Replan once that write is confirmed.
        if self._hvac_write is None and self._hvac_target is not None:
            if self._next_hvac_write() is None:
                self._hvac_target = None
            else:
                self._wake.set()

    def _poll_hvac_command(self) -> dict:
        """Serve either a write or its verification read, one command per poll."""
        if (write := self._hvac_write) is not None:
            return self._poll_write_confirmation(write)
        if (next_write := self._next_hvac_write()) is None:
            return {}

        name, value = next_write
        timeout = asyncio.get_running_loop().call_later(
            HVAC_CONFIRMATION_TIMEOUT, self._expire_hvac_write
        )
        self._hvac_write = _ConfirmedWrite(name, value, timeout)
        if self._hvac_target is not None:
            self._hvac_target.force = False
        return self._encode_write(name, value)

    def _poll_write_confirmation(self, write: _ConfirmedWrite) -> dict:
        now = time.monotonic()
        if now >= write.next_retry and write.retries and write.reported is not None:
            write.retries -= 1
            write.next_retry = now + 30.0
            write.next_read = 0.0
            write.reported = None
            return self._encode_write(write.name, write.value)
        if now >= write.next_read:
            write.next_read = now + self.config.keepalive_interval
            name = write.name
            if self.uses_control_value and name in BITMAP_PROPERTIES:
                name = "t_control_value"
            return self._read_property(name)
        return {}

    def _expire_hvac_write(self) -> None:
        if (write := self._hvac_write) is not None:
            _LOGGER.warning(
                "%s: device did not confirm %s=%s", self.config.name, write.name, write.value
            )
            self._cancel_hvac_transition()
            self._on_update("t_power", self.get_power())

    def _cancel_hvac_transition(self) -> None:
        if self._hvac_write is not None:
            self._hvac_write.timeout.cancel()
            self._hvac_write = None
        self._hvac_target = None

    def _handle_hvac_report(self, name: str, value: int) -> None:
        if self.uses_control_value:
            if name != "t_control_value" or value != self.get("t_control_value"):
                return
            control = SettingsBitmap(value)
            reported = {field: control.get(field) for field in ("t_power", "t_work_mode")}
        elif name in ("t_power", "t_work_mode"):
            reported = {name: value}
        else:
            return
        self._reported_hvac.update(reported)
        if (write := self._hvac_write) is not None and reported.get(write.name) == write.value:
            write.timeout.cancel()
            self._hvac_write = None
        self._advance_hvac_transition()

    def _has_commands_to_send(self) -> bool:
        if self._can_poll_command_queue():
            return True
        write = self._hvac_write if self._hvac_target is not None else self._preset_write
        if write is None:
            return self._hvac_target is not None or self._preset_target is not None
        now = time.monotonic()
        return now >= write.next_read or (
            write.retries > 0 and write.reported is not None and now >= write.next_retry
        )

    def _can_poll_command_queue(self) -> bool:
        if not self._commands:
            return False
        command = self._commands[0]
        target = self._hvac_target or self._preset_target
        return (
            target is None
            or command.priority == PRIORITY_STATUS
            or command.order < target.order
            or (self._hvac_target is None and self._preset_write is not None)
        )

    async def set_fan_speed(self, value: FanSpeed) -> None:
        await self.send_command("t_fan_speed", int(value))

    async def set_fan_vertical(self, value: AirFlow) -> None:
        await self.send_command("t_fan_power", int(value))

    async def set_fan_horizontal(self, value: AirFlow) -> None:
        await self.send_command("t_fan_leftright", int(value))

    async def set_preset(self, preset: str) -> None:
        """Show the selected preset while the module applies and confirms it."""
        if preset != PRESET_NONE and preset not in PRESET_SETTINGS:
            raise PropertyError(f'Unknown preset "{preset}"')
        self._set_preset_target(preset, PRESET_SETTINGS.get(preset))

    def _set_preset_target(self, preset: str | None, setting: tuple[str, int] | None) -> None:
        previous = self._preset_target
        if previous is not None and previous.preset is None and preset is None and setting is not None:
            name, value = setting
            if previous.settings.get(name) == value:
                return
            # Raw writes for separate properties retain their order. A newer
            # value for the same property replaces only that write.
            previous.settings[name] = value
            if self._preset_write is not None and self._preset_write.name == name:
                previous.unconfirmed.add(name)
                self._cancel_preset_write()
        else:
            if previous is not None and preset == previous.preset:
                return
            unconfirmed = previous.unconfirmed.copy() if previous is not None else set()
            if self._preset_write is not None:
                # A write already handed to the device may still take effect.
                unconfirmed.add(self._preset_write.name)
            settings = dict([setting]) if setting is not None else {}
            target = _PresetTarget(preset, settings, self._command_order, unconfirmed)
            if previous is None and self._next_preset_write(target) is None:
                return
            self._cancel_preset_transition()
            self._preset_target = target
            self._command_order += 1
        self._advance_preset_transition()
        self._on_update("preset_mode", self.get_preset())

    def _next_preset_write(self, target: _PresetTarget) -> tuple[str, int] | None:
        if target.preset is None:
            return next(iter(target.settings.items()), None)
        for name in PRESET_PROPERTIES:
            if name not in target.settings and (
                self._reported_presets.get(name) or name in target.unconfirmed
            ):
                return name, 0
        for name, value in target.settings.items():
            if self._reported_presets.get(name) != value or name in target.unconfirmed:
                return name, int(value)
        return None

    def _advance_preset_transition(self) -> None:
        if self._preset_write is not None or (target := self._preset_target) is None:
            return
        if self._next_preset_write(target) is not None:
            self._wake.set()
            return
        self._preset_target = None
        if target.preset == "fast_heat_cool":
            name, value = "t_fan_speed", int(FanSpeed.AUTO)
            updater = self._make_optimistic_updater(name, value, use_bitmap=self.uses_control_value)
            self._enqueue(PRIORITY_COMMAND, self._encode_write(name, value), updater)

    def _poll_preset_command(self) -> dict:
        if self._preset_write is not None:
            return self._poll_write_confirmation(self._preset_write)
        if (target := self._preset_target) is None or (step := self._next_preset_write(target)) is None:
            return {}
        name, value = step
        sleep_start = target.preset is not None and name == "t_sleep" and value != 0
        timeout = asyncio.get_running_loop().call_later(
            SLEEP_CONFIRMATION_TIMEOUT if sleep_start else HVAC_CONFIRMATION_TIMEOUT,
            self._expire_preset_write,
        )
        self._preset_write = _ConfirmedWrite(name, value, timeout)
        if sleep_start:
            self._preset_write.next_retry = time.monotonic() + 10.0
            self._preset_write.retries = 2
        return self._encode_write(name, value)

    def _expire_preset_write(self) -> None:
        if (write := self._preset_write) is not None:
            _LOGGER.warning(
                "%s: device did not confirm %s=%s", self.config.name, write.name, write.value
            )
            target = self._preset_target
            if target is not None and target.preset is None:
                # Failure of one raw write does not invalidate the other properties.
                self._cancel_preset_write()
                target.settings.pop(write.name, None)
                target.unconfirmed.add(write.name)
                self._advance_preset_transition()
            else:
                self._cancel_preset_transition()
            self._on_update("preset_mode", self.get_preset())

    def _cancel_preset_write(self) -> None:
        if self._preset_write is not None:
            self._preset_write.timeout.cancel()
            self._preset_write = None

    def _cancel_preset_transition(self) -> None:
        self._cancel_preset_write()
        self._preset_target = None

    def _handle_preset_report(self, name: str, value: int) -> None:
        if name == "t_control_value" and value == self.get(name):
            bitmap = SettingsBitmap(value)
            reported = {field: bitmap.get(field) for field in PRESET_PROPERTIES if field in BITMAP_PROPERTIES}
        elif name in PRESET_PROPERTIES:
            reported = {name: value}
        else:
            return
        self._reported_presets.update(reported)
        if (write := self._preset_write) is not None and write.name in reported:
            write.reported = reported[write.name]
            if write.reported == write.value:
                self._cancel_preset_write()
                if (target := self._preset_target) is not None:
                    target.unconfirmed.discard(write.name)
                    if target.preset is None:
                        target.settings.pop(write.name, None)
        self._advance_preset_transition()

    async def set_backlight(self, value: int) -> None:
        await self.send_command("t_backlight", int(value))

    # ---------------------------------------------------------- LAN callbacks

    def clear_command_peer(self, ip: str) -> None:
        """Revoke polling at an address confirmed for another module."""
        if self._command_peer == ip:
            self._command_peer = None
            self.last_contact = 0.0
            self._set_available(False)

    def handle_peer_ip(self, ip: str, *, authenticated: bool = False) -> bool:
        """Learn a new IP and invalidate trust unless the change is authenticated."""
        if authenticated:
            self._command_peer = ip
        if ip and ip != self.config.host:
            _LOGGER.info(
                "%s: device IP changed from %s to %s", self.config.name, self.config.host, ip
            )
            self.config.host = ip
            if not authenticated:
                # A scanner result is useful for re-registration, but writes
                # must wait until the module proves its identity cryptographically.
                self._command_peer = None
                self.last_contact = 0.0
                self._rediscover_after = None
                self._set_available(False)
            self._last_reg = 0.0  # re-register at the new address promptly
            self._wake.set()
            return True
        return False

    def mark_authenticated_contact(self) -> None:
        """Record a positively-authenticated contact (used by IP trust rules).

        The first authenticated contact triggers an immediate full status
        poll so entities get real data seconds after the module connects
        instead of waiting for the periodic refresh.
        """
        first_contact = self.last_contact == 0
        self.last_contact = time.monotonic()
        self._rediscover_after = None
        self._set_available(True)
        if first_contact:
            self.queue_status_refresh()

    def handle_key_exchange(self, key: dict, ip: str) -> dict:
        """Start a session for the configured peer pending a signed datapoint."""
        reply = self.session.start_exchange(key)
        self._updates_seq_no = 0
        self._command_peer = ip
        self._last_key_exchange = time.monotonic()
        self.last_contact = 0.0
        if self._hvac_write is not None:
            self._hvac_write.next_read = 0.0
        if self._preset_write is not None:
            self._preset_write.next_read = 0.0
        self._set_available(False)
        _LOGGER.debug("%s: key exchange completed", self.config.name)
        return reply

    def handle_commands_request(self) -> dict:
        """Serve a commands.json poll: one queued command (or empty data).

        A read can elicit the first signed datapoint even if the module only
        reports properties on request. Leave the queue intact until then.
        """
        if not self.binding_is_trusted:
            # Some modules expose power in the bitmap or as a separate property.
            name = "t_control_value" if self._command_seq_no % 2 else "t_power"
            payload = self._read_property(name)
        else:
            can_poll_queue = self._can_poll_command_queue()
            target = self._hvac_target or self._preset_target
            earlier_write = (
                can_poll_queue
                and self._commands[0].priority == PRIORITY_COMMAND
                and (target is None or self._commands[0].order < target.order)
            )
            payload = {}
            if not earlier_write:
                if self._hvac_target is not None:
                    payload = self._poll_hvac_command()
                else:
                    payload = self._poll_preset_command()
            if not payload and can_poll_queue:
                command = heapq.heappop(self._commands)
                payload = command.payload
                if command.updater:
                    command.updater()
        for prop_wrapper in payload.get("properties", []):
            prop = prop_wrapper["property"]
            _LOGGER.info(
                "%s: command delivered to module: %s=%s",
                self.config.name,
                prop["name"],
                prop["value"],
            )
        self._command_seq_no += 1
        return {"seq_no": self._command_seq_no, "data": payload}

    def handle_property_update(self, decrypted: dict) -> bool:
        """Apply a decrypted datapoint update from the device."""
        self.mark_authenticated_contact()
        seq_no = decrypted.get("seq_no")
        if not self._is_update_valid(seq_no):
            return False
        data = decrypted.get("data") or {}
        if not data:
            _LOGGER.debug("%s: unsupported update message %s", self.config.name, seq_no)
            return False
        name = normalize_name(str(data["name"]))
        if name not in AC_PROPERTIES:
            _LOGGER.warning("%s: ignoring unknown property %s", self.config.name, name)
            return False
        prop = AC_PROPERTIES[name]
        try:
            value = prop.py_type(data["value"])
        except (TypeError, ValueError):
            _LOGGER.warning("%s: bad value %r for %s", self.config.name, data["value"], name)
            return False
        if name in ("t_sleep", "t_control_value"):
            _LOGGER.info(
                "%s: device reports %s=%s",
                self.config.name,
                name,
                value,
            )
        self._apply_update(name, value)
        self._handle_hvac_report(name, value)
        self._handle_preset_report(name, value)
        return True

    def try_decrypt_update(self, payload: dict) -> dict | None:
        """Attempt to decrypt/validate a datapoint payload with this device's keys.

        Used by the LAN server to (re)attribute messages to devices when the
        source IP mapping may be stale.
        """
        if self._last_key_exchange == 0:
            return None
        try:
            return self.session.decrypt_message(payload)
        except Exception:  # noqa: BLE001 - wrong device simply fails to decrypt
            return None

    def _apply_update(self, name: str, value) -> None:
        prop = AC_PROPERTIES[name]
        if prop.precision != 1:
            value = round(value * prop.precision)

        if name == "t_control_value":
            if value == self._properties.get(name):
                # Still notify: repeat commands keep the UI coherent.
                self._on_update(name, value)
                return
            # Bare values 0..4 are command echoes, not real bitmaps; a real
            # bitmap is far larger and must decode cleanly. Anything that
            # does not decode is ignored so it cannot corrupt the cached
            # state (the next status refresh restores the authoritative one).
            if value > SLEEP_COMMAND_MAX:
                try:
                    decoded = SettingsBitmap(value).to_properties()
                except ValueError:
                    _LOGGER.info(
                        "%s: ignored non-bitmap t_control_value: %s",
                        self.config.name,
                        value,
                    )
                    return
                changed = {
                    key: item for key, item in decoded.items() if item != self._properties.get(key)
                }
                self._properties[name] = value
                self._properties.update(changed)
                for decoded_name, decoded_value in changed.items():
                    self._on_update(decoded_name, decoded_value)
            self._on_update(name, value)
            return

        if value == self._properties.get(name):
            # Still notify: write commands are optimistic and the entities
            # should render the requested state immediately.
            self._on_update(name, value)
            return
        self._properties[name] = value
        self._on_update(name, value)

    def _is_update_valid(self, cur_update_no) -> bool:
        if cur_update_no is None:
            return False
        # The device occasionally resets its sequence counter; accept that.
        if self._updates_seq_no > cur_update_no and cur_update_no > 0:
            _LOGGER.warning(
                "%s: stale update %s (last %s)",
                self.config.name,
                cur_update_no,
                self._updates_seq_no,
            )
            return False
        self._updates_seq_no = cur_update_no
        return True

    # ------------------------------------------------------------------ loops

    def _set_available(self, available: bool) -> None:
        if self.available != available:
            self.available = available
            _LOGGER.info(
                "%s: authenticated LAN connection is %s",
                self.config.name,
                "available" if available else "unavailable",
            )
            self._on_availability(available)

    async def _keepalive_loop(self) -> None:
        failures = 0
        while True:
            now = time.monotonic()
            has_commands = self._has_commands_to_send()
            due = (
                has_commands
                or not self.available
                or now - self._last_reg >= self.config.keepalive_interval
            )
            if not due:
                # Idle and healthy: sleep until a command arrives or the
                # next keep-alive falls due.
                self._wake.clear()
                remaining = max(0.1, self.config.keepalive_interval - (now - self._last_reg))
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    pass
                continue

            trusted = self.binding_is_trusted
            notify = int(has_commands or not trusted)
            # Give a fresh exchange one keep-alive interval to return a signed
            # datapoint before trying another POST, which resets the module's session.
            awaiting_datapoint = (
                self._command_peer is not None
                and now - self._last_key_exchange < self.config.keepalive_interval
            )
            method = "PUT" if (self.available and trusted) or awaiting_datapoint else "POST"
            dsn_query = f"?dsn={self.config.dsn}" if self.config.dsn else ""
            url = f"http://{self.config.host}:{self.config.device_port}/local_reg.json{dsn_query}"
            body = {
                "local_reg": {
                    "ip": self._local_ip,
                    "notify": notify,
                    "port": self.config.server_port,
                    "uri": "/local_lan",
                }
            }
            try:
                assert self._session is not None
                async with self._session.request(
                    method, url, json=body, timeout=REQUEST_TIMEOUT
                ) as resp:
                    if resp.status in (200, 202):
                        self._last_reg = time.monotonic()
                        failures = 0
                        # A successful local_reg only proves HA can reach the
                        # module. Availability requires a recent, authenticated
                        # callback in the opposite direction.
                        if not self.binding_is_trusted:
                            self._set_available(False)
                            if self._rediscover_after is None:
                                self._rediscover_after = (
                                    self._last_reg + MAX_FAILURES * self.config.keepalive_interval
                                )
                            elif self._last_reg >= self._rediscover_after:
                                self._on_lost()
                                self._rediscover_after = (
                                    self._last_reg
                                    + REDISCOVERY_FAILURE_INTERVAL * self.config.keepalive_interval
                                )
                        # Heartbeat: entities re-evaluate on every successful
                        # registration, so a transient error can never leave
                        # them stuck in "unavailable".
                        self._on_heartbeat()
                        self._wake.clear()
                        # While commands are pending, re-notify quickly so the
                        # module keeps polling; otherwise wait for the next
                        # keep-alive or an explicit wake-up.
                        if self._has_commands_to_send():
                            await asyncio.sleep(0.2)
                        else:
                            try:
                                await asyncio.wait_for(
                                    self._wake.wait(),
                                    timeout=self.config.keepalive_interval,
                                )
                            except asyncio.TimeoutError:
                                pass
                        continue
                    text = await resp.text()
                    _LOGGER.error(
                        "%s: local_reg failed: %s, %s (a 403 usually means the "
                        "advertised IP is on a different subnet than the module)",
                        self.config.name,
                        resp.status,
                        text[:120],
                    )
                    raise ConnectionError(f"local_reg failed: {resp.status}")
            except (
                aiohttp.ClientError,
                asyncio.TimeoutError,
                ConnectionError,
                AssertionError,
            ) as ex:
                failures += 1
                delay = min(BACKOFF_BASE**failures, BACKOFF_MAX)
                _LOGGER.debug(
                    "%s: failed to register (attempt %d): %s; retrying in %.1fs",
                    self.config.name,
                    failures,
                    ex,
                    delay,
                )
                if failures >= MAX_FAILURES:
                    self._set_available(False)
                    if failures == MAX_FAILURES or failures % REDISCOVERY_FAILURE_INTERVAL == 0:
                        self._on_lost()
                await asyncio.sleep(delay)

    async def _refresh_loop(self) -> None:
        # First full poll shortly after startup, then on the configured interval.
        await asyncio.sleep(min(FIRST_REFRESH_DELAY, self.config.refresh_interval))
        self.queue_status_refresh()
        while True:
            await asyncio.sleep(self.config.refresh_interval)
            self.queue_status_refresh()


def _detect_local_ip(target: str) -> str:
    """Best-effort detection of the LAN IP that can reach the device."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(0.5)
        sock.connect((target, 9))
        return sock.getsockname()[0]
    except OSError:
        try:
            sock.connect(("10.255.255.255", 1))
            return sock.getsockname()[0]
        except OSError:
            return ""
    finally:
        sock.close()
