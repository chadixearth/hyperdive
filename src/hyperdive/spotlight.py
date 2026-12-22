"""Native Win32 Global Spotlight Mini-Bar (`Ctrl+Shift+Space`) with WDA_EXCLUDEFROMCAPTURE.

Pops up in <5ms over any maximized app or game without switching back to the
Companion UI. Type any desktop task or learned procedural skill name, press
Enter to hide & execute immediately (or Esc to dismiss).
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import threading
from typing import Callable, Final

from hyperdive.dpi import enable_per_monitor_dpi_v2, get_primary_screen_size
from hyperdive.memory import ProceduralMemory

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WS_POPUP: Final[int] = 0x80000000
WS_BORDER: Final[int] = 0x00800000
WS_CHILD: Final[int] = 0x40000000
WS_VISIBLE: Final[int] = 0x10000000
ES_AUTOHSCROLL: Final[int] = 0x0080

WS_EX_TOPMOST: Final[int] = 0x00000008
WS_EX_TOOLWINDOW: Final[int] = 0x00000080

WDA_EXCLUDEFROMCAPTURE: Final[int] = 0x00000011

SW_HIDE: Final[int] = 0
SW_SHOW: Final[int] = 5

WM_DESTROY: Final[int] = 0x0002
WM_ACTIVATE: Final[int] = 0x0006
WM_SETFONT: Final[int] = 0x0030
WM_KEYDOWN: Final[int] = 0x0100
WM_COMMAND: Final[int] = 0x0111
WM_CTLCOLOREDIT: Final[int] = 0x0133
WM_CTLCOLORSTATIC: Final[int] = 0x0138
WM_APP_SHOW: Final[int] = 0x8010
WM_APP_HIDE: Final[int] = 0x8011
WM_APP_QUIT: Final[int] = 0x8012

WA_INACTIVE: Final[int] = 0
EN_CHANGE: Final[int] = 0x0300
VK_RETURN: Final[int] = 0x0D
VK_ESCAPE: Final[int] = 0x1B
GWLP_WNDPROC: Final[int] = -4

IDC_EDIT: Final[int] = 101
IDC_HINT: Final[int] = 102

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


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


_user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
_user32.RegisterClassExW.restype = wintypes.ATOM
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
_user32.CallWindowProcW.argtypes = [
    ctypes.c_void_p,
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
_user32.CallWindowProcW.restype = ctypes.c_ssize_t
_user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
_user32.SetWindowLongPtrW.restype = ctypes.c_void_p
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.ShowWindow.restype = wintypes.BOOL
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.SetForegroundWindow.restype = wintypes.BOOL
_user32.SetFocus.argtypes = [wintypes.HWND]
_user32.SetFocus.restype = wintypes.HWND
_user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
_user32.SetWindowTextW.restype = wintypes.BOOL
_user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetWindowTextW.restype = ctypes.c_int
_user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
_user32.GetWindowTextLengthW.restype = ctypes.c_int
_user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.PostMessageW.restype = wintypes.BOOL
_user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.SendMessageW.restype = ctypes.c_ssize_t
_user32.DestroyWindow.argtypes = [wintypes.HWND]
_user32.DestroyWindow.restype = wintypes.BOOL
_user32.PostQuitMessage.argtypes = [ctypes.c_int]
_user32.PostQuitMessage.restype = None
_user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
_user32.GetMessageW.restype = wintypes.BOOL
_user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
_user32.TranslateMessage.restype = wintypes.BOOL
_user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
_user32.DispatchMessageW.restype = ctypes.c_ssize_t
_user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
_user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
_user32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowDisplayAffinity.restype = wintypes.BOOL

_gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
_gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
_gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
_gdi32.DeleteObject.restype = wintypes.BOOL
_gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
_gdi32.SetTextColor.restype = wintypes.COLORREF
_gdi32.SetBkColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
_gdi32.SetBkColor.restype = wintypes.COLORREF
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
_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE


def _rgb(r: int, g: int, b: int) -> int:
    return (b << 16) | (g << 8) | r


class SpotlightBar:
    """Capture-excluded native Win32 floating Spotlight bar (`Ctrl+Shift+Space`)."""

    def __init__(
        self,
        *,
        on_submit: Callable[[str], None],
        memory: ProceduralMemory | None = None,
        exclude_from_capture: bool = True,
        width: int = 620,
        height: int = 86,
    ) -> None:
        self._on_submit = on_submit
        self._memory = memory
        self._exclude = exclude_from_capture
        self._width = width
        self._height = height

        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._start_error: BaseException | None = None
        self.hwnd: int = 0
        self._edit_hwnd: int = 0
        self._hint_hwnd: int = 0
        self._visible = False
        self.affinity_applied: bool = False
        self._wndproc_ref: WNDPROC | None = None
        self._edit_proc_ref: WNDPROC | None = None
        self._orig_edit_proc: int = 0
        self._bg_brush: int = 0
        self._font_input: int = 0
        self._font_hint: int = 0
        self._class_name = f"HyperDiveSpotlight_{id(self)}"

    @property
    def visible(self) -> bool:
        return self._visible

    def build_hint_text(self, query: str) -> str:
        clean = query.strip()
        if not clean:
            return "HyperDive Spotlight · Type a task or saved skill · Enter to run · Esc to close"
        if self._memory is not None:
            hits = self._memory.search_skills(clean, limit=1)
            if hits and hits[0].score >= 0.65:
                sk = hits[0]
                return f"Instant memory replay (~15ms): {sk.goal} ({len(sk.steps)} steps, 0 LLM calls)"
        return "Enter to run with HyperDive · Esc to dismiss"

    def start(self, timeout: float = 3.0) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._ready.clear()
        self._start_error = None
        self._thread = threading.Thread(target=self._ui_loop, name="hyperdive-spotlight", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=timeout):
            raise TimeoutError("SpotlightBar window failed to initialize")
        if self._start_error is not None:
            raise self._start_error

    def show(self) -> None:
        if self.hwnd:
            _user32.PostMessageW(self.hwnd, WM_APP_SHOW, 0, 0)

    def hide(self) -> None:
        if self.hwnd:
            _user32.PostMessageW(self.hwnd, WM_APP_HIDE, 0, 0)

    def toggle(self) -> None:
        if self._visible:
            self.hide()
        else:
            self.show()

    def get_display_affinity(self) -> int:
        if not self.hwnd:
            return 0
        val = wintypes.DWORD(0)
        if _user32.GetWindowDisplayAffinity(self.hwnd, ctypes.byref(val)):
            return int(val.value)
        return 0

    def stop(self) -> None:
        if self.hwnd:
            _user32.PostMessageW(self.hwnd, WM_APP_QUIT, 0, 0)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        self.hwnd = 0
        self._visible = False

    def _submit_from_ui(self) -> None:
        if not self._edit_hwnd:
            return
        length = int(_user32.GetWindowTextLengthW(self._edit_hwnd))
        buf = ctypes.create_unicode_buffer(length + 2)
        _user32.GetWindowTextW(self._edit_hwnd, buf, length + 1)
        goal = buf.value.strip()
        _user32.SetWindowTextW(self._edit_hwnd, "")
        self._visible = False
        _user32.ShowWindow(self.hwnd, SW_HIDE)
        if goal:
            threading.Thread(target=self._on_submit, args=(goal,), name="hyperdive-spotlight-run", daemon=True).start()

    def _ui_loop(self) -> None:
        try:
            enable_per_monitor_dpi_v2()
            hinst = _kernel32.GetModuleHandleW(None)
            self._bg_brush = int(_gdi32.CreateSolidBrush(_rgb(255, 255, 255)))
            self._font_input = int(
                _gdi32.CreateFontW(-22, 0, 0, 0, 500, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")
            )
            self._font_hint = int(
                _gdi32.CreateFontW(-13, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, "Consolas")
            )

            def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
                if msg == WM_APP_SHOW:
                    self._visible = True
                    _user32.SetWindowTextW(self._edit_hwnd, "")
                    _user32.SetWindowTextW(self._hint_hwnd, self.build_hint_text(""))
                    _user32.ShowWindow(hwnd, SW_SHOW)
                    _user32.SetForegroundWindow(hwnd)
                    _user32.SetFocus(self._edit_hwnd)
                    return 0
                if msg == WM_APP_HIDE:
                    self._visible = False
                    _user32.ShowWindow(hwnd, SW_HIDE)
                    return 0
                if msg == WM_APP_QUIT:
                    _user32.DestroyWindow(hwnd)
                    return 0
                if msg == WM_ACTIVATE and (wparam & 0xFFFF) == WA_INACTIVE:
                    self._visible = False
                    _user32.ShowWindow(hwnd, SW_HIDE)
                    return 0
                if msg == WM_COMMAND:
                    ctrl_id = wparam & 0xFFFF
                    notify = (wparam >> 16) & 0xFFFF
                    if ctrl_id == IDC_EDIT and notify == EN_CHANGE:
                        length = int(_user32.GetWindowTextLengthW(self._edit_hwnd))
                        buf = ctypes.create_unicode_buffer(length + 2)
                        _user32.GetWindowTextW(self._edit_hwnd, buf, length + 1)
                        _user32.SetWindowTextW(self._hint_hwnd, self.build_hint_text(buf.value))
                        return 0
                if msg == WM_CTLCOLOREDIT:
                    _gdi32.SetTextColor(wparam, _rgb(17, 17, 17))
                    _gdi32.SetBkColor(wparam, _rgb(255, 255, 255))
                    return self._bg_brush
                if msg == WM_CTLCOLORSTATIC:
                    _gdi32.SetTextColor(wparam, _rgb(120, 119, 116))
                    _gdi32.SetBkColor(wparam, _rgb(255, 255, 255))
                    return self._bg_brush
                if msg == WM_DESTROY:
                    _user32.PostQuitMessage(0)
                    return 0
                return int(_user32.DefWindowProcW(hwnd, msg, wparam, lparam))

            self._wndproc_ref = WNDPROC(_wndproc)
            wc = _WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hinst
            wc.hbrBackground = self._bg_brush
            wc.lpszClassName = self._class_name
            _user32.RegisterClassExW(ctypes.byref(wc))

            sw, sh = get_primary_screen_size()
            x = max(20, (sw - self._width) // 2)
            y = max(40, sh // 5)

            hwnd = _user32.CreateWindowExW(
                WS_EX_TOPMOST | WS_EX_TOOLWINDOW,
                self._class_name,
                "HyperDive Spotlight",
                WS_POPUP | WS_BORDER,
                x,
                y,
                self._width,
                self._height,
                None,
                None,
                hinst,
                None,
            )
            if not hwnd:
                raise RuntimeError(f"CreateWindowExW(Spotlight) failed: {ctypes.get_last_error()}")
            self.hwnd = int(hwnd)

            if self._exclude:
                self.affinity_applied = bool(
                    _user32.SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE)
                )

            self._edit_hwnd = int(
                _user32.CreateWindowExW(
                    0,
                    "EDIT",
                    "",
                    WS_CHILD | WS_VISIBLE | ES_AUTOHSCROLL,
                    16,
                    14,
                    self._width - 32,
                    34,
                    self.hwnd,
                    IDC_EDIT,
                    hinst,
                    None,
                )
            )
            self._hint_hwnd = int(
                _user32.CreateWindowExW(
                    0,
                    "STATIC",
                    self.build_hint_text(""),
                    WS_CHILD | WS_VISIBLE,
                    16,
                    56,
                    self._width - 32,
                    20,
                    self.hwnd,
                    IDC_HINT,
                    hinst,
                    None,
                )
            )
            _user32.SendMessageW(self._edit_hwnd, WM_SETFONT, self._font_input, 1)
            _user32.SendMessageW(self._hint_hwnd, WM_SETFONT, self._font_hint, 1)

            # Subclass Edit control to capture Enter (submit) and Esc (dismiss).
            def _edit_proc(ehwnd: int, msg: int, wparam: int, lparam: int) -> int:
                if msg == WM_KEYDOWN:
                    if wparam == VK_RETURN:
                        self._submit_from_ui()
                        return 0
                    if wparam == VK_ESCAPE:
                        self._visible = False
                        _user32.ShowWindow(self.hwnd, SW_HIDE)
                        return 0
                return int(_user32.CallWindowProcW(self._orig_edit_proc, ehwnd, msg, wparam, lparam))

            self._edit_proc_ref = WNDPROC(_edit_proc)
            fn_ptr = ctypes.cast(self._edit_proc_ref, ctypes.c_void_p).value
            self._orig_edit_proc = int(
                _user32.SetWindowLongPtrW(self._edit_hwnd, GWLP_WNDPROC, fn_ptr) or 0
            )
            self._ready.set()

            m = wintypes.MSG()
            while _user32.GetMessageW(ctypes.byref(m), None, 0, 0) > 0:
                _user32.TranslateMessage(ctypes.byref(m))
                _user32.DispatchMessageW(ctypes.byref(m))
        except BaseException as exc:
            self._start_error = exc
            self._ready.set()
        finally:
            for obj in (self._bg_brush, self._font_input, self._font_hint):
                if obj:
                    _gdi32.DeleteObject(obj)
            self._bg_brush = self._font_input = self._font_hint = 0
