"""OS-level hardware kill-switch (WH_MOUSE_LL + WH_KEYBOARD_LL) and modifier key-up sweep."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import threading
import time
from typing import Callable, Final

from hyperdive.protocol import AbortEvent, AbortReason, EpochClock

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WH_KEYBOARD_LL: Final[int] = 13
WH_MOUSE_LL: Final[int] = 14

WM_KEYDOWN: Final[int] = 0x0100
WM_KEYUP: Final[int] = 0x0101
WM_SYSKEYDOWN: Final[int] = 0x0104
WM_SYSKEYUP: Final[int] = 0x0105
WM_MOUSEMOVE: Final[int] = 0x0200
WM_QUIT: Final[int] = 0x0012

VK_ESCAPE: Final[int] = 0x1B
VK_SPACE: Final[int] = 0x20
VK_A: Final[int] = 0x41
CTRL_VKS: frozenset[int] = frozenset({0x11, 0xA2, 0xA3})
SHIFT_VKS: frozenset[int] = frozenset({0x10, 0xA0, 0xA1})
LLMHF_INJECTED: Final[int] = 0x00000001
LLKHF_INJECTED: Final[int] = 0x00000010

INPUT_KEYBOARD: Final[int] = 1
KEYEVENTF_KEYUP: Final[int] = 0x0002

MODIFIER_VKS: tuple[int, ...] = (
    0xA2,  # VK_LCONTROL
    0xA3,  # VK_RCONTROL
    0xA0,  # VK_LSHIFT
    0xA1,  # VK_RSHIFT
    0xA4,  # VK_LMENU (Left Alt)
    0xA5,  # VK_RMENU (Right Alt)
    0x5B,  # VK_LWIN
    0x5C,  # VK_RWIN
)


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

_user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
_user32.SetWindowsHookExW.restype = wintypes.HANDLE
_user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
_user32.UnhookWindowsHookEx.restype = wintypes.BOOL
_user32.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
_user32.CallNextHookEx.restype = ctypes.c_ssize_t
_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short
_user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
_user32.SendInput.restype = wintypes.UINT
_user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_user32.GetCursorPos.restype = wintypes.BOOL
_user32.PostThreadMessageW.argtypes = [
    wintypes.DWORD,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
_user32.PostThreadMessageW.restype = wintypes.BOOL
_user32.GetMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
]
_user32.GetMessageW.restype = wintypes.BOOL
_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wintypes.DWORD
_kernel32.GetLastError.argtypes = []
_kernel32.GetLastError.restype = wintypes.DWORD


def release_held_modifiers() -> list[int]:
    """Send KEYEVENTF_KEYUP for every modifier key currently held down."""
    released: list[int] = []
    inputs: list[_INPUT] = []
    for vk in MODIFIER_VKS:
        if _user32.GetAsyncKeyState(vk) & 0x8000:
            inp = _INPUT()
            inp.type = INPUT_KEYBOARD
            inp.u.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
            inputs.append(inp)
            released.append(vk)
    if inputs:
        arr = (_INPUT * len(inputs))(*inputs)
        _user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))
    return released


class KillSwitchStateMachine:
    """Deterministic, zero-I/O state machine for double-Esc and physical mouse takeover.

    - Physical double-Esc within `double_esc_window_ms` ALWAYS triggers an abort.
    - Physical mouse movement exceeding `mouse_threshold_px` from the armed anchor triggers an abort
      only while `armed` is True (i.e., active agent execution).
    - Synthetic events marked with `LLMHF_INJECTED` / `LLKHF_INJECTED` are always ignored.
    """

    def __init__(
        self,
        epoch_clock: EpochClock,
        *,
        double_esc_window_ms: float = 500.0,
        mouse_threshold_px: float = 35.0,
        on_abort: Callable[[AbortEvent], None] | None = None,
        on_mode_toggle: Callable[[], None] | None = None,
        on_spotlight_toggle: Callable[[], None] | None = None,
    ) -> None:
        self._clock = epoch_clock
        self._esc_window_ns = int(double_esc_window_ms * 1_000_000)
        self._mouse_threshold_px = float(mouse_threshold_px)
        self._on_abort = on_abort
        self._on_mode_toggle = on_mode_toggle
        self._on_spotlight_toggle = on_spotlight_toggle

        self._armed = False
        self._anchor_pos: tuple[int, int] | None = None
        self._esc_held = False
        self._last_esc_down_ns: int | None = None
        self._ctrl_held = False
        self._shift_held = False
        self._toggle_a_held = False
        self._toggle_space_held = False
        self._mode_toggle_count = 0
        self._spotlight_toggle_count = 0

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def mode_toggle_count(self) -> int:
        return self._mode_toggle_count

    @property
    def spotlight_toggle_count(self) -> int:
        return self._spotlight_toggle_count

    def arm(self, anchor_pos: tuple[int, int] | None = None) -> None:
        self._armed = True
        self._anchor_pos = anchor_pos

    def disarm(self) -> None:
        self._armed = False
        self._anchor_pos = None

    def on_key_event(
        self,
        vk_code: int,
        is_down: bool,
        is_injected: bool,
        now_ns: int | None = None,
    ) -> AbortEvent | None:
        # Synthetic LLKHF_INJECTED keys can NEVER trigger abort or toggle Control Mode.
        if is_injected:
            return None

        if vk_code in CTRL_VKS:
            self._ctrl_held = is_down
            return None
        if vk_code in SHIFT_VKS:
            self._shift_held = is_down
            return None
        if vk_code == VK_A:
            if not is_down:
                self._toggle_a_held = False
                return None
            if not self._toggle_a_held and self._ctrl_held and self._shift_held:
                self._toggle_a_held = True
                self._mode_toggle_count += 1
                if self._on_mode_toggle is not None:
                    self._on_mode_toggle()
            return None

        if vk_code == VK_SPACE:
            if not is_down:
                self._toggle_space_held = False
                return None
            if not self._toggle_space_held and self._ctrl_held and self._shift_held:
                self._toggle_space_held = True
                self._spotlight_toggle_count += 1
                if self._on_spotlight_toggle is not None:
                    self._on_spotlight_toggle()
            return None

        if vk_code != VK_ESCAPE:
            return None

        ts_ns = time.perf_counter_ns() if now_ns is None else now_ns
        if not is_down:
            self._esc_held = False
            return None

        # Ignore OS auto-repeat while Escape is held down continuously.
        if self._esc_held:
            return None
        self._esc_held = True

        if self._last_esc_down_ns is not None and (ts_ns - self._last_esc_down_ns) <= self._esc_window_ns:
            self._last_esc_down_ns = None
            self._armed = False
            self._anchor_pos = None
            event = self._clock.bump(
                AbortReason.DOUBLE_ESC,
                details="physical double-Esc within window",
                triggered_perf_ns=ts_ns,
            )
            if self._on_abort is not None:
                self._on_abort(event)
            return event

        self._last_esc_down_ns = ts_ns
        return None

    def on_mouse_move(
        self,
        x: int,
        y: int,
        is_injected: bool,
        now_ns: int | None = None,
    ) -> AbortEvent | None:
        if not self._armed:
            return None

        if is_injected:
            # Keep anchor synchronized with HyperDive's own SendInput moves so a 1px touchpad
            # jitter after a legitimate agent click does not measure distance from the old position.
            self._anchor_pos = (x, y)
            return None

        if self._anchor_pos is None:
            self._anchor_pos = (x, y)
            return None

        dx = x - self._anchor_pos[0]
        dy = y - self._anchor_pos[1]
        dist = math.hypot(dx, dy)
        if dist > self._mouse_threshold_px:
            ts_ns = time.perf_counter_ns() if now_ns is None else now_ns
            self._armed = False
            self._anchor_pos = None
            event = self._clock.bump(
                AbortReason.PHYSICAL_MOUSE,
                details=f"physical mouse moved {dist:.1f}px (> {self._mouse_threshold_px:.0f}px)",
                triggered_perf_ns=ts_ns,
            )
            if self._on_abort is not None:
                self._on_abort(event)
            return event
        return None


class HardwareKillSwitch:
    """Native Windows WH_MOUSE_LL + WH_KEYBOARD_LL kill-switch with async modifier release."""

    def __init__(
        self,
        epoch_clock: EpochClock,
        *,
        double_esc_window_ms: float = 500.0,
        mouse_threshold_px: float = 35.0,
        on_abort: Callable[[AbortEvent], None] | None = None,
        on_mode_toggle: Callable[[], None] | None = None,
        on_spotlight_toggle: Callable[[], None] | None = None,
    ) -> None:
        self._clock = epoch_clock
        self._user_callback = on_abort
        self._mode_toggle_callback = on_mode_toggle
        self._spotlight_toggle_callback = on_spotlight_toggle
        self._release_event = threading.Event()
        self._abort_pending = threading.Event()
        self._mode_toggle_event = threading.Event()
        self._spotlight_toggle_event = threading.Event()
        self._stop_worker = threading.Event()
        self._ready = threading.Event()
        self._start_error: BaseException | None = None

        self._hook_thread: threading.Thread | None = None
        self._worker_thread: threading.Thread | None = None
        self._hook_tid: int = 0
        self._kb_hook = None
        self._mouse_hook = None
        self._kb_proc_ref: HOOKPROC | None = None
        self._mouse_proc_ref: HOOKPROC | None = None
        self._last_release_count = 0

        self.state = KillSwitchStateMachine(
            epoch_clock,
            double_esc_window_ms=double_esc_window_ms,
            mouse_threshold_px=mouse_threshold_px,
            on_abort=self._handle_abort_from_hook,
            on_mode_toggle=self._handle_mode_toggle_from_hook,
            on_spotlight_toggle=self._handle_spotlight_toggle_from_hook,
        )

    @property
    def hooks_active(self) -> bool:
        return bool(self._kb_hook) and bool(self._mouse_hook)

    def _handle_abort_from_hook(self, event: AbortEvent) -> None:
        # Never call SendInput inside an LL hook callback — wake the release worker instead.
        self._abort_pending.set()
        self._release_event.set()
        if self._user_callback is not None:
            self._user_callback(event)

    def _handle_mode_toggle_from_hook(self) -> None:
        self._mode_toggle_event.set()
        self._release_event.set()

    def _handle_spotlight_toggle_from_hook(self) -> None:
        self._spotlight_toggle_event.set()
        self._release_event.set()

    def arm(self) -> tuple[int, int]:
        """Arm physical mouse takeover from the current physical cursor position."""
        pt = wintypes.POINT()
        if _user32.GetCursorPos(ctypes.byref(pt)):
            pos = (int(pt.x), int(pt.y))
        else:
            pos = (0, 0)
        self.state.arm(anchor_pos=pos)
        return pos

    def disarm(self) -> None:
        self.state.disarm()

    def start(self, timeout: float = 3.0) -> None:
        if self._hook_thread is not None and self._hook_thread.is_alive():
            return
        self._ready.clear()
        self._stop_worker.clear()
        self._start_error = None

        self._worker_thread = threading.Thread(
            target=self._modifier_release_loop, name="hyperdive-keyup-worker", daemon=True
        )
        self._worker_thread.start()

        self._hook_thread = threading.Thread(
            target=self._hook_loop, name="hyperdive-killswitch-hooks", daemon=True
        )
        self._hook_thread.start()

        if not self._ready.wait(timeout=timeout):
            raise TimeoutError("Kill-switch hook thread failed to initialize")
        if self._start_error is not None:
            raise self._start_error

    def stop(self) -> None:
        self._stop_worker.set()
        self._release_event.set()
        if self._hook_tid:
            _user32.PostThreadMessageW(self._hook_tid, WM_QUIT, 0, 0)
        if self._hook_thread is not None and self._hook_thread.is_alive():
            self._hook_thread.join(timeout=2.0)
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=1.0)
        self._hook_thread = None
        self._worker_thread = None
        self._hook_tid = 0

    def _modifier_release_loop(self) -> None:
        while not self._stop_worker.is_set():
            self._release_event.wait(timeout=0.5)
            if self._stop_worker.is_set():
                break
            if self._release_event.is_set():
                self._release_event.clear()
                if self._abort_pending.is_set():
                    self._abort_pending.clear()
                    released = release_held_modifiers()
                    self._last_release_count = len(released)
                if self._mode_toggle_event.is_set():
                    self._mode_toggle_event.clear()
                    if self._mode_toggle_callback is not None:
                        self._mode_toggle_callback()
                if self._spotlight_toggle_event.is_set():
                    self._spotlight_toggle_event.clear()
                    if self._spotlight_toggle_callback is not None:
                        self._spotlight_toggle_callback()

    def _hook_loop(self) -> None:
        self._hook_tid = int(_kernel32.GetCurrentThreadId())

        def _kb_proc(ncode: int, wparam: int, lparam: int) -> int:
            if ncode >= 0 and lparam:
                kb = ctypes.cast(lparam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                is_down = wparam in (WM_KEYDOWN, WM_SYSKEYDOWN)
                is_up = wparam in (WM_KEYUP, WM_SYSKEYUP)
                if is_down or is_up:
                    is_injected = bool(kb.flags & LLKHF_INJECTED)
                    self.state.on_key_event(int(kb.vkCode), is_down, is_injected)
            return _user32.CallNextHookEx(None, ncode, wparam, lparam)

        def _mouse_proc(ncode: int, wparam: int, lparam: int) -> int:
            if ncode >= 0 and wparam == WM_MOUSEMOVE and lparam:
                ms = ctypes.cast(lparam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                is_injected = bool(ms.flags & LLMHF_INJECTED)
                self.state.on_mouse_move(int(ms.pt.x), int(ms.pt.y), is_injected)
            return _user32.CallNextHookEx(None, ncode, wparam, lparam)

        self._kb_proc_ref = HOOKPROC(_kb_proc)
        self._mouse_proc_ref = HOOKPROC(_mouse_proc)

        try:
            self._kb_hook = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kb_proc_ref, None, 0)
            if not self._kb_hook:
                raise RuntimeError(f"SetWindowsHookExW(WH_KEYBOARD_LL) failed: {ctypes.get_last_error()}")
            self._mouse_hook = _user32.SetWindowsHookExW(
                WH_MOUSE_LL, self._mouse_proc_ref, None, 0
            )
            if not self._mouse_hook:
                _user32.UnhookWindowsHookEx(self._kb_hook)
                self._kb_hook = None
                raise RuntimeError(f"SetWindowsHookExW(WH_MOUSE_LL) failed: {ctypes.get_last_error()}")
        except BaseException as exc:
            self._start_error = exc
            self._ready.set()
            return

        self._ready.set()

        msg = wintypes.MSG()
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass

        if self._mouse_hook:
            _user32.UnhookWindowsHookEx(self._mouse_hook)
            self._mouse_hook = None
        if self._kb_hook:
            _user32.UnhookWindowsHookEx(self._kb_hook)
            self._kb_hook = None
