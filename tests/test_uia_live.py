"""Live Windows integration test proving SetWinEventHook + cached IUIAutomation on a real Win32 window."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import threading
import time

from hyperdive.dpi import enable_per_monitor_dpi_v2, get_window_info
from hyperdive.uia import UiaInspector

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_VISIBLE = 0x10000000
WS_CHILD = 0x40000000
WS_BORDER = 0x00800000
BS_PUSHBUTTON = 0x00000000
BS_AUTOCHECKBOX = 0x00000003
ES_PASSWORD = 0x0020
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002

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
_user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
_user32.SetWindowTextW.restype = wintypes.BOOL
_user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.PostMessageW.restype = wintypes.BOOL
_user32.PostQuitMessage.argtypes = [ctypes.c_int]
_user32.PostQuitMessage.restype = None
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
_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE


class _TestWin32App:
    """Minimal native Win32 dialog with real Button, CheckBox, Edit, and Password Edit controls."""

    def __init__(self) -> None:
        self.hwnd: int = 0
        self.save_btn_hwnd: int = 0
        self._ready = threading.Event()
        self._class_name = f"HyperDiveUiaFixture_{time.perf_counter_ns()}"
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._wndproc_ref = None

    def start(self) -> int:
        self._thread.start()
        assert self._ready.wait(timeout=3.0)
        assert self.hwnd != 0
        return self.hwnd

    def rename_save_button(self, new_label: str) -> None:
        assert self.save_btn_hwnd != 0
        assert _user32.SetWindowTextW(self.save_btn_hwnd, new_label)

    def stop(self) -> None:
        if self.hwnd:
            _user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
        self._thread.join(timeout=2.0)

    def _run(self) -> None:
        hinst = _kernel32.GetModuleHandleW(None)

        def _proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_DESTROY:
                _user32.PostQuitMessage(0)
                return 0
            return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(_proc)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = self._class_name
        _user32.RegisterClassExW(ctypes.byref(wc))

        hwnd = _user32.CreateWindowExW(
            0,
            self._class_name,
            "HyperDive UIA Test Window",
            WS_OVERLAPPEDWINDOW | WS_VISIBLE,
            100,
            100,
            520,
            340,
            None,
            None,
            hinst,
            None,
        )
        btn = _user32.CreateWindowExW(
            0, "BUTTON", "Save changes", WS_CHILD | WS_VISIBLE | BS_PUSHBUTTON,
            20, 20, 140, 36, hwnd, 101, hinst, None,
        )
        self.save_btn_hwnd = int(btn)
        _user32.CreateWindowExW(
            0, "BUTTON", "Enable Tutor Mode", WS_CHILD | WS_VISIBLE | BS_AUTOCHECKBOX,
            20, 70, 180, 30, hwnd, 102, hinst, None,
        )
        _user32.CreateWindowExW(
            0, "EDIT", "hello", WS_CHILD | WS_VISIBLE | WS_BORDER,
            20, 115, 220, 30, hwnd, 103, hinst, None,
        )
        _user32.CreateWindowExW(
            0, "EDIT", "", WS_CHILD | WS_VISIBLE | WS_BORDER | ES_PASSWORD,
            20, 160, 220, 30, hwnd, 104, hinst, None,
        )

        self.hwnd = int(hwnd)
        self._ready.set()

        msg = wintypes.MSG()
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _user32.TranslateMessage(ctypes.byref(msg))
            _user32.DispatchMessageW(ctypes.byref(msg))

        _user32.UnregisterClassW(self._class_name, hinst)


def test_uia_inspector_event_driven_delta_and_live_mutation() -> None:
    enable_per_monitor_dpi_v2()
    app = _TestWin32App()
    hwnd = app.start()
    inspector = UiaInspector(enable_event_hooks=True, cache_ttl_ms=500.0)
    try:
        win = get_window_info(hwnd)
        assert win is not None
        assert win.title == "HyperDive UIA Test Window"

        full_delta, total_count, _ = inspector.capture_delta(
            epoch=1, active_window=win, force_full=True
        )
        assert full_delta.mode == "full"
        assert total_count >= 4

        names = {n.name for n in full_delta.added}
        roles = {n.role for n in full_delta.added}
        assert "Save changes" in names
        assert "Enable Tutor Mode" in names
        assert {"Button", "CheckBox", "Edit"}.issubset(roles)
        assert any(n.role == "Edit" and n.sensitive for n in full_delta.added)
        save_id = next(n.id for n in full_delta.added if n.name == "Save changes")

        # Steady-state event-driven pass should emit empty diff well under 20ms (typically <1ms).
        diff_delta, _, steady_ms = inspector.capture_delta(
            epoch=2, active_window=win, force_full=False
        )
        assert diff_delta.mode == "diff"
        assert diff_delta.added == []
        assert diff_delta.removed == []
        assert steady_ms <= 20.0, f"Event-driven UIA delta took {steady_ms:.2f}ms (>20ms)"

        # Mutate a live Win32 button text -> SetWinEventHook (EVENT_OBJECT_NAMECHANGE) must invalidate
        # automatically and emit a diff containing the renamed button with the SAME stable ID!
        app.rename_save_button("Saved!")
        time.sleep(0.05)  # allow out-of-context WinEvent delivery
        mut_delta, _, _ = inspector.capture_delta(epoch=3, active_window=win, force_full=False)
        assert mut_delta.mode == "diff"
        assert any(n.id == save_id and n.name == "Saved!" for n in mut_delta.added)
    finally:
        inspector.close()
        app.stop()
