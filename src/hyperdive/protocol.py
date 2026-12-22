"""Core protocol data models and atomic epoch controller for HyperDive."""

from __future__ import annotations

import json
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
