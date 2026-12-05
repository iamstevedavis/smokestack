"""At-the-grill check for the WiFi move (#84): answers the spec's unknowns 1 and 2.

    Unknown 1: does PB.SetWifiCredentials make the grill try the new network at
               once, or only after a restart?
    Unknown 2: does Sys.Reboot drop the unsaved change (the move's undo)?

It moves the grill to a second network you name, WITHOUT saving (no
Config.Save), watches the station over Bluetooth for 60 s, then restarts the
WiFi module and checks the grill is back on its original network. If the
grill comes back on the test network instead, it puts the original network
back the same way. Only approved commands are sent: PB.SetWifiCredentials and
Sys.Reboot. The original WiFi password is read once with Config.Get, kept in
memory for that restore, and never printed.

Run it next to the grill, with the Pit Boss app at hand in case you need it:

    1. Stop the Smokestack container: the grill takes one Bluetooth connection.
    2. From a checkout with the ble-proxy extra installed:
         PITBOSS_PASSWORD=... .venv/bin/python scripts/wifi_move_check.py \\
             --proxy 192.168.1.107 --name PBL-...
       (Without --proxy it uses this machine's Bluetooth adapter.)
    3. Give it a second network the grill can reach, e.g. a guest network.
    4. Start the container again, and paste the summary into #84.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import os
import sys
import time
from collections.abc import AsyncIterator
from typing import Any

WATCH_SECONDS = 60
POLL_SECONDS = 2
REBOOT_WAIT_SECONDS = 90


def station(info: dict) -> tuple[str, str, bool]:
    """The station's (ssid, status, has address) from Sys.GetInfo."""
    wifi = info.get("wifi") or {}
    return (wifi.get("ssid") or "", wifi.get("status") or "", bool(wifi.get("sta_ip")))


def show(label: str, sta: tuple[str, str, bool]) -> None:
    ssid, status, has_ip = sta
    print(f"  {time.strftime('%H:%M:%S')} {label}: ssid={ssid!r} status={status!r} "
          f"address={'yes' if has_ip else 'no'}")


class Grill:
    """One Bluetooth session, through the proxy or the local adapter."""

    def __init__(self, args: argparse.Namespace, password: str) -> None:
        self.args = args
        self.password = password
        self.boss: Any = None
        self.conn: Any = None
        self._link: Any = None

    async def find(self) -> Any:
        if self._link is not None:
            return await self._link.find_device(self.args.name, timeout=REBOOT_WAIT_SECONDS)
        from bleak import BleakScanner

        device = await BleakScanner.find_device_by_name(
            self.args.name, timeout=REBOOT_WAIT_SECONDS
        )
        if device is None:
            raise RuntimeError(f"Can't see {self.args.name!r} over Bluetooth")
        return device

    async def connect(self) -> None:
        from pytboss import BleConnection, PitBoss

        self.conn = BleConnection(await self.find())
        self.boss = PitBoss(self.conn, self.args.model, password=self.password)
        await self.boss.start()

    async def disconnect(self) -> None:
        if self.boss is not None:
            with contextlib.suppress(Exception):
                await self.boss.stop()
        self.boss = self.conn = None

    async def info(self) -> dict:
        from pytboss.config import Config

        return await Config(self.conn).get_info()

    async def authed(self, call: Any) -> Any:
        """An authenticated call, retried once on Unauthorized: over Bluetooth
        the grill sometimes rejects the right password when pytboss's uptime
        estimate drifts (see sources/_pytboss.py poll_state)."""
        from pytboss.exceptions import Unauthorized

        try:
            return await call()
        except Unauthorized:
            self.boss._last_uptime = None
            return await call()

    @contextlib.asynccontextmanager
    async def session(self) -> AsyncIterator[Grill]:
        if self.args.proxy:
            from smokestack.sources.ble_proxy import proxy_link

            async with proxy_link(self.args.proxy, self.args.proxy_key) as link:
                self._link = link
                try:
                    yield self
                finally:
                    await self.disconnect()
        else:
            try:
                yield self
            finally:
                await self.disconnect()


async def reboot_and_read(grill: Grill) -> tuple[str, str, bool]:
    """Sys.Reboot, reconnect once the module is back, read the station."""
    print("Restarting the WiFi module (Sys.Reboot)...")
    with contextlib.suppress(Exception):
        await grill.authed(grill.boss.reboot)
    await grill.disconnect()
    await asyncio.sleep(10)
    deadline = time.monotonic() + REBOOT_WAIT_SECONDS
    while True:
        try:
            await grill.connect()
            break
        except Exception as exc:  # noqa: BLE001
            if time.monotonic() > deadline:
                raise RuntimeError(f"The grill didn't come back over Bluetooth: {exc}") from exc
            await asyncio.sleep(5)
    # The station needs a moment after boot to join a network.
    sta = station(await grill.info())
    for _ in range(30):
        if sta[2]:
            break
        await asyncio.sleep(POLL_SECONDS)
        sta = station(await grill.info())
    show("after restart", sta)
    return sta


async def run(args: argparse.Namespace) -> int:
    from pytboss.config import Config

    grill_password = os.environ.get("PITBOSS_PASSWORD", "")
    grill = Grill(args, grill_password)
    async with grill.session():
        await grill.connect()
        original = station(await grill.info())
        show("now", original)
        if not original[0] or not original[2]:
            print("The grill isn't joined to a network now; nothing to test against.")
            return 2
        # Config.Get with a key answers that subtree: {"ssid": ..., "pass": ...}.
        original_password = (await Config(grill.conn).get_config("wifi.sta")).get("pass")
        if original_password is None:
            print("Couldn't read the current WiFi settings (Config.Get); stopping before "
                  "changing anything.")
            return 2

        test_ssid = args.ssid or input("Test network name (SSID): ").strip()
        if test_ssid == original[0]:
            print("That's the network the grill is on now; pick a different one.")
            return 2
        test_password = getpass.getpass(f"Password for {test_ssid!r} (empty if open): ")
        print(f"\nMoving the grill to {test_ssid!r}, NOT saved, and watching for "
              f"{WATCH_SECONDS} s.")
        await grill.authed(lambda: grill.boss.set_wifi_credentials(test_ssid, test_password))

        seen: list[tuple[str, str, bool]] = []
        joined_test = False
        deadline = time.monotonic() + WATCH_SECONDS
        while time.monotonic() < deadline:
            sta = station(await grill.info())
            if not seen or sta != seen[-1]:
                show("watch", sta)
                seen.append(sta)
            if sta[0] == test_ssid and sta[2]:
                joined_test = True
                break
            await asyncio.sleep(POLL_SECONDS)
        left_original = any(s != original for s in seen)

        after = await reboot_and_read(grill)
        reverted = after[0] == original[0] and after[2]
        restored_by_script = False
        if not reverted:
            print(f"\nNot back on {original[0]!r}: putting the original network back.")
            await grill.authed(
                lambda: grill.boss.set_wifi_credentials(original[0], original_password)
            )
            after = await reboot_and_read(grill)
            restored_by_script = after[0] == original[0] and after[2]

    print("\n=== Summary for #84 (no passwords) ===")
    if joined_test:
        u1 = "at once: the grill joined the test network without a restart"
    elif left_original:
        u1 = "the station changed state without a restart, but didn't report the test SSID with an address within 60 s"
    else:
        u1 = "no change within 60 s: it looks like it only takes effect after a restart"
    print(f"Unknown 1 (PB.SetWifiCredentials takes effect): {u1}")
    def which(ssid: str) -> str:
        return {test_ssid: "test", original[0]: "original"}.get(ssid, "other")

    print("Station states seen while watching (network, status, address):",
          [(which(s[0]), s[1], s[2]) for s in seen])
    if reverted:
        u2 = "yes: after Sys.Reboot the grill was back on its original network"
    elif restored_by_script:
        u2 = "NO: after Sys.Reboot it kept the test network; the script restored the original"
    else:
        u2 = "NO, and the restore didn't take: put the grill back on your network with the Pit Boss app"
    print(f"Unknown 2 (Sys.Reboot drops the unsaved change): {u2}")
    return 0 if (reverted or restored_by_script) else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--name", required=True, help="the grill's Bluetooth name, PBL-...")
    parser.add_argument("--model", default="PB850PS2")
    parser.add_argument("--proxy", default="", help="ESPHome Bluetooth Proxy host[:port]")
    parser.add_argument("--proxy-key", default=os.environ.get("SMOKESTACK_BLE_PROXY_KEY", ""))
    parser.add_argument("--ssid", default="", help="the test network (asked if omitted)")
    sys.exit(asyncio.run(run(parser.parse_args())))


if __name__ == "__main__":
    main()
