"""Win32 Per-Monitor DPI v2 bootstrap and active/top-level window introspection."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from typing import Final

from hyperdive.protocol import ActiveWindow, Rect

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_dwmapi = ctypes.WinDLL("dwmapi")

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2: Final[int] = -4
SM_CXSCREEN: Final[int] = 0
SM_CYSCREEN: Final[int] = 1
SM_XVIRTUALSCREEN: Final[int] = 76
SM_YVIRTUALSCREEN: Final[int] = 77
SM_CXVIRTUALSCREEN: Final[int] = 78
SM_CYVIRTUALSCREEN: Final[int] = 79
PROCESS_QUERY_LIMITED_INFORMATION: Final[int] = 0x1000
DWMWA_EXTENDED_FRAME_BOUNDS: Final[int] = 9
DWMWA_CLOAKED: Final[int] = 14

_dpi_initialized = False

_user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
_user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
_user32.GetWindowTextLengthW.restype = ctypes.c_int
_user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetWindowTextW.restype = ctypes.c_int
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.GetWindowRect.restype = wintypes.BOOL
_user32.IsWindowVisible.argtypes = [wintypes.HWND]
_user32.IsWindowVisible.restype = wintypes.BOOL
_user32.IsIconic.argtypes = [wintypes.HWND]
_user32.IsIconic.restype = wintypes.BOOL
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.GetProcessWindowStation.argtypes = []
_user32.GetProcessWindowStation.restype = wintypes.HANDLE
_user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
_user32.GetThreadDesktop.restype = wintypes.HANDLE
_user32.GetUserObjectInformationW.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
]
_user32.GetUserObjectInformationW.restype = wintypes.BOOL
_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wintypes.DWORD

_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL
_kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
_kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

_dwmapi.DwmGetWindowAttribute.argtypes = [
    wintypes.HWND,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
]
_dwmapi.DwmGetWindowAttribute.restype = ctypes.HRESULT


def enable_per_monitor_dpi_v2() -> bool:
    """Enable Per-Monitor DPI Awareness v2 so DXGI, UIA, OCR, and HUD share 1:1 physical pixels."""
    global _dpi_initialized
    if _dpi_initialized:
        return True
    try:
        if _user32.SetProcessDpiAwarenessContext(
            ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
        ):
            _dpi_initialized = True
            return True
    except Exception:
        pass
    try:
        shcore = ctypes.windll.shcore
        # PROCESS_PER_MONITOR_DPI_AWARE = 2; E_ACCESSDENIED (0x80070005) means already set.
        hr = shcore.SetProcessDpiAwareness(2)
        if hr in (0, -2147024891):
            _dpi_initialized = True
            return True
    except Exception:
        pass
    return False


def get_current_desktop_name() -> str:
    """Return 'WindowStation\\Desktop' for the current thread (e.g., 'WinSta0\\Default')."""
    UOI_NAME = 2

    def _obj_name(handle: int) -> str:
        if not handle:
            return ""
        buf = ctypes.create_unicode_buffer(256)
        needed = wintypes.DWORD(0)
        if _user32.GetUserObjectInformationW(
            handle, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)
        ):
            return buf.value
        return ""

    wsta = _obj_name(_user32.GetProcessWindowStation())
    desk = _obj_name(_user32.GetThreadDesktop(_kernel32.GetCurrentThreadId()))
    return f"{wsta}\\{desk}" if (wsta or desk) else "unknown"


def get_primary_screen_size() -> tuple[int, int]:
    """Return physical pixel dimensions of the primary monitor."""
    enable_per_monitor_dpi_v2()
    return (
        int(_user32.GetSystemMetrics(SM_CXSCREEN)),
        int(_user32.GetSystemMetrics(SM_CYSCREEN)),
    )


def get_virtual_screen_rect() -> Rect:
    """Return physical pixel bounding rect across all attached monitors."""
    enable_per_monitor_dpi_v2()
    return Rect(
        x=int(_user32.GetSystemMetrics(SM_XVIRTUALSCREEN)),
        y=int(_user32.GetSystemMetrics(SM_YVIRTUALSCREEN)),
        w=int(_user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)),
        h=int(_user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)),
    )


def _get_process_exe(pid: int) -> str:
    if pid <= 0:
        return ""
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf_size = wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(buf_size.value)
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_size)):
            return os.path.basename(buf.value).lower()
        return ""
    finally:
        _kernel32.CloseHandle(handle)


def _get_window_rect(hwnd: int) -> Rect:
    rect = wintypes.RECT()
    hr = _dwmapi.DwmGetWindowAttribute(
        hwnd,
        DWMWA_EXTENDED_FRAME_BOUNDS,
        ctypes.byref(rect),
        ctypes.sizeof(rect),
    )
    if hr != 0:
        _user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return Rect.from_ltrb(rect.left, rect.top, rect.right, rect.bottom)


def _is_window_cloaked(hwnd: int) -> bool:
    cloaked = wintypes.DWORD(0)
    hr = _dwmapi.DwmGetWindowAttribute(
        hwnd,
        DWMWA_CLOAKED,
        ctypes.byref(cloaked),
        ctypes.sizeof(cloaked),
    )
    return hr == 0 and cloaked.value != 0


def get_window_info(hwnd: int) -> ActiveWindow | None:
    """Inspect a Win32 HWND and return its title, executable basename, and visible physical rect."""
    if not hwnd:
        return None
    length = _user32.GetWindowTextLengthW(hwnd)
    if length > 0:
        title_buf = ctypes.create_unicode_buffer(length + 1)
        _user32.GetWindowTextW(hwnd, title_buf, length + 1)
        title = title_buf.value
    else:
        title = ""

    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    exe = _get_process_exe(pid.value)
    rect = _get_window_rect(hwnd)
    return ActiveWindow(title=title, exe=exe, rect=rect, hwnd=int(hwnd))


def get_foreground_window_info() -> ActiveWindow:
    """Return metadata for the currently focused foreground window."""
    enable_per_monitor_dpi_v2()
    hwnd = _user32.GetForegroundWindow()
    info = get_window_info(hwnd)
    if info is not None:
        return info
    w, h = get_primary_screen_size()
    return ActiveWindow(title="", exe="", rect=Rect(0, 0, w, h), hwnd=0)


_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
_user32.EnumWindows.restype = wintypes.BOOL


def enumerate_visible_windows(exclude_hwnds: set[int] | None = None) -> list[ActiveWindow]:
    """Return all visible, unminimized, uncloaked top-level windows with non-empty rects."""
    enable_per_monitor_dpi_v2()
    excluded = exclude_hwnds or set()
    windows: list[ActiveWindow] = []

    def _callback(hwnd: int, _lparam: int) -> bool:
        h = int(hwnd)
        if h in excluded:
            return True
        if not _user32.IsWindowVisible(h) or _user32.IsIconic(h) or _is_window_cloaked(h):
            return True
        info = get_window_info(h)
        if info is not None and not info.rect.is_empty:
            windows.append(info)
        return True

    cb = _WNDENUMPROC(_callback)
    _user32.EnumWindows(cb, 0)
    return windows
