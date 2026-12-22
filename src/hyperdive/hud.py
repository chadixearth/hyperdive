"""60fps click-through Win32 HUD overlay with verified WDA_EXCLUDEFROMCAPTURE exclusion."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import threading
import time
from typing import Final, Sequence

from hyperdive.dpi import enable_per_monitor_dpi_v2, get_primary_screen_size
from hyperdive.protocol import OverlayBox, Rect

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WS_POPUP: Final[int] = 0x80000000
WS_VISIBLE: Final[int] = 0x10000000
WS_EX_TOPMOST: Final[int] = 0x00000008
WS_EX_TRANSPARENT: Final[int] = 0x00000020
WS_EX_TOOLWINDOW: Final[int] = 0x00000080
WS_EX_LAYERED: Final[int] = 0x00080000
WS_EX_NOACTIVATE: Final[int] = 0x08000000

LWA_COLORKEY: Final[int] = 0x00000001
WDA_NONE: Final[int] = 0x00000000
WDA_EXCLUDEFROMCAPTURE: Final[int] = 0x00000011

SW_SHOWNOACTIVATE: Final[int] = 4
HWND_TOPMOST: Final[int] = -1
SWP_NOMOVE: Final[int] = 0x0002
SWP_NOSIZE: Final[int] = 0x0001
SWP_NOACTIVATE: Final[int] = 0x0010
SWP_SHOWWINDOW: Final[int] = 0x0040

WM_PAINT: Final[int] = 0x000F
WM_DESTROY: Final[int] = 0x0002
WM_CLOSE: Final[int] = 0x0010
WM_ERASEBKGND: Final[int] = 0x0014
WM_APP_REDRAW: Final[int] = 0x8001
WM_APP_SET_AFFINITY: Final[int] = 0x8002
WM_APP_STOP: Final[int] = 0x8003

PS_SOLID: Final[int] = 0
TRANSPARENT_BK: Final[int] = 1
DT_LEFT: Final[int] = 0x00000000
DT_VCENTER: Final[int] = 0x00000004
DT_SINGLELINE: Final[int] = 0x00000020
DT_NOPREFIX: Final[int] = 0x00000800
SRCCOPY: Final[int] = 0x00CC0020
NULL_BRUSH: Final[int] = 5

# Transparent colorkey: RGB(1, 2, 3) -> Win32 COLORREF 0x00BBGGRR
COLORKEY_RGB: Final[tuple[int, int, int]] = (1, 2, 3)


def _rgb(r: int, g: int, b: int) -> int:
    return (int(r) & 0xFF) | ((int(g) & 0xFF) << 8) | ((int(b) & 0xFF) << 16)


COLORKEY_REF: Final[int] = _rgb(*COLORKEY_RGB)

WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class _PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wintypes.HDC),
        ("fErase", wintypes.BOOL),
        ("rcPaint", wintypes.RECT),
        ("fRestore", wintypes.BOOL),
        ("fIncUpdate", wintypes.BOOL),
        ("rgbReserved", ctypes.c_ubyte * 32),
    ]


_user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
_user32.RegisterClassExW.restype = wintypes.ATOM
_user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
_user32.UnregisterClassW.restype = wintypes.BOOL
_user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    wintypes.LPVOID,
]
_user32.CreateWindowExW.restype = wintypes.HWND
_user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.DefWindowProcW.restype = ctypes.c_ssize_t
_user32.DestroyWindow.argtypes = [wintypes.HWND]
_user32.DestroyWindow.restype = wintypes.BOOL
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.ShowWindow.restype = wintypes.BOOL
_user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
_user32.SetWindowPos.restype = wintypes.BOOL
_user32.SetLayeredWindowAttributes.argtypes = [
    wintypes.HWND,
    wintypes.COLORREF,
    ctypes.c_ubyte,
    wintypes.DWORD,
]
_user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
_user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
_user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
_user32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowDisplayAffinity.restype = wintypes.BOOL
_user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT), wintypes.BOOL]
_user32.InvalidateRect.restype = wintypes.BOOL
_user32.UpdateWindow.argtypes = [wintypes.HWND]
_user32.UpdateWindow.restype = wintypes.BOOL
_user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.PostMessageW.restype = wintypes.BOOL
_user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.SendMessageW.restype = ctypes.c_ssize_t
_user32.GetMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
]
_user32.GetMessageW.restype = wintypes.BOOL
_user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
_user32.TranslateMessage.restype = wintypes.BOOL
_user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
_user32.DispatchMessageW.restype = ctypes.c_ssize_t
_user32.PostQuitMessage.argtypes = [ctypes.c_int]
_user32.PostQuitMessage.restype = None
_user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(_PAINTSTRUCT)]
_user32.BeginPaint.restype = wintypes.HDC
_user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(_PAINTSTRUCT)]
_user32.EndPaint.restype = wintypes.BOOL
_user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
_user32.FillRect.restype = ctypes.c_int
_user32.DrawTextW.argtypes = [
    wintypes.HDC,
    wintypes.LPCWSTR,
    ctypes.c_int,
    ctypes.POINTER(wintypes.RECT),
    wintypes.UINT,
]
_user32.DrawTextW.restype = ctypes.c_int

_gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
_gdi32.CreateCompatibleDC.restype = wintypes.HDC
_gdi32.DeleteDC.argtypes = [wintypes.HDC]
_gdi32.DeleteDC.restype = wintypes.BOOL
_gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
_gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
_gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
_gdi32.SelectObject.restype = wintypes.HGDIOBJ
_gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
_gdi32.DeleteObject.restype = wintypes.BOOL
_gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
_gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
_gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.COLORREF]
_gdi32.CreatePen.restype = wintypes.HPEN
_gdi32.GetStockObject.argtypes = [ctypes.c_int]
_gdi32.GetStockObject.restype = wintypes.HGDIOBJ
_gdi32.Rectangle.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
_gdi32.Rectangle.restype = wintypes.BOOL
_gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
_gdi32.SetBkMode.restype = ctypes.c_int
_gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
_gdi32.SetTextColor.restype = wintypes.COLORREF
_gdi32.CreateFontW.argtypes = [
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPCWSTR,
]
_gdi32.CreateFontW.restype = wintypes.HFONT
_gdi32.BitBlt.argtypes = [
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.DWORD,
]
_gdi32.BitBlt.restype = wintypes.BOOL

_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE
_kernel32.GetLastError.argtypes = []
_kernel32.GetLastError.restype = wintypes.DWORD


class HudOverlay:
    """Click-through, capture-excluded Win32 overlay rendered on a dedicated UI thread."""

    def __init__(self, exclude_from_capture: bool = True) -> None:
        enable_per_monitor_dpi_v2()
        self._exclude_from_capture = exclude_from_capture
        self._lock = threading.Lock()
        self._boxes: list[OverlayBox] = []
        self._banner: str = ""
        self._ready = threading.Event()
        self._start_error: BaseException | None = None
        self._thread: threading.Thread | None = None
        self._hwnd: int = 0
        self._width, self._height = get_primary_screen_size()
        self._class_name = f"HyperDiveHud_{id(self)}_{time.perf_counter_ns()}"
        self._wndproc_ref: WNDPROC | None = None
        self._font = None

    @property
    def hwnd(self) -> int:
        return self._hwnd

    def start(self, timeout: float = 3.0) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._ready.clear()
        self._start_error = None
        self._thread = threading.Thread(target=self._ui_loop, name="hyperdive-hud", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=timeout):
            raise TimeoutError("HUD overlay thread failed to initialize in time")
        if self._start_error is not None:
            raise self._start_error

    def stop(self) -> None:
        if self._hwnd:
            _user32.PostMessageW(self._hwnd, WM_APP_STOP, 0, 0)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        self._hwnd = 0

    def set_boxes(self, boxes: Sequence[OverlayBox], banner: str = "") -> None:
        with self._lock:
            self._boxes = list(boxes)
            self._banner = banner
        if self._hwnd:
            _user32.SendMessageW(self._hwnd, WM_APP_REDRAW, 0, 0)

    def clear(self) -> None:
        self.set_boxes([], "")

    def set_capture_excluded(self, excluded: bool) -> bool:
        """Toggle WDA_EXCLUDEFROMCAPTURE on the HUD owning thread and return True on success."""
        if not self._hwnd:
            raise RuntimeError("HUD overlay is not started")
        flag = WDA_EXCLUDEFROMCAPTURE if excluded else WDA_NONE
        ok = bool(_user32.SendMessageW(self._hwnd, WM_APP_SET_AFFINITY, flag, 0))
        if ok:
            self._exclude_from_capture = excluded
        return ok

    def get_display_affinity(self) -> int:
        if not self._hwnd:
            return 0
        val = wintypes.DWORD(0)
        if _user32.GetWindowDisplayAffinity(self._hwnd, ctypes.byref(val)):
            return int(val.value)
        return -1

    def _paint(self, hwnd: int) -> None:
        ps = _PAINTSTRUCT()
        hdc = _user32.BeginPaint(hwnd, ctypes.byref(ps))
        if not hdc:
            return
        try:
            mem_dc = _gdi32.CreateCompatibleDC(hdc)
            bmp = _gdi32.CreateCompatibleBitmap(hdc, self._width, self._height)
            old_bmp = _gdi32.SelectObject(mem_dc, bmp)
            try:
                bg_brush = _gdi32.CreateSolidBrush(COLORKEY_REF)
                full_rc = wintypes.RECT(0, 0, self._width, self._height)
                _user32.FillRect(mem_dc, ctypes.byref(full_rc), bg_brush)
                _gdi32.DeleteObject(bg_brush)

                with self._lock:
                    boxes = list(self._boxes)
                    banner = self._banner

                old_font = _gdi32.SelectObject(mem_dc, self._font) if self._font else None
                _gdi32.SetBkMode(mem_dc, TRANSPARENT_BK)

                for box in boxes:
                    r = box.rect.clip(self._width, self._height)
                    if r.is_empty:
                        continue
                    if box.fill_rgb is not None:
                        fill_brush = _gdi32.CreateSolidBrush(_rgb(*box.fill_rgb))
                        frc = wintypes.RECT(r.x, r.y, r.right, r.bottom)
                        _user32.FillRect(mem_dc, ctypes.byref(frc), fill_brush)
                        _gdi32.DeleteObject(fill_brush)

                    pen = _gdi32.CreatePen(PS_SOLID, max(1, box.thickness), _rgb(*box.color_rgb))
                    old_pen = _gdi32.SelectObject(mem_dc, pen)
                    old_brush = _gdi32.SelectObject(mem_dc, _gdi32.GetStockObject(NULL_BRUSH))
                    _gdi32.Rectangle(mem_dc, r.x, r.y, r.right, r.bottom)
                    _gdi32.SelectObject(mem_dc, old_brush)
                    _gdi32.SelectObject(mem_dc, old_pen)
                    _gdi32.DeleteObject(pen)

                    tag = ""
                    if box.badge_id is not None and box.label:
                        tag = f"[{box.badge_id}] {box.label}"
                    elif box.badge_id is not None:
                        tag = f"[{box.badge_id}]"
                    elif box.label:
                        tag = box.label

                    if tag:
                        pill_w = min(260, max(44, len(tag) * 8 + 14))
                        pill_h = 22
                        py = max(0, r.y - pill_h - 2)
                        px = min(max(0, r.x), max(0, self._width - pill_w))
                        pill_rc = wintypes.RECT(px, py, px + pill_w, py + pill_h)
                        pill_brush = _gdi32.CreateSolidBrush(_rgb(18, 24, 38))
                        _user32.FillRect(mem_dc, ctypes.byref(pill_rc), pill_brush)
                        _gdi32.DeleteObject(pill_brush)

                        text_rc = wintypes.RECT(px + 6, py, px + pill_w - 4, py + pill_h)
                        _gdi32.SetTextColor(mem_dc, _rgb(245, 250, 255))
                        _user32.DrawTextW(
                            mem_dc,
                            tag,
                            -1,
                            ctypes.byref(text_rc),
                            DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX,
                        )

                if banner:
                    bw = min(560, max(220, len(banner) * 9 + 28))
                    bh = 30
                    bx = max(12, self._width - bw - 18)
                    by = 14
                    brc = wintypes.RECT(bx, by, bx + bw, by + bh)
                    pill_brush = _gdi32.CreateSolidBrush(_rgb(15, 23, 42))
                    _user32.FillRect(mem_dc, ctypes.byref(brc), pill_brush)
                    _gdi32.DeleteObject(pill_brush)
                    border_pen = _gdi32.CreatePen(PS_SOLID, 2, _rgb(0, 229, 255))
                    old_pen = _gdi32.SelectObject(mem_dc, border_pen)
                    old_brush = _gdi32.SelectObject(mem_dc, _gdi32.GetStockObject(NULL_BRUSH))
                    _gdi32.Rectangle(mem_dc, bx, by, bx + bw, by + bh)
                    _gdi32.SelectObject(mem_dc, old_brush)
                    _gdi32.SelectObject(mem_dc, old_pen)
                    _gdi32.DeleteObject(border_pen)
                    trc = wintypes.RECT(bx + 12, by, bx + bw - 8, by + bh)
                    _gdi32.SetTextColor(mem_dc, _rgb(0, 229, 255))
                    _user32.DrawTextW(
                        mem_dc,
                        banner,
                        -1,
                        ctypes.byref(trc),
                        DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX,
                    )

                if old_font is not None:
                    _gdi32.SelectObject(mem_dc, old_font)

                _gdi32.BitBlt(hdc, 0, 0, self._width, self._height, mem_dc, 0, 0, SRCCOPY)
            finally:
                _gdi32.SelectObject(mem_dc, old_bmp)
                _gdi32.DeleteObject(bmp)
                _gdi32.DeleteDC(mem_dc)
        finally:
            _user32.EndPaint(hwnd, ctypes.byref(ps))

    def _ui_loop(self) -> None:
        hinst = _kernel32.GetModuleHandleW(None)

        def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_ERASEBKGND:
                return 1
            if msg == WM_PAINT:
                self._paint(hwnd)
                return 0
            if msg == WM_APP_REDRAW:
                _user32.InvalidateRect(hwnd, None, False)
                _user32.UpdateWindow(hwnd)
                return 0
            if msg == WM_APP_SET_AFFINITY:
                ok = bool(_user32.SetWindowDisplayAffinity(hwnd, int(wparam)))
                _user32.InvalidateRect(hwnd, None, False)
                _user32.UpdateWindow(hwnd)
                return 1 if ok else 0
            if msg == WM_APP_STOP or msg == WM_CLOSE:
                _user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                _user32.PostQuitMessage(0)
                return 0
            return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(_wndproc)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = self._class_name

        try:
            if not _user32.RegisterClassExW(ctypes.byref(wc)):
                raise RuntimeError(f"RegisterClassExW failed: {ctypes.get_last_error()}")

            ex_style = (
                WS_EX_LAYERED
                | WS_EX_TRANSPARENT
                | WS_EX_TOPMOST
                | WS_EX_TOOLWINDOW
                | WS_EX_NOACTIVATE
            )
            hwnd = _user32.CreateWindowExW(
                ex_style,
                self._class_name,
                "HyperDive HUD",
                WS_POPUP | WS_VISIBLE,
                0,
                0,
                self._width,
                self._height,
                None,
                None,
                hinst,
                None,
            )
            if not hwnd:
                raise RuntimeError(f"CreateWindowExW failed: {ctypes.get_last_error()}")
            self._hwnd = int(hwnd)

            if not _user32.SetLayeredWindowAttributes(self._hwnd, COLORKEY_REF, 0, LWA_COLORKEY):
                raise RuntimeError(f"SetLayeredWindowAttributes failed: {ctypes.get_last_error()}")

            self._font = _gdi32.CreateFontW(
                -15, 0, 0, 0, 700, 0, 0, 0, 0, 0, 0, 5, 0, "Segoe UI"
            )

            affinity = WDA_EXCLUDEFROMCAPTURE if self._exclude_from_capture else WDA_NONE
            if not _user32.SetWindowDisplayAffinity(self._hwnd, affinity):
                err = ctypes.get_last_error()
                raise RuntimeError(
                    f"SetWindowDisplayAffinity(0x{affinity:x}) failed with Win32 error {err}"
                )

            _user32.ShowWindow(self._hwnd, SW_SHOWNOACTIVATE)
            _user32.SetWindowPos(
                self._hwnd,
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
            _user32.InvalidateRect(self._hwnd, None, False)
            _user32.UpdateWindow(self._hwnd)
        except BaseException as exc:
            self._start_error = exc
            self._ready.set()
            return

        self._ready.set()

        msg = wintypes.MSG()
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _user32.TranslateMessage(ctypes.byref(msg))
            _user32.DispatchMessageW(ctypes.byref(msg))

        if self._font:
            _gdi32.DeleteObject(self._font)
            self._font = None
        _user32.UnregisterClassW(self._class_name, hinst)
