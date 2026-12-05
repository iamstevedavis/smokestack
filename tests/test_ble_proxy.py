"""The ESPHome Bluetooth Proxy link and the ble_proxy source.

The proxy is a fake ESPHome API client; the habluetooth manager, the
bleak-esphome scanner and the pytboss hook are the real ones.
"""

from __future__ import annotations

import asyncio
import inspect

import pytest

pytest.importorskip("bleak_esphome")

import bleak  # noqa: E402
import bleak_retry_connector  # noqa: E402
import pytboss.ble  # noqa: E402
from aioesphomeapi import (  # noqa: E402
    APIConnectionError,
    APIVersion,
    BluetoothLEAdvertisement,
    BluetoothProxyFeature,
    DeviceInfo,
    EncryptionPlaintextAPIError,
    InvalidEncryptionKeyAPIError,
)

from smokestack.config import Settings  # noqa: E402
from smokestack.runtime import make_source  # noqa: E402
from smokestack.sources.ble_proxy import parse_host, proxy_link  # noqa: E402
from smokestack.sources.pytboss_ble_proxy import PytbossBleProxySource  # noqa: E402

ACTIVE = BluetoothProxyFeature.PASSIVE_SCAN | BluetoothProxyFeature.ACTIVE_CONNECTIONS
GRILL = "PBL-TEST"
GRILL_ADDRESS = 0x112233445566


class FakeProxy:
    """Enough of aioesphomeapi.APIClient for bleak-esphome's scanner."""

    def __init__(self, error=None, flags=ACTIVE, hang=False):
        self.error = error
        self.flags = flags
        self.hang = hang
        self.api_version = APIVersion(major=1, minor=12)
        self.on_stop = None
        self.disconnected = False
        self.made_with = None
        self._advertisements = None

    def __call__(self, host, port, key):
        self.made_with = (host, port, key)
        return self

    async def connect(self, on_stop=None, login=False):
        self.on_stop = on_stop
        if self.hang:
            await asyncio.sleep(3600)
        if self.error is not None:
            raise self.error

    async def device_info(self):
        return DeviceInfo(
            name="proxy",
            mac_address="AA:BB:CC:DD:EE:FF",
            bluetooth_proxy_feature_flags=self.flags,
        )

    async def disconnect(self, force=False):
        self.disconnected = True

    def subscribe_bluetooth_connections_free(self, callback):
        return lambda: None

    def subscribe_bluetooth_scanner_state(self, callback):
        return lambda: None

    def subscribe_bluetooth_le_raw_advertisements(self, callback):
        return lambda: None

    def subscribe_bluetooth_le_advertisements(self, callback):
        self._advertisements = callback
        return lambda: None

    def advertise(self, name=GRILL, address=GRILL_ADDRESS, rssi=-79):
        self._advertisements(
            BluetoothLEAdvertisement(
                address=address,
                rssi=rssi,
                address_type=1,
                name=name,
                service_uuids=[],
                service_data={},
                manufacturer_data={},
            )
        )


@pytest.fixture
def plain_bleak():
    """Each test starts and must end with bleak and pytboss untouched."""
    original = (
        bleak.BleakClient,
        bleak_retry_connector.BleakClientWithServiceCache,
        pytboss.ble.BleakClientWithServiceCache,
    )
    yield original
    assert (
        bleak.BleakClient,
        bleak_retry_connector.BleakClientWithServiceCache,
        pytboss.ble.BleakClientWithServiceCache,
    ) == original


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("192.168.1.107", ("192.168.1.107", 6053)),
        (" proxy.local:6054 ", ("proxy.local", 6054)),
        ("[fe80::1]:6053", ("fe80::1", 6053)),
        ("fe80::1", ("fe80::1", 6053)),
    ],
)
def test_proxy_host_parses_with_the_default_port(value, expected):
    assert parse_host(value) == expected


@pytest.mark.parametrize("value", ["proxy:abc", "proxy:0", "proxy:70000", ":6053"])
def test_bad_proxy_hosts_are_rejected(value):
    with pytest.raises(ValueError, match="Bluetooth proxy"):
        parse_host(value)


async def test_pytboss_connects_through_the_proxy_only_inside_the_link(plain_bleak):
    """The hook: pytboss bound the client class at import, before the
    manager patched bleak, so the link has to repoint it, then put it back."""
    from habluetooth.usage import HaBleakClientWithServiceCache

    proxy = FakeProxy()
    async with proxy_link("192.168.1.107", make_client=proxy):
        assert pytboss.ble.BleakClientWithServiceCache is HaBleakClientWithServiceCache
        assert bleak_retry_connector.BleakClientWithServiceCache is (
            HaBleakClientWithServiceCache
        )
    assert proxy.disconnected
    assert proxy.made_with == ("192.168.1.107", 6053, "")


def test_pytboss_still_binds_the_client_class_the_hook_replaces():
    """If pytboss stops importing the class by this name, the hook would
    silently do nothing and connections would go through BlueZ."""
    assert pytboss.ble.BleakClientWithServiceCache is (
        bleak_retry_connector.BleakClientWithServiceCache
    )
    source = inspect.getsource(pytboss.ble.BleConnection)
    assert "client_class=BleakClientWithServiceCache" in source


async def test_the_link_finds_the_grill_by_name(plain_bleak):
    proxy = FakeProxy()
    async with proxy_link("proxy:6054", "a2V5", make_client=proxy) as link:
        proxy.advertise(name="something-else", address=0x665544332211)
        proxy.advertise()
        device = await link.find_device(GRILL, timeout=1)
    assert device.name == GRILL
    assert proxy.made_with == ("proxy", 6054, "a2V5")


async def test_a_grill_the_proxy_cant_see_is_reported(plain_bleak):
    proxy = FakeProxy()
    async with proxy_link("192.168.1.107", make_client=proxy) as link:
        with pytest.raises(RuntimeError, match="hasn't seen 'PBL-TEST'.*Pit Boss app"):
            await link.find_device(GRILL, timeout=0.2, interval=0.05)


async def test_an_offline_proxy_times_out_with_its_address(plain_bleak):
    proxy = FakeProxy(hang=True)
    with pytest.raises(RuntimeError, match=r"Can't reach the Bluetooth proxy at 10\.0\.0\.9:6053"):
        async with proxy_link("10.0.0.9", connect_timeout=0.1, make_client=proxy):
            pass
    assert proxy.disconnected


async def test_an_unreachable_proxy_says_why(plain_bleak):
    proxy = FakeProxy(error=APIConnectionError("Connection refused"))
    with pytest.raises(RuntimeError, match="Can't reach.*Connection refused"):
        async with proxy_link("10.0.0.9", make_client=proxy):
            pass


async def test_a_wrong_key_names_the_setting(plain_bleak):
    proxy = FakeProxy(error=InvalidEncryptionKeyAPIError("bad key"))
    with pytest.raises(RuntimeError, match="encryption key.*SMOKESTACK_BLE_PROXY_KEY"):
        async with proxy_link("10.0.0.9", "a2V5", make_client=proxy):
            pass


async def test_a_key_for_a_proxy_without_one_says_to_clear_it(plain_bleak):
    proxy = FakeProxy(error=EncryptionPlaintextAPIError("plaintext"))
    with pytest.raises(RuntimeError, match="no encryption key.*Clear it"):
        async with proxy_link("10.0.0.9", "a2V5", make_client=proxy):
            pass


async def test_a_passive_proxy_is_refused(plain_bleak):
    proxy = FakeProxy(flags=BluetoothProxyFeature.PASSIVE_SCAN)
    with pytest.raises(RuntimeError, match="only listens.*active: true"):
        async with proxy_link("10.0.0.9", make_client=proxy):
            pass


async def test_a_device_that_isnt_a_proxy_is_refused(plain_bleak):
    proxy = FakeProxy(flags=0)
    with pytest.raises(RuntimeError, match="isn't a Bluetooth proxy"):
        async with proxy_link("10.0.0.9", make_client=proxy):
            pass


async def test_losing_the_proxy_tells_its_bluetooth_clients(plain_bleak):
    proxy = FakeProxy()
    dropped = []
    async with proxy_link("10.0.0.9", make_client=proxy):
        # bleak-esphome's client registers here while it is connected.
        from habluetooth import get_manager

        scanner = next(iter(get_manager().async_current_scanners()))
        client_data = scanner.connector.client.keywords["client_data"]
        client_data.disconnect_callbacks.add(lambda: dropped.append(True))
        await proxy.on_stop(False)
    assert dropped == [True]


def test_ble_proxy_source_needs_a_name_and_a_proxy():
    source = PytbossBleProxySource(model="PB850PS2", device_name="", password="")
    with pytest.raises(ValueError, match="device_name"):
        source.validate()
    source.device_name = GRILL
    with pytest.raises(ValueError, match="ble_proxy_host"):
        source.validate()
    source.proxy_host = "proxy:nope"
    with pytest.raises(ValueError, match="port"):
        source.validate()
    source.proxy_host = "192.168.1.107"
    source.validate()
    assert source.name == "ble_proxy"


def test_proxy_settings_come_from_the_env_and_reach_the_source(monkeypatch):
    monkeypatch.setenv("PITBOSS_SOURCE", "ble_proxy")
    monkeypatch.setenv("PITBOSS_DEVICE_NAME", GRILL)
    monkeypatch.setenv("SMOKESTACK_BLE_PROXY_HOST", "192.168.1.107")
    monkeypatch.setenv("SMOKESTACK_BLE_PROXY_KEY", "a2V5")
    source = make_source(Settings.from_env())
    assert isinstance(source, PytbossBleProxySource)
    assert (source.device_name, source.proxy_host, source.proxy_key) == (
        GRILL,
        "192.168.1.107",
        "a2V5",
    )


async def test_ble_proxy_source_reads_through_the_proxy(monkeypatch, plain_bleak):
    """The whole session: link up, grill found, pytboss gets the proxy's
    device, the link is torn down when the session ends."""
    import smokestack.sources.ble_proxy as ble_proxy
    import smokestack.sources.pytboss_ble as pytboss_ble

    proxy = FakeProxy()
    real_link = ble_proxy.proxy_link

    def link(host, key):
        return real_link(host, key, make_client=proxy)

    monkeypatch.setattr(ble_proxy, "proxy_link", link)
    seen = {}

    class FakeBoss:
        def __init__(self, connection, model, password):
            seen["device"] = connection._ble_device
            seen["client_class"] = pytboss.ble.BleakClientWithServiceCache

        async def start(self):
            pass

        async def stop(self):
            seen["stopped"] = True

    async def poll(self, boss, refresher):
        return {"grillTemp": 225}

    import pytboss as pytboss_pkg

    monkeypatch.setattr(pytboss_pkg, "PitBoss", FakeBoss)
    monkeypatch.setattr(pytboss_ble.PytbossBleSource, "_poll", poll)
    find = ble_proxy.ProxyLink.find_device

    async def advertise_then_find(self, name):
        proxy.advertise()
        return await find(self, name, timeout=1)

    monkeypatch.setattr(ble_proxy.ProxyLink, "find_device", advertise_then_find)

    source = PytbossBleProxySource(
        model="PB850PS2", device_name=GRILL, password="", proxy_host="10.0.0.9"
    )
    stream = source.readings()
    assert await anext(stream) == {"grillTemp": 225}
    await stream.aclose()

    from habluetooth.usage import HaBleakClientWithServiceCache

    assert seen["device"].name == GRILL
    assert seen["client_class"] is HaBleakClientWithServiceCache
    assert seen["stopped"] and proxy.disconnected
