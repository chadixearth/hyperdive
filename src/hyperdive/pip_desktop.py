"""Phase 4B UFO2-style Picture-in-Picture (PiP) isolated Windows Desktop session.

Creates a secondary Win32 desktop (`CreateDesktopW`) inside the current WindowStation and
launches apps into it (`CreateProcessW` with `lpDesktop`) so autonomous background tasks
never hijack the user's primary cursor or steal window focus.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import io
import threading
import time
from typing import Final

import numpy as np
from PIL import Image

from hyperdive.protocol import Rect

DESKTOP_ALL_ACCESS: Final[int] = 0x000F01FF
DESKTOP_MIN_ACCESS: Final[int] = 0x000001FF
PW_RENDERFULLCONTENT: Final[int] = 0x00000002
STARTF_USESHOWWINDOW: Final[int] = 0x00000001
SW_SHOWNORMAL: Final[int] = 1


@dataclass(frozen=True, slots=True)
class PipWindowInfo:
    hwnd: int
    title: str
    rect: Rect

    def to_dict(self) -> dict:
        return {"hwnd": self.hwnd, "title": self.title, "rect": self.rect.to_list()}


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


class PipDesktopSession:
    """Manages an isolated background Win32 desktop and its launched processes."""

    def __init__(self, name: str | None = None) -> None:
        self.desktop_name = name or f"HyperDivePiP_{int(time.time() * 1000) % 1_000_000}"
        self._u32 = ctypes.WinDLL("user32", use_last_error=True)
        self._g32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._bind_win32()

        self._hdesk: int = 0
        self._processes: list[tuple[int, int]] = []  # (hProcess, pid)
        self._lock = threading.Lock()

    def _bind_win32(self) -> None:
        self._u32.CreateDesktopW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
        ]
        self._u32.CreateDesktopW.restype = wintypes.HANDLE
        self._u32.CloseDesktop.argtypes = [wintypes.HANDLE]
        self._u32.CloseDesktop.restype = wintypes.BOOL
        self._u32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
        self._u32.SetThreadDesktop.restype = wintypes.BOOL
        self._u32.EnumDesktopWindows.argtypes = [wintypes.HANDLE, _WNDENUMPROC, wintypes.LPARAM]
        self._u32.EnumDesktopWindows.restype = wintypes.BOOL
        self._u32.IsWindowVisible.argtypes = [wintypes.HWND]
        self._u32.IsWindowVisible.restype = wintypes.BOOL
        self._u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        self._u32.GetWindowTextLengthW.restype = ctypes.c_int
        self._u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self._u32.GetWindowTextW.restype = ctypes.c_int
        self._u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        self._u32.GetWindowRect.restype = wintypes.BOOL
        self._u32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
        self._u32.PrintWindow.restype = wintypes.BOOL

        self._g32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        self._g32.CreateCompatibleDC.restype = wintypes.HDC
        self._g32.DeleteDC.argtypes = [wintypes.HDC]
        self._g32.DeleteDC.restype = wintypes.BOOL
        self._g32.CreateDIBSection.argtypes = [
            wintypes.HDC,
            ctypes.POINTER(_BITMAPINFO),
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.HANDLE,
            wintypes.DWORD,
        ]
        self._g32.CreateDIBSection.restype = wintypes.HBITMAP
        self._g32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        self._g32.SelectObject.restype = wintypes.HGDIOBJ
        self._g32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        self._g32.DeleteObject.restype = wintypes.BOOL

        self._k32.CreateProcessW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.BOOL,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.LPCWSTR,
            ctypes.POINTER(_STARTUPINFOW),
            ctypes.POINTER(_PROCESS_INFORMATION),
        ]
        self._k32.CreateProcessW.restype = wintypes.BOOL
        self._k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self._k32.TerminateProcess.restype = wintypes.BOOL
        self._k32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._k32.CloseHandle.restype = wintypes.BOOL

    @property
    def active(self) -> bool:
        return self._hdesk != 0

    @property
    def desktop_path(self) -> str:
        return f"WinSta0\\{self.desktop_name}"

    @property
    def pids(self) -> list[int]:
        with self._lock:
            return [pid for _, pid in self._processes]

    def start(self) -> None:
        if self._hdesk:
            return
        hdesk = self._u32.CreateDesktopW(
            self.desktop_name, None, None, 0, DESKTOP_ALL_ACCESS, None
        )
        if not hdesk:
            hdesk = self._u32.CreateDesktopW(
                self.desktop_name, None, None, 0, DESKTOP_MIN_ACCESS, None
            )
        if not hdesk:
            err = ctypes.get_last_error()
            if err == 5:
                raise PermissionError(
                    f"CreateDesktopW('{self.desktop_name}') denied by OS desktop ACL (Win32 error 5). "
                    "Run HyperDive from your regular Windows desktop session to use PiP background desktops."
                )
            raise OSError(f"CreateDesktopW('{self.desktop_name}') failed with Win32 error {err}")
        self._hdesk = int(hdesk)

    def launch_app(self, command_line: str) -> int:
        if not self._hdesk:
            raise RuntimeError("PiP desktop session is not started")
        clean_cmd = command_line.strip()
        if not clean_cmd:
            raise ValueError("command_line cannot be empty")

        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(_STARTUPINFOW)
        si.lpDesktop = self.desktop_path
        si.dwFlags = STARTF_USESHOWWINDOW
        si.wShowWindow = SW_SHOWNORMAL
        pi = _PROCESS_INFORMATION()

        cmd_buf = ctypes.create_unicode_buffer(clean_cmd)
        ok = self._k32.CreateProcessW(
            None,
            cmd_buf,
            None,
            None,
            False,
            0,
            None,
            None,
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if not ok:
            raise OSError(f"CreateProcessW({clean_cmd!r}) on PiP desktop failed: {ctypes.get_last_error()}")
        if pi.hThread:
            self._k32.CloseHandle(pi.hThread)
        pid = int(pi.dwProcessId)
        with self._lock:
            self._processes.append((int(pi.hProcess), pid))
        return pid

    def list_windows(self) -> list[PipWindowInfo]:
        if not self._hdesk:
            return []
        found: list[PipWindowInfo] = []

        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            if not self._u32.IsWindowVisible(hwnd):
                return True
            rc = wintypes.RECT()
            if not self._u32.GetWindowRect(hwnd, ctypes.byref(rc)):
                return True
            rect = Rect.from_ltrb(rc.left, rc.top, rc.right, rc.bottom)
            if rect.w < 16 or rect.h < 16:
                return True
            length = self._u32.GetWindowTextLengthW(hwnd)
            title = ""
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                self._u32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value
            found.append(PipWindowInfo(hwnd=int(hwnd), title=title, rect=rect))
            return True

        cb = _WNDENUMPROC(_enum_cb)
        self._u32.EnumDesktopWindows(self._hdesk, cb, 0)
        return found

    def capture_preview_png(self, hwnd: int | None = None) -> bytes | None:
        """Capture a visible PiP desktop window into PNG bytes without switching desktops."""
        if not self._hdesk:
            return None
        target_hwnd = hwnd
        target_rect: Rect | None = None
        windows = self.list_windows()
        if target_hwnd is None:
            if not windows:
                return None
            # Prefer largest visible titled window
            windows.sort(key=lambda w: (bool(w.title), w.rect.area), reverse=True)
            target_hwnd = windows[0].hwnd
            target_rect = windows[0].rect
        else:
            for w in windows:
                if w.hwnd == target_hwnd:
                    target_rect = w.rect
                    break
        if not target_hwnd or target_rect is None or target_rect.is_empty:
            return None

        result_holder: list[bytes | None] = [None]

        def _worker() -> None:
            if not self._u32.SetThreadDesktop(self._hdesk):
                return
            w, h = min(1920, target_rect.w), min(1080, target_rect.h)
            mem_dc = self._g32.CreateCompatibleDC(0)
            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = w
            bmi.bmiHeader.biHeight = -h
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bits = ctypes.c_void_p()
            hbmp = self._g32.CreateDIBSection(mem_dc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
            if not hbmp:
                self._g32.DeleteDC(mem_dc)
                return
            old_obj = self._g32.SelectObject(mem_dc, hbmp)
            try:
                self._u32.PrintWindow(target_hwnd, mem_dc, PW_RENDERFULLCONTENT)
                buf_type = ctypes.c_ubyte * (w * h * 4)
                arr = np.ctypeslib.as_array(buf_type.from_address(bits.value)).reshape(h, w, 4).copy()
                rgb = np.ascontiguousarray(arr[:, :, 2::-1])
                img = Image.fromarray(rgb, mode="RGB")
                out = io.BytesIO()
                img.save(out, format="PNG")
                result_holder[0] = out.getvalue()
            finally:
                self._g32.SelectObject(mem_dc, old_obj)
                self._g32.DeleteObject(hbmp)
                self._g32.DeleteDC(mem_dc)

        t = threading.Thread(target=_worker, name="hyperdive-pip-cap", daemon=True)
        t.start()
        t.join(timeout=3.0)
        return result_holder[0]

    def close(self) -> None:
        with self._lock:
            procs = list(self._processes)
            self._processes.clear()
        for hproc, _pid in procs:
            try:
                self._k32.TerminateProcess(hproc, 0)
            finally:
                self._k32.CloseHandle(hproc)
        if self._hdesk:
            self._u32.CloseDesktop(self._hdesk)
            self._hdesk = 0
