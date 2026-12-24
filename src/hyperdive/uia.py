"""Tier 0 Windows UI Automation (SetWinEventHook + cached IUIAutomation FindAllBuildCache) + ScreenDelta differ."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import threading
import time
from typing import Final, Sequence

from hyperdive.dpi import (
    enable_per_monitor_dpi_v2,
    get_foreground_window_info,
    get_primary_screen_size,
    get_window_info,
)
from hyperdive.protocol import ActiveWindow, Rect, ScreenDelta, UiNode

CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50007: "ListItem",
    50010: "MenuBar",
    50011: "MenuItem",
    50013: "RadioButton",
    50015: "Slider",
    50019: "TabItem",
    50021: "ToolBar",
    50024: "TreeItem",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
}

SENSITIVE_FIELD_KEYWORDS: tuple[str, ...] = (
    "password",
    "passcode",
    "secret",
    "api key",
    "apikey",
    "access token",
    "private key",
    "cvv",
    "security code",
    "ssn",
    "credit card",
)

WINEVENT_OUTOFCONTEXT: Final[int] = 0x0000
EVENT_SYSTEM_FOREGROUND: Final[int] = 0x0003
EVENT_SYSTEM_MINIMIZEEND: Final[int] = 0x0017
EVENT_OBJECT_CREATE: Final[int] = 0x8000
EVENT_OBJECT_VALUECHANGE: Final[int] = 0x800E
WM_QUIT: Final[int] = 0x0012
GA_ROOT: Final[int] = 2

_WINEVENTPROC = ctypes.WINFUNCTYPE(
    None,
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.HWND,
    wintypes.LONG,
    wintypes.LONG,
    wintypes.DWORD,
    wintypes.DWORD,
)


class _WinEventInvalidator:
    """Zero-polling Win32 SetWinEventHook listener that flags UIA mutations in <0.1ms."""

    def __init__(self) -> None:
        self._u32 = ctypes.WinDLL("user32", use_last_error=True)
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._u32.SetWinEventHook.argtypes = [
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HMODULE,
            _WINEVENTPROC,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        self._u32.SetWinEventHook.restype = wintypes.HANDLE
        self._u32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
        self._u32.UnhookWinEvent.restype = wintypes.BOOL
        self._u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        self._u32.GetAncestor.restype = wintypes.HWND
        self._u32.PostThreadMessageW.argtypes = [
            wintypes.DWORD,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        self._u32.PostThreadMessageW.restype = wintypes.BOOL
        self._u32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        self._u32.GetMessageW.restype = wintypes.BOOL
        self._k32.GetCurrentThreadId.argtypes = []
        self._k32.GetCurrentThreadId.restype = wintypes.DWORD

        self._lock = threading.Lock()
        self._global_seq = 1
        self._hwnd_seq: dict[int, int] = {}
        self._tid = 0
        self._ready = threading.Event()
        self._proc_ref: _WINEVENTPROC | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._ready.clear()
        self._thread = threading.Thread(target=self._loop, name="hyperdive-winevent", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def stop(self) -> None:
        if self._tid:
            self._u32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        self._tid = 0

    def version_for(self, hwnd: int) -> int:
        with self._lock:
            return self._hwnd_seq.get(hwnd, 0) + self._global_seq

    def _loop(self) -> None:
        self._tid = int(self._k32.GetCurrentThreadId())

        def _cb(
            _hook: int,
            event: int,
            hwnd: int,
            _id_obj: int,
            _id_child: int,
            _evt_thread: int,
            _evt_time: int,
        ) -> None:
            if event == EVENT_SYSTEM_FOREGROUND:
                with self._lock:
                    self._global_seq += 1
                return
            if hwnd:
                root = int(self._u32.GetAncestor(hwnd, GA_ROOT) or hwnd)
                with self._lock:
                    self._hwnd_seq[root] = self._hwnd_seq.get(root, 0) + 1

        self._proc_ref = _WINEVENTPROC(_cb)
        h1 = self._u32.SetWinEventHook(
            EVENT_SYSTEM_FOREGROUND,
            EVENT_SYSTEM_MINIMIZEEND,
            None,
            self._proc_ref,
            0,
            0,
            WINEVENT_OUTOFCONTEXT,
        )
        h2 = self._u32.SetWinEventHook(
            EVENT_OBJECT_CREATE,
            EVENT_OBJECT_VALUECHANGE,
            None,
            self._proc_ref,
            0,
            0,
            WINEVENT_OUTOFCONTEXT,
        )
        self._ready.set()

        msg = wintypes.MSG()
        while self._u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass

        if h2:
            self._u32.UnhookWinEvent(h2)
        if h1:
            self._u32.UnhookWinEvent(h1)


@dataclass(frozen=True, slots=True)
class RawUiElement:
    """Normalized element snapshot before ID assignment and delta diffing."""

    stable_key: str
    role: str
    name: str
    rect: Rect
    sensitive: bool = False
    focused: bool = False


def is_sensitive_field(name: str, automation_id: str, is_password: bool) -> bool:
    if is_password:
        return True
    haystack = f"{name} {automation_id}".lower()
    return any(kw in haystack for kw in SENSITIVE_FIELD_KEYWORDS)


class UiaDeltaDiffer:
    """Converts successive RawUiElement snapshots into compact ScreenDelta messages."""

    def __init__(self) -> None:
        self._last_hwnd: int | None = None
        self._next_id: int = 1
        self._key_to_id: dict[str, int] = {}
        self._last_nodes: dict[int, UiNode] = {}
        self._last_focused_id: int | None = None

    def reset(self) -> None:
        self._last_hwnd = None
        self._key_to_id.clear()
        self._last_nodes.clear()
        self._last_focused_id = None

    @property
    def last_focused_id(self) -> int | None:
        return self._last_focused_id

    @property
    def last_node_count(self) -> int:
        return len(self._last_nodes)

    def diff(
        self,
        *,
        epoch: int,
        screen: tuple[int, int],
        active_window: ActiveWindow,
        elements: Sequence[RawUiElement],
        ts_ms: int | None = None,
        force_full: bool = False,
        visual_patch_attached: bool = False,
    ) -> ScreenDelta:
        now_ms = int(time.time() * 1000) if ts_ms is None else ts_ms
        window_switched = force_full or self._last_hwnd != active_window.hwnd

        if window_switched:
            self._key_to_id.clear()
            self._last_nodes.clear()
            self._last_hwnd = active_window.hwnd

        current_nodes: dict[int, UiNode] = {}
        added: list[UiNode] = []
        focused_id: int | None = None
        seen_keys: set[str] = set()

        for raw in elements:
            key = raw.stable_key
            if key in seen_keys:
                key = f"{key}@{raw.rect.x},{raw.rect.y}"
            seen_keys.add(key)

            node_id = self._key_to_id.get(key)
            if node_id is None:
                node_id = self._next_id
                self._next_id += 1
                self._key_to_id[key] = node_id

            node = UiNode(
                id=node_id,
                role=raw.role,
                name=raw.name,
                rect=raw.rect,
                src="uia",
                sensitive=raw.sensitive,
                focused=raw.focused,
                stable_key=key,
            )
            current_nodes[node_id] = node
            if raw.focused:
                focused_id = node_id

            prev = self._last_nodes.get(node_id)
            if (
                window_switched
                or prev is None
                or prev.role != node.role
                or prev.name != node.name
                or prev.rect != node.rect
                or prev.sensitive != node.sensitive
            ):
                added.append(node)

        removed = (
            []
            if window_switched
            else sorted(node_id for node_id in self._last_nodes if node_id not in current_nodes)
        )

        # Prune vanished keys so IDs do not leak unboundedly on dynamic web apps.
        active_ids = set(current_nodes.keys())
        self._key_to_id = {k: v for k, v in self._key_to_id.items() if v in active_ids}
        self._last_nodes = current_nodes
        self._last_focused_id = focused_id

        return ScreenDelta(
            epoch=epoch,
            ts_ms=now_ms,
            screen=screen,
            active_window=active_window,
            mode="full" if window_switched else "diff",
            added=added,
            removed=removed,
            focused_id=focused_id,
            visual_patch_attached=visual_patch_attached,
        )


class UiaInspector:
    """Event-driven cached Windows UI Automation inspector (`SetWinEventHook` + `FindAllBuildCache`)."""

    def __init__(
        self,
        max_nodes: int = 120,
        timeout_ms: int = 25,
        enable_event_hooks: bool = True,
        cache_ttl_ms: float = 400.0,
    ) -> None:
        enable_per_monitor_dpi_v2()
        self._max_nodes = max_nodes
        self._timeout_ms = timeout_ms
        self._cache_ttl_s = cache_ttl_ms / 1000.0
        self._differ = UiaDeltaDiffer()
        self._uia = None
        self._uia_mod = None
        self._cache_request = None
        self._condition = None
        self._events: _WinEventInvalidator | None = _WinEventInvalidator() if enable_event_hooks else None
        self._cached_hwnd: int = 0
        self._cached_version: int = -1
        self._cached_at: float = 0.0
        self._cached_elements: list[RawUiElement] = []

        self._init_com()
        if self._events is not None:
            self._events.start()

    def _init_com(self) -> None:
        import comtypes
        import comtypes.client

        try:
            comtypes.CoInitialize()
        except OSError:
            pass

        uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient

        uia = None
        for cls_name, iface_name in (
            ("CUIAutomation8", "IUIAutomation2"),
            ("CUIAutomation", "IUIAutomation"),
        ):
            cls = getattr(UIAutomationClient, cls_name, None)
            iface = getattr(UIAutomationClient, iface_name, None)
            if cls is not None and iface is not None:
                try:
                    uia = comtypes.CoCreateInstance(
                        cls._reg_clsid_,
                        interface=iface,
                        clsctx=comtypes.CLSCTX_INPROC_SERVER,
                    )
                    break
                except Exception:
                    continue

        if uia is None:
            raise RuntimeError("Failed to create IUIAutomation COM client")

        for prop in ("ConnectionTimeout", "TransactionTimeout"):
            try:
                setattr(uia, prop, self._timeout_ms)
            except Exception:
                pass

        cache_req = uia.CreateCacheRequest()
        try:
            cache_req.AutomationElementMode = uia_mod.AutomationElementMode_None
        except Exception:
            pass

        for prop_id in (
            uia_mod.UIA_ControlTypePropertyId,
            uia_mod.UIA_NamePropertyId,
            uia_mod.UIA_BoundingRectanglePropertyId,
            uia_mod.UIA_IsPasswordPropertyId,
            uia_mod.UIA_HasKeyboardFocusPropertyId,
            uia_mod.UIA_IsOffscreenPropertyId,
            uia_mod.UIA_AutomationIdPropertyId,
            uia_mod.UIA_RuntimeIdPropertyId,
            uia_mod.UIA_IsEnabledPropertyId,
        ):
            cache_req.AddProperty(prop_id)

        self._uia = uia
        self._uia_mod = uia_mod
        self._cache_request = cache_req
        self._condition = uia.CreateTrueCondition()

    def _query_com_snapshot(self, active_window: ActiveWindow) -> list[RawUiElement]:
        if not active_window.hwnd or self._uia is None:
            return []

        screen_w, screen_h = get_primary_screen_size()
        elements: list[RawUiElement] = []

        try:
            root = self._uia.ElementFromHandle(active_window.hwnd)
            if not root:
                return []
            arr = root.FindAllBuildCache(
                self._uia_mod.TreeScope_Subtree,
                self._condition,
                self._cache_request,
            )
            if not arr:
                return []

            total = int(arr.Length)
            for idx in range(total):
                if len(elements) >= self._max_nodes:
                    break
                el = arr.GetElement(idx)
                try:
                    ct_id = int(el.CachedControlType)
                    role = CONTROL_TYPE_NAMES.get(ct_id)
                    if role is None:
                        continue
                    if bool(el.CachedIsOffscreen) or not bool(el.CachedIsEnabled):
                        continue

                    raw_rect = el.CachedBoundingRectangle
                    rect = Rect.from_ltrb(
                        int(raw_rect.left),
                        int(raw_rect.top),
                        int(raw_rect.right),
                        int(raw_rect.bottom),
                    ).clip(screen_w, screen_h)
                    if rect.w < 4 or rect.h < 4:
                        continue

                    name = (el.CachedName or "").strip()
                    auto_id = (el.CachedAutomationId or "").strip()
                    is_pw = bool(el.CachedIsPassword)
                    focused = bool(el.CachedHasKeyboardFocus)

                    try:
                        rt_id = el.GetCachedPropertyValue(self._uia_mod.UIA_RuntimeIdPropertyId)
                        if isinstance(rt_id, (tuple, list)):
                            rt_str = ".".join(str(x) for x in rt_id)
                        else:
                            rt_str = str(rt_id or "")
                    except Exception:
                        rt_str = ""

                    stable_key = rt_str or f"{role}:{auto_id}:{name}:{rect.x},{rect.y}"
                    elements.append(
                        RawUiElement(
                            stable_key=stable_key,
                            role=role,
                            name=name[:120],
                            rect=rect,
                            sensitive=is_sensitive_field(name, auto_id, is_pw),
                            focused=focused,
                        )
                    )
                except Exception:
                    continue
        except Exception:
            pass

        return elements

    def snapshot_window(
        self,
        active_window: ActiveWindow,
        *,
        force_refresh: bool = False,
    ) -> tuple[list[RawUiElement], float]:
        """Return interactive UIA elements using event-driven invalidation (<=1ms when unchanged)."""
        t0 = time.perf_counter()
        if not active_window.hwnd:
            return [], (time.perf_counter() - t0) * 1000.0

        now = time.perf_counter()
        cur_ver = self._events.version_for(active_window.hwnd) if self._events is not None else -1
        cache_valid = (
            not force_refresh
            and self._events is not None
            and active_window.hwnd == self._cached_hwnd
            and cur_ver == self._cached_version
            and (now - self._cached_at) < self._cache_ttl_s
        )
        if cache_valid:
            return self._cached_elements, (time.perf_counter() - t0) * 1000.0

        elements = self._query_com_snapshot(active_window)
        self._cached_hwnd = active_window.hwnd
        self._cached_version = (
            self._events.version_for(active_window.hwnd) if self._events is not None else -1
        )
        self._cached_at = time.perf_counter()
        self._cached_elements = elements
        elapsed_ms = (self._cached_at - t0) * 1000.0
        return elements, elapsed_ms

    def capture_delta(
        self,
        epoch: int,
        active_window: ActiveWindow | None = None,
        force_full: bool = False,
        force_refresh: bool = False,
    ) -> tuple[ScreenDelta, int, float]:
        """Snapshot the active window and return `(ScreenDelta, total_node_count, elapsed_ms)`."""
        t0 = time.perf_counter()
        win = active_window or get_foreground_window_info()
        screen = get_primary_screen_size()

        now = time.perf_counter()
        cur_ver = self._events.version_for(win.hwnd) if (self._events is not None and win.hwnd) else -1
        if (
            not force_full
            and not force_refresh
            and self._events is not None
            and win.hwnd
            and win.hwnd == self._cached_hwnd
            and cur_ver == self._cached_version
            and (now - self._cached_at) < self._cache_ttl_s
        ):
            delta = ScreenDelta(
                epoch=epoch,
                ts_ms=int(time.time() * 1000),
                screen=screen,
                active_window=win,
                mode="diff",
                added=[],
                removed=[],
                focused_id=self._differ.last_focused_id,
                visual_patch_attached=False,
            )
            return delta, self._differ.last_node_count, (time.perf_counter() - t0) * 1000.0

        raw_elements, _ = self.snapshot_window(win, force_refresh=force_full or force_refresh)
        delta = self._differ.diff(
            epoch=epoch,
            screen=screen,
            active_window=win,
            elements=raw_elements,
            force_full=force_full,
        )
        return delta, len(raw_elements), (time.perf_counter() - t0) * 1000.0

    def list_browser_tabs(self, hwnd: int, *, exe: str = "") -> list[dict[str, object]]:
        """Extract all visible top-strip browser TabItem elements from a Chrome/Edge/Brave/Firefox HWND (~20ms, zero CDP)."""
        if not hwnd or self._uia is None or self._uia_mod is None or self._cache_request is None:
            return []
        screen_w, screen_h = get_primary_screen_size()
        win_info = get_window_info(int(hwnd))
        win_top = int(win_info.rect.y) if (win_info is not None and not win_info.rect.is_empty) else 0
        tabs: list[dict[str, object]] = []
        try:
            root = self._uia.ElementFromHandle(int(hwnd))
            if not root:
                return []
            tab_cond = getattr(self, "_tab_condition", None)
            if tab_cond is None:
                tab_cond = self._uia.CreatePropertyCondition(
                    self._uia_mod.UIA_ControlTypePropertyId,
                    50019,  # UIA_TabItemControlTypeId
                )
                self._tab_condition = tab_cond
            arr = root.FindAllBuildCache(
                self._uia_mod.TreeScope_Subtree,
                tab_cond,
                self._cache_request,
            )
            if not arr:
                return []
            total = int(arr.Length)
            for idx in range(min(total, 60)):
                el = arr.GetElement(idx)
                try:
                    if bool(el.CachedIsOffscreen):
                        continue
                    name = (el.CachedName or "").strip()
                    if not name:
                        continue
                    raw_rect = el.CachedBoundingRectangle
                    rect = Rect.from_ltrb(
                        int(raw_rect.left),
                        int(raw_rect.top),
                        int(raw_rect.right),
                        int(raw_rect.bottom),
                    ).clip(screen_w, screen_h)
                    if rect.w < 12 or rect.h < 10:
                        continue
                    # Real browser tab strip sits within the top ~72px of the browser window itself
                    # (works for both maximized AND floating windows, and excludes in-page web role="tab" bars!).
                    rel_y = rect.y - win_top
                    if rel_y < -8 or rel_y > 72:
                        continue
                    tabs.append(
                        {
                            "hwnd": int(hwnd),
                            "exe": exe,
                            "title": name[:120],
                            "rect": rect.to_list(),
                            "cx": rect.x + rect.w // 2,
                            "cy": rect.y + rect.h // 2,
                        }
                    )
                except Exception:
                    continue
        except Exception:
            pass
        if tabs:
            # Keep only the top tab-strip band (filters out any secondary tab rows inside web pages).
            min_y = min(int(t["rect"][1]) for t in tabs)
            tabs = [t for t in tabs if int(t["rect"][1]) <= min_y + 18]
            tabs.sort(key=lambda t: int(t["rect"][0]))  # Left-to-right visual tab order
        return tabs

    def close(self) -> None:
        if self._events is not None:
            self._events.stop()
