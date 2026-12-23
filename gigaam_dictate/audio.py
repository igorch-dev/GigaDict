"""Запись с микрофона и конвертация в 16 кГц mono float32."""
from __future__ import annotations

import logging
import sys
import threading
import time

import numpy as np

log = logging.getLogger(__name__)

try:  # PortAudio может отсутствовать (headless/Linux без libportaudio2)
    import sounddevice as sd

    AUDIO_ERROR = None
except Exception as _ex:  # noqa: BLE001
    sd = None
    AUDIO_ERROR = _ex

TARGET_SR = 16_000

API_PRIORITY = {
    "Windows WASAPI": 0,
    "Windows DirectSound": 1,
    "MME": 2,
    "Windows WDM-KS": 3,
    "Core Audio": 0,
    "ALSA": 0,
    "PulseAudio": 1,
    "JACK": 2,
}

VIRTUAL_HINTS = (
    "steam streaming",
    "virtual",
    "vb-audio",
    "voicemeeter",
    "cable output",
    "cable input",
    "vb-cable",
    "virtual cable",
    "переназначение",
    "sound mapper",
    "первичный драйвер",
    "стерео микшер",
    "stereo mix",
    "what u hear",
    "loopback",
)

NON_MIC_HINTS = ("line input", "линейный вход", "лин. вход")


def is_virtual(name: str) -> bool:
    low = name.lower()
    return any(h in low for h in VIRTUAL_HINTS)


def _is_mic_name(name: str) -> bool:
    low = name.lower()
    return any(h in low for h in ("микрофон", "microphone", "mic", "гарнитур", "headset", "headphone"))


def windows_capture_snapshot():
    from .win_audio import capture_snapshot

    return capture_snapshot(lambda name: is_virtual(name)
                            or any(h in name.lower() for h in NON_MIC_HINTS))


_windows_lock = threading.RLock()
_windows_reservations = 0
_windows_topology = None

def _reset_portaudio():
    # PortAudio's Windows device table is cached at initialization. Rebuild
    # only in our own process, never while any recorder (including prewarm or
    # test recording) owns a stream/reservation.
    sd._terminate()
    sd._initialize()


def _reserve_windows_device(spec):
    from .win_audio import wasapi_index_by_id

    global _windows_reservations, _windows_topology
    with _windows_lock:
        snapshot = windows_capture_snapshot()
        endpoint = snapshot.choose(spec)
        if endpoint is None:
            raise RuntimeError("Нет активных физических микрофонов Windows")
        if _windows_reservations == 0:
            reset = snapshot.topology != _windows_topology
            if reset:
                _reset_portaudio()
                _windows_topology = snapshot.topology
            index = wasapi_index_by_id(sd, endpoint)
            if index is None and not reset:
                # The driver may have re-created PortAudio indices without
                # changing the set of Windows endpoint IDs.
                _reset_portaudio()
                index = wasapi_index_by_id(sd, endpoint)
        else:
            index = wasapi_index_by_id(sd, endpoint)
        if index is None:
            # Never silently open a different (possibly loopback) endpoint.
            _windows_topology = None
            raise RuntimeError("Активный микрофон ещё недоступен через WASAPI")
        _windows_reservations += 1
        return index


def _release_windows_device(failed=False):
    global _windows_reservations, _windows_topology
    with _windows_lock:
        _windows_reservations -= 1
        if failed:
            _windows_topology = None


def windows_device_items(snapshot):
    """[(stable MMDevice ID, display name)] — one entry per endpoint."""
    counts = {}
    for device in snapshot.devices:
        key = device.name.casefold()
        counts[key] = counts.get(key, 0) + 1
    seen = {}
    result = []
    for device in snapshot.devices:
        key = device.name.casefold()
        seen[key] = seen.get(key, 0) + 1
        label = f"{device.name} ({seen[key]})" if counts[key] > 1 else device.name
        result.append((device.id, label))
    return result


def tagged_devices():
    """Все входные устройства: [(index, base_name, api, is_default_api)]."""
    out = []
    try:
        hostapis = sd.query_hostapis()
        devices = sd.query_devices()
    except Exception:
        log.warning("Не удалось перечислить устройства", exc_info=True)
        return out
    for idx, d in enumerate(devices):
        if d.get("max_input_channels", 0) < 1:
            continue
        api = hostapis[d["hostapi"]]["name"]
        out.append((idx, d["name"].strip(), api))
    return out


def list_input_devices():
    """Windows: active stable endpoint IDs; other platforms: indices."""
    if sys.platform == "win32":
        return windows_device_items(windows_capture_snapshot())
    best = {}
    for idx, name, api in tagged_devices():
        prio = API_PRIORITY.get(api, 9)
        key = name.lower()
        if key not in best or prio < best[key][0]:
            best[key] = (prio, idx, name, api)
    items = sorted(best.values(), key=lambda x: (x[0], x[2].lower()))
    return [(idx, f"{name} [{api.replace('Windows ', '')}]") for _, idx, name, api in items]


def pick_auto_device() -> int | None:
    """Выбирает физический микрофон, если он есть, иначе системный по умолчанию."""
    best = {}
    for idx, name, api in tagged_devices():
        prio = API_PRIORITY.get(api, 9)
        key = name.lower()
        if key not in best or prio < best[key][0]:
            best[key] = (prio, idx, name, api)

    candidates = [
        (0 if _is_mic_name(name) else 1, prio, idx, name)
        for prio, idx, name, api in best.values()
        if not is_virtual(name) and not any(h in name.lower() for h in NON_MIC_HINTS)
    ]
    candidates.sort()
    if candidates:
        log.info("Автовыбор микрофона: %s (#%s)", candidates[0][3], candidates[0][2])
        return candidates[0][2]
    return None


def _resample(x: np.ndarray, sr_in: int, sr_out: int = TARGET_SR) -> np.ndarray:
    if sr_in == sr_out:
        return x.astype(np.float32, copy=False)
    try:
        import soxr

        return soxr.resample(x, sr_in, sr_out, quality="HQ").astype(np.float32, copy=False)
    except Exception:
        log.warning("soxr недоступен — линейная интерполяция", exc_info=True)
        n = int(round(len(x) * sr_out / sr_in))
        return np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype(np.float32)


class Recorder:
    def __init__(self, device_spec="auto"):
        self.device_spec = device_spec
        self.stream = None
        self._chunks: list[np.ndarray] = []
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._ready.set()
        self._start_error: Exception | None = None
        self._start_thread: threading.Thread | None = None
        self.sr = TARGET_SR
        self.channels = 1
        self.device_label = "?"
        self.device_index = None
        self._windows_reserved = False
        self._close_lock = threading.Lock()

    @property
    def start_error(self) -> Exception | None:
        return self._start_error

    def _resolve_device(self):
        spec = self.device_spec
        if sys.platform == "win32":
            index = _reserve_windows_device(spec)
            self._windows_reserved = True
            return index
        if isinstance(spec, int):
            return spec
        if spec is None:
            return None
        return pick_auto_device()

    def _callback(self, indata, frames, time_info, status):
        if status:
            log.debug("Статус аудиопотока: %s", status)
        with self._lock:
            self._chunks.append(indata.copy())

    def _open(self, sr: int):
        self.stream = sd.InputStream(
            device=self.device_index,
            channels=self.channels,
            samplerate=sr,
            dtype="float32",
            blocksize=int(sr * 0.05),
            callback=self._callback,
        )
        self.stream.start()

    def _release_device(self, failed=False):
        if self._windows_reserved:
            self._windows_reserved = False
            _release_windows_device(failed)

    def _close_stream(self):
        stream, self.stream = self.stream, None
        if stream is None:
            return
        try:
            stream.stop()
        except Exception:
            log.debug("Ошибка остановки потока", exc_info=True)
        finally:
            try:
                stream.close()
            except Exception:
                log.warning("Ошибка закрытия потока", exc_info=True)

    def _close_and_release(self, failed=False):
        with self._close_lock:
            try:
                self._close_stream()
            finally:
                self._release_device(failed)

    def _start_impl(self):
        if sd is None:
            raise RuntimeError(f"Аудиоподсистема недоступна: {AUDIO_ERROR}")
        try:
            device = self._resolve_device()
            self.device_index = device
            if sys.platform == "win32":
                # Exact WASAPI mapping; a disappearing device is an error,
                # not a reason to open another endpoint behind the user's back.
                info = sd.query_devices(device, "input")
            else:
                try:
                    info = sd.query_devices(device if device is not None else sd.default.device[0], "input")
                except Exception:
                    info = sd.query_devices(kind="input")
            self.device_label = info["name"]
            self.channels = max(1, min(2, int(info.get("max_input_channels", 1))))
            self.sr = int(round(info.get("default_samplerate") or 48000))
            with self._lock:
                self._chunks = []
            try:
                self._open(self.sr)
            except Exception:
                self._close_stream()
                log.warning("Не открылся поток на %s Гц, пробую 16 кГц", self.sr, exc_info=True)
                self.sr = TARGET_SR
                self._open(self.sr)
        except Exception:
            self._close_and_release(failed=True)
            raise

    def start(self):
        """Синхронный запуск (для тестов и прогрева)."""
        self._ready.clear()
        self._start_error = None
        try:
            self._start_impl()
        except Exception as ex:
            self._start_error = ex
            raise
        finally:
            self._ready.set()

    def start_async(self) -> None:
        """Открывает микрофон в фоне, не блокируя обработчик клавиши.

        Первое открытие потока на Linux (PipeWire/PulseAudio, Bluetooth)
        может занимать секунды. При синхронном открытии в потоке evdev
        отпускание клавиши теряется и первая запись пропадает.
        """
        self._ready.clear()
        self._start_error = None
        self._start_thread = threading.Thread(target=self._async_start, daemon=True)
        self._start_thread.start()

    def _async_start(self) -> None:
        try:
            self._start_impl()
        except Exception as ex:
            self._start_error = ex
            log.exception("Не удалось открыть микрофон")
        finally:
            self._ready.set()

    def wait_ready(self, timeout: float = 5.0) -> bool:
        return self._ready.wait(timeout)

    def stop(self) -> np.ndarray:
        self.wait_ready(5.0)
        if sys.platform == "win32" and not self._ready.is_set():
            # The opening thread still owns the reservation. Never reset
            # PortAudio underneath it; close asynchronously when it returns.
            threading.Thread(target=self._close_when_ready, daemon=True).start()
            self._start_error = RuntimeError("Микрофон не открылся вовремя")
            return np.zeros(0, dtype=np.float32)
        self._close_and_release()
        with self._lock:
            chunks = self._chunks
            self._chunks = []
        if not chunks:
            return np.zeros(0, dtype=np.float32)
        audio = np.concatenate(chunks, axis=0)
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        audio = audio.reshape(-1).astype(np.float32, copy=False)
        audio = np.nan_to_num(audio, nan=0.0, posinf=0.0, neginf=0.0)
        return _resample(audio, self.sr)

    def _close_when_ready(self):
        self._ready.wait()
        self._close_and_release()
        with self._lock:
            self._chunks = []

    def cancel(self):
        if not self.wait_ready(3.0) and sys.platform == "win32":
            threading.Thread(target=self._close_when_ready, daemon=True).start()
            return
        self._close_and_release()
        with self._lock:
            self._chunks = []

    @property
    def active(self) -> bool:
        return self.stream is not None


def prewarm(device_spec="auto") -> str:
    """Открывает и сразу закрывает поток, чтобы первый запуск был быстрым.

    Без прогрева первый InputStream на PulseAudio/PipeWire (особенно
    Bluetooth-гарнитура) открывается заметно дольше, и первая запись
    успевает закончиться до начала захвата звука.
    """
    rec = Recorder(device_spec)
    try:
        rec.start()
        time.sleep(0.12)
        label = rec.device_label
        rec.stop()
        return label
    except Exception as ex:
        log.info("Прогрев микрофона не удался: %s", ex)
        return ""


def record_seconds(seconds: float, device_spec="auto") -> tuple[np.ndarray, str]:
    """Синхронная запись для проверки микрофона."""
    import time

    rec = Recorder(device_spec)
    rec.start()
    try:
        time.sleep(seconds)
    finally:
        audio = rec.stop()
    return audio, rec.device_label
