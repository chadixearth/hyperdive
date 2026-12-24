"""Core protocol data models and atomic epoch controller for HyperDive."""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal


@dataclass(frozen=True, slots=True)
class Rect:
    """Screen-space rectangle in physical pixels (x, y, width, height)."""

    x: int
    y: int
    w: int
    h: int

    @classmethod
    def from_ltrb(cls, left: int, top: int, right: int, bottom: int) -> Rect:
        return cls(
            x=int(left),
            y=int(top),
            w=max(0, int(right) - int(left)),
            h=max(0, int(bottom) - int(top)),
        )

    @property
    def right(self) -> int:
        return self.x + self.w

    @property
    def bottom(self) -> int:
        return self.y + self.h

    @property
    def area(self) -> int:
        return max(0, self.w) * max(0, self.h)

    @property
    def is_empty(self) -> bool:
        return self.w <= 0 or self.h <= 0

    def to_list(self) -> list[int]:
        return [self.x, self.y, self.w, self.h]

    def xyxy(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.right, self.bottom)

    def clip(self, width: int, height: int) -> Rect:
        left = max(0, min(self.x, width))
        top = max(0, min(self.y, height))
        right = max(0, min(self.right, width))
        bottom = max(0, min(self.bottom, height))
        return Rect.from_ltrb(left, top, right, bottom)

    def intersects(self, other: Rect, pad: int = 0) -> bool:
        if self.is_empty or other.is_empty:
            return False
        return not (
            self.right + pad < other.x
            or other.right + pad < self.x
            or self.bottom + pad < other.y
            or other.bottom + pad < self.y
        )

    def union(self, other: Rect) -> Rect:
        if self.is_empty:
            return other
        if other.is_empty:
            return self
        return Rect.from_ltrb(
            min(self.x, other.x),
            min(self.y, other.y),
            max(self.right, other.right),
            max(self.bottom, other.bottom),
        )


@dataclass(frozen=True, slots=True)
class ActiveWindow:
    """Metadata describing the focused or enumerated Win32 top-level window."""

    title: str
    exe: str
    rect: Rect
    hwnd: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "exe": self.exe,
            "rect": self.rect.to_list(),
        }


@dataclass(frozen=True, slots=True)
class UiNode:
    """Interactive UI element grounded via UIA (Tier 0) or local WinRT OCR (Tier 1)."""

    id: int
    role: str
    name: str
    rect: Rect
    src: Literal["uia", "ocr"] = "uia"
    sensitive: bool = False
    focused: bool = False
    stable_key: str = ""

    def signature(self) -> str:
        """Compact 8-char content/geometry hash for speculative precondition checks."""
        raw = f"{self.role}|{self.name}|{self.rect.x},{self.rect.y},{self.rect.w},{self.rect.h}|{int(self.sensitive)}"
        return hashlib.blake2b(raw.encode("utf-8"), digest_size=4).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "role": self.role,
            "name": self.name,
            "rect": self.rect.to_list(),
            "src": self.src,
        }
        if self.sensitive:
            payload["sensitive"] = True
        return payload


@dataclass(frozen=True, slots=True)
class ScreenDelta:
    """Compact screen delta matching OPEN_SKYDIVE_BLUEPRINT Section 7A."""

    epoch: int
    ts_ms: int
    screen: tuple[int, int]
    active_window: ActiveWindow
    mode: Literal["full", "diff"]
    added: list[UiNode] = field(default_factory=list)
    removed: list[int] = field(default_factory=list)
    focused_id: int | None = None
    visual_patch_attached: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch": self.epoch,
            "ts_ms": self.ts_ms,
            "screen": [self.screen[0], self.screen[1]],
            "active_window": self.active_window.to_dict(),
            "mode": self.mode,
            "added": [node.to_dict() for node in self.added],
            "removed": list(self.removed),
            "focused_id": self.focused_id,
            "visual_patch_attached": self.visual_patch_attached,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class OverlayBox:
    """Annotation box drawn on the click-through HUD overlay."""

    rect: Rect
    label: str = ""
    badge_id: int | None = None
    color_rgb: tuple[int, int, int] = (0, 229, 255)
    thickness: int = 3
    fill_rgb: tuple[int, int, int] | None = None


class ControlMode(StrEnum):
    """Execution posture: safe read-only Tutor by default; explicit Control enables OS input."""

    TUTOR = "tutor"
    CONTROL = "control"


class ActionOp(StrEnum):
    """Supported hybrid GUI + OS action primitives in a speculative micro-batch."""

    HIGHLIGHT = "highlight"
    CLICK = "click"
    DOUBLE_CLICK = "double_click"
    RIGHT_CLICK = "right_click"
    DRAG = "drag"
    TYPE = "type"
    HOTKEY = "hotkey"
    SCROLL = "scroll"
    WAIT_UI_CHANGE = "wait_ui_change"
    OPEN_APP = "open_app"
    CLIPBOARD_SET = "clipboard_set"
    DONE = "done"
    ASK_USER = "ask_user"


@dataclass(frozen=True, slots=True)
class ActionStep:
    """Single atomic step inside an ActionBatch."""

    op: ActionOp
    id: int | None = None
    x: int | None = None
    y: int | None = None
    points: tuple[tuple[int, int], ...] = ()
    button: Literal["left", "right", "middle"] = "left"
    text: str = ""
    keys: tuple[str, ...] = ()
    delta: int = 0
    direction: str = ""
    label: str = ""
    ms: int = 0
    timeout_ms: int = 400
    app: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ActionStep:
        op_raw = str(data.get("op", "")).strip().lower().replace("-", "_")
        inferred_dir = ""
        _OP_SYNONYMS: dict[str, tuple[ActionOp, str]] = {
            "press": (ActionOp.HOTKEY, ""),
            "key": (ActionOp.HOTKEY, ""),
            "keypress": (ActionOp.HOTKEY, ""),
            "press_key": (ActionOp.HOTKEY, ""),
            "key_press": (ActionOp.HOTKEY, ""),
            "shortcut": (ActionOp.HOTKEY, ""),
            "scroll_down": (ActionOp.SCROLL, "down"),
            "scrolldown": (ActionOp.SCROLL, "down"),
            "scroll_up": (ActionOp.SCROLL, "up"),
            "scrollup": (ActionOp.SCROLL, "up"),
            "scroll_left": (ActionOp.SCROLL, "left"),
            "scroll_right": (ActionOp.SCROLL, "right"),
            "wait": (ActionOp.WAIT_UI_CHANGE, ""),
            "sleep": (ActionOp.WAIT_UI_CHANGE, ""),
            "write": (ActionOp.TYPE, ""),
            "input": (ActionOp.TYPE, ""),
            "enter_text": (ActionOp.TYPE, ""),
            "type_text": (ActionOp.TYPE, ""),
            "launch": (ActionOp.OPEN_APP, ""),
            "open": (ActionOp.OPEN_APP, ""),
            "start": (ActionOp.OPEN_APP, ""),
            "left_click": (ActionOp.CLICK, ""),
            "tap": (ActionOp.CLICK, ""),
            "copy": (ActionOp.CLIPBOARD_SET, ""),
        }
        if op_raw in _OP_SYNONYMS:
            op, inferred_dir = _OP_SYNONYMS[op_raw]
        else:
            op = ActionOp(op_raw)

        # Normalize keys: accept list ['ctrl','w'], combo string 'ctrl+w', or singular 'key': 'PageDown'.
        raw_keys = data.get("keys")
        if not raw_keys and data.get("key"):
            raw_keys = data.get("key")
        if isinstance(raw_keys, str):
            parts = [p.strip().lower() for p in re.split(r"[+]", raw_keys) if p.strip()]
            keys = tuple(parts)
        elif isinstance(raw_keys, (list, tuple)):
            keys = tuple(str(k).strip().lower() for k in raw_keys if str(k).strip())
        else:
            keys = ()

        btn = str(data.get("button", "left")).strip().lower()
        if btn not in ("left", "right", "middle"):
            btn = "left"
        raw_pts = data.get("points") or data.get("path") or []
        pts: list[tuple[int, int]] = []
        if isinstance(raw_pts, list):
            for p in raw_pts:
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    pts.append((int(round(float(p[0]))), int(round(float(p[1])))))
                elif isinstance(p, dict) and "x" in p and "y" in p:
                    pts.append((int(round(float(p["x"]))), int(round(float(p["y"])))))
        if not pts and data.get("start") and data.get("end"):
            s, e = data["start"], data["end"]
            if isinstance(s, (list, tuple)) and isinstance(e, (list, tuple)) and len(s) >= 2 and len(e) >= 2:
                pts = [(int(round(float(s[0]))), int(round(float(s[1])))), (int(round(float(e[0]))), int(round(float(e[1]))))]
        if not pts and data.get("x") is not None and data.get("y") is not None and data.get("to_x") is not None and data.get("to_y") is not None:
            pts = [
                (int(round(float(data["x"]))), int(round(float(data["y"])))),
                (int(round(float(data["to_x"]))), int(round(float(data["to_y"])))),
            ]
        # Geometric shape shorthand for op='drag' (circle / smile / rect) -> crisp multi-point strokes!
        shape = str(data.get("shape", "")).strip().lower()
        if op == ActionOp.DRAG and not pts and shape and data.get("x") is not None and data.get("y") is not None:
            cx = float(data["x"])
            cy = float(data["y"])
            rad = max(6.0, min(400.0, float(data.get("radius", data.get("r", 40)))))
            if shape == "circle":
                steps = 24
                pts = [
                    (int(round(cx + rad * math.cos(2.0 * math.pi * i / steps))),
                     int(round(cy + rad * math.sin(2.0 * math.pi * i / steps))))
                    for i in range(steps + 1)
                ]
            elif shape in ("smile", "arc"):
                steps = 12
                pts = [
                    (int(round(cx + rad * math.cos(math.pi * (0.15 + 0.70 * i / steps)))),
                     int(round(cy + rad * math.sin(math.pi * (0.15 + 0.70 * i / steps)))))
                    for i in range(steps + 1)
                ]
            elif shape in ("rect", "box", "square"):
                w = max(10.0, float(data.get("w", data.get("width", rad * 2))))
                h = max(10.0, float(data.get("h", data.get("height", rad * 2))))
                x1, y1 = int(round(cx - w / 2)), int(round(cy - h / 2))
                x2, y2 = int(round(cx + w / 2)), int(round(cy + h / 2))
                pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)]

        # Normalize scroll direction / amount / delta cleanly (never leave delta=0 on scroll!).
        direction = (str(data.get("direction", "")).strip().lower() or inferred_dir)
        raw_delta = data.get("delta", data.get("dy"))
        raw_amount = data.get("amount", data.get("steps", data.get("clicks")))
        delta_val = int(round(float(raw_delta))) if raw_delta is not None else 0
        if op == ActionOp.SCROLL:
            mag = abs(int(round(float(raw_amount)))) if raw_amount is not None else (abs(delta_val) if delta_val != 0 else 6)
            if mag >= 60:
                mag = max(1, min(20, int(round(mag / 100.0))))
            if direction in ("down", "bottom"):
                delta_val = -mag
            elif direction in ("up", "top"):
                delta_val = mag
            elif direction == "left":
                delta_val = -mag
            elif direction == "right":
                delta_val = mag
            elif delta_val == 0:
                delta_val = -mag  # Default scroll down if neither delta nor direction specified
            elif abs(delta_val) >= 60:
                delta_val = max(-20, min(20, int(round(delta_val / 100.0)) or (-1 if delta_val < 0 else 1)))

        text_val = str(data.get("text", data.get("value", "")))
        label_val = str(data.get("label", data.get("name", data.get("target", ""))))
        app_val = str(data.get("app", data.get("url", data.get("target", "")))).strip() if op == ActionOp.OPEN_APP else str(data.get("app", "")).strip()

        return cls(
            op=op,
            id=int(data["id"]) if data.get("id") is not None else None,
            x=int(round(float(data["x"]))) if data.get("x") is not None else None,
            y=int(round(float(data["y"]))) if data.get("y") is not None else None,
            points=tuple(pts),
            button=btn,  # type: ignore[arg-type]
            text=text_val,
            keys=keys,
            delta=delta_val,
            direction=direction,
            label=label_val,
            ms=max(0, min(5000, int(data.get("ms", 0)))),
            timeout_ms=max(50, min(10_000, int(data.get("timeout_ms", 400)))),
            app=app_val,
        )


@dataclass(frozen=True, slots=True)
class BatchPreconditions:
    """Local state guards verified in <3ms before committing speculative actions."""

    exe: str | None = None
    title_contains: str | None = None
    require_ids: tuple[int, ...] = ()
    require_hashes: dict[int, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> BatchPreconditions:
        if not data:
            return cls()
        exe = str(data["exe"]).strip().lower() if data.get("exe") else None
        title = str(data["title_contains"]).strip() if data.get("title_contains") else None
        req_ids = tuple(int(i) for i in (data.get("require_ids") or []))
        req_hashes = {int(k): str(v).strip().lower() for k, v in (data.get("require_hashes") or {}).items()}
        return cls(exe=exe, title_contains=title, require_ids=req_ids, require_hashes=req_hashes)


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def _extract_json_object(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if not text:
        raise ValueError("Empty LLM response; expected ActionBatch JSON object")
    match = _JSON_FENCE_RE.search(text)
    if match:
        text = match.group(1).strip()
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object for ActionBatch, got {type(parsed).__name__}")
    return parsed


@dataclass(frozen=True, slots=True)
class ActionBatch:
    """Speculative verified action bundle matching OPEN_SKYDIVE_BLUEPRINT Section 7B."""

    epoch: int
    mode: Literal["act", "tutor", "done", "ask"]
    speech: str
    preconditions: BatchPreconditions
    actions: tuple[ActionStep, ...]
    raw_json: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, fallback_epoch: int = 0, raw_json: str = "") -> ActionBatch:
        epoch = int(data.get("epoch", fallback_epoch))
        mode_raw = str(data.get("mode", "act")).strip().lower()
        if mode_raw not in ("act", "tutor", "done", "ask"):
            mode_raw = "act"
        speech = str(data.get("speech", "")).strip()
        precond = BatchPreconditions.from_dict(data.get("preconditions"))
        raw_actions = data.get("actions") or []
        if not isinstance(raw_actions, list):
            raise ValueError("ActionBatch.actions must be a list")
        actions = tuple(ActionStep.from_dict(item) for item in raw_actions if isinstance(item, dict))
        return cls(
            epoch=epoch,
            mode=mode_raw,  # type: ignore[arg-type]
            speech=speech,
            preconditions=precond,
            actions=actions,
            raw_json=raw_json,
        )

    @classmethod
    def from_text(cls, raw: str, *, fallback_epoch: int = 0) -> ActionBatch:
        obj = _extract_json_object(raw)
        return cls.from_dict(obj, fallback_epoch=fallback_epoch, raw_json=raw)


class AbortReason(StrEnum):
    """Deterministic causes for bumping the full-duplex execution epoch."""

    DOUBLE_ESC = "double_esc"
    PHYSICAL_MOUSE = "physical_mouse"
    FOCUS_CHANGED = "focus_changed"
    USER_VOICE = "user_voice"
    MANUAL = "manual"


@dataclass(frozen=True, slots=True)
class AbortEvent:
    """Immutable record emitted whenever the epoch advances due to an interrupt."""

    epoch: int
    reason: AbortReason
    triggered_perf_ns: int
    details: str = ""


class EpochClock:
    """Monotonic, thread-safe epoch counter for DuplexGUI-grade cancellation.

    Every physical mouse nudge, double-Esc, user utterance, or focus change
    atomically advances `epoch`. Any in-flight perception or action tagged with
    an older epoch is immediately invalidated.
    """

    def __init__(self, initial: int = 1) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._epoch = initial
        self._last_abort: AbortEvent | None = None

    @property
    def current(self) -> int:
        with self._lock:
            return self._epoch

    def is_current(self, epoch: int) -> bool:
        with self._lock:
            return self._epoch == epoch

    def last_abort(self) -> AbortEvent | None:
        with self._lock:
            return self._last_abort

    def bump(
        self,
        reason: AbortReason,
        details: str = "",
        triggered_perf_ns: int | None = None,
    ) -> AbortEvent:
        ts_ns = time.perf_counter_ns() if triggered_perf_ns is None else triggered_perf_ns
        with self._cond:
            self._epoch += 1
            event = AbortEvent(
                epoch=self._epoch,
                reason=reason,
                triggered_perf_ns=ts_ns,
                details=details,
            )
            self._last_abort = event
            self._cond.notify_all()
            return event

    def wait_for_change(self, since_epoch: int, timeout: float | None = None) -> bool:
        with self._cond:
            if self._epoch != since_epoch:
                return True
            return self._cond.wait_for(lambda: self._epoch != since_epoch, timeout=timeout)
