"""ToS-compliant JSON-RPC 2.0 MCP stdio server (`hyperdive mcp`).

Lets official subscribed clients (Antigravity, Claude Code, Codex CLI, Gemini CLI, Cursor)
drive HyperDive's local eyes, click-through HUD, and safety-gated executor over local stdio
without ever touching, scraping, or proxying user subscription credentials.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from typing import Any, Callable, TextIO

from hyperdive import __version__
from hyperdive.canvas_draw import image_to_cf_dib, render_vector_scene
from hyperdive.capture import encode_visual_crop
from hyperdive.config import resolve_provider
from hyperdive.dpi import get_foreground_window_info
from hyperdive.engine import PerceptionEngine
from hyperdive.executor import SpeculativeExecutor
from hyperdive.input_os import InputDriver, Win32InputDriver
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
        return {str(nid): n.signature() for nid, n in self._node_map.items()}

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
                "timings_ms": {
                    "uia": round(step.uia_ms, 2),
                    "capture": round(step.capture_ms, 2),
                    "ocr": round(step.ocr_ms, 2),
                    "total": round(step.total_ms, 2),
                },
            }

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

            # Self-healing node_map refresh: if any step references an element `id` not yet cached
            # (or from an earlier window), capture a fresh ScreenDelta automatically before failing!
            referenced_ids = [s.id for s in batch.actions if s.id is not None]
            if referenced_ids and any(rid not in self._node_map for rid in referenced_ids):
                try:
                    fresh_step = self.perception.step(force_full=True, update_hud=False)
                    self._refresh_node_map(fresh_step.delta)
                    if fresh_step.delta.active_window.exe:
                        active_win = fresh_step.delta.active_window
                except Exception:
                    pass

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
