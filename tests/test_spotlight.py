"""Tests for native Win32 SpotlightBar (WDA_EXCLUDEFROMCAPTURE + memory hints) and Ctrl+Shift+Space hook."""

from __future__ import annotations

import time

from hyperdive.memory import ProceduralMemory, RecordedStep
from hyperdive.protocol import EpochClock
from hyperdive.safety import KillSwitchStateMachine, VK_SPACE
from hyperdive.spotlight import SpotlightBar, WDA_EXCLUDEFROMCAPTURE


def test_spotlight_bar_affinity_and_instant_memory_hint() -> None:
    mem = ProceduralMemory(":memory:")
    submitted: list[str] = []
    bar = SpotlightBar(on_submit=submitted.append, memory=mem, exclude_from_capture=True)
    try:
        mem.remember_skill(
            goal="Save settings in Chrome",
            exe="chrome.exe",
            steps=[RecordedStep(op="hotkey", keys=("ctrl", "s"))],
        )
        assert "Instant memory replay (~15ms)" in bar.build_hint_text("save settings chrome")
        assert "Enter to run" in bar.build_hint_text("something completely brand new")

        bar.start(timeout=3.0)
        assert bar.hwnd != 0
        assert bar.affinity_applied is True
        assert bar.get_display_affinity() == WDA_EXCLUDEFROMCAPTURE

        bar.show()
        time.sleep(0.05)
        bar.hide()
        time.sleep(0.05)
        assert bar.visible is False
    finally:
        bar.stop()
        mem.close()


def test_ctrl_shift_space_spotlight_hotkey_physical_only() -> None:
    clock = EpochClock(initial=1)
    toggles = {"n": 0}
    sm = KillSwitchStateMachine(clock, on_spotlight_toggle=lambda: toggles.__setitem__("n", toggles["n"] + 1))

    # Injected Ctrl+Shift+Space MUST be rejected!
    sm.on_key_event(0xA2, True, is_injected=True)
    sm.on_key_event(0xA0, True, is_injected=True)
    sm.on_key_event(VK_SPACE, True, is_injected=True)
    assert toggles["n"] == 0

    # Physical Ctrl+Shift+Space triggers toggle once per press (auto-repeat ignored).
    sm.on_key_event(0xA2, True, is_injected=False)
    sm.on_key_event(0xA0, True, is_injected=False)
    sm.on_key_event(VK_SPACE, True, is_injected=False)
    sm.on_key_event(VK_SPACE, True, is_injected=False)  # OS auto-repeat
    assert toggles["n"] == 1
    assert sm.spotlight_toggle_count == 1
