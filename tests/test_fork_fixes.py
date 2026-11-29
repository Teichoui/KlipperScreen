"""Regression tests for fixes made on top of upstream's network/async code.

Kept in one file so the fork-only fixes are easy to find. Headless: no display.
"""

import concurrent.futures
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import gi

    gi.require_version("NM", "1.0")
    from gi.repository import NM, GLib

    from ks_includes import async_utils
    from ks_includes.gio_nm import NetworkManagerClient, WirelessDevice
except Exception as exc:  # pragma: no cover - environment without libnm/GI
    raise unittest.SkipTest(f"libnm/GI unavailable: {exc}")


def _device(name, state, wireless=True):
    return WirelessDevice(interface=name, wireless=wireless, state=int(state), ip_address="?")


class DefaultInterfaceTests(unittest.TestCase):
    """An unmanaged WiFi-Direct p2p0 must never win over a usable wlan0."""

    def _manager(self):
        manager = NetworkManagerClient.__new__(NetworkManagerClient)
        manager.client = SimpleNamespace(get_primary_connection=lambda: None)
        return manager

    def test_managed_wifi_preferred_over_listed_first_unmanaged(self):
        devices = (
            _device("p2p0", NM.DeviceState.UNMANAGED),
            _device("wlan0", NM.DeviceState.DISCONNECTED),
        )
        self.assertEqual(self._manager()._default_interface(devices), "wlan0")

    def test_unmanaged_wifi_is_still_the_fallback(self):
        devices = (_device("p2p0", NM.DeviceState.UNMANAGED),)
        self.assertEqual(self._manager()._default_interface(devices), "p2p0")

    def test_wifi_preferred_over_ethernet(self):
        devices = (
            _device("eth0", NM.DeviceState.ACTIVATED, wireless=False),
            _device("wlan0", NM.DeviceState.DISCONNECTED),
        )
        self.assertEqual(self._manager()._default_interface(devices), "wlan0")


class StartIdempotentTests(unittest.TestCase):
    def test_second_start_does_not_invalidate_pending_initialization(self):
        manager = NetworkManagerClient(
            on_snapshot=lambda _s: None,
            on_operation=lambda _r: None,
            client_factory=lambda cancellable, ready: None,  # never completes
            client_finish=lambda result: None,
        )
        manager.start()
        generation = manager.generation
        manager.start()
        self.assertEqual(manager.generation, generation)
        self.assertTrue(manager.starting)


class FormatTimeTests(unittest.TestCase):
    def test_fractional_seconds_use_the_displayed_count_for_plural(self):
        import builtins

        builtins.__dict__.setdefault("_", lambda s: s)
        from ks_includes.screen_panel import ScreenPanel

        self.assertIn("seconds", ScreenPanel.format_time(1.9))
        self.assertNotIn("seconds", ScreenPanel.format_time(1.0))


class BedMeshPositionTests(unittest.TestCase):
    def test_default_profile_is_counted_once(self):
        import builtins

        builtins.__dict__.setdefault("_", lambda s: s)
        from panels.bed_mesh import Panel

        panel = Panel.__new__(Panel)
        panel.profiles = {"": {}, "default": {}, "a": {}, "z": {}}
        # Rows: "" (0), default (1), a (2), z (3)
        self.assertEqual(panel._get_position(""), 0)
        self.assertEqual(panel._get_position("default"), 1)
        self.assertEqual(panel._get_position("a"), 2)
        self.assertEqual(panel._get_position("z"), 3)


class GtkThreadCancelTests(unittest.TestCase):
    def test_cancelled_future_skips_callback_without_error(self):
        import threading

        calls = []
        fut_holder = {}

        def worker():
            fut_holder["fut"] = async_utils.on_gtk_thread(calls.append, 1)

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        fut = fut_holder["fut"]
        self.assertTrue(fut.cancel())
        # Run the queued idle callback on the main context.
        context = GLib.MainContext.default()
        while context.iteration(False):
            pass
        self.assertEqual(calls, [])
        with self.assertRaises(concurrent.futures.CancelledError):
            fut.result(timeout=0)


if __name__ == "__main__":
    unittest.main()
