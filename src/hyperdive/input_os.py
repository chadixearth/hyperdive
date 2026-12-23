"""Native Win32 SendInput mouse/keyboard driver and non-GUI hybrid tools (clipboard, open_app)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from pathlib import Path
import re
import shlex
import time
from typing import Final, Literal, Protocol, Sequence

from hyperdive.dpi import enable_per_monitor_dpi_v2, get_virtual_screen_rect

HYPERDIVE_INPUT_TAG: Final[int] = 0x48595044  # 'HYPD'

INPUT_MOUSE: Final[int] = 0
INPUT_KEYBOARD: Final[int] = 1

MOUSEEVENTF_MOVE: Final[int] = 0x0001
MOUSEEVENTF_LEFTDOWN: Final[int] = 0x0002
MOUSEEVENTF_LEFTUP: Final[int] = 0x0004
MOUSEEVENTF_RIGHTDOWN: Final[int] = 0x0008
MOUSEEVENTF_RIGHTUP: Final[int] = 0x0010
MOUSEEVENTF_MIDDLEDOWN: Final[int] = 0x0020
MOUSEEVENTF_MIDDLEUP: Final[int] = 0x0040
MOUSEEVENTF_WHEEL: Final[int] = 0x0800
MOUSEEVENTF_VIRTUALDESK: Final[int] = 0x4000
MOUSEEVENTF_ABSOLUTE: Final[int] = 0x8000

KEYEVENTF_KEYUP: Final[int] = 0x0002
KEYEVENTF_UNICODE: Final[int] = 0x0004

CF_DIB: Final[int] = 8
CF_UNICODETEXT: Final[int] = 13
GMEM_MOVEABLE: Final[int] = 0x0002
SW_SHOWNORMAL: Final[int] = 1

VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "win": 0x5B,
    "lwin": 0x5B,
    "rwin": 0x5C,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
}


def resolve_vk(key: str) -> int:
    """Resolve a human key name ('ctrl', 'enter', 'a', '5', 'f5') to a Win32 Virtual-Key code."""
    k = key.strip().lower()
    if k in VK_MAP:
        return VK_MAP[k]
    if len(k) == 1:
        ch = k.upper()
        code = ord(ch)
        if ord("A") <= code <= ord("Z") or ord("0") <= code <= ord("9"):
            return code
    raise ValueError(f"Unsupported key name for hotkey: {key!r}")


def normalize_virtual_coords(
    x: int,
    y: int,
    *,
    vx: int,
    vy: int,
    vw: int,
    vh: int,
) -> tuple[int, int]:
    """Convert physical screen coordinates to Win32 0..65535 absolute virtual desktop space."""
    denom_x = max(1, vw - 1)
    denom_y = max(1, vh - 1)
    nx = int(round(((x - vx) * 65535) / denom_x))
    ny = int(round(((y - vy) * 65535) / denom_y))
    return (max(0, min(65535, nx)), max(0, min(65535, ny)))


class InputDriver(Protocol):
    """Abstract OS input interface allowing deterministic testing without moving the real cursor."""

    def click(
        self,
        x: int,
        y: int,
        *,
        button: Literal["left", "right", "middle"] = "left",
        clicks: int = 1,
    ) -> None: ...

    def drag_path(
        self,
        points: Sequence[tuple[int, int]],
        *,
        button: Literal["left", "right", "middle"] = "left",
        step_px: int = 12,
        step_delay_s: float = 0.002,
    ) -> None: ...

    def type_text(self, text: str) -> None: ...

    def hotkey(self, keys: Sequence[str]) -> None: ...

    def scroll(self, delta: int, *, x: int | None = None, y: int | None = None) -> None: ...

    def clipboard_set(self, text: str) -> None: ...

    def clipboard_set_image_dib(self, dib_bytes: bytes) -> None: ...

    def open_app(self, app: str) -> None: ...


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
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


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


class Win32InputDriver:
    """Native Win32 SendInput + Clipboard + ShellExecute driver using isolated WinDLL handles."""

    def __init__(self) -> None:
        enable_per_monitor_dpi_v2()
        self._u32 = ctypes.WinDLL("user32", use_last_error=True)
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._shell32 = ctypes.WinDLL("shell32", use_last_error=True)

        self._u32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
        self._u32.SendInput.restype = wintypes.UINT
        self._u32.OpenClipboard.argtypes = [wintypes.HWND]
        self._u32.OpenClipboard.restype = wintypes.BOOL
        self._u32.CloseClipboard.argtypes = []
        self._u32.CloseClipboard.restype = wintypes.BOOL
        self._u32.EmptyClipboard.argtypes = []
        self._u32.EmptyClipboard.restype = wintypes.BOOL
        self._u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        self._u32.SetClipboardData.restype = wintypes.HANDLE

        self._k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        self._k32.GlobalAlloc.restype = wintypes.HGLOBAL
        self._k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        self._k32.GlobalLock.restype = ctypes.c_void_p
        self._k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        self._k32.GlobalUnlock.restype = wintypes.BOOL

        self._shell32.ShellExecuteW.argtypes = [
            wintypes.HWND,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            ctypes.c_int,
        ]
        self._shell32.ShellExecuteW.restype = wintypes.HINSTANCE

    def _send(self, items: list[_INPUT]) -> None:
        if not items:
            return
        arr = (_INPUT * len(items))(*items)
        sent = int(self._u32.SendInput(len(items), arr, ctypes.sizeof(_INPUT)))
        if sent != len(items):
            raise OSError(f"SendInput sent {sent}/{len(items)} events (err={ctypes.get_last_error()})")

    def _make_mouse(self, dx: int, dy: int, flags: int, data: int = 0) -> _INPUT:
        inp = _INPUT()
        inp.type = INPUT_MOUSE
        inp.u.mi = _MOUSEINPUT(
            dx=dx,
            dy=dy,
            mouseData=data & 0xFFFFFFFF,
            dwFlags=flags,
            time=0,
            dwExtraInfo=HYPERDIVE_INPUT_TAG,
        )
        return inp

    def _make_key(self, vk: int, scan: int, flags: int) -> _INPUT:
        inp = _INPUT()
        inp.type = INPUT_KEYBOARD
        inp.u.ki = _KEYBDINPUT(
            wVk=vk,
            wScan=scan,
            dwFlags=flags,
            time=0,
            dwExtraInfo=HYPERDIVE_INPUT_TAG,
        )
        return inp

    def _abs_coords(self, x: int, y: int) -> tuple[int, int]:
        vr = get_virtual_screen_rect()
        return normalize_virtual_coords(x, y, vx=vr.x, vy=vr.y, vw=vr.w, vh=vr.h)

    def click(
        self,
        x: int,
        y: int,
        *,
        button: Literal["left", "right", "middle"] = "left",
        clicks: int = 1,
    ) -> None:
        nx, ny = self._abs_coords(x, y)
        if button == "right":
            down_f, up_f = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
        elif button == "middle":
            down_f, up_f = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
        else:
            down_f, up_f = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP

        move_f = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
        events = [self._make_mouse(nx, ny, move_f)]
        for _ in range(max(1, clicks)):
            events.append(self._make_mouse(nx, ny, down_f | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK))
            events.append(self._make_mouse(nx, ny, up_f | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK))
        self._send(events)

    def drag_path(
        self,
        points: Sequence[tuple[int, int]],
        *,
        button: Literal["left", "right", "middle"] = "left",
        step_px: int = 12,
        step_delay_s: float = 0.002,
    ) -> None:
        """Hold mouse button down, drag smoothly along points (e.g. Paint drawing), and release cleanly."""
        if len(points) < 2:
            return
        if button == "right":
            down_f, up_f = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
        elif button == "middle":
            down_f, up_f = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
        else:
            down_f, up_f = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP

        move_f = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
        x0, y0 = int(points[0][0]), int(points[0][1])
        nx0, ny0 = self._abs_coords(x0, y0)
        self._send([self._make_mouse(nx0, ny0, move_f)])
        time.sleep(0.004)
        self._send([self._make_mouse(nx0, ny0, down_f | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK)])
        last_nx, last_ny = nx0, ny0
        try:
            prev_x, prev_y = x0, y0
            for raw_x, raw_y in points[1:]:
                tx, ty = int(raw_x), int(raw_y)
                dist = ((tx - prev_x) ** 2 + (ty - prev_y) ** 2) ** 0.5
                steps = max(1, min(60, int(dist / max(4, step_px))))
                for i in range(1, steps + 1):
                    frac = i / float(steps)
                    ix = int(round(prev_x + (tx - prev_x) * frac))
                    iy = int(round(prev_y + (ty - prev_y) * frac))
                    last_nx, last_ny = self._abs_coords(ix, iy)
                    self._send([self._make_mouse(last_nx, last_ny, move_f)])
                    if step_delay_s > 0:
                        time.sleep(step_delay_s)
                prev_x, prev_y = tx, ty
        finally:
            self._send([self._make_mouse(last_nx, last_ny, up_f | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK)])

    def type_text(self, text: str) -> None:
        if not text:
            return
        events: list[_INPUT] = []
        for ch in text:
            if ch == "\n":
                events.append(self._make_key(0x0D, 0, 0))
                events.append(self._make_key(0x0D, 0, KEYEVENTF_KEYUP))
                continue
            utf16 = ch.encode("utf-16-le")
            for idx in range(0, len(utf16), 2):
                unit = int.from_bytes(utf16[idx : idx + 2], "little")
                events.append(self._make_key(0, unit, KEYEVENTF_UNICODE))
                events.append(self._make_key(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
        self._send(events)

    def hotkey(self, keys: Sequence[str]) -> None:
        vks = [resolve_vk(k) for k in keys if k.strip()]
        if not vks:
            return
        pressed: list[int] = []
        try:
            for vk in vks:
                self._send([self._make_key(vk, 0, 0)])
                pressed.append(vk)
        finally:
            if pressed:
                release_events = [self._make_key(vk, 0, KEYEVENTF_KEYUP) for vk in reversed(pressed)]
                self._send(release_events)

    def scroll(self, delta: int, *, x: int | None = None, y: int | None = None) -> None:
        events: list[_INPUT] = []
        if x is not None and y is not None:
            nx, ny = self._abs_coords(x, y)
            events.append(
                self._make_mouse(nx, ny, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK)
            )
        events.append(self._make_mouse(0, 0, MOUSEEVENTF_WHEEL, data=delta * 120))
        self._send(events)

    def clipboard_set(self, text: str) -> None:
        data = (text + "\0").encode("utf-16-le")
        for _ in range(5):
            if self._u32.OpenClipboard(0):
                break
            time.sleep(0.01)
        else:
            raise OSError("Failed to open Win32 clipboard")
        try:
            self._u32.EmptyClipboard()
            hmem = self._k32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not hmem:
                raise OSError("GlobalAlloc failed for clipboard")
            ptr = self._k32.GlobalLock(hmem)
            if not ptr:
                raise OSError("GlobalLock failed for clipboard")
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                self._k32.GlobalUnlock(hmem)
            if not self._u32.SetClipboardData(CF_UNICODETEXT, hmem):
                raise OSError(f"SetClipboardData failed: {ctypes.get_last_error()}")
        finally:
            self._u32.CloseClipboard()

    def clipboard_set_image_dib(self, dib_bytes: bytes) -> None:
        """Place a Windows CF_DIB bitmap onto the clipboard for instant Ctrl+V paste into Paint/apps."""
        if not dib_bytes:
            return
        for _ in range(5):
            if self._u32.OpenClipboard(0):
                break
            time.sleep(0.01)
        else:
            raise OSError("Failed to open Win32 clipboard for image")
        try:
            self._u32.EmptyClipboard()
            hmem = self._k32.GlobalAlloc(GMEM_MOVEABLE, len(dib_bytes))
            if not hmem:
                raise OSError("GlobalAlloc failed for clipboard DIB")
            ptr = self._k32.GlobalLock(hmem)
            if not ptr:
                raise OSError("GlobalLock failed for clipboard DIB")
            try:
                ctypes.memmove(ptr, dib_bytes, len(dib_bytes))
            finally:
                self._k32.GlobalUnlock(hmem)
            if not self._u32.SetClipboardData(CF_DIB, hmem):
                raise OSError(f"SetClipboardData(CF_DIB) failed: {ctypes.get_last_error()}")
        finally:
            self._u32.CloseClipboard()

    def open_app(self, app: str) -> None:
        target, params = split_open_app_target(app)
        res = int(self._shell32.ShellExecuteW(0, "open", target, params, None, SW_SHOWNORMAL))
        if res <= 32:
            raise OSError(f"ShellExecuteW('open', {target!r}, {params!r}) failed with code {res}")


_URI_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_BARE_WEB_URL_RE = re.compile(r"^(?:www\.)?[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+(?:/[^\s]*)?$")
_APP_ALIASES: Final[dict[str, str]] = {
    "camera": "microsoft.windows.camera:",
    "camera.exe": "microsoft.windows.camera:",
    "windowscamera.exe": "microsoft.windows.camera:",
    "windows camera": "microsoft.windows.camera:",
    "settings": "ms-settings:",
    "windows settings": "ms-settings:",
    "photos": "ms-photos:",
    "clock": "ms-clock:",
    "store": "ms-windows-store:",
    "microsoft store": "ms-windows-store:",
    "snipping tool": "ms-screenclip:",
    "paint": "mspaint.exe",
    "ms paint": "mspaint.exe",
    "notepad": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "chrome": "chrome.exe",
    "google chrome": "chrome.exe",
    "edge": "msedge.exe",
    "microsoft edge": "msedge.exe",
    "explorer": "explorer.exe",
    "file explorer": "explorer.exe",
    "vscode": "code",
    "vs code": "code",
}
_LOCAL_EXTS: Final[frozenset[str]] = frozenset(
    {
        ".exe",
        ".bat",
        ".cmd",
        ".lnk",
        ".msc",
        ".txt",
        ".md",
        ".pdf",
        ".png",
        ".jpg",
        ".py",
        ".json",
        ".docx",
        ".xlsx",
    }
)


def split_open_app_target(app: str) -> tuple[str, str | None]:
    """Split an open_app target into (lpFile, lpParameters) for Windows ShellExecuteW.

    Supports UWP aliases ('camera' -> 'microsoft.windows.camera:'), bare executables
    ('notepad.exe'), URIs ('https://youtube.com'), paths with spaces, AND exe+URL combos
    ('chrome.exe youtube.com/results?...').
    """
    clean = app.strip()
    if not clean:
        raise ValueError("open_app requires a non-empty executable or URI")
    low_whole = clean.lower()
    if low_whole in _APP_ALIASES:
        return _APP_ALIASES[low_whole], None
    if _URI_SCHEME_RE.match(clean) or low_whole.startswith(
        ("mailto:", "ms-", "microsoft.windows.")
    ):
        return clean, None
    if Path(clean).exists():
        return clean, None
    if " " in clean:
        try:
            parts = shlex.split(clean, posix=False)
        except ValueError:
            parts = clean.split()
        if len(parts) >= 2:
            raw_exe = parts[0].strip('"')
            exe = _APP_ALIASES.get(raw_exe.lower(), raw_exe)
            norm_args: list[str] = []
            for tok in parts[1:]:
                unq = tok.strip('"')
                low = unq.lower()
                if (
                    _BARE_WEB_URL_RE.match(unq)
                    and not any(low.endswith(ext) for ext in _LOCAL_EXTS)
                    and not _URI_SCHEME_RE.match(unq)
                ):
                    norm_args.append(f"https://{unq}")
                else:
                    norm_args.append(tok)
            return exe, " ".join(norm_args)
    if (
        "/" in clean
        and _BARE_WEB_URL_RE.match(clean)
        and not any(low_whole.endswith(ext) for ext in _LOCAL_EXTS)
    ):
        return f"https://{clean}", None
    return clean, None
