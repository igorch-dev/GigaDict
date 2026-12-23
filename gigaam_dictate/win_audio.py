"""Windows Core Audio: real active capture devices, identified by MMDevice ID.

The Windows device catalog is independent of PortAudio's cached device numbers.
Only WASAPI is used to open a selected endpoint; all other API aliases are ignored.
"""
from __future__ import annotations

import contextlib
import ctypes as C
import sys
import uuid
from dataclasses import dataclass

# IUnknown / IMMDevice / IPropertyStore vtables (Windows SDK mmdeviceapi.h,
# propsys.h). No dependency on extra COM wrappers or a subprocess per poll.
_ACTIVE = 1
_NOT_FOUND = 0x80070490
_CHANGED_MODE = 0x80010106


@dataclass(frozen=True)
class CaptureDevice:
    id: str
    name: str


@dataclass(frozen=True)
class CaptureSnapshot:
    devices: tuple[CaptureDevice, ...]
    default: str | None

    def choose(self, spec) -> str | None:
        ids = {device.id for device in self.devices}
        if isinstance(spec, str) and spec in ids:
            return spec
        if self.default in ids:
            return self.default
        return self.devices[0].id if self.devices else None

    @property
    def topology(self):
        return frozenset(device.id for device in self.devices)


def _guid(text):
    return (C.c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


def _check(hr):
    if hr < 0:
        raise OSError(f"Core Audio HRESULT 0x{hr & 0xFFFFFFFF:08X}")


def _method(ptr, index, result, *args):
    vtable = C.cast(ptr, C.POINTER(C.POINTER(C.c_void_p))).contents
    return C.WINFUNCTYPE(result, C.c_void_p, *args)(vtable[index])


def _release(ptr):
    if ptr:
        _method(ptr, 2, C.c_ulong)(ptr)


@contextlib.contextmanager
def _com():
    if sys.platform != "win32":
        raise RuntimeError("Core Audio is available only on Windows")
    # Use WinDLL rather than OleDLL HRESULT checking, to permit an existing STA.
    ole = C.WinDLL("ole32")
    ole.CoInitializeEx.argtypes = [C.c_void_p, C.c_ulong]
    ole.CoInitializeEx.restype = C.c_long
    ole.CoUninitialize.argtypes = []
    ole.CoTaskMemFree.argtypes = [C.c_void_p]
    ole.CoTaskMemFree.restype = None
    hr = ole.CoInitializeEx(None, 0)
    if hr & 0xFFFFFFFF != _CHANGED_MODE:
        _check(hr)
    try:
        yield ole
    finally:
        if hr >= 0:
            ole.CoUninitialize()


def _endpoint_id(ptr, ole):
    value = C.c_void_p()
    _check(_method(ptr, 5, C.c_long, C.POINTER(C.c_void_p))(ptr, C.byref(value)))
    try:
        return C.wstring_at(value)
    finally:
        ole.CoTaskMemFree(value)


class _PropertyKey(C.Structure):
    _fields_ = [("fmtid", C.c_ubyte * 16), ("pid", C.c_uint32)]


class _PropValue(C.Union):
    _fields_ = [("pwsz", C.c_void_p), ("storage", C.c_void_p * 2)]


class _PropVariant(C.Structure):
    _fields_ = [
        ("vt", C.c_ushort), ("reserved1", C.c_ushort),
        ("reserved2", C.c_ushort), ("reserved3", C.c_ushort),
        ("value", _PropValue),
    ]


def _friendly_name(ptr, ole):
    store = C.c_void_p()
    # IMMDevice::OpenPropertyStore(STGM_READ)
    _check(_method(ptr, 4, C.c_long, C.c_ulong, C.POINTER(C.c_void_p))(
        ptr, 0, C.byref(store)))
    value = _PropVariant()
    try:
        key = _PropertyKey(_guid("a45c254e-df1c-4efd-8020-67d146a850e0"), 14)
        _check(_method(store, 5, C.c_long, C.POINTER(_PropertyKey), C.POINTER(_PropVariant))(
            store, C.byref(key), C.byref(value)))
        if value.vt == 31 and value.value.pwsz:  # VT_LPWSTR
            return C.wstring_at(value.value.pwsz).strip()
        return ""
    finally:
        ole.PropVariantClear.argtypes = [C.POINTER(_PropVariant)]
        ole.PropVariantClear.restype = C.c_long
        ole.PropVariantClear(C.byref(value))
        _release(store)


def capture_snapshot(excluded=lambda name: False) -> CaptureSnapshot:
    """Enumerate eCapture/DEVICE_STATE_ACTIVE, not legacy driver aliases."""
    with _com() as ole:
        enum = C.c_void_p()
        clsid = _guid("bcde0395-e52f-467c-8e3d-c4579291692e")
        iid = _guid("a95664d2-9614-4f35-a746-de8db63617e6")
        ole.CoCreateInstance.argtypes = [
            C.c_void_p, C.c_void_p, C.c_ulong, C.c_void_p, C.POINTER(C.c_void_p),
        ]
        ole.CoCreateInstance.restype = C.c_long
        _check(ole.CoCreateInstance(C.byref(clsid), None, 1, C.byref(iid), C.byref(enum)))
        collection = C.c_void_p()
        default = C.c_void_p()
        devices = {}
        try:
            # IMMDeviceEnumerator::EnumAudioEndpoints(eCapture, DEVICE_STATE_ACTIVE)
            _check(_method(enum, 3, C.c_long, C.c_int, C.c_ulong, C.POINTER(C.c_void_p))(
                enum, 1, _ACTIVE, C.byref(collection)))
            count = C.c_uint()
            _check(_method(collection, 3, C.c_long, C.POINTER(C.c_uint))(
                collection, C.byref(count)))
            for index in range(count.value):
                device = C.c_void_p()
                _check(_method(collection, 4, C.c_long, C.c_uint, C.POINTER(C.c_void_p))(
                    collection, index, C.byref(device)))
                try:
                    endpoint = _endpoint_id(device, ole)
                    name = _friendly_name(device, ole)
                    if name and not excluded(name):
                        devices[endpoint] = CaptureDevice(endpoint, name)
                finally:
                    _release(device)
            # IMMDeviceEnumerator::GetDefaultAudioEndpoint(eCapture, eConsole)
            hr = _method(enum, 4, C.c_long, C.c_int, C.c_int, C.POINTER(C.c_void_p))(
                enum, 1, 0, C.byref(default))
            if hr & 0xFFFFFFFF == _NOT_FOUND:
                default_id = None
            else:
                _check(hr)
                default_id = _endpoint_id(default, ole)
            return CaptureSnapshot(
                tuple(sorted(devices.values(), key=lambda d: (d.name.casefold(), d.id))),
                default_id if default_id in devices else None,
            )
        finally:
            _release(default)
            _release(collection)
            _release(enum)


def wasapi_index_by_id(sd, endpoint_id):
    """Match exactly, never guess from a friendly name or stale device index.

    PaWasapi_GetIMMDevice returns PortAudio's borrowed IMMDevice pointer;
    PortAudio owns it. IMMDevice::GetId allocates only its string.
    """
    hostapis = sd.query_hostapis()
    # Load the exact same PortAudio DLL as sounddevice (same module instance).
    pa = C.CDLL(sd._libname)
    get_device = pa.PaWasapi_GetIMMDevice
    get_device.argtypes = [C.c_int, C.POINTER(C.c_void_p)]
    get_device.restype = C.c_int
    with _com() as ole:
        for index, info in enumerate(sd.query_devices()):
            if (info["max_input_channels"] < 1
                    or hostapis[info["hostapi"]]["name"] != "Windows WASAPI"):
                continue
            ptr = C.c_void_p()
            if get_device(index, C.byref(ptr)) == 0 and ptr:
                if _endpoint_id(ptr, ole) == endpoint_id:
                    return index
    return None
