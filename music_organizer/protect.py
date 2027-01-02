"""Secrets kept on this computer, encrypted by Windows (DPAPI): only the same Windows account on the same computer
reads them. A copied file is worth nothing; a program running as you can still read them."""
from __future__ import annotations

import base64
import sys

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p
    for _f in (_crypt32.CryptProtectData, _crypt32.CryptUnprotectData):
        _f.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                       wintypes.DWORD, ctypes.POINTER(_Blob)]
        _f.restype = wintypes.BOOL
    _NO_WINDOW = 0x1  # CRYPTPROTECT_UI_FORBIDDEN: fail instead of asking something

    def _run(function, data: bytes) -> bytes:
        held = ctypes.create_string_buffer(data, len(data))
        given, got = _Blob(len(data), ctypes.cast(held, ctypes.POINTER(ctypes.c_char))), _Blob()
        if not function(ctypes.byref(given), None, None, None, None, _NO_WINDOW, ctypes.byref(got)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.string_at(got.data, got.size)
        finally:
            _kernel32.LocalFree(got.data)


def protect(text: str) -> str:
    """text, encrypted. OSError: Windows can't (or this isn't Windows)."""
    if sys.platform != "win32":
        raise OSError("only Windows has DPAPI")
    return base64.b64encode(_run(_crypt32.CryptProtectData, text.encode("utf-8"))).decode("ascii")


def unprotect(kept: str) -> str:
    """What protect was given. OSError: another Windows account or computer encrypted it, or it is damaged."""
    if sys.platform != "win32":
        raise OSError("only Windows has DPAPI")
    try:
        return _run(_crypt32.CryptUnprotectData, base64.b64decode(kept, validate=True)).decode("utf-8")
    except ValueError as e:
        raise OSError("damaged") from e
