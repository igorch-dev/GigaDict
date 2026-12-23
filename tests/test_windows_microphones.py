"""Use cases for live Windows microphone discovery (without recording real audio)."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from gigaam_dictate import audio, app, win_audio
from gigaam_dictate.config import DEFAULT_CONFIG, load_config
from gigaam_dictate.menu import Menu


A = win_audio.CaptureDevice("{endpoint-A}", "USB microphone")
B = win_audio.CaptureDevice("{endpoint-B}", "Headset microphone")
C = win_audio.CaptureDevice("{endpoint-C}", "USB microphone")


def snapshot(*devices, default=None):
    return win_audio.CaptureSnapshot(tuple(devices), default)


class FakeIcon:
    def __init__(self):
        self.menu = None
        self.refreshes = 0

    def update_menu(self):
        self.refreshes += 1


class FakeNativeCapture:
    opened = []
    seconds = 0.5
    failure = None

    def __init__(self, endpoint, callback):
        self.endpoint = endpoint
        self.callback = callback
        self.rate = 16000
        self.channels = 1
        self.error = None

    def start(self):
        self.opened.append(self.endpoint)
        n = int(self.seconds * self.rate)
        for start in range(0, n, 800):
            count = min(800, n-start)
            self.callback(np.full((count, 1), 0.1, dtype=np.float32), count, None, None)

    def stop(self):
        self.error = self.failure

    close = stop


class MicrophoneUseCases(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def app_with(self, spec=None):
        cfg = dict(DEFAULT_CONFIG, device_index=spec)
        with patch.object(app.sys, "platform", "win32"):
            return app.DictateApp(self.base, cfg)

    def submenu(self, menu):
        return next(i.submenu for i in menu.items if i.text == "Микрофон").items

    def test_one_real_mic_only_no_aliases_or_api_duplicates(self):
        available = snapshot(A, default=A.id)
        d = self.app_with()
        with patch.object(app.sys, "platform", "win32"), patch.object(
            app, "windows_capture_snapshot", return_value=available
        ):
            items = self.submenu(d._build_menu())
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].text, A.name)
            self.assertTrue(items[0].checked)
            self.assertNotIn("Обновить список микрофонов", [i.text for i in d._build_menu().items])

    def test_fresh_core_audio_catalog_filters_virtual_and_line_inputs(self):
        def fake_native(excluded):
            all_inputs = [A, win_audio.CaptureDevice("vb", "CABLE Output (VB-Audio Point)"),
                          win_audio.CaptureDevice("steam", "Steam Streaming Microphone"),
                          win_audio.CaptureDevice("mix", "Stereo Mix"),
                          win_audio.CaptureDevice("line", "Line Input (Realtek)")]
            return snapshot(*(d for d in all_inputs if not excluded(d.name)), default=A.id)
        with patch.object(win_audio, "capture_snapshot", side_effect=fake_native):
            self.assertEqual(audio.windows_capture_snapshot().devices, (A,))

    def test_connect_disconnect_updates_real_submenu_and_remembers_selection(self):
        d = self.app_with(A.id)
        d.icon = FakeIcon()
        first = snapshot(A, default=A.id)
        connected = snapshot(A, B, default=B.id)
        unplugged = snapshot(B, default=B.id)
        empty = snapshot()
        sequence = [first, connected, unplugged, empty, connected]
        with patch.object(app.sys, "platform", "win32"), patch.object(
            app, "windows_capture_snapshot", side_effect=sequence
        ), patch("gigaam_dictate.menu.to_pystray", side_effect=lambda menu: menu):
            menus = []
            for _ in sequence:
                self.assertTrue(d._refresh_windows_devices())
                menus.append(self.submenu(d.icon.menu))
            self.assertEqual([x.text for x in menus[0]], [A.name])
            self.assertEqual([x.text for x in menus[1]], [A.name, B.name])
            self.assertEqual([x.text for x in menus[2]], [B.name])
            self.assertFalse(menus[3][0].enabled)
            self.assertEqual([x.text for x in menus[4]], [A.name, B.name])
            self.assertTrue(menus[4][0].checked)
            self.assertEqual(d.cfg["device_index"], A.id)
            # Selecting the other mic persists the stable ID.
            menus[4][1].action()
            self.assertTrue(menus[4][1].checked)
            self.assertEqual(load_config(self.base)["device_index"], B.id)

    def test_system_default_change_without_plugging_updates_selection(self):
        d = self.app_with()
        d.icon = FakeIcon()
        snapshots = [snapshot(A, B, default=A.id), snapshot(A, B, default=B.id)]
        with patch.object(app.sys, "platform", "win32"), patch.object(
            app, "windows_capture_snapshot", side_effect=snapshots
        ), patch("gigaam_dictate.menu.to_pystray", side_effect=lambda menu: menu):
            d._refresh_windows_devices()
            self.assertTrue(self.submenu(d.icon.menu)[0].checked)
            d._refresh_windows_devices()
            self.assertTrue(self.submenu(d.icon.menu)[1].checked)
            self.assertIsNone(d.cfg["device_index"])

    def test_poll_loop_no_manual_click(self):
        d = self.app_with()
        d.icon = FakeIcon()
        with patch.object(app.sys, "platform", "win32"), patch.object(
            app, "windows_capture_snapshot", side_effect=[snapshot(A), snapshot(B), snapshot(A, B)]
        ), patch("gigaam_dictate.menu.to_pystray", side_effect=lambda menu: menu), patch.object(
            d._stop, "wait", side_effect=[False, False, True]
        ) as wait:
            d._watch_windows_devices()
        self.assertEqual([x.text for x in self.submenu(d.icon.menu)], [A.name, B.name])
        self.assertEqual([call.args for call in wait.call_args_list], [(1.0,)] * 3)

    def test_open_popup_is_not_destroyed_by_background_refresh(self):
        d = self.app_with()
        d.icon = FakeIcon()
        with patch.object(app.sys, "platform", "win32"), patch.object(
            app, "windows_capture_snapshot", side_effect=[snapshot(A), snapshot(B)]
        ), patch("gigaam_dictate.menu.to_pystray", side_effect=lambda menu: menu):
            d._refresh_windows_devices()
            native_menu = d.icon.menu
            d._windows_menu_open = True
            d._refresh_windows_devices()
            self.assertIs(d.icon.menu, native_menu)
            self.assertEqual(d._windows_snapshot.devices, (B,))
            d._windows_menu_open = False
            d._rebuild_windows_menu_locked()
            self.assertEqual([x.text for x in self.submenu(d.icon.menu)], [B.name])

    def test_same_friendly_name_two_physical_devices_not_merged(self):
        items = audio.windows_device_items(snapshot(A, C))
        self.assertEqual([x[0] for x in items], [A.id, C.id])
        self.assertNotEqual(items[0][1], items[1][1])

    def test_legacy_number_is_never_reused(self):
        d = self.app_with(17)
        self.assertIsNone(d.cfg["device_index"])
        self.assertIsNone(load_config(self.base)["device_index"])

    def test_recording_uses_endpoint_id_across_reorder_and_default_fallback(self):
        FakeNativeCapture.opened = []
        topology = [snapshot(A, B, default=B.id)]
        with patch.object(audio.sys, "platform", "win32"), patch.object(
            audio, "windows_capture_snapshot", side_effect=lambda: topology[0]
        ), patch("gigaam_dictate.win_capture.WindowsCapture", FakeNativeCapture):
            first = audio.Recorder(A.id)
            first.start()
            topology[0] = snapshot(B, default=B.id)
            simultaneous = audio.Recorder(A.id)
            simultaneous.start()
            self.assertEqual(first.stop().size, 8000)
            simultaneous.cancel()
            topology[0] = snapshot(B, A, default=B.id)
            restored = audio.Recorder(A.id)
            restored.start()
            self.assertTrue(np.allclose(restored.stop(), 0.1))
            self.assertEqual(FakeNativeCapture.opened, [A.id, B.id, A.id])
            topology[0] = snapshot()
            with self.assertRaises(RuntimeError):
                audio.Recorder(A.id).start()
            self.assertEqual(len(FakeNativeCapture.opened), 3)

    def test_long_recording_reaches_text_insertion_and_next_recording(self):
        d = self.app_with(A.id)
        d._engine_ready.set()
        with patch.object(audio.sys, "platform", "win32"), patch.object(
            audio, "windows_capture_snapshot", return_value=snapshot(A, default=A.id)
        ), patch("gigaam_dictate.win_capture.WindowsCapture", FakeNativeCapture), patch.object(
            d, "engine"
        ) as engine, patch.object(app.insert, "foreground_title", return_value="test"), patch.object(
            app.insert, "insert_text"
        ) as insert:
            engine.ready = True
            engine.transcribe.return_value = "test transcription"
            for duration in (2, 10, 21, 60, 120, 2):
                with patch.object(FakeNativeCapture, "seconds", duration):
                    d.recorder = audio.Recorder(A.id)
                    d.recorder.start_async()
                    d.state = "processing"
                    d._process()
                    self.assertEqual(engine.transcribe.call_args.args[0].size, duration * 16000)
                    self.assertEqual(insert.call_args.args[0], "test transcription")
                    self.assertEqual(d.state, "idle")
            self.assertEqual(insert.call_count, 6)

    def test_hotkey_repeat_does_not_interrupt_recording_or_notify(self):
        d = self.app_with(A.id)
        d.state = "recording"
        recorder = d.recorder
        with patch.object(d, "_notify") as notify:
            for _ in range(120):
                d.begin()
            notify.assert_not_called()
            self.assertIs(d.recorder, recorder)
            self.assertEqual(d.state, "recording")

    def test_capture_error_is_not_silently_inserted_as_partial_text(self):
        d = self.app_with(A.id)
        d._engine_ready.set()
        with patch.object(audio.sys, "platform", "win32"), patch.object(
            audio, "windows_capture_snapshot", return_value=snapshot(A, default=A.id)
        ), patch("gigaam_dictate.win_capture.WindowsCapture", FakeNativeCapture), patch.object(
            FakeNativeCapture, "failure", OSError("device disconnected")
        ), patch.object(d, "_notify") as notify, patch.object(app.insert, "insert_text") as insert:
            d.recorder = audio.Recorder(A.id)
            d.recorder.start()
            d._process()
            insert.assert_not_called()
            self.assertIn("device disconnected", notify.call_args.args[0])
            self.assertEqual(d.state, "idle")


@unittest.skipUnless(sys.platform == "win32", "Windows Core Audio")
class NativeWindowsInventory(unittest.TestCase):
    def test_active_endpoint_snapshot_and_ids(self):
        snap = audio.windows_capture_snapshot()
        self.assertEqual(len(snap.devices), len(snap.topology))
        self.assertTrue(all(d.name and d.id.startswith("{0.0.1.") for d in snap.devices))
        self.assertTrue(snap.default is None or snap.default in snap.topology)
        self.assertTrue(all(not audio.is_virtual(d.name) for d in snap.devices))


if __name__ == "__main__":
    unittest.main()
