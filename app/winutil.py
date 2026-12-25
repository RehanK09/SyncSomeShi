"""Small OS helpers: long-path safety, timestamps (incl. creation time), process flags."""
from __future__ import annotations

import os
import subprocess
import sys

_NT = os.name == "nt"
_EPOCH_DIFF = 116444736000000000  # 1601 -> 1970 in 100ns ticks


def lp(path) -> str:
    """Extended-length form for long Windows paths (>=240 chars); identity elsewhere."""
    p = str(path)
    if not _NT or p.startswith("\\\\?\\"):
        return p
    p = os.path.abspath(p)
    if len(p) < 240:
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def strip_lp(path) -> str:
    p = str(path)
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[8:]
    if p.startswith("\\\\?\\"):
        return p[4:]
    return p


def arg_path(path) -> str:
    """Path to hand to an external exe: plain unless it really is over the classic limit."""
    p = strip_lp(path)
    return p if len(p) < 255 else lp(p)


def same_dir(a, b) -> bool:
    na = os.path.normcase(os.path.abspath(strip_lp(a)))
    nb = os.path.normcase(os.path.abspath(strip_lp(b)))
    return na == nb


def exists(p) -> bool:
    return os.path.exists(lp(p))


def makedirs(p) -> None:
    os.makedirs(lp(p), exist_ok=True)


def replace(src, dst) -> None:
    os.replace(lp(src), lp(dst))


def remove_quiet(p) -> None:
    try:
        os.remove(lp(p))
    except OSError:
        pass


def process_flags(low_priority: bool = True) -> int:
    if not _NT:
        return 0
    flags = subprocess.CREATE_NO_WINDOW
    if low_priority:
        flags |= subprocess.BELOW_NORMAL_PRIORITY_CLASS
    return flags


if _NT:
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                 wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _k32.SetFileTime.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _INVALID = ctypes.c_void_p(-1).value

    def _set_creation_time(path: str, birth_seconds: float) -> None:
        ticks = int(birth_seconds * 10_000_000) + _EPOCH_DIFF
        ft = wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
        # FILE_WRITE_ATTRIBUTES, share all, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL
        h = _k32.CreateFileW(lp(path), 0x100, 7, None, 3, 0x80, None)
        if h is None or h == _INVALID:
            return
        try:
            _k32.SetFileTime(h, ctypes.byref(ft), None, None)
        finally:
            _k32.CloseHandle(h)
    class _SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", wintypes.LPVOID),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    _SHFileOperationW = _shell32.SHFileOperationW
    _SHFileOperationW.argtypes = [ctypes.POINTER(_SHFILEOPSTRUCTW)]
    _SHFileOperationW.restype = ctypes.c_int

    def send_to_recycle_bin(path: str) -> bool:
        """Move a file to Windows Recycle Bin silently."""
        full_path = os.path.abspath(strip_lp(path))
        if not os.path.exists(full_path):
            return False
        # pFrom must be double null-terminated
        p_from = full_path + "\0\0"
        op = _SHFILEOPSTRUCTW(
            hwnd=None,
            wFunc=0x0003,  # FO_DELETE
            pFrom=p_from,
            pTo=None,
            fFlags=0x0040 | 0x0010 | 0x0004 | 0x0400,  # FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
            fAnyOperationsAborted=False,
            hNameMappings=None,
            lpszProgressTitle=None,
        )
        return _SHFileOperationW(ctypes.byref(op)) == 0
else:
    def _set_creation_time(path: str, birth_seconds: float) -> None:  # pragma: no cover
        return

    def send_to_recycle_bin(path: str) -> bool:
        try:
            os.remove(path)
            return True
        except OSError:
            return False


def apply_times(dst, st: os.stat_result) -> None:
    """Copy creation (Windows), access and modification time from stat result `st` onto dst."""
    if _NT:
        birth = getattr(st, "st_birthtime", None) or st.st_ctime
        _set_creation_time(str(dst), birth)
    os.utime(lp(dst), ns=(st.st_atime_ns, st.st_mtime_ns))


def open_path(p) -> None:
    p = str(p)
    if _NT:
        os.startfile(p)  # noqa: S606 - user's own folder/file
    elif sys.platform == "darwin":
        subprocess.Popen(["open", p])
    else:
        subprocess.Popen(["xdg-open", p])
