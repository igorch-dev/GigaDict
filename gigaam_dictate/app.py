"""GigaDict: иконка в трее, глобальная клавиша, голосовой ввод в активное окно."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

import numpy as np

from . import __version__
from . import config as cfgmod
from . import hotkey, insert, ipc, sysutil
from .audio import (Recorder, list_input_devices, record_seconds,
                    windows_capture_snapshot, windows_device_items)
from .engine import AsrEngine
from .icons import COLORS, STATE_TEXT, make_icon

log = cfgmod.log

PRESET_KEYS = ["ctrl_r", "alt_r", "f9", "f10", "scroll_lock", "pause"]


def is_wayland() -> bool:
    return sys.platform.startswith("linux") and (
        bool(os.environ.get("WAYLAND_DISPLAY")) or os.environ.get("XDG_SESSION_TYPE") == "wayland"
    )


class DictateApp:
    def __init__(self, base, cfg: dict):
        self.base = base
        self.cfg = cfg
        self.state = "loading"
        self.last_text = ""
        self.devices = []
        self._windows_snapshot = None
        self._windows_device_lock = threading.RLock()
        self._windows_menu_open = False
        self._windows_menu_dirty = False
        if sys.platform == "win32" and isinstance(cfg.get("device_index"), int):
            # Old PortAudio numbers are not stable after reconnect/reboot.
            # Don't blindly restore an index that can point at a different mic.
            cfg["device_index"] = None
            cfgmod.save_config(base, cfg)
        self.recorder = Recorder(cfg.get("device_index"))
        self.engine = AsrEngine()
        self.icon = None
        self._state_lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._listener = None
        self._target = None
        self._awaiting_hotkey = False
        self._evdev_active = False
        self._stop = threading.Event()
        self._ipc = None
        self._last_busy_notify = 0.0
        self._engine_ready = threading.Event()
        self._short_tap_notice = 0.0

    # ---------- инфраструктура ----------
    def _apply_icon(self, state: str) -> None:
        if self.icon is None:
            return
        try:
            self.icon.icon = make_icon(COLORS[state])
            self.icon.title = f"GigaDict: {STATE_TEXT[state]}"
        except Exception:
            log.warning("Не удалось обновить значок трея", exc_info=True)

    def _set_state(self, state: str) -> None:
        self.state = state
        log.debug("Состояние: %s", state)
        self._apply_icon(state)

    def _beep(self, freq: int, ms: int = 60) -> None:
        if not self.cfg.get("beep", False):
            return
        try:
            if sys.platform.startswith("win"):
                import winsound

                winsound.Beep(freq, ms)
        except Exception:
            pass

    def _notify(self, message: str, title: str = "GigaDict") -> None:
        log.info("Уведомление: %s", message)
        try:
            if self.icon is not None:
                self.icon.notify(message, title)
        except Exception:
            pass

    def run(self, use_tray: bool = True) -> None:
        self._ipc = ipc.IpcServer(self.base, self._ipc_command)
        self._ipc.start()

        self.icon = None
        if use_tray:
            try:
                if sys.platform.startswith("linux"):
                    from .tray_linux import LinuxTray

                    self.icon = LinuxTray(
                        "gigadict",
                        make_icon(COLORS["loading"]),
                        "GigaDict",
                        self._build_menu(),
                    )
                else:
                    import pystray

                    from .menu import to_pystray

                    self.icon = pystray.Icon(
                        "gigadict",
                        make_icon(COLORS["loading"]),
                        "GigaDict: загрузка модели…",
                        menu=to_pystray(self._build_menu()),
                    )
                    self._patch_left_click()
            except Exception:
                log.warning("Трей недоступен, работаю без иконки", exc_info=True)

        if sys.platform == "win32":
            threading.Thread(target=self._watch_windows_devices, daemon=True).start()
        threading.Thread(target=self._sync_autostart, daemon=True).start()
        if sys.platform.startswith("linux"):
            threading.Thread(target=self._warmup_uinput, daemon=True).start()
        threading.Thread(target=self._load_model, daemon=True).start()
        self._start_hotkey()
        log.info("Интерфейс запущен, модель грузится в фоне")
        if self.icon is not None:
            self.icon.run()
        else:
            log.info("Режим без трея: управление через --toggle / --start / --stop")
            self._stop.wait()

    def _ipc_command(self, command: str) -> str:
        cmd = (command or "").strip().lower()
        if cmd == "toggle":
            self.toggle_from_menu()
        elif cmd == "start":
            self.begin()
        elif cmd == "stop":
            self.finish()
        elif cmd == "quit":
            threading.Thread(target=self.quit, daemon=True).start()
            return "bye"
        elif cmd == "ping":
            return "pong"
        return self.state

    def _patch_left_click(self) -> None:
        """На Windows ЛКМ по иконке тоже открывает меню (а не default-пункт)."""
        if not sys.platform.startswith("win") or self.icon is None:
            return
        try:
            from pystray import _win32 as backend

            original = self.icon._on_notify

            def on_notify(wparam, lparam):
                if lparam not in (backend.win32.WM_LBUTTONUP, backend.win32.WM_RBUTTONUP):
                    return original(wparam, lparam)
                # Re-read immediately before opening the popup; background
                # polling must not destroy a Win32 HMENU in TrackPopupMenuEx.
                with self._windows_device_lock:
                    try:
                        self._refresh_windows_devices()
                    except Exception:
                        log.debug("Микрофоны ещё не обновились", exc_info=True)
                    self._rebuild_windows_menu_locked()
                    self._windows_menu_open = True
                try:
                    return original(wparam, backend.win32.WM_RBUTTONUP)
                finally:
                    with self._windows_device_lock:
                        self._windows_menu_open = False
                        self._rebuild_windows_menu_locked()

            self.icon._message_handlers[backend.win32.WM_NOTIFY] = on_notify
            log.info("ЛКМ по значку трея открывает меню")
        except Exception:
            log.debug("Не удалось переназначить ЛКМ", exc_info=True)

    def _sync_autostart(self) -> None:
        """Первый запуск: включить автозапуск, если так задано в конфиге."""
        try:
            if self.cfg.get("autostart") and not sysutil.autostart_enabled():
                ok = sysutil.set_autostart(True, self._autostart_command())
                log.info("Автозапуск при входе: %s", "включён" if ok else "не удалось")
        except Exception:
            log.warning("Не удалось настроить автозапуск", exc_info=True)

    def _warmup_uinput(self) -> None:
        try:
            from . import uinput_keys

            if uinput_keys.available():
                uinput_keys.warmup()
        except Exception:
            log.debug("Не удалось подготовить uinput", exc_info=True)

    def _load_model(self) -> None:
        started = time.perf_counter()
        try:
            if sys.platform != "win32":
                self.devices = list_input_devices()
            try:
                from .audio import prewarm

                label = prewarm(self.cfg.get("device_index"))
                if label:
                    log.info("Микрофон прогрет: %s", label)
            except Exception:
                log.debug("Прогрев микрофона не удался", exc_info=True)
            self.engine.load()
            self._engine_ready.set()
            if self.state == "loading":
                self._set_state("idle")
            log.info("Модель: %s (%s)", self.engine.backend, self.engine.device_name)
            if self.icon is not None:
                self.icon.update_menu()
            log.info("Микрофон: %s", self._current_device_label())
            if time.perf_counter() - started > 2:
                self._notify("Модель загружена, можно диктовать", "GigaDict")
        except Exception as ex:
            log.exception("Не удалось загрузить модель")
            self._engine_ready.set()
            self._notify(f"Модель не загрузилась: {ex}. Подробности в логе.", "GigaDict: ошибка")
            sysutil.message_box(
                f"Не удалось загрузить модель:\n{ex}\n\nЛог: {cfgmod.log_path(self.base)}",
                "GigaDict",
                error=True,
            )
            self.quit()

    def _current_device_label(self) -> str:
        spec = self.cfg.get("device_index")
        try:
            if sys.platform == "win32":
                snapshot = self._windows_snapshot or windows_capture_snapshot()
                selected = snapshot.choose(spec)
                return dict(windows_device_items(snapshot)).get(selected, "нет микрофона")
            import sounddevice as sd

            if isinstance(spec, int):
                idx = spec
            elif spec is None:
                idx = sd.default.device[0]
            else:
                from .audio import pick_auto_device

                idx = pick_auto_device()
                if idx is None:
                    idx = sd.default.device[0]
            info = sd.query_devices(idx, "input")
            return info["name"]
        except Exception:
            return "неизвестно"

    # ---------- горячая клавиша ----------
    def _start_hotkey(self) -> None:
        if sys.platform.startswith("linux"):
            if self._start_evdev_hotkey():
                return
            # На X11 pynput работает сразу, evdev догонит в фоне.
            # На Wayland ждём evdev: pynput там глобальные клавиши не видит.
            if not is_wayland():
                self._start_pynput_hotkey()
            # udev ACL на /dev/input может примениться через несколько секунд
            # после входа в систему. Не откатываемся сразу: пробуем в фоне,
            # не задерживая появление трея.
            threading.Thread(target=self._retry_evdev_hotkey, daemon=True).start()
            return
        self._start_pynput_hotkey()

    def _retry_evdev_hotkey(self) -> None:
        for _ in range(15):
            time.sleep(1.0)
            if self._stop.is_set():
                return
            try:
                old = self._listener
                self._listener = None
                if self._start_evdev_hotkey():
                    if old is not None and old is not self._listener:
                        try:
                            old.stop()
                        except Exception:
                            pass
                    self._notify(
                        f"Запись по клавише {hotkey.pretty(self.cfg['hotkey'])}",
                        "GigaDict: клавиатура",
                    )
                    return
                self._listener = old
            except Exception:
                log.debug("Повтор evdev не удался", exc_info=True)
        log.warning("evdev так и не стал доступен")
        if is_wayland():
            log.info("Wayland: evdev недоступен — назначаю сочетание через GNOME.")
            self._notify(
                "Нет доступа к /dev/input: одиночная клавиша не работает. "
                "Перезайдите в сеанс (udev ACL). Пока используется Ctrl+Alt+G.",
                "GigaDict: клавиатура",
            )
            self._setup_wayland_shortcut()
        elif self._listener is None:
            self._start_pynput_hotkey()

    def _start_pynput_hotkey(self) -> None:
        try:
            from pynput import keyboard

            self._target = hotkey.parse(self.cfg["hotkey"])

            def on_press(key):
                try:
                    if self._awaiting_hotkey:
                        self._capture_key(key)
                        return
                    if key == self._target:
                        if self.cfg["mode"] == "hold":
                            self.begin()
                        elif self.state == "recording":
                            self.finish()
                        else:
                            self.begin()
                    elif key == keyboard.Key.esc and self.state == "recording":
                        self.cancel_recording()
                except Exception:
                    log.exception("Ошибка обработки нажатия")

            def on_release(key):
                try:
                    if self._awaiting_hotkey:
                        return
                    if self.cfg["mode"] == "hold" and key == self._target and self.state == "recording":
                        self.finish()
                except Exception:
                    log.exception("Ошибка обработки отпускания")

            self._listener = keyboard.Listener(on_press=on_press, on_release=on_release)
            self._listener.start()
            log.info("Горячая клавиша: %s (%s)", self.cfg["hotkey"], self.cfg["mode"])
        except Exception as ex:
            self._listener = None
            log.warning(
                "Глобальная клавиша недоступна: %s. Используйте трей или «GigaDict --toggle».", ex
            )

    def _restart_hotkey(self) -> None:
        old = self._listener
        self._listener = None
        if old is not None:
            try:
                old.stop()
            except Exception:
                pass
        self._start_hotkey()

    def _start_evdev_hotkey(self) -> bool:
        try:
            from . import hotkey_evdev

            if not hotkey_evdev.available():
                return False
            try:
                hotkey_evdev.parse(self.cfg["hotkey"])
            except ValueError:
                # старый конфиг мог получить ctrl+alt+g от GNOME-хелпера
                self.cfg["hotkey"] = "ctrl_r"
                cfgmod.save_config(self.base, self.cfg)
            self._listener = hotkey_evdev.EvdevListener(
                self.cfg["hotkey"],
                self._evdev_press,
                self._evdev_release,
                self._evdev_capture,
            )
            self._listener.start()
            self._evdev_active = True
            log.info("Горячая клавиша (evdev): %s", hotkey.pretty(self.cfg["hotkey"]))
            note = getattr(self._listener, "fallback_note", None)
            if note:
                self._notify(note, "GigaDict: клавиатура")
            return True
        except Exception:
            self._evdev_active = False
            self._listener = None
            log.debug("Перехват через evdev недоступен", exc_info=True)
            return False

    def _evdev_press(self) -> None:
        try:
            if self.cfg["mode"] == "hold":
                self.begin()
            elif self.state == "recording":
                self.finish()
            else:
                self.begin()
        except Exception:
            log.exception("Ошибка обработки нажатия (evdev)")

    def _evdev_release(self) -> None:
        try:
            if self.cfg["mode"] == "hold" and self.state == "recording":
                self.finish()
        except Exception:
            log.exception("Ошибка обработки отпускания (evdev)")

    def _evdev_capture(self, code: int) -> bool:
        if not self._awaiting_hotkey:
            return False
        from . import hotkey_evdev

        self._awaiting_hotkey = False
        if code == 1:  # KEY_ESC
            self._notify("Смена клавиши отменена")
            return True
        spec = hotkey_evdev.to_spec(code)
        self._apply_hotkey(spec)
        self._notify(f"Клавиша записи: {hotkey.pretty(spec)}")
        return True

    def _begin_hotkey_capture(self, icon=None, item=None) -> None:
        if self._evdev_active:
            self._awaiting_hotkey = True
            self._notify("Нажмите нужную клавишу. Esc — отмена.", "GigaDict: смена клавиши")
            return
        if is_wayland():
            threading.Thread(
                target=self._setup_wayland_shortcut, args=(True,), daemon=True
            ).start()
            return
        self._awaiting_hotkey = True
        self._notify("Нажмите нужную клавишу. Esc — отмена.", "GigaDict: смена клавиши")

    def _setup_wayland_shortcut(self, force: bool = False) -> None:
        if not is_wayland():
            return
        if self.cfg.get("linux_shortcut_set") and not force:
            return
        try:
            from .linux_shortcut import setup_shortcut

            setup_shortcut(self.base, self.cfg, self._notify)
            if self.icon is not None:
                self.icon.update_menu()
        except Exception:
            log.warning("Не удалось настроить сочетание Wayland", exc_info=True)

    def _capture_key(self, key) -> None:
        from pynput import keyboard

        if key == keyboard.Key.esc:
            self._awaiting_hotkey = False
            self._notify("Смена клавиши отменена")
            return
        spec = hotkey.to_spec(key)
        if not spec:
            return
        self._awaiting_hotkey = False
        self._apply_hotkey(spec)
        self._notify(f"Клавиша записи: {hotkey.pretty(spec)}")

    def _apply_hotkey(self, spec: str) -> None:
        self.cfg["hotkey"] = spec
        cfgmod.save_config(self.base, self.cfg)
        threading.Thread(target=self._restart_hotkey, daemon=True).start()
        if self.icon is not None:
            self.icon.update_menu()

    def set_hotkey(self, spec: str) -> None:
        self._apply_hotkey(spec)

    # ---------- запись ----------
    def begin(self) -> None:
        busy = None
        with self._state_lock:
            if self.state in ("recording", "processing"):
                busy = self.state
            else:
                # Запись разрешена и во время загрузки модели: звук
                # запишется, а распознавание подождёт готовности модели.
                self.state = "recording"
                if sys.platform == "win32":
                    # A device change or a slow cancellation of the previous
                    # stream cannot affect this new recording.
                    self.recorder = Recorder(self.cfg.get("device_index"))
        if busy == "recording":
            # Held hotkeys generate repeats, not new recording requests.
            return
        if busy is not None:
            now = time.monotonic()
            if now - self._last_busy_notify > 2:
                self._last_busy_notify = now
                self._notify("Идёт распознавание, подождите", "GigaDict")
            return
        # Красный — сразу, не дожидаясь открытия потока (Bluetooth-микрофоны
        # иногда открываются больше секунды).
        self._apply_icon("recording")
        # Открытие микрофона — в фоне, чтобы не блокировать поток evdev:
        # иначе отпускание клавиши теряется и первая запись пропадает.
        self.recorder.start_async()
        self._timer = threading.Timer(float(self.cfg.get("max_seconds", 120)), self.finish)
        self._timer.daemon = True
        self._timer.start()

    def cancel_recording(self) -> None:
        with self._state_lock:
            if self.state != "recording":
                return
            self.state = "idle"
            recorder = self.recorder
        if self._timer:
            self._timer.cancel()
        recorder.cancel()
        self._beep(300, 80)
        self._set_state("idle")
        log.info("Запись отменена")

    def finish(self) -> None:
        with self._state_lock:
            if self.state != "recording":
                return
            self.state = "processing"
        if self._timer:
            self._timer.cancel()
        self._process_t0 = time.perf_counter()
        self._set_state("processing")
        threading.Thread(target=self._process, daemon=True).start()

    def _settle_idle_icon(self) -> None:
        if self.state == "idle":
            self._apply_icon("idle")

    def _notify_short_tap(self) -> None:
        now = time.monotonic()
        if now - self._short_tap_notice < 30:
            return
        self._short_tap_notice = now
        if self.cfg.get("mode") == "hold":
            hint = "Удерживайте клавишу, пока говорите"
        else:
            hint = "Запись слишком короткая"
        self._notify(hint, "GigaDict")

    def _process(self) -> None:
        t0 = time.perf_counter()
        try:
            audio = self.recorder.stop()
            err = self.recorder.start_error
            if err is not None:
                log.warning("Микрофон не открылся: %s", err)
                self._beep(320, 120)
                self._notify(f"Микрофон недоступен: {err}", "GigaDict: ошибка")
                return
            duration = audio.size / 16000.0
            if duration < 0.35:
                log.info("Слишком короткая запись (%.2f c) — пропускаю", duration)
                self._notify_short_tap()
                return

            rms = float(np.sqrt(np.mean(np.square(audio)))) if audio.size else 0.0
            if rms < 0.0015:
                log.warning("Тишина в записи (rms=%.5f), устройство: %s", rms, self.recorder.device_label)
                return

            # Если запись началась во время загрузки модели — дождёмся её.
            if not self._engine_ready.wait(180):
                self._notify("Модель ещё загружается, попробуйте ещё раз", "GigaDict")
                return
            if not self.engine.ready:
                self._notify("Модель не загрузилась — см. лог", "GigaDict: ошибка")
                return

            text = self.engine.transcribe(audio)
            latency = time.perf_counter() - t0
            if not text:
                log.info("Речь не распознана (%.1f c аудио)", duration)
                return

            self.last_text = text
            if self.icon is not None:
                self.icon.update_menu()
            target = insert.foreground_title()
            insert.insert_text(
                text,
                mode=self.cfg.get("insert_mode", "paste"),
                restore_clipboard=self.cfg.get("restore_clipboard", False),
            )
            log.info(
                "OK %.1f c аудио → %.2f c распознавание (RTF %.3f) → «%s» [окно: %s]",
                duration,
                latency,
                latency / max(duration, 0.01),
                text,
                target,
            )
        except Exception as ex:
            log.exception("Ошибка распознавания")
            self._notify(f"Ошибка распознавания: {ex}", "GigaDict: ошибка")
        finally:
            self.state = "idle"
            elapsed = time.perf_counter() - getattr(self, "_process_t0", 0.0)
            delay = 0.7 - elapsed
            if delay > 0:
                timer = threading.Timer(delay, self._settle_idle_icon)
                timer.daemon = True
                timer.start()
            else:
                self._apply_icon("idle")

    # ---------- действия меню ----------
    def toggle_from_menu(self, icon=None, item=None) -> None:
        if self.state == "recording":
            self.finish()
        elif self.state == "idle":
            self.begin()

    def set_mode(self, mode: str) -> None:
        self.cfg["mode"] = mode
        cfgmod.save_config(self.base, self.cfg)
        if self.icon is not None:
            self.icon.update_menu()

    def set_insert_mode(self, mode: str) -> None:
        self.cfg["insert_mode"] = mode
        cfgmod.save_config(self.base, self.cfg)
        if self.icon is not None:
            self.icon.update_menu()

    def _rebuild_windows_menu_locked(self):
        if self.icon is not None and self._windows_menu_dirty and not self._windows_menu_open:
            from .menu import to_pystray

            # pystray's Menu is immutable: update_menu() alone rebuilds
            # only the native handle of the OLD submenu.
            self.icon.menu = to_pystray(self._build_menu())
            self._windows_menu_dirty = False

    def _refresh_windows_devices(self) -> bool:
        # MMDevice list is live even during a recording. PortAudio is only
        # refreshed when opening the next stream; no interruption of capture.
        with self._windows_device_lock:
            snapshot = windows_capture_snapshot()
            if snapshot == self._windows_snapshot:
                return False
            self._windows_snapshot = snapshot
            self.devices = windows_device_items(snapshot)
            self._windows_menu_dirty = True
            self._rebuild_windows_menu_locked()
            log.info("Активных микрофонов Windows: %d", len(self.devices))
            return True

    def _watch_windows_devices(self):
        failed = False
        while not self._stop.is_set():
            try:
                self._refresh_windows_devices()
                failed = False
            except Exception:
                if not failed:
                    log.warning("Не удалось обновить список микрофонов Windows", exc_info=True)
                failed = True
            if self._stop.wait(1.0):
                break

    def set_device(self, index) -> None:
        if sys.platform == "win32":
            snapshot = self._windows_snapshot
            if snapshot is None or index not in snapshot.topology:
                return  # device disconnected after creation of native menu
        self.cfg["device_index"] = index
        if sys.platform != "win32":
            self.recorder.device_spec = index
            self.recorder.device_index = None
        cfgmod.save_config(self.base, self.cfg)
        log.info("Микрофон: %s", self._current_device_label())
        if self.icon is not None:
            self.icon.update_menu()

    def refresh_devices(self, icon=None, item=None) -> None:
        if sys.platform == "win32":
            try:
                self._refresh_windows_devices()
            except Exception:
                log.warning("Не удалось обновить микрофоны", exc_info=True)
                return
        else:
            self.devices = list_input_devices()
            self.recorder.device_spec = self.cfg.get("device_index")
        log.info("Список микрофонов обновлён (%d устройств)", len(self.devices))
        self._notify(f"Найдено устройств: {len(self.devices)}")
        if self.icon is not None:
            self.icon.update_menu()

    def check_mic(self, icon=None, item=None) -> None:
        def work():
            try:
                audio, label = record_seconds(2.5, self.cfg.get("device_index"))
                if audio.size == 0:
                    sysutil.message_box("Аудио не получено. Проверьте микрофон.", "GigaDict", error=True)
                    return
                rms = float(np.sqrt(np.mean(np.square(audio))))
                peak = float(np.max(np.abs(audio)))
                dbfs = 20 * np.log10(max(rms, 1e-9))
                verdict = "Похоже, микрофон работает." if rms > 0.002 else "Слишком тихо: выберите другой микрофон."
                sysutil.message_box(
                    f"Устройство: {label}\n"
                    f"RMS: {rms:.4f} ({dbfs:.1f} dBFS), пик: {peak:.3f}\n\n{verdict}",
                    "GigaDict: проверка микрофона",
                )
                log.info("Проверка микрофона: %s rms=%.4f peak=%.3f", label, rms, peak)
            except Exception as ex:
                log.exception("Проверка микрофона не удалась")
                sysutil.message_box(f"Не удалось записать: {ex}", "GigaDict", error=True)

        threading.Thread(target=work, daemon=True).start()

    def keyboard_diag(self, icon=None, item=None) -> None:
        try:
            from . import hotkey_evdev

            available = hotkey_evdev.available()
        except Exception:
            available = False
        text = f"Клавиша: {hotkey.pretty(self.cfg['hotkey'])}. evdev: {'да' if available else 'нет'}."
        if not available:
            text += (
                " Нет доступа к /dev/input: перезайдите в сеанс или добавьте "
                "пользователя в группу input (sudo usermod -aG input $USER)."
            )
        self._notify(text, "GigaDict: клавиатура")

    @staticmethod
    def _ver_tuple(value: str):
        nums = []
        for part in (value or "").lstrip("v").split("."):
            digits = "".join(ch for ch in part if ch.isdigit())
            nums.append(int(digits) if digits else 0)
        while len(nums) < 3:
            nums.append(0)
        return tuple(nums[:4])

    def _installed_version(self):
        if not sys.platform.startswith("win"):
            return None
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{B7C0E5E2-9F3A-4D6B-8A1C-2E7F5D4A9C31}_is1"
        try:
            import winreg

            for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                try:
                    with winreg.OpenKey(root, key_path) as key:
                        return str(winreg.QueryValueEx(key, "DisplayVersion")[0])
                except OSError:
                    pass
        except Exception:
            log.debug("Не удалось прочитать установленную версию", exc_info=True)
        return None

    def check_updates(self, icon=None, item=None) -> None:
        self._notify("Проверяю обновления…", "GigaDict")
        threading.Thread(target=self._check_updates_worker, daemon=True).start()

    def _check_updates_worker(self) -> None:
        api = "https://api.github.com/repos/igorch-dev/GigaDict/releases/latest"
        try:
            req = urllib.request.Request(api, headers={"User-Agent": "GigaDict"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            tag = str(data.get("tag_name") or "")
            installed = self._installed_version()
            current = max(self._ver_tuple(__version__), self._ver_tuple(installed or "0"))
            if self._ver_tuple(tag) <= current:
                sysutil.message_box(
                    f"У вас актуальная версия {installed or __version__}.", "GigaDict"
                )
                return

            if sys.platform.startswith("linux"):
                self._linux_update(data, tag)
                return

            asset = next(
                (a for a in data.get("assets", []) if a.get("name") == "GigaDict-windows-x64-setup.exe"),
                None,
            )
            if asset is None:
                sysutil.message_box(
                    "В последнем релизе нет установщика для Windows.", "GigaDict", error=True
                )
                return
            dest = os.path.join(tempfile.gettempdir(), f"GigaDict-update-{tag.lstrip('v')}.exe")
            self._notify(f"Скачиваю обновление {tag}…", "GigaDict")
            urllib.request.urlretrieve(asset["browser_download_url"], dest)
            self._notify("Запускаю установщик…", "GigaDict")
            # Установщик показывается с обычным окном (виден прогресс) и сам
            # запускает новую версию после установки. Приложение передаёт
            # управление и закрывается — это не падение.
            subprocess.Popen(
                [dest],
                creationflags=0x00000008 | 0x00000200,
                close_fds=True,
            )
            time.sleep(0.5)
            self.quit()
        except Exception as ex:
            log.exception("Не удалось проверить обновления")
            sysutil.message_box(f"Не удалось проверить обновления:\n{ex}", "GigaDict", error=True)

    def _linux_update(self, data: dict, tag: str) -> None:
        from .sysutil import _linux as linux_util

        latest = tag.lstrip("v")
        running = __version__
        flavor = linux_util.package_flavor("gigadict")
        installed = linux_util.package_version("gigadict")
        log.info(
            "Обновления: запущена %s, установлена %s (%s), на GitHub %s",
            running,
            installed or "—",
            flavor or "не пакет",
            latest,
        )
        current = max(self._ver_tuple(running), self._ver_tuple(installed or "0"))
        if self._ver_tuple(tag) <= current:
            if installed and self._ver_tuple(installed) > self._ver_tuple(running):
                sysutil.message_box(
                    f"Установлена версия {installed}, а запущена {running}.\n\n"
                    "Пакет уже обновлён — перезапустите GigaDict:\n"
                    "трей → Выход, затем запустите снова.",
                    "GigaDict: обновление",
                )
            else:
                sysutil.message_box(
                    f"У вас последняя версия GigaDict {running}.", "GigaDict"
                )
            return

        url = data.get("html_url") or "https://github.com/igorch-dev/GigaDict/releases/latest"
        update_cmd = linux_util.update_command()
        if not installed or not flavor:
            command_hint = f"\n\nОбновление пакета:\n  {update_cmd}" if update_cmd else ""
            sysutil.message_box(
                f"Доступна версия {latest} (запущена {running}).\n\n"
                "GigaDict установлен не из пакета, поэтому автоматическая "
                f"установка недоступна.{command_hint}\n\n"
                f"Или скачайте пакет со страницы релиза:\n{url}",
                "GigaDict: обновление",
            )
            return

        answer = linux_util.ask_yes_no(
            f"Доступна версия GigaDict {latest}, у вас {running}.\n\n"
            "Скачать и установить сейчас?\n"
            "Потребуется пароль администратора.",
            "GigaDict: обновление",
        )
        if answer is None:
            sysutil.message_box(
                f"Доступна версия {latest} (у вас {running}).\n\n"
                "Установите обновление командой:\n"
                f"  {update_cmd}\n\n"
                f"Или скачайте пакет: {url}",
                "GigaDict: обновление",
            )
            return
        if not answer:
            return

        if flavor == "pacman":
            asset = next(
                (
                    a
                    for a in data.get("assets", [])
                    if str(a.get("name", "")).startswith(f"gigadict-{latest}-")
                    and str(a.get("name", "")).endswith("-x86_64.pkg.tar.zst")
                ),
                None,
            )
            missing = f"В релизе {latest} нет пакета для CachyOS/Arch Linux."
        else:
            asset = next(
                (
                    a
                    for a in data.get("assets", [])
                    if a.get("name") == f"gigadict_{latest}_amd64.deb"
                ),
                None,
            )
            missing = f"В релизе {latest} нет .deb для amd64."
        if asset is None:
            sysutil.message_box(
                f"{missing}\n\n"
                f"Скачайте вручную: {url}",
                "GigaDict: обновление",
                error=True,
            )
            return

        dest = os.path.join(tempfile.gettempdir(), str(asset["name"]))
        self._notify(f"Скачиваю GigaDict {latest}…", "GigaDict")
        log.info("Скачивание обновления: %s", asset["browser_download_url"])
        urllib.request.urlretrieve(asset["browser_download_url"], dest)
        self._notify("Устанавливаю обновление (нужен пароль)…", "GigaDict")
        ok, err = linux_util.install_package(dest)
        try:
            os.unlink(dest)
        except OSError:
            pass
        if not ok:
            log.warning("Не удалось установить обновление: %s", err)
            sysutil.message_box(
                f"Не удалось установить обновление:\n{err}\n\n"
                "Можно обновить вручную:\n"
                f"  {update_cmd}",
                "GigaDict",
                error=True,
            )
            return
        log.info("Обновление установлено: %s", latest)
        self._notify(f"GigaDict {latest} установлен. Перезапускаю…", "GigaDict")
        self._restart_app()

    def _restart_app(self) -> None:
        cmd = [str(a) for a in self._autostart_command()]
        line = "sleep 1; exec " + " ".join(shlex.quote(a) for a in cmd)
        try:
            subprocess.Popen(
                ["sh", "-c", line],
                start_new_session=True,
                close_fds=True,
            )
        except Exception:
            log.exception("Не удалось перезапустить GigaDict")
        self.quit()

    def open_log(self, icon=None, item=None) -> None:
        path = cfgmod.log_path(self.base)
        if path.exists():
            sysutil.open_path(path)
        else:
            sysutil.message_box(f"Лог пока пуст: {path}", "GigaDict")

    def _autostart_command(self) -> list[str]:
        if getattr(sys, "frozen", False):
            return [sys.executable]
        return [sysutil.python_gui_executable(), str(self.base / "run.pyw")]

    def toggle_autostart(self, icon=None, item=None) -> None:
        if sysutil.autostart_enabled():
            ok = sysutil.set_autostart(False, [])
            self.cfg["autostart"] = False
        else:
            ok = sysutil.set_autostart(True, self._autostart_command())
            self.cfg["autostart"] = bool(ok)
            if not ok:
                self._notify("Не удалось включить автозапуск", "GigaDict")
        cfgmod.save_config(self.base, self.cfg)
        if self.icon is not None:
            self.icon.update_menu()

    def quit(self, icon=None, item=None) -> None:
        log.info("Выход")
        self._stop.set()
        if self._ipc is not None:
            try:
                self._ipc.stop()
            except Exception:
                pass
        try:
            if self._listener is not None:
                self._listener.stop()
        except Exception:
            pass
        try:
            self.recorder.cancel()
        except Exception:
            pass
        if sys.platform.startswith("linux"):
            try:
                from . import uinput_keys

                uinput_keys.close()
            except Exception:
                pass
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass

    # ---------- меню ----------
    def _device_items(self):
        from .menu import Menu, MenuItem

        if sys.platform == "win32":
            snapshot = self._windows_snapshot
            if snapshot is None:
                try:
                    snapshot = windows_capture_snapshot()
                except Exception:
                    log.debug("Первичный список микрофонов недоступен", exc_info=True)
                    return [MenuItem("Микрофоны недоступны", enabled=False)]
                self._windows_snapshot = snapshot
                self.devices = windows_device_items(snapshot)
            if not snapshot.devices:
                return [MenuItem("Нет активных микрофонов", enabled=False)]
            return [
                MenuItem(label, (lambda k: lambda: self.set_device(k))(key),
                         checked=lambda item, key=key: (
                             self._windows_snapshot is not None
                             and self._windows_snapshot.choose(self.cfg.get("device_index")) == key
                         ), radio=True)
                for key, label in windows_device_items(snapshot)
            ]

        items = [
            MenuItem(
                "Системный микрофон (по умолчанию)",
                lambda: self.set_device(None),
                checked=lambda i: self.cfg.get("device_index") is None,
                radio=True,
            ),
            MenuItem(
                "Авто (физический микрофон)",
                lambda: self.set_device("auto"),
                checked=lambda i: self.cfg.get("device_index") == "auto",
                radio=True,
            ),
        ]
        if not self.devices:
            self.devices = list_input_devices()
        for idx, label in self.devices:
            items.append(
                MenuItem(
                    label,
                    (lambda i: lambda: self.set_device(i))(idx),
                    checked=(lambda i: lambda it: self.cfg.get("device_index") == i)(idx),
                    radio=True,
                )
            )
        return items

    def _hotkey_items(self):
        from .menu import Menu, MenuItem

        items = [
            MenuItem(lambda i: f"Назначена: {hotkey.pretty(self.cfg['hotkey'])}", None, enabled=False),
            Menu.SEPARATOR,
        ]
        for spec in PRESET_KEYS:
            items.append(
                MenuItem(
                    lambda i, s=spec: ("✓ " if self.cfg["hotkey"] == s else "") + hotkey.pretty(s),
                    (lambda s: lambda: self.set_hotkey(s))(spec),
                    checked=(lambda s: lambda i: self.cfg["hotkey"] == s)(spec),
                    radio=True,
                )
            )
        items.append(Menu.SEPARATOR)
        items.append(MenuItem("Назначить клавишу…", self._begin_hotkey_capture))
        return items

    def _last_text_label(self) -> str:
        if not self.last_text:
            return "Последний текст: —"
        txt = self.last_text if len(self.last_text) <= 60 else self.last_text[:57] + "…"
        return f"«{txt}»"

    def _build_menu(self):
        from .menu import Menu, MenuItem

        m = MenuItem
        items = [
            m(
                lambda i: f"GigaDict {__version__} · {STATE_TEXT.get(self.state, '')}",
                None,
                enabled=False,
            ),
            m(lambda i: f"Клавиша: {hotkey.pretty(self.cfg['hotkey'])}", None, enabled=False),
            Menu.SEPARATOR,
        ]
        items.append(
            m(
                lambda i: f"Клавиша записи: {hotkey.pretty(self.cfg['hotkey'])}",
                Menu(*self._hotkey_items()),
            )
        )
        items.append(
            m(
                "Режим",
                Menu(
                    m(
                        "Удерживать клавишу",
                        lambda: self.set_mode("hold"),
                        checked=lambda i: self.cfg["mode"] == "hold",
                        radio=True,
                    ),
                    m(
                        "Нажал — говорю, нажал — стоп",
                        lambda: self.set_mode("toggle"),
                        checked=lambda i: self.cfg["mode"] == "toggle",
                        radio=True,
                    ),
                ),
            )
        )
        items.append(m("Микрофон", Menu(*self._device_items())))
        if sys.platform != "win32":
            items.append(m("Обновить список микрофонов", self.refresh_devices))
        items.append(Menu.SEPARATOR)
        items.append(
            m("Запускать при входе", self.toggle_autostart, checked=lambda i: self.cfg.get("autostart", False))
        )
        items.append(m("Проверить обновления…", self.check_updates))
        items.append(Menu.SEPARATOR)
        items.append(m("Выход", self.quit))
        return Menu(*items)


def _parse_args():
    parser = argparse.ArgumentParser(
        prog="GigaDict",
        description="Локальный голосовой ввод на GigaAM-v4",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--toggle", action="store_true", help="начать/остановить запись в запущенном экземпляре")
    group.add_argument("--start", action="store_true", help="начать запись")
    group.add_argument("--stop", action="store_true", help="остановить запись")
    group.add_argument("--quit", action="store_true", help="закрыть запущенный экземпляр")
    group.add_argument("--status", action="store_true", help="показать состояние")
    parser.add_argument("--no-tray", action="store_true", help="работать без значка в трее (Wayland)")
    parser.add_argument("--version", action="store_true", help="показать версию")
    return parser.parse_args()


def main() -> None:
    sysutil.enable_dpi_awareness()
    base = cfgmod.base_dir()
    cfgmod.setup_logging(base)

    args = _parse_args()
    if args.version:
        print(__version__)
        return

    command = None
    for name in ("toggle", "start", "stop", "quit", "status"):
        if getattr(args, name):
            command = name
            break
    if command:
        reply = ipc.send(base, command)
        if sys.stdout is not None:
            print("GigaDict не запущен." if reply is None else reply)
        elif reply is None:
            sysutil.message_box("GigaDict не запущен.", "GigaDict")
        return

    cfg = cfgmod.load_config(base)

    if sysutil.single_instance("GigaDict") is None:
        sysutil.message_box("GigaDict уже запущен (иконка в трее).", "GigaDict")
        return

    log.info("Старт: %s, Python %s", sys.platform, sys.version.split()[0])

    app = DictateApp(base, cfg)
    try:
        app.run(use_tray=not args.no_tray)
    except KeyboardInterrupt:
        app.quit()
    except Exception as ex:
        log.exception("Критическая ошибка")
        sysutil.message_box(
            f"GigaDict завершился с ошибкой:\n{ex}\n\nЛог: {cfgmod.log_path(base)}",
            "GigaDict",
            error=True,
        )
