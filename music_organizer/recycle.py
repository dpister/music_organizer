"""A file into the Recycle Bin of Windows (elsewhere, or on a drive without one, it is deleted)."""
from __future__ import annotations

import ctypes
import sys
from pathlib import Path


class _Operation(ctypes.Structure):  # SHFILEOPSTRUCTW (64-bit layout)
    _fields_ = [("hwnd", ctypes.c_void_p), ("wFunc", ctypes.c_uint), ("pFrom", ctypes.c_wchar_p),
                ("pTo", ctypes.c_wchar_p), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", ctypes.c_int),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", ctypes.c_wchar_p)]


FO_DELETE = 3
FLAGS = 0x40 | 0x10 | 0x4 | 0x400  # FOF_ALLOWUNDO | NOCONFIRMATION | SILENT | NOERRORUI: no windows of Explorer


def recycle(path: Path) -> None:
    """Raises OSError if the file is still there afterwards (open in a player, no permission)."""
    path = path.resolve(strict=True)
    if sys.platform != "win32":
        path.unlink()
        return
    op = _Operation(wFunc=FO_DELETE, pFrom=str(path) + "\0", fFlags=FLAGS)  # (a list of names, ended by an empty one)
    failed = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if failed or op.fAnyOperationsAborted or path.exists():
        raise OSError("Windows couldn't delete the file. Is it open in another program?")
