"""Unit tests for KillSwitchStateMachine (double-Esc, physical mouse takeover, injected filtering)."""

from __future__ import annotations

from hyperdive.protocol import AbortReason, EpochClock
from hyperdive.safety import KillSwitchStateMachine, VK_A, VK_ESCAPE


def test_double_esc_triggers_within_window_and_ignores_key_repeat() -> None:
    clock = EpochClock(initial=1)
    sm = KillSwitchStateMachine(clock, double_esc_window_ms=500.0)

    # First press + OS auto-repeat while held -> must NOT trigger
    assert sm.on_key_event(VK_ESCAPE, is_down=True, is_injected=False, now_ns=1_000_000_000) is None
    assert sm.on_key_event(VK_ESCAPE, is_down=True, is_injected=False, now_ns=1_100_000_000) is None
    assert sm.on_key_event(VK_ESCAPE, is_down=False, is_injected=False, now_ns=1_150_000_000) is None
    assert clock.current == 1

    # Second distinct press 250ms after first down -> MUST trigger
    evt = sm.on_key_event(VK_ESCAPE, is_down=True, is_injected=False, now_ns=1_250_000_000)
    assert evt is not None
    assert evt.reason == AbortReason.DOUBLE_ESC
    assert evt.epoch == 2


def test_double_esc_outside_window_does_not_trigger() -> None:
    clock = EpochClock(initial=1)
    sm = KillSwitchStateMachine(clock, double_esc_window_ms=500.0)

    assert sm.on_key_event(VK_ESCAPE, True, False, now_ns=1_000_000_000) is None
    assert sm.on_key_event(VK_ESCAPE, False, False, now_ns=1_050_000_000) is None
    # 600ms later -> outside 500ms window
    assert sm.on_key_event(VK_ESCAPE, True, False, now_ns=1_600_000_000) is None
    assert clock.current == 1


def test_injected_events_never_trigger_abort() -> None:
    clock = EpochClock(initial=1)
    sm = KillSwitchStateMachine(clock, double_esc_window_ms=500.0, mouse_threshold_px=35.0)
    sm.arm(anchor_pos=(100, 100))

    assert sm.on_key_event(VK_ESCAPE, True, is_injected=True, now_ns=1_000_000_000) is None
    assert sm.on_key_event(VK_ESCAPE, False, is_injected=True, now_ns=1_050_000_000) is None
    assert sm.on_key_event(VK_ESCAPE, True, is_injected=True, now_ns=1_100_000_000) is None
    assert sm.on_mouse_move(500, 500, is_injected=True, now_ns=1_120_000_000) is None
    assert clock.current == 1
    assert sm.armed


def test_physical_mouse_takeover_triggers_only_when_armed_and_over_threshold() -> None:
    clock = EpochClock(initial=1)
    sm = KillSwitchStateMachine(clock, mouse_threshold_px=35.0)

    # Disarmed: big mouse moves do nothing
    assert sm.on_mouse_move(800, 800, is_injected=False, now_ns=1_000_000_000) is None
    assert clock.current == 1

    # Armed: move 20px (<= 35px) does nothing
    sm.arm(anchor_pos=(500, 500))
    assert sm.on_mouse_move(520, 500, is_injected=False, now_ns=2_000_000_000) is None
    assert clock.current == 1
    assert sm.armed

    # Move 40px (> 35px) triggers PHYSICAL_MOUSE abort and disarms
    evt = sm.on_mouse_move(540, 500, is_injected=False, now_ns=2_010_000_000)
    assert evt is not None
    assert evt.reason == AbortReason.PHYSICAL_MOUSE
    assert evt.epoch == 2
    assert not sm.armed


def test_injected_mouse_move_updates_anchor_preventing_1px_false_abort() -> None:
    clock = EpochClock(initial=1)
    sm = KillSwitchStateMachine(clock, mouse_threshold_px=35.0)
    sm.arm(anchor_pos=(100, 100))

    # Agent's own SendInput jumps cursor to (1200, 700)
    assert sm.on_mouse_move(1200, 700, is_injected=True, now_ns=1_000_000_000) is None
    assert clock.current == 1

    # 2px physical touchpad jitter near (1200, 700) MUST NOT false-trigger!
    assert sm.on_mouse_move(1202, 701, is_injected=False, now_ns=1_010_000_000) is None
    assert clock.current == 1
    assert sm.armed

    # Real >35px physical human takeover from (1200, 700) DOES trigger immediately!
    evt = sm.on_mouse_move(1250, 700, is_injected=False, now_ns=1_020_000_000)
    assert evt is not None
    assert evt.reason == AbortReason.PHYSICAL_MOUSE
    assert clock.current == 2


def test_ctrl_shift_a_mode_toggle_accepts_physical_and_rejects_injected() -> None:
    clock = EpochClock(initial=1)
    toggles: list[int] = []
    sm = KillSwitchStateMachine(clock, on_mode_toggle=lambda: toggles.append(1))

    # Synthetic LLM-injected Ctrl+Shift+A MUST be ignored!
    sm.on_key_event(0xA2, True, is_injected=True)
    sm.on_key_event(0xA0, True, is_injected=True)
    sm.on_key_event(VK_A, True, is_injected=True)
    sm.on_key_event(VK_A, False, is_injected=True)
    assert toggles == []
    assert sm.mode_toggle_count == 0

    # Physical Ctrl+Shift+A fires exactly once (ignoring auto-repeat while held)
    sm.on_key_event(0xA2, True, is_injected=False)
    sm.on_key_event(0xA0, True, is_injected=False)
    sm.on_key_event(VK_A, True, is_injected=False)
    sm.on_key_event(VK_A, True, is_injected=False)  # auto-repeat
    sm.on_key_event(VK_A, False, is_injected=False)
    sm.on_key_event(0xA0, False, is_injected=False)
    sm.on_key_event(0xA2, False, is_injected=False)
    assert len(toggles) == 1
    assert sm.mode_toggle_count == 1

