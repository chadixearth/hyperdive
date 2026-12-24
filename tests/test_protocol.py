"""Unit tests for protocol schemas, Rect math, and EpochClock concurrency."""

from __future__ import annotations

import json
import threading
import time

from hyperdive.protocol import (
    AbortReason,
    ActionOp,
    ActionStep,
    ActiveWindow,
    EpochClock,
    Rect,
    ScreenDelta,
    UiNode,
)


def test_rect_operations_clip_and_union() -> None:
    r = Rect.from_ltrb(-20, 10, 120, 60)
    assert r == Rect(-20, 10, 140, 50)
    assert r.clip(100, 50) == Rect(0, 10, 100, 40)

    a = Rect(10, 20, 30, 40)
    b = Rect(35, 50, 20, 20)
    assert a.intersects(b)
    assert a.union(b) == Rect(10, 20, 45, 50)


def test_screen_delta_matches_blueprint_schema() -> None:
    delta = ScreenDelta(
        epoch=42,
        ts_ms=1797950123456,
        screen=(1920, 1080),
        active_window=ActiveWindow(
            title="Settings — Chrome",
            exe="chrome.exe",
            rect=Rect(0, 0, 1920, 1040),
            hwnd=12345,
        ),
        mode="diff",
        added=[
            UiNode(id=14, role="Button", name="Save changes", rect=Rect(1410, 880, 132, 38), src="uia"),
            UiNode(
                id=15,
                role="Edit",
                name="API Key",
                rect=Rect(420, 310, 560, 36),
                src="uia",
                sensitive=True,
                focused=True,
            ),
        ],
        removed=[9, 10],
        focused_id=15,
        visual_patch_attached=False,
    )

    parsed = json.loads(delta.to_json())
    assert parsed == {
        "epoch": 42,
        "ts_ms": 1797950123456,
        "screen": [1920, 1080],
        "active_window": {
            "title": "Settings — Chrome",
            "exe": "chrome.exe",
            "rect": [0, 0, 1920, 1040],
        },
        "mode": "diff",
        "added": [
            {"id": 14, "role": "Button", "name": "Save changes", "rect": [1410, 880, 132, 38], "src": "uia"},
            {
                "id": 15,
                "role": "Edit",
                "name": "API Key",
                "rect": [420, 310, 560, 36],
                "src": "uia",
                "sensitive": True,
            },
        ],
        "removed": [9, 10],
        "focused_id": 15,
        "visual_patch_attached": False,
    }


def test_epoch_clock_monotonic_and_wakes_waiter_fast() -> None:
    clock = EpochClock(initial=1)
    assert clock.current == 1
    assert clock.is_current(1)

    woken_ns: list[int] = []

    def waiter() -> None:
        changed = clock.wait_for_change(1, timeout=1.0)
        if changed:
            woken_ns.append(time.perf_counter_ns())

    t = threading.Thread(target=waiter)
    t.start()
    time.sleep(0.01)

    evt = clock.bump(AbortReason.DOUBLE_ESC, details="unit-test")
    t.join(timeout=1.0)

    assert evt.epoch == 2
    assert evt.reason == AbortReason.DOUBLE_ESC
    assert not clock.is_current(1)
    assert clock.is_current(2)
    assert clock.last_abort() == evt
    assert len(woken_ns) == 1
    wake_ms = (woken_ns[0] - evt.triggered_perf_ns) / 1_000_000.0
    assert wake_ms < 20.0


def test_action_step_normalizes_scroll_direction_keys_and_llm_synonyms() -> None:
    s1 = ActionStep.from_dict({"op": "scroll", "direction": "down", "amount": 8})
    assert s1.op == ActionOp.SCROLL and s1.delta == -8 and s1.direction == "down"

    s2 = ActionStep.from_dict({"op": "scroll_up", "amount": 4})
    assert s2.op == ActionOp.SCROLL and s2.delta == 4 and s2.direction == "up"

    s3 = ActionStep.from_dict({"op": "scroll", "delta": -600})
    assert s3.op == ActionOp.SCROLL and s3.delta == -6

    s4 = ActionStep.from_dict({"op": "press", "key": "PageDown"})
    assert s4.op == ActionOp.HOTKEY and s4.keys == ("pagedown",)

    s5 = ActionStep.from_dict({"op": "hotkey", "keys": "ctrl+shift+t"})
    assert s5.op == ActionOp.HOTKEY and s5.keys == ("ctrl", "shift", "t")

    s6 = ActionStep.from_dict({"op": "write", "value": "hello"})
    assert s6.op == ActionOp.TYPE and s6.text == "hello"

    s7 = ActionStep.from_dict({"op": "click", "target": "Subscribe"})
    assert s7.op == ActionOp.CLICK and s7.label == "Subscribe"

    s8 = ActionStep.from_dict({"op": "open", "url": "https://youtube.com"})
    assert s8.op == ActionOp.OPEN_APP and s8.app == "https://youtube.com"
