"""Regression tests for the Wi-Fi device stale-path bug in the async sdbus backend.

NetworkManager re-creates the wireless device under a new D-Bus path when the
radio is toggled. The cached ``wlan_device`` proxy must be re-resolved, or later
accesses fail with a stale-object error. These tests verify that
``toggle_wifi`` and ``_refresh_wlan_device_if_stale`` re-resolve the device.
"""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import sdbus  # noqa: F401  (import check only)

    import ks_includes.sdbus_nm as sdbus_nm
except Exception as exc:  # pragma: no cover - environment without the sdbus backend
    raise unittest.SkipTest(f"sdbus backend unavailable: {exc}")


def _wifi_type():
    return sdbus_nm.enums.DeviceType.WIFI


class FakeDevice:
    """Stand-in for NetworkDeviceGeneric: reports itself as wireless or not."""

    def __init__(self, path, is_wifi):
        self.path = path
        self.is_wifi = is_wifi

    @property
    def device_type(self):
        async def _get():
            return _wifi_type() if self.is_wifi else sdbus_nm.enums.DeviceType.WIRELESS

        return _get()


def fake_devices(wireless_path):
    """Patch the module device constructors so resolution is deterministic.

    ``_resolve_wireless_device`` reads these names from module globals, so the
    patch must be active on the module while the awaited code runs.
    """

    def make_generic(path):
        return FakeDevice(path, is_wifi=path == wireless_path)

    class FakeWireless(SimpleNamespace):
        # _resolve_wireless_device skips unmanaged devices (e.g. p2p0), so the
        # fake needs an awaitable ``state`` like the real NetworkDeviceWireless.
        @property
        def state(self):
            async def _get():
                return sdbus_nm.enums.DeviceState.DISCONNECTED

            return _get()

    def make_wireless(path):
        return FakeWireless(path=path, kind="wireless")

    return mock.patch.multiple(
        sdbus_nm,
        NetworkDeviceGeneric=make_generic,
        NetworkDeviceWireless=make_wireless,
    )


def make_manager(device_paths):
    """A bare SdbusNm with only the attributes the tested methods touch."""
    obj = sdbus_nm.SdbusNm.__new__(sdbus_nm.SdbusNm)
    obj.nm = SimpleNamespace()
    obj.nm._paths = list(device_paths)

    async def get_devices():
        return list(obj.nm._paths)

    obj.nm.get_devices = get_devices
    obj.nm.wireless_enabled = SimpleNamespace(
        set_async=mock.AsyncMock(side_effect=lambda enable: setattr(obj.nm, "_enabled", enable))
    )
    obj.wlan_device = None
    obj.wlan_device_path = None
    obj.wifi = False
    obj.popup = lambda *args, **kwargs: None
    obj.monitor_connection = False
    obj._monitor_task = None
    obj._destroyed = False
    return obj


class ToggleWifiReResolvesTests(unittest.TestCase):
    def test_toggle_wifi_picks_up_new_device_path(self):
        old_path = "/org/freedesktop/NetworkManager/Devices/3"
        new_path = "/org/freedesktop/NetworkManager/Devices/5"
        obj = make_manager([new_path])
        # The proxy from a previous resolution still points at the old path.
        obj.wlan_device = SimpleNamespace(path=old_path)
        obj.wlan_device_path = old_path

        with fake_devices(new_path):
            asyncio.run(obj.toggle_wifi(True))

        self.assertEqual(obj.wlan_device_path, new_path)
        self.assertEqual(obj.wlan_device.path, new_path)
        obj.nm.wireless_enabled.set_async.assert_awaited_once_with(True)

    def test_toggle_wifi_moves_away_from_stale_path(self):
        old_path = "/org/freedesktop/NetworkManager/Devices/3"
        new_path = "/org/freedesktop/NetworkManager/Devices/5"
        obj = make_manager([new_path])
        obj.wlan_device = SimpleNamespace(path=old_path)
        obj.wlan_device_path = old_path

        with fake_devices(new_path):
            asyncio.run(obj.toggle_wifi(True))

        self.assertIsNot(obj.wlan_device_path, old_path)


class RefreshIfStaleTests(unittest.TestCase):
    def test_refresh_when_path_gone(self):
        old_path = "/org/freedesktop/NetworkManager/Devices/1"
        new_path = "/org/freedesktop/NetworkManager/Devices/9"
        obj = make_manager([new_path])
        obj.wlan_device = SimpleNamespace(path=old_path)
        obj.wlan_device_path = old_path

        with fake_devices(new_path):
            asyncio.run(obj._refresh_wlan_device_if_stale())

        self.assertEqual(obj.wlan_device_path, new_path)

    def test_refresh_noop_when_path_still_valid(self):
        valid_path = "/org/freedesktop/NetworkManager/Devices/9"
        obj = make_manager([valid_path])
        live = SimpleNamespace(path=valid_path)
        obj.wlan_device = live
        obj.wlan_device_path = valid_path

        with fake_devices(valid_path):
            asyncio.run(obj._refresh_wlan_device_if_stale())

        # Not stale: the cached proxy must be left untouched (no re-resolution).
        self.assertIs(obj.wlan_device, live)


class PrimaryInterfaceTests(unittest.TestCase):
    def test_primary_connection_vanishing_falls_back_to_wifi_device(self):
        async def primary():
            return "/org/freedesktop/NetworkManager/ActiveConnection/1"

        async def iface():
            return "wlan0"

        class Vanished:
            def __init__(self, path):
                pass

            @property
            def devices(self):
                async def _get():
                    raise sdbus.DbusUnknownObjectError("gone")

                return _get()

        obj = make_manager([])
        obj.nm.primary_connection = primary()
        obj.wlan_device = SimpleNamespace(interface=iface())
        with mock.patch.object(sdbus_nm, "ActiveConnection", Vanished):
            result = asyncio.run(obj.get_primary_interface())
        self.assertEqual(result, "wlan0")


class PreferManagedWifiTests(unittest.TestCase):
    """Chipsets with a WiFi-Direct p2p0 twin: never pick the unmanaged one."""

    UNMANAGED = "/org/freedesktop/NetworkManager/Devices/2"  # p2p0
    MANAGED = "/org/freedesktop/NetworkManager/Devices/3"  # wlan0

    def _resolve(self, paths, unmanaged):
        class Generic:
            def __init__(self, path):
                self.path = path

            @property
            def device_type(self):
                async def _get():
                    return _wifi_type()

                return _get()

        class Wireless(SimpleNamespace):
            @property
            def state(self):
                async def _get():
                    states = sdbus_nm.enums.DeviceState
                    return states.UNMANAGED if self.path in unmanaged else states.DISCONNECTED

                return _get()

        obj = make_manager(paths)
        with mock.patch.multiple(
            sdbus_nm,
            NetworkDeviceGeneric=Generic,
            NetworkDeviceWireless=lambda path: Wireless(path=path),
        ):
            asyncio.run(obj._resolve_wireless_device())
        return obj

    def test_managed_device_wins_even_when_listed_after_unmanaged(self):
        obj = self._resolve([self.UNMANAGED, self.MANAGED], {self.UNMANAGED})
        self.assertEqual(obj.wlan_device_path, self.MANAGED)
        self.assertTrue(obj.wifi)

    def test_falls_back_to_unmanaged_when_nothing_else(self):
        obj = self._resolve([self.UNMANAGED], {self.UNMANAGED})
        self.assertEqual(obj.wlan_device_path, self.UNMANAGED)
        self.assertTrue(obj.wifi)


if __name__ == "__main__":
    unittest.main()
