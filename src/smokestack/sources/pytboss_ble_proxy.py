"""Pit Boss over Bluetooth through an ESPHome Bluetooth Proxy.

The same session as the `ble` source (polling, commands, password handling),
reached through a proxy near the grill instead of the host's adapter. Only
the transport differs: see docs/specs/2026-12-04-ble-proxy.md.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from smokestack.sources.pytboss_ble import PytbossBleSource


@dataclass
class PytbossBleProxySource(PytbossBleSource):
    """Poll a Pit Boss grill over BLE through an ESPHome proxy."""

    # The proxy's address: host, host:port or [v6]:port (default port 6053).
    proxy_host: str = ""
    # The proxy's API encryption key (base64), if it has one.
    proxy_key: str = ""
    name: str = "ble_proxy"

    def __post_init__(self) -> None:
        super().__post_init__()
        self._link: Any = None

    def validate(self) -> None:
        if not self.device_name:
            raise ValueError("device_name is required for PITBOSS_SOURCE=ble_proxy")
        if not self.proxy_host:
            raise ValueError(
                "ble_proxy_host is required for PITBOSS_SOURCE=ble_proxy"
            )
        from smokestack.sources.ble_proxy import parse_host

        parse_host(self.proxy_host)

    @asynccontextmanager
    async def _bluetooth(self) -> AsyncIterator[None]:
        """Open the proxy link for the session; close it after."""
        from smokestack.sources.ble_proxy import proxy_link

        async with proxy_link(self.proxy_host, self.proxy_key) as link:
            self._link = link
            try:
                yield
            finally:
                self._link = None

    async def _find_device(self) -> Any:
        return await self._link.find_device(self.device_name)
