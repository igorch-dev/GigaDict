"""Direct Windows shared-mode WASAPI capture by stable MMDevice endpoint ID.

All COM calls, including release, run on the capture thread. Never cache or
reinitialise PortAudio device indices while opening Windows microphones.
"""
from __future__ import annotations

import ctypes as C
import logging
import struct
import threading

import numpy as np

from .win_audio import _com, _guid, _check, _method, _release

log = logging.getLogger(__name__)


def parse_mix_format(data: bytes):
    tag, channels, rate, _, block, bits, extra = struct.unpack_from('<HHIIHHH', data)
    if tag == 0xFFFE:
        if extra < 22 or len(data) < 40:
            raise ValueError('Invalid WAVEFORMATEXTENSIBLE')
        tag = struct.unpack_from('<I', data, 24)[0]
        if data[28:40] != bytes.fromhex('00001000800000aa00389b71'):
            raise ValueError('Unsupported WASAPI subtype')
    if channels < 1 or rate < 1 or block != channels * (bits // 8):
        raise ValueError('Invalid WASAPI mix format')
    if not ((tag == 3 and bits == 32) or (tag == 1 and bits in (16, 24, 32))):
        raise ValueError(f'Unsupported WASAPI format: {tag}/{bits}')
    return tag, channels, rate, block, bits


def decode_pcm(raw: bytes, tag: int, bits: int, channels: int) -> np.ndarray:
    if tag == 3:
        values = np.frombuffer(raw, dtype='<f4').copy()
    elif bits == 24:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        n = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        values = ((n ^ 0x800000) - 0x800000).astype(np.float32) / 8388608.0
    else:
        values = np.frombuffer(raw, dtype='<i2' if bits == 16 else '<i4').astype(np.float32)
        values /= float(1 << (bits - 1))
    return values.reshape(-1, channels)


class WindowsCapture:
    def __init__(self, endpoint: str, callback):
        self.endpoint = endpoint
        self.callback = callback
        self.rate = 0
        self.channels = 0
        self.error = None
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True, name='WASAPI capture')
        self._thread.start()
        self._ready.wait()
        if self.error is not None:
            raise self.error

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            if self._thread.is_alive():
                self.error = TimeoutError('WASAPI capture did not stop')

    close = stop

    def _run(self):
        try:
            with _com() as ole:
                self._capture(ole)
        except Exception as exc:
            self.error = exc
            log.exception('WASAPI capture failed')
        finally:
            self._ready.set()

    def _capture(self, ole):
        enum, dev, client, capture, fmt = (C.c_void_p() for _ in range(5))
        started = False
        P = C.POINTER
        hr, uint, ptr = C.c_long, C.c_uint32, C.c_void_p
        try:
            clsid = _guid('bcde0395-e52f-467c-8e3d-c4579291692e')
            iid = _guid('a95664d2-9614-4f35-a746-de8db63617e6')
            ole.CoCreateInstance.argtypes = [ptr, ptr, C.c_ulong, ptr, P(ptr)]
            ole.CoCreateInstance.restype = hr
            _check(ole.CoCreateInstance(C.byref(clsid), None, 1, C.byref(iid), C.byref(enum)))
            _check(_method(enum, 5, hr, C.c_wchar_p, P(ptr))(enum, self.endpoint, C.byref(dev)))
            iid = _guid('1cb9ad4c-dbfa-4c32-b178-c2f568a703b2')
            _check(_method(dev, 3, hr, ptr, C.c_ulong, ptr, P(ptr))(dev, C.byref(iid), 23, None, C.byref(client)))
            _check(_method(client, 8, hr, P(ptr))(client, C.byref(fmt)))
            header = C.string_at(fmt, 18)
            extra = struct.unpack_from('<H', header, 16)[0]
            tag, self.channels, self.rate, block, bits = parse_mix_format(C.string_at(fmt, 18 + extra))
            # Shared mode, actual endpoint native mix format, 100 ms buffer.
            _check(_method(client, 3, hr, C.c_int, uint, C.c_int64, C.c_int64, ptr, ptr)(client, 0, 0, 1_000_000, 0, fmt, None))
            iid = _guid('c8adbd64-e71e-48a0-a4de-185c395cd317')
            _check(_method(client, 14, hr, ptr, P(ptr))(client, C.byref(iid), C.byref(capture)))
            _check(_method(client, 10, hr)(client))
            started = True
            self._ready.set()
            log.info('WASAPI opened %s: %d Hz, %d channels', self.endpoint, self.rate, self.channels)
            next_packet = _method(capture, 5, hr, P(uint))
            get_buffer = _method(capture, 3, hr, P(ptr), P(uint), P(uint), P(C.c_uint64), P(C.c_uint64))
            release_buffer = _method(capture, 4, hr, uint)
            while True:
                n = uint()
                _check(next_packet(capture, C.byref(n)))
                while n.value:
                    data, frames, flags = ptr(), uint(), uint()
                    _check(get_buffer(capture, C.byref(data), C.byref(frames), C.byref(flags), None, None))
                    try:
                        if flags.value & 2:
                            samples = np.zeros((frames.value, self.channels), dtype=np.float32)
                        else:
                            samples = decode_pcm(C.string_at(data, frames.value * block), tag, bits, self.channels)
                        self.callback(samples, frames.value, None, None)
                    finally:
                        _check(release_buffer(capture, frames))
                    _check(next_packet(capture, C.byref(n)))
                if self._stop.is_set():
                    break
                self._stop.wait(0.01)
        finally:
            if started:
                _method(client, 11, hr)(client)
            if fmt:
                ole.CoTaskMemFree(fmt)
            for obj in (capture, client, dev, enum):
                _release(obj)
