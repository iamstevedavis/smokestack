"""Bluetooth through an ESPHome Bluetooth Proxy.

`proxy_link` connects to one proxy over its native API and makes bleak, and
pytboss with it, scan and connect through that proxy instead of the host's
BlueZ. See docs/specs/2026-12-04-ble-proxy.md.

Needs the `ble-proxy` extra (bleak-esphome). Imported lazily, so installs
without it still run the other sources.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_PORT = 6053
CONNECT_TIMEOUT_SECONDS = 15.0
FIND_TIMEOUT_SECONDS = 30.0
KEY_SETTING = "SMOKESTACK_BLE_PROXY_KEY"


def parse_host(value: str) -> tuple[str, int]:
    """Split `host`, `host:port` or `[v6]:port` into a host and port.

    The port defaults to 6053, ESPHome's API port.
    """
    value = value.strip()
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        port = rest.removeprefix(":")
    elif value.count(":") == 1:
        host, port = value.split(":")
    else:
        host, port = value, ""  # a name, an IPv4 address or a bare IPv6 one
    if not host:
        raise ValueError(f"No Bluetooth proxy host in {value!r}")
    if not port:
        return host, DEFAULT_PORT
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"Bad Bluetooth proxy port in {value!r}")
    return host, int(port)


def _api_client(host: str, port: int, key: str) -> Any:
    """The ESPHome API client. A seam for the tests."""
    from aioesphomeapi import APIClient

    return APIClient(host, port, None, noise_psk=key or None, client_info="smokestack")


class ProxyLink:
    """An open connection to the proxy, through which bleak now connects."""

    def __init__(self, manager: Any, label: str) -> None:
        self._manager = manager
        self.label = label

    async def find_device(
        self, name: str, timeout: float = FIND_TIMEOUT_SECONDS, interval: float = 0.5
    ) -> Any:
        """The `BLEDevice` the proxy has seen advertising as `name`.

        Matched by name: the grill's address is random. Raises RuntimeError
        after `timeout` seconds without it.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            for info in self._manager.async_discovered_service_info(True):
                if info.name == name:
                    device = self._manager.async_ble_device_from_address(
                        info.address, True
                    )
                    if device is not None:
                        logger.info(
                            "Bluetooth proxy %s sees %s at %s dBm",
                            self.label,
                            name,
                            info.rssi,
                        )
                        return device
            if loop.time() >= deadline:
                raise RuntimeError(
                    f"The Bluetooth proxy at {self.label} hasn't seen {name!r} "
                    f"in {timeout:.0f} s. Check the grill is on and in the "
                    "proxy's range, and close the Pit Boss app: the grill "
                    "takes one Bluetooth connection at a time and stops "
                    "advertising while it has one."
                )
            await asyncio.sleep(interval)


def _make_manager() -> Any:
    """A habluetooth manager with no local adapters: only the proxy scans."""
    import habluetooth
    from bluetooth_adapters.adapters import BluetoothAdapters

    class NoLocalAdapters(BluetoothAdapters):
        async def refresh(self) -> None:
            return None

        @property
        def history(self) -> dict[str, Any]:
            return {}

        @property
        def adapters(self) -> dict[str, Any]:
            return {}

        @property
        def default_adapter(self) -> str:
            return ""

    class ProxyOnlyManager(habluetooth.BluetoothManager):
        def _discover_service_info(self, service_info: Any) -> None:
            # Home Assistant dispatches discoveries here; we look them up
            # when needed instead.
            return None

    return ProxyOnlyManager(bluetooth_adapters=NoLocalAdapters())


@asynccontextmanager
async def pytboss_through_proxy() -> AsyncIterator[None]:
    """Point pytboss's Bluetooth client class at habluetooth's wrapper.

    pytboss binds `BleakClientWithServiceCache` when it is imported, so the
    manager's patch of bleak_retry_connector doesn't reach it if pytboss was
    imported first. Put back on exit.
    """
    import pytboss.ble
    from habluetooth.usage import HaBleakClientWithServiceCache

    original = pytboss.ble.BleakClientWithServiceCache
    pytboss.ble.BleakClientWithServiceCache = HaBleakClientWithServiceCache
    try:
        yield
    finally:
        pytboss.ble.BleakClientWithServiceCache = original


def _connect_error(label: str, exc: BaseException) -> RuntimeError:
    from aioesphomeapi import (
        EncryptionPlaintextAPIError,
        InvalidEncryptionKeyAPIError,
        RequiresEncryptionAPIError,
    )

    if isinstance(exc, (InvalidEncryptionKeyAPIError, RequiresEncryptionAPIError)):
        return RuntimeError(
            f"The Bluetooth proxy at {label} rejected the encryption key: {exc}. "
            f"Set {KEY_SETTING} to the API encryption key in the proxy's "
            "ESPHome config."
        )
    if isinstance(exc, EncryptionPlaintextAPIError):
        return RuntimeError(
            f"The Bluetooth proxy at {label} has no encryption key, but "
            f"{KEY_SETTING} is set. Clear it, or add the key to the proxy."
        )
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return RuntimeError(
            f"Can't reach the Bluetooth proxy at {label}: no answer in "
            f"{CONNECT_TIMEOUT_SECONDS:.0f} s. Check it is powered and on the "
            "network."
        )
    return RuntimeError(f"Can't reach the Bluetooth proxy at {label}: {exc}")


@asynccontextmanager
async def proxy_link(
    host: str,
    key: str = "",
    connect_timeout: float = CONNECT_TIMEOUT_SECONDS,
    make_client: Callable[[str, int, str], Any] | None = None,
) -> AsyncIterator[ProxyLink]:
    """Connect to the proxy and route bleak through it until the block exits.

    Raises RuntimeError with a readable message if the proxy can't be
    reached, rejects the key, or can't make connections.
    """
    import habluetooth
    from aioesphomeapi import APIConnectionError, BluetoothProxyFeature

    import bleak_esphome

    address, port = parse_host(host)
    label = f"{address}:{port}"
    manager = _make_manager()
    habluetooth.set_manager(manager)
    await manager.async_setup()
    cli = (make_client or _api_client)(address, port, key)
    client_data: Any = None
    unregister: Callable[[], None] | None = None

    async def on_stop(expected: bool) -> None:
        # The proxy went away: tell the Bluetooth clients on it at once, so
        # pytboss sees the drop instead of waiting for a request to time out.
        if not expected:
            logger.warning("Lost the Bluetooth proxy at %s", label)
        if client_data is not None:
            for callback in list(client_data.disconnect_callbacks):
                try:
                    callback()
                except Exception:  # noqa: BLE001
                    logger.debug("Disconnect callback failed", exc_info=True)

    try:
        try:
            await asyncio.wait_for(
                cli.connect(on_stop=on_stop, login=True), connect_timeout
            )
            device_info = await asyncio.wait_for(cli.device_info(), connect_timeout)
        except (APIConnectionError, TimeoutError, asyncio.TimeoutError) as exc:
            raise _connect_error(label, exc) from exc
        flags = device_info.bluetooth_proxy_feature_flags_compat(cli.api_version)
        if not flags & BluetoothProxyFeature.ACTIVE_CONNECTIONS:
            raise RuntimeError(
                f"The ESPHome device at {label} ({device_info.name}) "
                + (
                    "only listens; it can't connect to the grill. Turn on "
                    "`active: true` under `bluetooth_proxy:` in its config."
                    if flags
                    else "isn't a Bluetooth proxy."
                )
            )
        client_data = bleak_esphome.connect_scanner(cli, device_info, True)
        scanner = client_data.scanner
        scanner.async_setup()
        unregister = manager.async_register_scanner(scanner)
        logger.info("Connected to Bluetooth proxy %s (%s)", label, device_info.name)
        async with pytboss_through_proxy():
            yield ProxyLink(manager, label)
    finally:
        if unregister is not None:
            unregister()
        try:
            await cli.disconnect()
        except Exception:  # noqa: BLE001
            logger.debug("Proxy disconnect failed", exc_info=True)
        manager.async_stop()
