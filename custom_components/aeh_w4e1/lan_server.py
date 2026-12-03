"""Local LAN HTTP server that AEH-W4E1 modules connect to.

Endpoints (Ayla LAN mode):
  - POST /local_lan/key_exchange.json       (module -> us)
  - GET  /local_lan/commands.json           (module polls us)
  - POST /local_lan/property/datapoint.json (module pushes updates)
        plus /ack and /node/ variants.

Key exchanges select a device by key ID and require its configured source
address. Command polls use the peer address of the current session. Signed
datapoints authenticate the device and can re-bind the IP map when modules
have swapped addresses.
The server itself is Home Assistant-free and testable standalone; the
integration binds it to a port chosen per the port policy (OS-assigned by
default) and wires the callbacks to the issue registry.
"""

import asyncio
import logging
import socket
from collections.abc import Callable
from ipaddress import ip_address

from aiohttp import web

from .const import COMMANDS_PATH, DATAPONT_PATHS, KEY_EXCHANGE_PATH
from .device import AehW4e1Device
from .encryption import KeyIdMismatch

_LOGGER = logging.getLogger(__name__)

Callbacks = dict[str, Callable[..., None]]


async def _matches_host(host: str, peer: str) -> bool:
    """Check the source IP against a configured address or hostname."""
    if peer == host:
        return True
    if not host:
        return False
    try:
        ip_address(host)
    except ValueError:
        # Manual entries can already contain a hostname.
        try:
            async with asyncio.timeout(5):
                addresses = await asyncio.get_running_loop().getaddrinfo(
                    host, None, family=socket.AF_INET, type=socket.SOCK_STREAM
                )
        except (OSError, TimeoutError, UnicodeError):
            return False
        return any(address[0] == peer for *_, address in addresses)
    return False


class LanServer:
    """Shared aiohttp application serving all configured devices on one port."""

    def __init__(self, port: int, callbacks: Callbacks | None = None) -> None:
        self.port = port
        self.bound_port = port  # updated by the binder (0 = OS-assigned)
        self._callbacks = callbacks or {}
        self._devices_by_key_id: dict[int, AehW4e1Device] = {}
        self._devices_by_ip: dict[str, AehW4e1Device] = {}

        self.app = web.Application()
        self.app.add_routes(
            [
                web.post(KEY_EXCHANGE_PATH, self._key_exchange_handler),
                web.get(COMMANDS_PATH, self._commands_handler),
                *(web.post(path, self._datapoint_handler) for path in DATAPONT_PATHS),
            ]
        )

    # ------------------------------------------------------------ registration

    @property
    def device_count(self) -> int:
        return len(self._devices_by_key_id)

    def register(self, device: AehW4e1Device) -> None:
        self._devices_by_key_id[device.config.lanip_key_id] = device
        if device.config.host:
            self._devices_by_ip.setdefault(device.config.host, device)

    def unregister(self, device: AehW4e1Device) -> None:
        if self._devices_by_key_id.get(device.config.lanip_key_id) is device:
            self._devices_by_key_id.pop(device.config.lanip_key_id, None)
        self._remove_device_ips(device)

    def _remove_device_ips(self, device: AehW4e1Device) -> None:
        """Remove every stale source-IP mapping owned by a device."""
        for mapped_ip, mapped_device in tuple(self._devices_by_ip.items()):
            if mapped_device is device:
                self._devices_by_ip.pop(mapped_ip, None)

    def _bind_ip(self, device: AehW4e1Device, ip: str) -> None:
        """Re-bind the source-IP map after a positively identified contact."""
        current = self._devices_by_ip.get(ip)
        if current is device:
            for mapped_ip, mapped_device in tuple(self._devices_by_ip.items()):
                if mapped_device is device and mapped_ip != ip:
                    self._devices_by_ip.pop(mapped_ip, None)
        else:
            if current is not None:
                _LOGGER.warning(
                    "IP %s moved from %s to %s", ip, current.config.name, device.config.name
                )
                current.clear_command_peer(ip)
                self._devices_by_ip.pop(ip, None)
            self._remove_device_ips(device)
            self._devices_by_ip[ip] = device
        device.handle_peer_ip(ip, authenticated=True)
        # Always surface the authenticated address. A preceding unauthenticated
        # subnet scan may already have updated the in-memory host, while the
        # config entry still contains the previous address.
        if callback := self._callbacks.get("ip_changed"):
            callback(device, ip)

    # ---------------------------------------------------------------- handlers

    async def _key_exchange_handler(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except (TypeError, ValueError):
            return web.Response(status=400, text="Invalid JSON")
        if not isinstance(data, dict):
            return web.Response(status=400, text="Invalid key exchange")
        key = data.get("key_exchange", {})
        try:
            key_id = int(key["key_id"])
        except (KeyError, TypeError, ValueError):
            _LOGGER.warning("Malformed key exchange from %s", request.remote)
            return web.Response(status=400, text="Invalid key exchange")
        device = self._devices_by_key_id.get(key_id)
        if device is None:
            # Unknown module: it may belong to another host, or its key was
            # replaced. Reply 404 as the module expects for unknown ids.
            _LOGGER.info("Key exchange from %s with unknown key_id %s", request.remote, key_id)
            if callback := self._callbacks.get("unknown_key_id"):
                callback(key_id, request.remote)
            return web.Response(status=404, text="Unknown key id")
        ip = request.remote
        host = device.config.host
        if (
            ip is None
            or not await _matches_host(host, ip)
            or device.config.host != host
            or self._devices_by_key_id.get(key_id) is not device
        ):
            _LOGGER.debug("Key exchange from unexpected IP %s", ip)
            return web.Response(status=404, text="Unknown device")
        try:
            reply = device.handle_key_exchange(key, ip)
        except (KeyIdMismatch, ValueError, KeyError, TypeError) as ex:
            _LOGGER.error("Invalid key exchange from %s: %s", request.remote, ex)
            return web.Response(status=400, text="Invalid key exchange")
        return web.json_response(reply)

    async def _commands_handler(self, request: web.Request) -> web.Response:
        ip = request.remote
        if ip is None:
            return web.Response(status=404, text="Unknown device")
        matches = [device for device in self._devices_by_key_id.values() if device.command_peer == ip]
        if len(matches) != 1:
            _LOGGER.debug("Commands poll without a unique session at %s", ip)
            return web.Response(status=404, text="Unknown device")
        device = matches[0]
        return web.json_response(device.session.encrypt_message(device.handle_commands_request()))

    async def _datapoint_handler(self, request: web.Request) -> web.Response:
        ip = request.remote
        if ip is None:
            return web.Response(status=400, text="Missing peer address")
        try:
            data = await request.json()
        except (TypeError, ValueError):
            return web.Response(status=400, text="Invalid JSON")
        if not isinstance(data, dict):
            return web.Response(status=400, text="Invalid datapoint")
        device = self._devices_by_ip.get(ip)
        decrypted = None
        if device is not None:
            decrypted = device.try_decrypt_update(data)
        if decrypted is None:
            # Source-IP mapping stale (IPs swapped): try every device session;
            # a valid signature is cryptographic proof of identity.
            for candidate in self._devices_by_key_id.values():
                if candidate is device:
                    continue
                decrypted = candidate.try_decrypt_update(data)
                if decrypted is not None:
                    device = candidate
                    _LOGGER.info(
                        "Datapoint from %s attributed to %s by signature",
                        ip,
                        candidate.config.name,
                    )
                    break
        if decrypted is None or device is None:
            _LOGGER.error("Failed to decrypt/validate datapoint from %s", ip)
            if callback := self._callbacks.get("invalid_datapoint"):
                callback(ip)
            return web.Response(status=400, text="Invalid signature")
        self._bind_ip(device, ip)
        try:
            device.handle_property_update(decrypted)
        except Exception:  # noqa: BLE001 - never break the module's poll loop
            _LOGGER.exception("Failed to handle property update")
        return web.Response(status=200)
