"""'Show Me Once, Replay in 15ms' Macro Recorder for HyperDive Procedural Memory.

Captures real physical user clicks, coalesced typing, and hotkeys via isolated
Win32 WH_MOUSE_LL / WH_KEYBOARD_LL hooks (strictly ignoring injected events),
anchors every click to its live UIA control or window-relative [0..1] geometry,
refuses sensitive/password windows and secret strings, and saves directly into
`ProceduralMemory` for millisecond zero-LLM replay.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import queue
import threading
import time
from typing import Callable, Final

from hyperdive.dpi import get_foreground_window_info
from hyperdive.memory import (
    LearnedSkill,
    ProceduralMemory,
    RecordedStep,
    contains_secret_pattern,
    is_sensitive_window,
)
from hyperdive.protocol import ActiveWindow, UiNode

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WH_KEYBOARD_LL: Final[int] = 13
WH_MOUSE_LL: Final[int] = 14
WM_KEYDOWN: Final[int] = 0x0100
WM_KEYUP: Final[int] = 0x0101
WM_SYSKEYDOWN: Final[int] = 0x0104
WM_SYSKEYUP: Final[int] = 0x0105
WM_LBUTTONDOWN: Final[int] = 0x0201
WM_RBUTTONDOWN: Final[int] = 0x0204
WM_QUIT: Final[int] = 0x0012

LLMHF_INJECTED: Final[int] = 0x00000001
LLKHF_INJECTED: Final[int] = 0x00000010

CTRL_VKS: frozenset[int] = frozenset({0x11, 0xA2, 0xA3})
SHIFT_VKS: frozenset[int] = frozenset({0x10, 0xA0, 0xA1})
ALT_VKS: frozenset[int] = frozenset({0x12, 0xA4, 0xA5})
WIN_VKS: frozenset[int] = frozenset({0x5B, 0x5C})
MODIFIER_VKS: frozenset[int] = CTRL_VKS | SHIFT_VKS | ALT_VKS | WIN_VKS

SPECIAL_VK_NAMES: dict[int, str] = {
    0x08: "backspace",
    0x09: "tab",
    0x0D: "enter",
    0x1B: "esc",
    0x20: "space",
    0x21: "pageup",
    0x22: "pagedown",
    0x23: "end",
    0x24: "home",
    0x25: "left",
    0x26: "up",
    0x27: "right",
    0x28: "down",
    0x2E: "delete",
    **{0x70 + i: f"f{i + 1}" for i in range(12)},
}

_SHIFT_SYMBOL_MAP: dict[str, str] = {
    "1": "!",
    "2": "@",
    "3": "#",
    "4": "$",
    "5": "%",
    "6": "^",
    "7": "&",
    "8": "*",
    "9": "(",
    "0": ")",
    "-": "_",
    "=": "+",
    "[": "{",
    "]": "}",
    "\\": "|",
    ";": ":",
    "'": '"',
    ",": "<",
    ".": ">",
    "/": "?",
    "`": "~",
}

_OEM_VK_CHARS: dict[int, str] = {
    0xBA: ";",
    0xBB: "=",
    0xBC: ",",
    0xBD: "-",
    0xBE: ".",
    0xBF: "/",
    0xC0: "`",
    0xDB: "[",
    0xDC: "\\",
    0xDD: "]",
    0xDE: "'",
}

IGNORED_WINDOW_TITLES: tuple[str, ...] = (
    "hyperdive companion",
    "hyperdive spotlight",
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


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

_user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
_user32.SetWindowsHookExW.restype = wintypes.HANDLE
_user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
_user32.UnhookWindowsHookEx.restype = wintypes.BOOL
_user32.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
_user32.CallNextHookEx.restype = ctypes.c_ssize_t
_user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.PostThreadMessageW.restype = wintypes.BOOL
_user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
_user32.GetMessageW.restype = wintypes.BOOL
_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wintypes.DWORD


def _vk_to_printable_char(vk_code: int, shift: bool) -> str | None:
    if 0x41 <= vk_code <= 0x5A:
        ch = chr(vk_code).lower()
        return ch.upper() if shift else ch
    if 0x30 <= vk_code <= 0x39:
        ch = chr(vk_code)
        return _SHIFT_SYMBOL_MAP.get(ch, ch) if shift else ch
    if vk_code == 0x20:
        return " "
    if vk_code in _OEM_VK_CHARS:
        ch = _OEM_VK_CHARS[vk_code]
        return _SHIFT_SYMBOL_MAP.get(ch, ch) if shift else ch
    return None


def _vk_to_key_name(vk_code: int) -> str | None:
    if vk_code in SPECIAL_VK_NAMES:
        return SPECIAL_VK_NAMES[vk_code]
    if 0x41 <= vk_code <= 0x5A or 0x30 <= vk_code <= 0x39:
        return chr(vk_code).lower()
    return None


def _is_ignored_hyperdive_window(win: ActiveWindow | None) -> bool:
    if win is None:
        return False
    title_l = win.title.lower()
    return any(tag in title_l for tag in IGNORED_WINDOW_TITLES)


class MacroRecorderStateMachine:
    """Deterministic macro event coalescer (clicks, double-clicks, typing, hotkeys, privacy filter)."""

    def __init__(self, *, double_click_ms: float = 350.0, double_click_px: float = 6.0) -> None:
        self._dbl_ms = double_click_ms
        self._dbl_px = double_click_px
        self._steps: list[RecordedStep] = []
        self._typed_chars: list[str] = []
        self._ctrl = False
        self._shift = False
        self._alt = False
        self._win = False
        self._last_click_ts: float | None = None
        self._last_click_xy: tuple[int, int] | None = None
        self._last_click_exe: str = ""
        self.start_exe: str = ""
        self.start_title: str = ""
        self.skipped_sensitive: int = 0

    @property
    def step_count(self) -> int:
        return len(self._steps) + (1 if self._typed_chars else 0)

    def _record_start_window(self, win: ActiveWindow) -> None:
        if not self.start_exe and win.exe:
            self.start_exe = win.exe.lower()
            self.start_title = win.title

    def _flush_typed(self) -> None:
        if not self._typed_chars:
            return
        text = "".join(self._typed_chars)
        self._typed_chars.clear()
        if not text:
            return
        if contains_secret_pattern(text):
            self.skipped_sensitive += 1
            return
        self._steps.append(RecordedStep(op="type", text=text))

    def on_click(
        self,
        *,
        x: int,
        y: int,
        button: str,
        active_window: ActiveWindow,
        node: UiNode | None = None,
        now_s: float | None = None,
    ) -> bool:
        if _is_ignored_hyperdive_window(active_window):
            return False
        if is_sensitive_window(active_window) or (node is not None and node.sensitive):
            self.skipped_sensitive += 1
            self._typed_chars.clear()
            return False

        self._flush_typed()
        self._record_start_window(active_window)
        ts = time.perf_counter() if now_s is None else now_s
        exe_l = active_window.exe.lower()

        # Coalesce rapid left clicks at the same spot into one double_click.
        if (
            button == "left"
            and self._steps
            and self._steps[-1].op == "click"
            and self._last_click_ts is not None
            and self._last_click_xy is not None
            and self._last_click_exe == exe_l
            and (ts - self._last_click_ts) * 1000.0 <= self._dbl_ms
            and math.hypot(x - self._last_click_xy[0], y - self._last_click_xy[1]) <= self._dbl_px
        ):
            prev = self._steps[-1]
            self._steps[-1] = RecordedStep(
                op="double_click",
                target_role=prev.target_role,
                target_name=prev.target_name,
                target_stable_key=prev.target_stable_key,
                target_src=prev.target_src,
                rel_x=prev.rel_x,
                rel_y=prev.rel_y,
                button="left",
                label=prev.label,
            )
            self._last_click_ts = None
            return True

        wr = active_window.rect
        rel_x: float | None = None
        rel_y: float | None = None
        if not wr.is_empty:
            rel_x = max(0.0, min(1.0, (x - wr.x) / float(wr.w)))
            rel_y = max(0.0, min(1.0, (y - wr.y) / float(wr.h)))

        op = "right_click" if button == "right" else "click"
        if node is not None and (node.name or node.stable_key):
            if not wr.is_empty:
                cx = node.rect.x + node.rect.w / 2.0
                cy = node.rect.y + node.rect.h / 2.0
                rel_x = max(0.0, min(1.0, (cx - wr.x) / float(wr.w)))
                rel_y = max(0.0, min(1.0, (cy - wr.y) / float(wr.h)))
            step = RecordedStep(
                op=op,
                target_role=node.role,
                target_name=node.name,
                target_stable_key=node.stable_key,
                target_src=node.src,
                rel_x=rel_x,
                rel_y=rel_y,
                button=button,
                label=node.name[:28],
            )
        else:
            if rel_x is None or rel_y is None:
                return False
            step = RecordedStep(
                op=op,
                target_src="visual",
                rel_x=rel_x,
                rel_y=rel_y,
                button=button,
            )

        self._steps.append(step)
        self._last_click_ts = ts
        self._last_click_xy = (x, y)
        self._last_click_exe = exe_l
        return True

    def on_key(
        self,
        *,
        vk_code: int,
        is_down: bool,
        active_window: ActiveWindow,
        focused_sensitive: bool = False,
    ) -> bool:
        if vk_code in CTRL_VKS:
            self._ctrl = is_down
            return False
        if vk_code in SHIFT_VKS:
            self._shift = is_down
            return False
        if vk_code in ALT_VKS:
            self._alt = is_down
            return False
        if vk_code in WIN_VKS:
            self._win = is_down
            return False

        if not is_down:
            return False
        if _is_ignored_hyperdive_window(active_window):
            return False
        if is_sensitive_window(active_window) or focused_sensitive:
            self.skipped_sensitive += 1
            self._typed_chars.clear()
            return False

        self._record_start_window(active_window)

        # Ignore HyperDive's own global toggle shortcuts (Ctrl+Shift+A / Ctrl+Shift+Space).
        if self._ctrl and self._shift and vk_code in (0x41, 0x20):
            return False

        # Modifier chord (Ctrl/Alt/Win + key) -> record explicit hotkey step.
        if self._ctrl or self._alt or self._win:
            key_name = _vk_to_key_name(vk_code)
            if not key_name:
                return False
            self._flush_typed()
            combo: list[str] = []
            if self._ctrl:
                combo.append("ctrl")
            if self._shift:
                combo.append("shift")
            if self._alt:
                combo.append("alt")
            if self._win:
                combo.append("win")
            combo.append(key_name)
            self._steps.append(RecordedStep(op="hotkey", keys=tuple(combo)))
            return True

        # Backspace edits buffered text cleanly if typing, else emits backspace hotkey.
        if vk_code == 0x08:
            if self._typed_chars:
                self._typed_chars.pop()
                return True
            self._steps.append(RecordedStep(op="hotkey", keys=("backspace",)))
            return True

        ch = _vk_to_printable_char(vk_code, self._shift)
        if ch is not None:
            self._typed_chars.append(ch)
            return True

        special = SPECIAL_VK_NAMES.get(vk_code)
        if special:
            self._flush_typed()
            self._steps.append(RecordedStep(op="hotkey", keys=(special,)))
            return True

        return False

    def finalize(self) -> tuple[str, str, list[RecordedStep]]:
        self._flush_typed()
        return self.start_exe, self.start_title, list(self._steps)


class MacroRecorder:
    """Live Win32 low-level hook recorder that turns a human demo into a 15ms LearnedSkill."""

    def __init__(
        self,
        *,
        node_lookup: Callable[[int, int, ActiveWindow], UiNode | None] | None = None,
        get_active_window: Callable[[], ActiveWindow] = get_foreground_window_info,
    ) -> None:
        self._node_lookup = node_lookup
        self._get_active_window = get_active_window
        self._state = MacroRecorderStateMachine()
        self._lock = threading.Lock()
        self._queue: queue.SimpleQueue[tuple] = queue.SimpleQueue()
        self._stop_ev = threading.Event()
        self._ready = threading.Event()
        self._hook_thread: threading.Thread | None = None
        self._worker_thread: threading.Thread | None = None
        self._hook_tid = 0
        self._kb_hook = None
        self._mouse_hook = None
        self._kb_ref: HOOKPROC | None = None
        self._mouse_ref: HOOKPROC | None = None
        self._recording = False

    @property
    def recording(self) -> bool:
        with self._lock:
            return self._recording

    @property
    def step_count(self) -> int:
        with self._lock:
            return self._state.step_count

    def start(self, timeout: float = 3.0) -> None:
        with self._lock:
            if self._recording:
                return
            self._state = MacroRecorderStateMachine()
            self._stop_ev.clear()
            self._ready.clear()
            self._recording = True

        self._worker_thread = threading.Thread(target=self._worker_loop, name="hyperdive-rec-worker", daemon=True)
        self._worker_thread.start()
        self._hook_thread = threading.Thread(target=self._hook_loop, name="hyperdive-rec-hooks", daemon=True)
        self._hook_thread.start()
        self._ready.wait(timeout=timeout)

    def stop(self) -> tuple[str, str, list[RecordedStep]]:
        with self._lock:
            if not self._recording:
                return self._state.finalize()
            self._recording = False

        self._stop_ev.set()
        if self._hook_tid:
            _user32.PostThreadMessageW(self._hook_tid, WM_QUIT, 0, 0)
        self._queue.put(("stop",))
        if self._hook_thread is not None and self._hook_thread.is_alive():
            self._hook_thread.join(timeout=2.0)
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=2.0)
        self._hook_thread = None
        self._worker_thread = None
        self._hook_tid = 0
        with self._lock:
            return self._state.finalize()

    def stop_and_save(self, memory: ProceduralMemory, *, goal: str) -> LearnedSkill | None:
        exe, title, steps = self.stop()
        if not steps or not goal.strip():
            return None
        return memory.remember_skill(goal=goal.strip(), exe=exe, title_hint=title, steps=steps)

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            kind = item[0]
            if kind == "stop":
                break
            try:
                win = self._get_active_window()
                if kind == "click":
                    _, x, y, btn, ts = item
                    node = self._node_lookup(x, y, win) if self._node_lookup is not None else None
                    with self._lock:
                        self._state.on_click(x=x, y=y, button=btn, active_window=win, node=node, now_s=ts)
                elif kind == "key":
                    _, vk, is_down = item
                    with self._lock:
                        self._state.on_key(vk_code=vk, is_down=is_down, active_window=win)
            except Exception:
                continue

    def _hook_loop(self) -> None:
        self._hook_tid = int(_kernel32.GetCurrentThreadId())

        def _kb_proc(ncode: int, wparam: int, lparam: int) -> int:
            if ncode >= 0 and lparam:
                kb = ctypes.cast(lparam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                if not (kb.flags & LLKHF_INJECTED):
                    is_down = wparam in (WM_KEYDOWN, WM_SYSKEYDOWN)
                    is_up = wparam in (WM_KEYUP, WM_SYSKEYUP)
                    if is_down or is_up:
                        self._queue.put(("key", int(kb.vkCode), is_down))
            return _user32.CallNextHookEx(None, ncode, wparam, lparam)

        def _mouse_proc(ncode: int, wparam: int, lparam: int) -> int:
            if ncode >= 0 and lparam and wparam in (WM_LBUTTONDOWN, WM_RBUTTONDOWN):
                ms = ctypes.cast(lparam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                if not (ms.flags & LLMHF_INJECTED):
                    btn = "right" if wparam == WM_RBUTTONDOWN else "left"
                    self._queue.put(("click", int(ms.pt.x), int(ms.pt.y), btn, time.perf_counter()))
            return _user32.CallNextHookEx(None, ncode, wparam, lparam)

        self._kb_ref = HOOKPROC(_kb_proc)
        self._mouse_ref = HOOKPROC(_mouse_proc)
        try:
            self._kb_hook = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kb_ref, None, 0)
            self._mouse_hook = _user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_ref, None, 0)
        finally:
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
