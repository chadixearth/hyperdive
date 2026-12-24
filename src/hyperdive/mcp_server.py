"""ToS-compliant JSON-RPC 2.0 MCP stdio server (`hyperdive mcp`).

Lets official subscribed clients (Antigravity, Claude Code, Codex CLI, Gemini CLI, Cursor)
drive HyperDive's local eyes, click-through HUD, and safety-gated executor over local stdio
without ever touching, scraping, or proxying user subscription credentials.
"""

from __future__ import annotations

from collections import deque
import json
import sys
import threading
import time
from typing import Any, Callable, TextIO

from hyperdive import __version__
from hyperdive.browser_cdp import BrowserCdpClient
from hyperdive.canvas_draw import image_to_cf_dib, render_vector_scene
from hyperdive.capture import encode_visual_crop
from hyperdive.config import resolve_provider
from hyperdive.dpi import (
    enumerate_app_windows,
    find_matching_window,
    focus_window_hwnd,
    get_foreground_window_info,
)
from hyperdive.engine import PerceptionEngine
from hyperdive.executor import SpeculativeExecutor
from hyperdive.input_os import InputDriver, Win32InputDriver, split_open_app_target
from hyperdive.memory import ProceduralMemory, RecordedStep
from hyperdive.policy import ConfirmCallback, SafetyPolicy, native_confirm_dialog
from hyperdive.protocol import (
    ActionBatch,
    ControlMode,
    OverlayBox,
    Rect,
    UiNode,
)
from hyperdive.reflex import ReflexConfig, ReflexEngine, ReflexGuard

SUPPORTED_PROTOCOL_VERSION = "2024-11-05"

COLOR_MAP: dict[str, tuple[int, int, int]] = {
    "cyan": (0, 229, 255),
    "amber": (255, 196, 0),
    "red": (255, 82, 82),
    "green": (74, 222, 128),
}

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_screen_delta",
        "description": (
            "Capture the active Windows foreground window via Tier-0 UIA (with automatic "
            "Tier-1 WinRT OCR fallback for Canvas/low-UIA apps) and return a compact ScreenDelta "
            "JSON with element IDs, screen coordinates, 8-char hashes, and the current epoch."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "force_full": {
                    "type": "boolean",
                    "description": "Return all currently visible elements instead of an incremental diff.",
                    "default": False,
                },
                "include_ocr": {
                    "type": "boolean",
                    "description": "Force WinRT OCR over dirty rectangles even when UIA nodes exist.",
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "highlight",
        "description": (
            "Draw capture-excluded click-through boxes on the desktop HUD overlay around "
            "element IDs from the latest get_screen_delta call. Safe read-only guidance."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Element IDs to highlight on screen.",
                },
                "label": {
                    "type": "string",
                    "description": "Optional short hint shown on the HUD banner.",
                    "default": "",
                },
                "color": {
                    "type": "string",
                    "enum": ["cyan", "amber", "red", "green"],
                    "default": "cyan",
                },
            },
            "required": ["ids"],
            "additionalProperties": False,
        },
    },
    {
        "name": "act_batch",
        "description": (
            "Execute a speculative verified micro-batch of actions guarded by EpochClock, "
            "preconditions, Tutor/Control posture, and the hardcoded native Win32 Confirm Gate."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "epoch": {"type": "integer", "description": "Epoch returned by get_screen_delta."},
                "speech": {"type": "string", "default": ""},
                "preconditions": {
                    "type": "object",
                    "properties": {
                        "exe": {"type": "string"},
                        "title_contains": {"type": "string"},
                        "require_ids": {"type": "array", "items": {"type": "integer"}},
                        "require_hashes": {"type": "object"},
                    },
                },
                "actions": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Ordered list of ActionStep objects (highlight, click, double_click, right_click, drag, type, hotkey, scroll, wait_ui_change, open_app, clipboard_set).",
                },
                "return_delta": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, immediately capture and return the post-action ScreenDelta in the same response to save an MCP round trip.",
                },
            },
            "required": ["epoch", "actions"],
            "additionalProperties": False,
        },
    },
    {
        "name": "wait_for_change",
        "description": "Wait up to timeout_ms for a UIA mutation or epoch bump, then return a fresh ScreenDelta.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "timeout_ms": {"type": "integer", "default": 1000, "minimum": 50, "maximum": 10000},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_status",
        "description": "Return current HyperDive epoch, Tutor/Control mode, capture backend, and active window.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "clear_hud",
        "description": "Clear all highlights and banners from the desktop HUD overlay.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "inspect_screen",
        "description": (
            "Capture the active window (or an explicit [x, y, w, h] screen region) as a JPEG image "
            "with an optional physical-pixel coordinate grid. Use for 2D/3D games, Canvas apps, "
            "or visual UI where UIA/OCR text is insufficient."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "region": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "minItems": 4,
                    "maxItems": 4,
                    "description": "Optional [x, y, w, h] physical pixel crop; defaults to active window.",
                },
                "grid": {
                    "type": "boolean",
                    "default": True,
                    "description": "Overlay subtle physical-pixel coordinate grid lines and labels.",
                },
                "grid_step": {
                    "type": "integer",
                    "default": 150,
                    "minimum": 50,
                    "maximum": 400,
                },
                "quality": {
                    "type": "integer",
                    "default": 72,
                    "minimum": 30,
                    "maximum": 95,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "recall_memory",
        "description": (
            "Search HyperDive's local Procedural Skill & App-Landmark Memory in <1ms to retrieve "
            "past verified workflows and known window-relative element coordinates (resolved to live "
            "screen pixels for the active window)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": "", "description": "Task or UI landmark search text."},
                "exe": {"type": "string", "default": "", "description": "Optional executable filter (defaults to active window)."},
                "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 20},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "save_memory",
        "description": (
            "Save a verified multi-step workflow and/or named window-relative UI landmark to "
            "HyperDive's local SQLite memory so future runs can replay locally in milliseconds. "
            "Secrets and sensitive windows are automatically refused."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "Natural-language task label for the skill."},
                "exe": {"type": "string", "default": "", "description": "Target executable (defaults to active window)."},
                "steps": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "List of RecordedStep dicts (or ActionStep dicts with x/y converted relative to active window).",
                },
                "anchors": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Optional named visual/UI landmarks: {label, role?, x?, y?, rel_x?, rel_y?, src?}.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "replay_memory",
        "description": (
            "Re-bind a learned skill by skill_id or goal to the live screen and execute it locally "
            "through SpeculativeExecutor + SafetyPolicy + ConfirmGate in one fast MCP call."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "skill_id": {"type": "string", "default": ""},
                "goal": {"type": "string", "default": ""},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "watch_reflex",
        "description": (
            "Watch the active window locally for up to duration_s seconds (<5ms local UIA reflex, "
            "0 LLM calls) and automatically skip video ads ('Skip', 'Skip Ad') or dismiss benign "
            "modals ('No thanks', 'Not now', 'Dismiss') the instant they appear."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "duration_s": {"type": "number", "default": 15.0, "minimum": 0.2, "maximum": 60.0},
                "max_triggers": {"type": "integer", "default": 3, "minimum": 1, "maximum": 10},
                "skip_ads": {"type": "boolean", "default": True},
                "dismiss_modals": {"type": "boolean", "default": True},
                "dismiss_cookies": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "draw_on_canvas",
        "description": (
            "Render crisp, mathematically accurate vector art (chessboards, grids, diagrams, "
            "illustrations, shapes, text) using safe Pillow primitives in <20ms and paste it "
            "directly into MS Paint (or any active canvas app) via Win32 CF_DIB clipboard + Ctrl+V. "
            "ALWAYS prefer this over raw mouse dragging for chessboards, scenes, diagrams, or drawings!"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "width": {"type": "integer", "default": 800, "minimum": 64, "maximum": 1600},
                "height": {"type": "integer", "default": 600, "minimum": 64, "maximum": 1200},
                "bg": {"type": "string", "default": "#ffffff", "description": "Background hex color."},
                "elements": {
                    "type": "array",
                    "description": (
                        "Ordered vector elements (bottom to top): "
                        "{type:'checkerboard', rows:8, cols:8, size:480, light:'#f0d9b5', dark:'#b58863', labels:true}, "
                        "{type:'rect', x, y, w, h, fill, outline, width}, "
                        "{type:'circle', cx, cy, r, fill, outline, width}, "
                        "{type:'ellipse', x, y, w, h, fill, outline, width}, "
                        "{type:'polygon', points:[[x,y],...], fill, outline}, "
                        "{type:'line', points:[[x,y],...], color, width}, "
                        "{type:'arc', cx, cy, r, start, end, color, width}, "
                        "{type:'text', x, y, text, color, size}."
                    ),
                    "items": {"type": "object"},
                },
                "open_paint": {
                    "type": "boolean",
                    "default": True,
                    "description": "Automatically open MS Paint if not already active before pasting.",
                },
                "clear_first": {
                    "type": "boolean",
                    "default": False,
                    "description": "Send Ctrl+A, Delete before pasting to clear existing canvas.",
                },
            },
            "required": ["elements"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smart_plan",
        "description": (
            "Delegate complex spatial, creative, or multi-step reasoning to the Slow Deep Planner "
            "model (e.g., gemini-3.8-flash) with a live coordinate-gridded screenshot and UIA tree. "
            "Use when a task requires careful planning, dense UI navigation, or rich drawing specs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Exact complex goal to plan carefully."},
            },
            "required": ["task"],
            "additionalProperties": False,
        },
    },
    {
        "name": "focus_window",
        "description": (
            "List currently open/minimized desktop windows or instantly switch focus (<5ms) back to an "
            "ALREADY OPEN window/tab (e.g. 'ChatGPT', 'Chrome', 'Camera', 'Paint', 'VS Code') using live "
            "titles AND session memory — ALWAYS prefer this over open_app when returning to an existing app or page!"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "default": "",
                    "description": "App name, website/tab title, or executable to switch to (e.g. 'ChatGPT', 'Chrome', 'Camera').",
                },
                "hwnd": {
                    "type": "integer",
                    "default": 0,
                    "description": "Optional exact window handle (hwnd) from open_windows or session_history.",
                },
                "list_only": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, only list open windows and recent session actions without switching focus.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "browser_action",
        "description": (
            "Universal Chrome/Edge/Brave multi-tab & web tool (uses CDP when open, or automatic native Windows UIA "
            "TabItem/element fallback so it ALWAYS works on normal Chrome without special flags!). "
            "Supports action='list_tabs' | 'switch_tab' (query) | 'close_tabs' (query to close OR keep to close all OTHER tabs!) "
            "| 'navigate' (url) | 'scroll' (direction='down'|'up'|'left'|'right'|'top'|'bottom', amount=6) "
            "| 'back' | 'forward' | 'refresh' | 'new_tab' | 'read_page' | 'click' (text) | 'fill' (query, value, press_enter)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "list_tabs",
                        "switch_tab",
                        "close_tabs",
                        "navigate",
                        "scroll",
                        "back",
                        "forward",
                        "refresh",
                        "new_tab",
                        "read_page",
                        "click",
                        "fill",
                    ],
                    "description": "Browser operation to run.",
                },
                "query": {"type": "string", "default": "", "description": "Tab title/URL to switch/close, or input field label."},
                "keep": {"type": "string", "default": "", "description": "For action='close_tabs': keep tabs matching this text and close all OTHER tabs."},
                "url": {"type": "string", "default": "", "description": "Target URL for action='navigate' or 'new_tab'."},
                "direction": {"type": "string", "default": "down", "description": "For action='scroll': down | up | left | right | top | bottom."},
                "amount": {"type": "integer", "default": 6, "description": "For action='scroll': scroll notches (default 6; 10-15 for a big scroll)."},
                "text": {"type": "string", "default": "", "description": "Visible button/link text for action='click'."},
                "value": {"type": "string", "default": "", "description": "Text to type for action='fill'."},
                "selector": {"type": "string", "default": "", "description": "Optional CSS selector for click/fill."},
                "new_tab": {"type": "boolean", "default": False, "description": "Open in a new tab for action='navigate'."},
                "press_enter": {"type": "boolean", "default": False, "description": "Press Enter after action='fill'."},
                "max_chars": {"type": "integer", "default": 3000, "minimum": 200, "maximum": 8000},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
]


class HyperDiveMcpServer:
    """Line-delimited JSON-RPC 2.0 MCP server wrapping HyperDive Phase 1 & Phase 2."""

    def __init__(
        self,
        *,
        perception: PerceptionEngine | None = None,
        control_mode: ControlMode = ControlMode.TUTOR,
        driver: InputDriver | None = None,
        policy: SafetyPolicy | None = None,
        confirm_callback: ConfirmCallback = native_confirm_dialog,
        enable_hud: bool = True,
        enable_killswitch: bool = True,
        get_active_window: Callable | None = None,
        list_windows_fn: Callable[[], list[dict[str, Any]]] | None = None,
        focus_hwnd_fn: Callable[[int], bool] | None = None,
        list_tabs_fn: Callable[[int, str], list[dict[str, Any]]] | None = None,
        cdp: BrowserCdpClient | None = None,
        memory: ProceduralMemory | None = None,
        enable_memory: bool = True,
    ) -> None:
        self._owns_perception = perception is None
        self.perception = perception or PerceptionEngine(
            enable_hud=enable_hud,
            enable_killswitch=enable_killswitch,
            enable_ocr=True,
        )
        self._owns_memory = memory is None and enable_memory
        self.memory: ProceduralMemory | None = (
            memory if memory is not None else (ProceduralMemory() if enable_memory else None)
        )
        self._mode_lock = threading.Lock()
        self._control_mode = control_mode
        self._node_map: dict[int, UiNode] = {}
        self._last_active_window = None
        self._get_active_window = get_active_window or get_foreground_window_info
        if list_windows_fn is not None:
            self._list_windows = list_windows_fn
        elif driver is None:
            self._list_windows = lambda: enumerate_app_windows(include_minimized=True)
        else:
            self._list_windows = lambda: []
        self._focus_hwnd = focus_hwnd_fn or focus_window_hwnd
        self._list_tabs_for_hwnd = list_tabs_fn
        self._session_log: deque[dict[str, Any]] = deque(maxlen=25)
        self._window_memory: dict[int, dict[str, Any]] = {}

        if self.perception.killswitch is not None:
            self.perception.killswitch._mode_toggle_callback = self.toggle_control_mode

        self.executor = SpeculativeExecutor(
            epoch_clock=self.perception.clock,
            policy=policy or SafetyPolicy(),
            driver=driver or Win32InputDriver(),
            hud=self.perception.hud,
            killswitch=self.perception.killswitch,
            confirm_callback=confirm_callback,
            get_active_window=self._get_active_window,
        )
        self.cdp = cdp or BrowserCdpClient(
            policy=self.executor._policy,
            confirm_callback=confirm_callback,
        )

    @property
    def control_mode(self) -> ControlMode:
        with self._mode_lock:
            return self._control_mode

    def toggle_control_mode(self) -> ControlMode:
        with self._mode_lock:
            self._control_mode = (
                ControlMode.CONTROL if self._control_mode == ControlMode.TUTOR else ControlMode.TUTOR
            )
            mode = self._control_mode
        if self.perception.hud is not None:
            self.perception.hud.set_boxes(
                [], banner=f"HyperDive MCP | {mode.value.upper()} MODE (Ctrl+Shift+A)"
            )
        return mode

    def _refresh_node_map(self, delta) -> dict[str, str]:
        if delta.mode == "full":
            self._node_map.clear()
        for rem in delta.removed:
            self._node_map.pop(rem, None)
        for node in delta.added:
            self._node_map[node.id] = node
        self._last_active_window = delta.active_window
        self._remember_window(delta.active_window)
        return {str(nid): n.signature() for nid, n in self._node_map.items()}

    def _remember_window(self, win: Any) -> None:
        hwnd = int(getattr(win, "hwnd", 0) or 0)
        title = str(getattr(win, "title", "") or "").strip()
        exe = str(getattr(win, "exe", "") or "").strip().lower()
        if not hwnd or not (title or exe):
            return
        entry = self._window_memory.get(hwnd)
        if entry is None:
            self._window_memory[hwnd] = {
                "hwnd": hwnd,
                "exe": exe,
                "title": title,
                "titles_seen": [title] if title else [],
                "last_ts": time.time(),
            }
        else:
            entry["exe"] = exe or entry["exe"]
            entry["title"] = title or entry["title"]
            entry["last_ts"] = time.time()
            seen: list[str] = entry["titles_seen"]
            if title and title not in seen:
                seen.append(title)
                if len(seen) > 12:
                    del seen[:-12]

    def _record_session_event(self, tool: str, summary: str, win: Any = None) -> None:
        w = win or self._last_active_window
        self._remember_window(w)
        self._session_log.append(
            {
                "ts": time.strftime("%H:%M:%S"),
                "tool": tool,
                "summary": summary[:140],
                "window": str(getattr(w, "title", "") or "")[:80],
                "exe": str(getattr(w, "exe", "") or ""),
                "hwnd": int(getattr(w, "hwnd", 0) or 0),
            }
        )

    def _compact_open_windows(self, limit: int = 10) -> list[dict[str, Any]]:
        try:
            wins = self._list_windows()
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for w in wins[:limit]:
            out.append(
                {
                    "hwnd": int(w.get("hwnd", 0)),
                    "exe": str(w.get("exe", "")),
                    "title": str(w.get("title", ""))[:80],
                    "minimized": bool(w.get("minimized", False)),
                }
            )
        return out

    def session_context_summary(self) -> str:
        """Compact snapshot of open windows & recent actions for Live session continuity."""
        lines: list[str] = []
        wins = self._compact_open_windows(limit=10)
        if wins:
            lines.append(
                "OPEN WINDOWS RIGHT NOW: "
                + "; ".join(
                    f"[{w['hwnd']}] {w['title']} ({w['exe']}{' MINIMIZED' if w['minimized'] else ''})"
                    for w in wins
                )
            )
        if self._session_log:
            recent = list(self._session_log)[-8:]
            lines.append(
                "RECENT ACTIONS THIS SESSION: "
                + " | ".join(
                    f"{e['ts']} {e['tool']} in {e['window'] or e['exe']}: {e['summary']}"
                    for e in recent
                )
            )
        try:
            if self.cdp.available():
                tabs = self.cdp.list_tabs()[:10]
                if tabs:
                    lines.append(
                        "OPEN BROWSER TABS (CDP): "
                        + "; ".join(f"{t.title[:48]} ({t.url[:70]})" for t in tabs)
                    )
            else:
                uia_tabs = self._list_uia_browser_tabs()[:12]
                if uia_tabs:
                    lines.append(
                        "OPEN BROWSER TABS (UIA): "
                        + "; ".join(f"{t['title'][:48]} ({t['exe']})" for t in uia_tabs)
                    )
        except Exception:
            pass
        return "\n".join(lines)

    def _list_uia_browser_tabs(self) -> list[dict[str, Any]]:
        browser_exes = {"chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"}
        all_tabs: list[dict[str, Any]] = []
        for win in self._list_windows():
            exe = str(win.get("exe", "")).lower()
            if exe not in browser_exes:
                continue
            hwnd = int(win.get("hwnd", 0))
            if not hwnd:
                continue
            try:
                if self._list_tabs_for_hwnd is not None:
                    tabs = self._list_tabs_for_hwnd(hwnd, exe)
                elif hasattr(self.perception.uia, "list_browser_tabs"):
                    tabs = self.perception.uia.list_browser_tabs(hwnd, exe=exe)
                else:
                    tabs = []
                all_tabs.extend(tabs)
            except Exception:
                continue
        return all_tabs

    def _detect_blocking_dialog(self, delta: Any, expected_hwnd: int) -> dict[str, Any] | None:
        """Detect native browser 'Leave site?' / save-changes / confirmation modals blocking tab close."""
        modal_btn_words = {
            "leave",
            "leave site",
            "leave page",
            "stay",
            "cancel",
            "don't save",
            "dont save",
            "discard",
            "discard changes",
            "close anyway",
            "close all tabs",
            "save",
            "ok",
            "yes",
            "no",
        }
        found_buttons: list[str] = []
        for node in getattr(delta, "added", []) or []:
            if node.role in ("Button", "SplitButton"):
                n_clean = (node.name or "").strip()
                if n_clean.lower() in modal_btn_words:
                    found_buttons.append(n_clean)
        aw = getattr(delta, "active_window", None)
        aw_title = str(getattr(aw, "title", "") or "")
        aw_hwnd = int(getattr(aw, "hwnd", 0) or 0)
        title_low = aw_title.lower()
        modal_title_hit = any(
            kw in title_low
            for kw in ("leave site", "leave page", "confirm", "unsaved", "close", "save changes", "alert")
        )
        # Distinct dialog HWND or paired modal buttons (e.g. Leave + Cancel, Save + Don't Save).
        if modal_title_hit or (expected_hwnd and aw_hwnd and aw_hwnd != expected_hwnd) or len(found_buttons) >= 2:
            return {
                "detected": True,
                "window_title": aw_title,
                "buttons": found_buttons[:8],
            }
        return None

    def _find_node_by_label(self, label_text: str, *, roles: tuple[str, ...] | None = None) -> UiNode | None:
        q = label_text.strip().lower()
        if not q:
            return None
        tokens = [tok for tok in q.replace("-", " ").split() if len(tok) >= 2]
        best: UiNode | None = None
        best_score = 0
        for node in self._node_map.values():
            if roles and node.role not in roles:
                continue
            n_low = (node.name or "").strip().lower()
            if not n_low:
                continue
            score = 0
            if n_low == q:
                score = 120
            elif q in n_low:
                score = 85
            elif n_low in q and len(n_low) >= 3:
                score = 55
            elif tokens:
                hits = sum(1 for tok in tokens if tok in n_low)
                if hits == len(tokens):
                    score = 70
                elif hits > 0:
                    score = hits * 20
            if score > best_score:
                best_score = score
                best = node
        return best

    def _match_open_or_remembered_window(
        self,
        *,
        query: str = "",
        hwnd: int = 0,
        wins: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        pool = wins if wins is not None else self._list_windows()
        if hwnd:
            for w in pool:
                if int(w.get("hwnd", 0)) == int(hwnd):
                    return w
        q = query.strip()
        if not q:
            return None
        direct = find_matching_window(q, pool)
        if direct is not None:
            return direct
        # Fallback to Session Window Memory: e.g. Chrome HWND previously showed "ChatGPT - Google Chrome"
        # even if the user later switched tabs inside that same Chrome window!
        q_low = q.lower()
        q_tokens = [tok for tok in q_low.replace("-", " ").split() if len(tok) >= 2]
        live_by_hwnd = {int(w.get("hwnd", 0)): w for w in pool}
        best_mem: tuple[float, dict[str, Any]] | None = None
        for mem_hwnd, meta in self._window_memory.items():
            live = live_by_hwnd.get(mem_hwnd)
            if live is None:
                continue
            titles_blob = " ".join(meta.get("titles_seen") or []).lower()
            exe = str(meta.get("exe", "")).lower()
            matched = q_low in titles_blob or (q_tokens and all(tok in titles_blob or tok in exe for tok in q_tokens))
            if matched:
                ts = float(meta.get("last_ts", 0.0))
                if best_mem is None or ts > best_mem[0]:
                    best_mem = (ts, live)
        return best_mem[1] if best_mem is not None else None

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = arguments or {}

        if name == "get_screen_delta":
            step = self.perception.step(
                force_full=bool(args.get("force_full", False)),
                force_ocr=bool(args.get("include_ocr", False)),
                update_hud=False,
            )
            hashes = self._refresh_node_map(step.delta)
            return {
                "control_mode": self.control_mode.value,
                "delta": step.delta.to_dict(),
                "node_hashes": hashes,
                "open_windows": self._compact_open_windows(limit=10),
                "recent_history": list(self._session_log)[-6:],
                "timings_ms": {
                    "uia": round(step.uia_ms, 2),
                    "capture": round(step.capture_ms, 2),
                    "ocr": round(step.ocr_ms, 2),
                    "total": round(step.total_ms, 2),
                },
            }

        if name == "focus_window":
            query = str(args.get("query", "")).strip()
            req_hwnd = int(args.get("hwnd", 0) or 0)
            list_only = bool(args.get("list_only", False))
            wins = self._list_windows()
            compact_wins = [
                {
                    "hwnd": int(w.get("hwnd", 0)),
                    "exe": str(w.get("exe", "")),
                    "title": str(w.get("title", ""))[:80],
                    "minimized": bool(w.get("minimized", False)),
                }
                for w in wins[:15]
            ]
            if list_only or (not query and not req_hwnd):
                return {
                    "control_mode": self.control_mode.value,
                    "open_windows": compact_wins,
                    "recent_history": list(self._session_log)[-8:],
                }
            target = self._match_open_or_remembered_window(query=query, hwnd=req_hwnd, wins=wins)
            if target is None:
                return {
                    "focused": False,
                    "reason": f"no_matching_window:{query or req_hwnd}",
                    "open_windows": compact_wins,
                    "recent_history": list(self._session_log)[-8:],
                }
            if self.control_mode != ControlMode.CONTROL:
                return {
                    "focused": False,
                    "tutor_mode": True,
                    "matched_window": target,
                    "open_windows": compact_wins,
                }
            target_hwnd = int(target.get("hwnd", 0))
            ok = bool(self._focus_hwnd(target_hwnd))
            time.sleep(0.06)
            step = self.perception.step(force_full=True, update_hud=False)
            hashes = self._refresh_node_map(step.delta)
            switched_tab = ""
            # If user asked for a specific site/tab (e.g. 'ChatGPT') inside an already-open browser
            # window whose active tab is currently something else, click the matching UIA tab!
            if ok and query and query.lower() not in (step.delta.active_window.title or "").lower():
                q_low = query.lower()
                for node in step.delta.added:
                    if node.role in ("TabItem", "ListItem", "Button", "Hyperlink") and q_low in (node.name or "").lower():
                        cx = node.rect.x + node.rect.w // 2
                        cy = node.rect.y + node.rect.h // 2
                        try:
                            self.executor._driver.click(cx, cy)
                            switched_tab = node.name
                            time.sleep(0.08)
                            step = self.perception.step(force_full=True, update_hud=False)
                            hashes = self._refresh_node_map(step.delta)
                        except Exception:
                            pass
                        break
            self._record_session_event(
                "focus_window",
                f"focused '{target.get('title', '')}'" + (f" -> tab '{switched_tab}'" if switched_tab else ""),
                step.delta.active_window,
            )
            return {
                "focused": ok,
                "switched_tab": switched_tab,
                "window": {
                    "hwnd": target_hwnd,
                    "exe": str(target.get("exe", "")),
                    "title": str(target.get("title", "")),
                },
                "delta": step.delta.to_dict(),
                "node_hashes": hashes,
                "open_windows": self._compact_open_windows(limit=10),
            }

        if name == "browser_action":
            action = str(args.get("action", "list_tabs")).strip().lower()
            query = str(args.get("query", "")).strip()
            keep = str(args.get("keep", "")).strip()
            mode = self.control_mode

            if action == "list_tabs":
                if self.cdp.available():
                    tabs = self.cdp.list_tabs()
                    return {"backend": "cdp", "cdp_available": True, "tabs": [t.to_dict() for t in tabs[:20]]}
                uia_tabs = self._list_uia_browser_tabs()
                return {
                    "backend": "uia",
                    "cdp_available": False,
                    "tabs": [{"title": t["title"], "exe": t["exe"], "hwnd": t["hwnd"]} for t in uia_tabs[:20]],
                    "open_windows": self._compact_open_windows(limit=10),
                }

            if action == "switch_tab":
                if self.cdp.available():
                    res_cdp = self.cdp.switch_tab(query, control_mode=mode)
                    if res_cdp.get("switched"):
                        tab_info = res_cdp.get("tab") or {}
                        self._record_session_event("browser_action", f"switched CDP tab '{tab_info.get('title', query)}'")
                        return res_cdp
                # Native Windows UIA TabItem switch (works on ANY Chrome/Edge without CDP!).
                uia_tabs = self._list_uia_browser_tabs()
                q_low = query.lower()
                matched_tab = next((t for t in uia_tabs if q_low and q_low in str(t.get("title", "")).lower()), None)
                if matched_tab is not None:
                    if mode != ControlMode.CONTROL:
                        return {"backend": "uia", "switched": False, "tutor_mode": True, "matched_tab": matched_tab}
                    self._focus_hwnd(int(matched_tab["hwnd"]))
                    time.sleep(0.05)
                    self.executor._driver.click(int(matched_tab["cx"]), int(matched_tab["cy"]))
                    time.sleep(0.06)
                    step = self.perception.step(force_full=True, update_hud=False)
                    self._refresh_node_map(step.delta)
                    self._record_session_event("browser_action", f"switched UIA tab '{matched_tab['title']}'", step.delta.active_window)
                    return {
                        "backend": "uia",
                        "switched": True,
                        "tab": {"title": matched_tab["title"], "exe": matched_tab["exe"]},
                        "delta": step.delta.to_dict(),
                    }
                fb = self.call_tool("focus_window", {"query": query})
                return {"backend": "focus_window", "cdp_available": False, "fallback": "focus_window", **fb}

            if action == "close_tabs":
                if self.cdp.available():
                    res_cl = self.cdp.close_tabs(query=query, keep=keep, control_mode=mode)
                    if res_cl.get("closed"):
                        self._record_session_event("browser_action", f"closed {res_cl['closed']} CDP tab(s)")
                    return {"backend": "cdp", **res_cl}
                # Native Windows UIA TabItem right-to-left middle-click close (works on ANY Chrome/Edge!).
                uia_tabs = self._list_uia_browser_tabs()
                if not uia_tabs:
                    return {"backend": "uia", "closed": 0, "reason": "no_browser_tabs_found"}
                q_low = query.lower()
                k_low = keep.lower()
                if k_low:
                    keepers = [t for t in uia_tabs if k_low in str(t.get("title", "")).lower()]
                    if not keepers:
                        return {
                            "backend": "uia",
                            "closed": 0,
                            "reason": f"keep_target_not_found:{keep}",
                            "tabs": [t["title"] for t in uia_tabs],
                        }
                    keep_keys = {(t["hwnd"], t["title"], tuple(t["rect"])) for t in keepers}
                    to_close = [t for t in uia_tabs if (t["hwnd"], t["title"], tuple(t["rect"])) not in keep_keys]
                elif q_low:
                    to_close = [t for t in uia_tabs if q_low in str(t.get("title", "")).lower()]
                else:
                    return {"backend": "uia", "closed": 0, "reason": "provide query or keep"}
                if mode != ControlMode.CONTROL:
                    return {"backend": "uia", "closed": 0, "tutor_mode": True, "would_close": [t["title"] for t in to_close]}
                if not to_close:
                    return {"backend": "uia", "closed": 0, "remaining_tabs": [t["title"] for t in uia_tabs]}
                # Group by browser HWND, middle-click RIGHT-TO-LEFT, and VERIFY EVERY TAB ACTUALLY CLOSED!
                # Never lie about closing a tab if a 'Leave site?' / confirmation modal blocked it!
                closed_titles: list[str] = []
                still_open: list[str] = []
                blocking_dialog: dict[str, Any] | None = None
                fresh_delta: dict[str, Any] | None = None

                by_hwnd: dict[int, list[dict[str, Any]]] = {}
                for t in to_close:
                    by_hwnd.setdefault(int(t["hwnd"]), []).append(t)

                for h_win, group in by_hwnd.items():
                    self._focus_hwnd(h_win)
                    time.sleep(0.08)
                    targets_rtl = sorted(group, key=lambda x: int(x["cx"]), reverse=True)
                    for idx_t, tab in enumerate(targets_rtl):
                        pre_tabs = [t for t in self._list_uia_browser_tabs() if int(t["hwnd"]) == h_win]
                        pre_count = len(pre_tabs)
                        cx, cy = int(tab["cx"]), int(tab["cy"])
                        self.executor._driver.click(cx, cy, button="middle")
                        time.sleep(0.10)

                        after_tabs = [t for t in self._list_uia_browser_tabs() if int(t["hwnd"]) == h_win]
                        if len(after_tabs) < pre_count:
                            closed_titles.append(str(tab["title"]))
                            continue

                        # Tab did NOT close on middle-click — inspect screen for a blocking modal!
                        step_chk = self.perception.step(force_full=True, update_hud=False)
                        self._refresh_node_map(step_chk.delta)
                        dlg = self._detect_blocking_dialog(step_chk.delta, h_win)
                        if dlg is not None:
                            blocking_dialog = dlg
                            fresh_delta = step_chk.delta.to_dict()
                            still_open.extend(str(rem["title"]) for rem in targets_rtl[idx_t:])
                            break

                        # No modal yet: retry once cleanly via left-click focus + Ctrl+W!
                        self.executor._driver.click(cx, cy, button="left")
                        time.sleep(0.05)
                        self.executor._driver.hotkey(["ctrl", "w"])
                        time.sleep(0.12)
                        after_retry = [t for t in self._list_uia_browser_tabs() if int(t["hwnd"]) == h_win]
                        if len(after_retry) < pre_count:
                            closed_titles.append(str(tab["title"]))
                            continue

                        # Still open after retry (e.g., Ctrl+W popped a 'Leave site?' modal!): stop & report honestly!
                        step_chk2 = self.perception.step(force_full=True, update_hud=False)
                        self._refresh_node_map(step_chk2.delta)
                        blocking_dialog = self._detect_blocking_dialog(step_chk2.delta, h_win) or {
                            "detected": True,
                            "window_title": step_chk2.delta.active_window.title,
                            "reason": "tab_remained_open_after_close_attempt",
                        }
                        fresh_delta = step_chk2.delta.to_dict()
                        still_open.extend(str(rem["title"]) for rem in targets_rtl[idx_t:])
                        break
                    if blocking_dialog is not None:
                        break

                remaining = [t["title"] for t in self._list_uia_browser_tabs()]
                completed_ok = len(still_open) == 0 and blocking_dialog is None
                self._record_session_event(
                    "browser_action",
                    (
                        f"closed {len(closed_titles)} UIA tab(s)"
                        + (f" (blocked on {still_open[:3]}: {blocking_dialog})" if not completed_ok else "")
                    ),
                )
                out_cl: dict[str, Any] = {
                    "backend": "uia",
                    "completed": completed_ok,
                    "closed": len(closed_titles),
                    "closed_titles": closed_titles,
                    "still_open": still_open,
                    "remaining_tabs": remaining,
                }
                if blocking_dialog is not None:
                    out_cl["blocking_dialog"] = blocking_dialog
                if fresh_delta is not None:
                    out_cl["delta"] = fresh_delta
                return out_cl

            if action == "navigate":
                url_str = str(args.get("url", "")).strip()
                if self.cdp.available():
                    res_nav = self.cdp.navigate(
                        url_str,
                        new_tab=bool(args.get("new_tab", False)),
                        tab_query=query,
                        control_mode=mode,
                    )
                    if res_nav.get("navigated"):
                        self._record_session_event("browser_action", f"navigated to {res_nav.get('url', '')}")
                        return res_nav
                # Always work even without CDP by opening URL cleanly in the user's browser!
                if not url_str:
                    raise ValueError("navigate requires a non-empty url")
                norm_url = url_str if "://" in url_str else f"https://{url_str}"
                act_res = self.call_tool(
                    "act_batch",
                    {
                        "epoch": self.perception.clock.current,
                        "speech": f"Navigate to {norm_url}",
                        "actions": [{"op": "open_app", "app": norm_url}],
                        "return_delta": True,
                    },
                )
                return {"backend": "open_app", "navigated": bool(act_res.get("completed")), "url": norm_url, **act_res}

            if action == "scroll":
                direction = str(args.get("direction", "down")).strip().lower() or "down"
                amount = max(1, min(25, int(args.get("amount", 6) or 6)))
                if direction == "top":
                    act = {"op": "hotkey", "keys": ["ctrl", "home"]}
                elif direction == "bottom":
                    act = {"op": "hotkey", "keys": ["ctrl", "end"]}
                else:
                    act = {"op": "scroll", "direction": direction, "amount": amount}
                act_res = self.call_tool(
                    "act_batch",
                    {"epoch": self.perception.clock.current, "speech": f"Scroll {direction}", "actions": [act]},
                )
                return {"backend": "win32", "scrolled": bool(act_res.get("completed")), "direction": direction, "amount": amount, **act_res}

            if action in ("back", "forward", "refresh", "new_tab"):
                url_str = str(args.get("url", "")).strip()
                if action == "new_tab" and url_str:
                    return self.call_tool("browser_action", {"action": "navigate", "url": url_str, "new_tab": True})
                key_map = {
                    "back": ["alt", "left"],
                    "forward": ["alt", "right"],
                    "refresh": ["f5"],
                    "new_tab": ["ctrl", "t"],
                }
                act_res = self.call_tool(
                    "act_batch",
                    {"epoch": self.perception.clock.current, "speech": f"Browser {action}", "actions": [{"op": "hotkey", "keys": key_map[action]}]},
                )
                return {"backend": "win32", "action": action, **act_res}

            if action == "read_page":
                if self.cdp.available():
                    return self.cdp.read_page(tab_query=query, max_chars=int(args.get("max_chars", 3000)))
                delta_res = self.call_tool("get_screen_delta", {"force_full": True})
                return {"backend": "uia", "cdp_available": False, **delta_res}

            if action == "click":
                target_text = str(args.get("text", "")).strip()
                if self.cdp.available():
                    res_clk = self.cdp.click_element(
                        target_text,
                        selector=str(args.get("selector", "")),
                        tab_query=query,
                        control_mode=mode,
                    )
                    if res_clk.get("clicked") or res_clk.get("halted_reason"):
                        if res_clk.get("clicked"):
                            self._record_session_event("browser_action", f"CDP clicked '{res_clk.get('label', '')}'")
                        return res_clk
                # UIA fallback: find visible element matching target_text & route through act_batch safety gate!
                node = self._find_node_by_label(target_text)
                if node is None:
                    fresh = self.perception.step(force_full=True, update_hud=False)
                    self._refresh_node_map(fresh.delta)
                    node = self._find_node_by_label(target_text)
                if node is None:
                    return {"backend": "uia", "clicked": False, "reason": f"element_not_found:{target_text}"}
                act_res = self.call_tool(
                    "act_batch",
                    {
                        "epoch": self.perception.clock.current,
                        "actions": [{"op": "click", "id": node.id}],
                        "return_delta": True,
                    },
                )
                return {"backend": "uia", "clicked": bool(act_res.get("completed")), "label": node.name, **act_res}

            if action == "fill":
                val = str(args.get("value", ""))
                press_ent = bool(args.get("press_enter", False))
                if self.cdp.available():
                    res_fill = self.cdp.fill_element(
                        query,
                        val,
                        selector=str(args.get("selector", "")),
                        press_enter=press_ent,
                        tab_query=str(args.get("tab_query", "")),
                        control_mode=mode,
                    )
                    if res_fill.get("filled") or res_fill.get("halted_reason"):
                        if res_fill.get("filled"):
                            self._record_session_event("browser_action", f"CDP filled '{res_fill.get('label', '')}'")
                        return res_fill
                # UIA fallback: find Edit/ComboBox matching query (or any Edit box) and click + type + optional Enter!
                fresh = self.perception.step(force_full=True, update_hud=False)
                self._refresh_node_map(fresh.delta)
                node = self._find_node_by_label(query, roles=("Edit", "ComboBox")) if query else None
                if node is None:
                    node = next((n for n in self._node_map.values() if n.role in ("Edit", "ComboBox")), None)
                if node is None:
                    return {"backend": "uia", "filled": False, "reason": f"input_not_found:{query}"}
                actions_list: list[dict[str, Any]] = [
                    {"op": "click", "id": node.id},
                    {"op": "type", "text": val},
                ]
                if press_ent:
                    actions_list.append({"op": "hotkey", "keys": ["enter"]})
                act_res = self.call_tool(
                    "act_batch",
                    {"epoch": self.perception.clock.current, "actions": actions_list, "return_delta": True},
                )
                return {"backend": "uia", "filled": bool(act_res.get("completed")), "label": node.name, **act_res}

            raise ValueError(f"Unsupported browser_action: {action!r}")

        if name == "highlight":
            ids = [int(i) for i in (args.get("ids") or [])]
            label = str(args.get("label", "")).strip()
            color = COLOR_MAP.get(str(args.get("color", "cyan")).lower(), COLOR_MAP["cyan"])
            boxes: list[OverlayBox] = []
            missing: list[int] = []
            for nid in ids:
                node = self._node_map.get(nid)
                if node is None:
                    missing.append(nid)
                    continue
                boxes.append(
                    OverlayBox(
                        rect=node.rect,
                        label=label or node.name[:24] or node.role,
                        badge_id=node.id,
                        color_rgb=color,
                        thickness=3,
                    )
                )
            if self.perception.hud is not None:
                banner = f"HyperDive MCP | {label or f'Highlighting {len(boxes)} target(s)'}"
                self.perception.hud.set_boxes(boxes, banner=banner)
            return {"highlighted": len(boxes), "missing_ids": missing}

        if name == "act_batch":
            batch = ActionBatch.from_dict(
                {
                    "epoch": args.get("epoch", self.perception.clock.current),
                    "mode": "act",
                    "speech": args.get("speech", ""),
                    "preconditions": args.get("preconditions") or {},
                    "actions": args.get("actions") or [],
                },
                fallback_epoch=self.perception.clock.current,
            )
            # Always read live foreground window so post-open_app batches never fail on stale state.
            live_win = self._get_active_window()
            active_win = live_win if live_win.exe else (self._last_active_window or live_win)
            self._last_active_window = active_win

            # Self-healing node_map refresh & fuzzy label click resolution:
            # 1. If any step references an element `id` not yet cached, refresh ScreenDelta first.
            referenced_ids = [s.id for s in batch.actions if s.id is not None]
            if referenced_ids and any(rid not in self._node_map for rid in referenced_ids):
                try:
                    fresh_step = self.perception.step(force_full=True, update_hud=False)
                    self._refresh_node_map(fresh_step.delta)
                    if fresh_step.delta.active_window.exe:
                        active_win = fresh_step.delta.active_window
                except Exception:
                    pass

            # 2. If a click/double_click/right_click step lacks valid `id` and `(x, y)` but has
            # `label` or `text`, resolve it against live UIA nodes automatically!
            needs_label_heal = any(
                s.op.value in ("click", "double_click", "right_click")
                and (s.x is None or s.y is None)
                and (s.id is None or s.id not in self._node_map)
                and (s.label or s.text)
                for s in batch.actions
            )
            if needs_label_heal:
                from dataclasses import replace as _dc_replace

                refreshed_once = False
                healed_actions = []
                for s in batch.actions:
                    if (
                        s.op.value in ("click", "double_click", "right_click")
                        and (s.x is None or s.y is None)
                        and (s.id is None or s.id not in self._node_map)
                        and (s.label or s.text)
                    ):
                        hint = (s.label or s.text or "").strip()
                        matched = self._find_node_by_label(hint)
                        if matched is None and not refreshed_once:
                            refreshed_once = True
                            try:
                                fresh_step = self.perception.step(force_full=True, update_hud=False)
                                self._refresh_node_map(fresh_step.delta)
                                if fresh_step.delta.active_window.exe:
                                    active_win = fresh_step.delta.active_window
                                matched = self._find_node_by_label(hint)
                            except Exception:
                                matched = None
                        if matched is not None:
                            s = _dc_replace(s, id=matched.id)
                    healed_actions.append(s)
                batch = _dc_replace(batch, actions=healed_actions)

            start_hwnd = active_win.hwnd
            pre_ver = (
                self.perception.uia._events.version_for(start_hwnd)
                if (self.perception.uia._events is not None and start_hwnd)
                else -1
            )

            def _ui_changed() -> bool:
                cur_win = get_foreground_window_info()
                if cur_win.hwnd and cur_win.hwnd != start_hwnd:
                    return True
                if self.perception.uia._events is not None and start_hwnd:
                    return self.perception.uia._events.version_for(start_hwnd) != pre_ver
                return False

            # Smart anti-duplicate open_app: if batch is a single bare app launch (e.g., "chrome.exe",
            # "camera", "notepad.exe") OR a bare site homepage (e.g., "https://chatgpt.com") and a
            # matching window is ALREADY open on the desktop, focus that existing window in <5ms
            # instead of spawning a duplicate Chrome/app window!
            if (
                self.control_mode == ControlMode.CONTROL
                and len(batch.actions) == 1
                and batch.actions[0].op.value == "open_app"
                and batch.actions[0].app
            ):
                from urllib.parse import urlparse

                raw_app = batch.actions[0].app.strip()
                try:
                    norm_target, norm_params = split_open_app_target(raw_app)
                except ValueError:
                    norm_target, norm_params = raw_app, None

                match_queries: list[str] = []
                low_t = norm_target.lower()
                if norm_params is None and not low_t.startswith(("http://", "https://", "mailto:")):
                    match_queries.append(raw_app)
                    if norm_target != raw_app:
                        match_queries.append(norm_target)
                elif norm_params is None and low_t.startswith(("http://", "https://")):
                    parsed = urlparse(norm_target)
                    # Only treat root/homepage URLs (no deep path/query) as "switch to existing site".
                    if (parsed.path in ("", "/")) and not parsed.query:
                        host = (parsed.hostname or "").lower().removeprefix("www.")
                        stem = host.split(".")[0] if host else ""
                        if len(stem) >= 3:
                            match_queries.append(stem)

                existing = None
                for mq in match_queries:
                    try:
                        existing = self._match_open_or_remembered_window(query=mq)
                    except Exception:
                        existing = None
                    if existing is not None:
                        break
                if existing is not None:
                    ex_hwnd = int(existing.get("hwnd", 0))
                    t_foc = time.perf_counter()
                    foc_ok = bool(self._focus_hwnd(ex_hwnd))
                    foc_ms = (time.perf_counter() - t_foc) * 1000.0
                    if foc_ok:
                        time.sleep(0.06)
                        step = self.perception.step(force_full=True, update_hud=False)
                        hashes = self._refresh_node_map(step.delta)
                        self._record_session_event(
                            "act_batch",
                            f"reused existing window '{existing.get('title', '')}' instead of launching duplicate {raw_app}",
                            step.delta.active_window,
                        )
                        return {
                            "control_mode": self.control_mode.value,
                            "epoch": self.perception.clock.current,
                            "completed": True,
                            "precondition_ok": True,
                            "halted_reason": "",
                            "total_ms": round(foc_ms, 2),
                            "reused_existing_window": True,
                            "outcomes": [
                                {
                                    "index": 0,
                                    "op": "focus_window",
                                    "status": "executed",
                                    "elapsed_ms": round(foc_ms, 2),
                                    "detail": f"focused existing '{existing.get('title', '')}' ({existing.get('exe', '')})",
                                }
                            ],
                            "delta": step.delta.to_dict(),
                            "node_hashes": hashes,
                            "open_windows": self._compact_open_windows(limit=10),
                        }

            res = self.executor.execute_batch(
                batch,
                node_map=self._node_map,
                active_window=active_win,
                control_mode=self.control_mode,
                wait_for_change_fn=_ui_changed,
            )
            if self.memory is not None and res.completed and self.control_mode == ControlMode.CONTROL:
                for step_act, outcome in zip(batch.actions, res.outcomes):
                    if outcome.status != "executed" or step_act.id is None:
                        continue
                    node = self._node_map.get(step_act.id)
                    if node is not None and not node.sensitive and node.name:
                        self.memory.remember_anchor(
                            exe=active_win.exe,
                            label=node.name,
                            role=node.role,
                            rect=node.rect,
                            active_window=active_win,
                            src=node.src,
                        )
            out: dict[str, Any] = {
                "control_mode": self.control_mode.value,
                "epoch": res.epoch,
                "completed": res.completed,
                "precondition_ok": res.precondition_ok,
                "halted_reason": res.halted_reason,
                "total_ms": round(res.total_ms, 2),
                "outcomes": [
                    {
                        "index": o.index,
                        "op": o.op.value,
                        "status": o.status,
                        "elapsed_ms": round(o.elapsed_ms, 2),
                        "detail": o.detail,
                    }
                    for o in res.outcomes
                ],
            }
            has_open_app = any(s.op.value == "open_app" for s in batch.actions)
            if has_open_app and res.completed and self.control_mode == ControlMode.CONTROL:
                # Wait briefly for the launched app (e.g., Chrome profile picker or Paint) to appear & paint UIA.
                settle_deadline = time.perf_counter() + 0.85
                while time.perf_counter() < settle_deadline:
                    cur = self._get_active_window()
                    if cur.hwnd and cur.hwnd != start_hwnd:
                        time.sleep(0.15)
                        break
                    time.sleep(0.03)

            if bool(args.get("return_delta", False)) or (has_open_app and res.completed):
                step = self.perception.step(force_full=has_open_app, update_hud=False)
                out["delta"] = step.delta.to_dict()
                out["node_hashes"] = self._refresh_node_map(step.delta)
                out["open_windows"] = self._compact_open_windows(limit=10)
            self._record_session_event(
                "act_batch",
                batch.speech or ", ".join(f"{o.op.value}:{o.detail or o.status}" for o in res.outcomes[:4]),
                self._last_active_window,
            )
            return out

        if name == "wait_for_change":
            timeout_ms = max(50, min(10_000, int(args.get("timeout_ms", 1000))))
            start_epoch = self.perception.clock.current
            win = get_foreground_window_info()
            pre_ver = (
                self.perception.uia._events.version_for(win.hwnd)
                if (self.perception.uia._events is not None and win.hwnd)
                else -1
            )
            deadline = time.perf_counter() + (timeout_ms / 1000.0)
            changed = False
            while time.perf_counter() < deadline:
                if not self.perception.clock.is_current(start_epoch):
                    changed = True
                    break
                if self.perception.uia._events is not None and win.hwnd:
                    if self.perception.uia._events.version_for(win.hwnd) != pre_ver:
                        changed = True
                        break
                time.sleep(0.015)
            step = self.perception.step(force_full=False, update_hud=False)
            hashes = self._refresh_node_map(step.delta)
            return {
                "changed": changed,
                "delta": step.delta.to_dict(),
                "node_hashes": hashes,
            }

        if name == "get_status":
            win = self._get_active_window()
            abort = self.perception.clock.last_abort()
            return {
                "epoch": self.perception.clock.current,
                "control_mode": self.control_mode.value,
                "capture_backend": self.perception.capturer.backend,
                "active_window": win.to_dict(),
                "cached_nodes": len(self._node_map),
                "last_abort": abort.reason.value if abort is not None else None,
                "open_windows": self._compact_open_windows(limit=10),
                "recent_history": list(self._session_log)[-8:],
                "memory_stats": self.memory.stats() if self.memory is not None else {"skills": 0, "anchors": 0, "total_successes": 0},
            }

        if name == "clear_hud":
            if self.perception.hud is not None:
                self.perception.hud.clear()
            return {"cleared": True}

        if name == "inspect_screen":
            frame = self.perception.capturer.grab(force_fresh=False)
            win = get_foreground_window_info()
            fh, fw = frame.bgra.shape[:2]
            raw_reg = args.get("region")
            if isinstance(raw_reg, list) and len(raw_reg) == 4:
                crop = Rect(int(raw_reg[0]), int(raw_reg[1]), int(raw_reg[2]), int(raw_reg[3])).clip(fw, fh)
            elif not win.rect.is_empty:
                crop = win.rect.clip(fw, fh)
            else:
                crop = Rect(0, 0, fw, fh)
            b64, iw, ih = encode_visual_crop(
                frame.bgra,
                crop,
                grid=bool(args.get("grid", True)),
                grid_step=int(args.get("grid_step", 150)),
                max_width=0,
                quality=int(args.get("quality", 72)),
            )
            return {
                "_mcp_content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "epoch": self.perception.clock.current,
                                "control_mode": self.control_mode.value,
                                "active_window": win.to_dict(),
                                "crop_rect": crop.to_list(),
                                "image_size": [iw, ih],
                                "capture_ms": round(frame.capture_ms, 2),
                            },
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    },
                    {"type": "image", "data": b64, "mimeType": "image/jpeg"},
                ]
            }

        if name == "recall_memory":
            if self.memory is None:
                return {"enabled": False, "skills": [], "anchors": []}
            win = self._last_active_window or self._get_active_window()
            query = str(args.get("query", "")).strip()
            exe = str(args.get("exe", "")).strip() or win.exe
            limit = max(1, min(20, int(args.get("limit", 5))))
            skills = self.memory.search_skills(query, exe=exe, limit=limit) if query else self.memory.list_skills(limit=limit)
            anchors = self.memory.search_anchors(query, exe=exe, limit=limit)
            return {
                "enabled": True,
                "active_exe": win.exe,
                "stats": self.memory.stats(),
                "skills": [s.to_dict() for s in skills],
                "anchors": [a.to_dict(active_window=win) for a in anchors],
            }

        if name == "save_memory":
            if self.memory is None:
                return {"saved": False, "reason": "memory_disabled"}
            win = self._last_active_window or self._get_active_window()
            exe = str(args.get("exe", "")).strip() or win.exe
            goal = str(args.get("goal", "")).strip()
            saved_skill = None
            raw_steps = args.get("steps") or []
            if goal and isinstance(raw_steps, list) and raw_steps:
                rec_steps: list[RecordedStep] = []
                for item in raw_steps:
                    if not isinstance(item, dict):
                        continue
                    if "x" in item and "y" in item and "rel_x" not in item and not win.rect.is_empty:
                        enriched = dict(item)
                        enriched["target_src"] = "visual"
                        enriched["rel_x"] = (float(item["x"]) - win.rect.x) / win.rect.w
                        enriched["rel_y"] = (float(item["y"]) - win.rect.y) / win.rect.h
                        rec_steps.append(RecordedStep.from_dict(enriched))
                    else:
                        rec_steps.append(RecordedStep.from_dict(item))
                saved_skill = self.memory.remember_skill(
                    goal=goal,
                    exe=exe,
                    title_hint=win.title,
                    steps=rec_steps,
                )

            saved_anchors: list[dict[str, Any]] = []
            for anc in (args.get("anchors") or []):
                if not isinstance(anc, dict):
                    continue
                rel_x = float(anc["rel_x"]) if anc.get("rel_x") is not None else None
                rel_y = float(anc["rel_y"]) if anc.get("rel_y") is not None else None
                if (rel_x is None or rel_y is None) and anc.get("x") is not None and anc.get("y") is not None and not win.rect.is_empty:
                    rel_x = (float(anc["x"]) - win.rect.x) / win.rect.w
                    rel_y = (float(anc["y"]) - win.rect.y) / win.rect.h
                saved = self.memory.remember_anchor(
                    exe=str(anc.get("exe", "")).strip() or exe,
                    label=str(anc.get("label", "")).strip(),
                    role=str(anc.get("role", "VisualTarget")).strip(),
                    rel_x=rel_x,
                    rel_y=rel_y,
                    src=str(anc.get("src", "visual")).strip() or "visual",
                    active_window=win,
                )
                if saved is not None:
                    saved_anchors.append(saved.to_dict(active_window=win))

            return {
                "saved": bool(saved_skill or saved_anchors),
                "skill": saved_skill.to_dict() if saved_skill is not None else None,
                "anchors": saved_anchors,
            }

        if name == "replay_memory":
            if self.memory is None:
                return {"replayed": False, "reason": "memory_disabled"}
            step = self.perception.step(force_full=True, update_hud=False)
            self._refresh_node_map(step.delta)
            skill_id = str(args.get("skill_id", "")).strip()
            goal = str(args.get("goal", "")).strip()
            skill = (
                self.memory.get_skill(skill_id)
                if skill_id
                else self.memory.match_for_replay(goal, active_window=step.delta.active_window)
            )
            if skill is None:
                return {"replayed": False, "reason": "skill_not_found"}
            batch = self.memory.build_replay_batch(
                skill,
                epoch=step.delta.epoch,
                node_map=self._node_map,
                active_window=step.delta.active_window,
            )
            if batch is None:
                self.memory.record_outcome(skill.skill_id, success=False)
                return {"replayed": False, "reason": "target_drift", "skill_id": skill.skill_id}
            res = self.executor.execute_batch(
                batch,
                node_map=self._node_map,
                active_window=step.delta.active_window,
                control_mode=self.control_mode,
            )
            if self.control_mode == ControlMode.CONTROL:
                self.memory.record_outcome(skill.skill_id, success=res.completed, elapsed_ms=res.total_ms)
            return {
                "replayed": res.completed,
                "skill_id": skill.skill_id,
                "goal": skill.goal,
                "control_mode": self.control_mode.value,
                "halted_reason": res.halted_reason,
                "total_ms": round(res.total_ms, 2),
                "outcomes": [
                    {
                        "index": o.index,
                        "op": o.op.value,
                        "status": o.status,
                        "elapsed_ms": round(o.elapsed_ms, 2),
                        "detail": o.detail,
                    }
                    for o in res.outcomes
                ],
            }

        if name == "watch_reflex":
            duration_s = max(0.2, min(60.0, float(args.get("duration_s", 15.0))))
            max_triggers = max(1, min(10, int(args.get("max_triggers", 3))))
            cfg = ReflexConfig(
                skip_ads=bool(args.get("skip_ads", True)),
                dismiss_modals=bool(args.get("dismiss_modals", True)),
                dismiss_cookies=bool(args.get("dismiss_cookies", False)),
            )
            guard = ReflexGuard(
                perception=self.perception,
                executor=self.executor,
                get_control_mode=lambda: self.control_mode,
                engine=ReflexEngine(cfg),
            )
            actions = guard.watch_for(duration_s=duration_s, max_triggers=max_triggers)
            return {
                "control_mode": self.control_mode.value,
                "duration_s": duration_s,
                "triggered_count": len(actions),
                "actions": actions,
            }

        if name == "draw_on_canvas":
            t0 = time.perf_counter()
            img = render_vector_scene(
                {
                    "width": args.get("width", 800),
                    "height": args.get("height", 600),
                    "bg": args.get("bg", "#ffffff"),
                    "elements": args.get("elements") or [],
                }
            )
            dib = image_to_cf_dib(img)
            render_ms = (time.perf_counter() - t0) * 1000.0
            if self.control_mode != ControlMode.CONTROL:
                return {
                    "rendered": True,
                    "pasted": False,
                    "control_mode": self.control_mode.value,
                    "size": [img.width, img.height],
                    "elements": len(args.get("elements") or []),
                    "render_ms": round(render_ms, 2),
                    "detail": "Tutor Mode active (read-only); switch to Control Mode to paste onto canvas.",
                }

            win = self._get_active_window()
            if bool(args.get("open_paint", True)) and win.exe.lower() != "mspaint.exe":
                self.executor._driver.open_app("mspaint.exe")
                deadline = time.perf_counter() + 3.0
                while time.perf_counter() < deadline:
                    win = self._get_active_window()
                    if win.exe.lower() == "mspaint.exe":
                        time.sleep(0.25)
                        break
                    time.sleep(0.08)

            # Respect hardcoded PrivacyMask: never paste into sensitive/password/banking windows.
            if self.executor._policy._privacy.is_sensitive(win):
                return {
                    "rendered": True,
                    "pasted": False,
                    "halted_reason": "sensitive_window",
                    "size": [img.width, img.height],
                }

            self.executor._driver.clipboard_set_image_dib(dib)
            if bool(args.get("clear_first", False)):
                self.executor._driver.hotkey(("ctrl", "a"))
                time.sleep(0.05)
                self.executor._driver.hotkey(("delete",))
                time.sleep(0.05)
            # Focus canvas interior in Paint before Ctrl+V so paste always lands on the canvas.
            if win.exe.lower() == "mspaint.exe" and not win.rect.is_empty:
                cx = win.rect.x + win.rect.w // 2
                cy = min(win.rect.bottom - 60, win.rect.y + max(240, win.rect.h // 2))
                self.executor._driver.click(cx, cy, button="left", clicks=1)
                time.sleep(0.05)
            self.executor._driver.hotkey(("ctrl", "v"))
            total_ms = (time.perf_counter() - t0) * 1000.0
            return {
                "rendered": True,
                "pasted": True,
                "control_mode": self.control_mode.value,
                "active_exe": win.exe,
                "size": [img.width, img.height],
                "elements": len(args.get("elements") or []),
                "render_ms": round(render_ms, 2),
                "total_ms": round(total_ms, 2),
            }

        if name == "smart_plan":
            task = str(args.get("task", "")).strip()
            if not task:
                return {"error": "task cannot be empty"}
            import httpx

            prov = resolve_provider("auto")
            step = self.perception.step(force_full=True, update_hud=False)
            self._refresh_node_map(step.delta)
            img_b64 = None
            if prov.supports_vision and getattr(step, "frame", None) is not None:
                img_b64, _, _ = encode_visual_crop(
                    step.frame.bgra,
                    step.delta.active_window.rect,
                    grid=True,
                    grid_step=200,
                    quality=70,
                )
            prompt_text = (
                f"Task: {task}\n"
                f"Active window: {json.dumps(step.delta.active_window.to_dict())}\n"
                f"Visible UIA nodes (top 30): {json.dumps([n.to_dict() for n in step.delta.added[:30]])}\n"
                "Return a concise, accurate, actionable step-by-step plan (or exact draw_on_canvas JSON "
                "elements if this is a drawing/diagram request). Be geometrically precise."
            )
            user_content: Any = (
                [
                    {"type": "text", "text": prompt_text},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
                ]
                if img_b64
                else prompt_text
            )
            headers: dict[str, str] = {"Content-Type": "application/json"}
            if prov.api_key:
                if prov.api_style == "anthropic":
                    headers["x-api-key"] = prov.api_key
                    headers["anthropic-version"] = "2023-06-01"
                else:
                    headers["Authorization"] = f"Bearer {prov.api_key}"
            t0 = time.perf_counter()
            with httpx.Client(timeout=25.0) as client:
                if prov.api_style == "anthropic":
                    resp = client.post(
                        f"{prov.base_url}/messages",
                        headers=headers,
                        json={
                            "model": prov.slow_model,
                            "max_tokens": 900,
                            "messages": [{"role": "user", "content": prompt_text}],
                        },
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    plan_text = "".join(b.get("text", "") for b in (data.get("content") or []) if b.get("type") == "text")
                else:
                    resp = client.post(
                        f"{prov.base_url}/chat/completions",
                        headers=headers,
                        json={
                            "model": prov.slow_model,
                            "max_tokens": 900,
                            "messages": [{"role": "user", "content": user_content}],
                        },
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    plan_text = (((data.get("choices") or [{}])[0].get("message") or {}).get("content")) or ""
            return {
                "planner_model": f"{prov.name}:{prov.slow_model}",
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "plan": plan_text[:2500],
            }

        raise KeyError(f"Unknown MCP tool: {name}")

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 request/notification and return response dict (or None for notifications)."""
        req_id = msg.get("id")
        method = str(msg.get("method", ""))
        params = msg.get("params") or {}

        # Notifications have no `id` and expect no reply.
        if req_id is None and method.startswith("notifications/"):
            return None

        try:
            if method == "initialize":
                client_ver = str(params.get("protocolVersion") or SUPPORTED_PROTOCOL_VERSION)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": client_ver,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "hyperdive", "version": __version__},
                    },
                }

            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}

            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

            if method == "tools/call":
                tool_name = str(params.get("name", ""))
                tool_args = params.get("arguments") or {}
                payload = self.call_tool(tool_name, tool_args)
                if isinstance(payload, dict) and "_mcp_content" in payload:
                    content = payload["_mcp_content"]
                else:
                    content = [
                        {
                            "type": "text",
                            "text": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                        }
                    ]
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": content,
                        "isError": False,
                    },
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except KeyError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": str(exc)},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Tool error: {type(exc).__name__}: {exc}"}],
                    "isError": True,
                },
            }

    def serve_stdio(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        """Serve newline-delimited JSON-RPC 2.0 MCP messages until stdin EOF."""
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                err = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                out_stream.write(json.dumps(err) + "\n")
                out_stream.flush()
                continue

            reply = self.handle_message(msg)
            if reply is not None:
                out_stream.write(json.dumps(reply, ensure_ascii=False) + "\n")
                out_stream.flush()

    def close(self) -> None:
        if self._owns_memory and self.memory is not None:
            self.memory.close()
        if self._owns_perception:
            self.perception.close()
