"""Tests for deterministic <5ms local ReflexEngine (ad-skip, modal-dismiss & safety boundaries)."""

from __future__ import annotations

import time
from typing import Literal, Sequence

from hyperdive.executor import SpeculativeExecutor
from hyperdive.protocol import (
    ActiveWindow,
    ControlMode,
    EpochClock,
    Rect,
    ScreenDelta,
    UiNode,
)
from hyperdive.reflex import ReflexConfig, ReflexEngine, ReflexRule


class _RecordingDriver:
    def __init__(self) -> None:
        self.events: list[tuple] = []

    def click(self, x: int, y: int, *, button: Literal["left", "right", "middle"] = "left", clicks: int = 1) -> None:
        self.events.append(("click", x, y, button, clicks))

    def type_text(self, text: str) -> None:
        self.events.append(("type", text))

    def hotkey(self, keys: Sequence[str]) -> None:
        self.events.append(("hotkey", tuple(keys)))

    def scroll(self, delta: int, *, x: int | None = None, y: int | None = None) -> None:
        self.events.append(("scroll", delta))

    def clipboard_set(self, text: str) -> None:
        self.events.append(("clipboard", text))

    def open_app(self, app: str) -> None:
        self.events.append(("open_app", app))


def _delta(win: ActiveWindow, nodes: list[UiNode], epoch: int = 1) -> ScreenDelta:
    return ScreenDelta(
        epoch=epoch,
        ts_ms=1797970000000,
        screen=(1920, 1080),
        active_window=win,
        mode="full",
        added=nodes,
    )


def test_reflex_skips_youtube_ad_ignores_countdown_and_enforces_cooldown() -> None:
    chrome = ActiveWindow("MrBeast - YouTube - Google Chrome", "chrome.exe", Rect(0, 0, 1920, 1020), hwnd=1)
    engine = ReflexEngine(ReflexConfig(skip_ads=True, dismiss_modals=True, cooldown_ms=1500.0))

    # 1. Countdown label "Skip in 5" must NOT trigger!
    countdown = UiNode(10, "Button", "Skip in 5", Rect(1200, 720, 120, 40), src="uia")
    assert engine.find_match(_delta(chrome, [countdown]), now_s=10.0) is None

    # 2. Actionable "Skip" button triggers in <5ms and executes cleanly via SpeculativeExecutor!
    skip_btn = UiNode(11, "Button", "Skip", Rect(1200, 720, 120, 40), src="uia")
    t0 = time.perf_counter()
    match = engine.find_match(_delta(chrome, [skip_btn]), now_s=10.0)
    match_ms = (time.perf_counter() - t0) * 1000.0
    assert match is not None
    assert match.rule.name == "skip_ad"
    assert match_ms < 5.0

    clock = EpochClock(initial=1)
    driver = _RecordingDriver()
    executor = SpeculativeExecutor(
        epoch_clock=clock,
        driver=driver,
        get_active_window=lambda: chrome,
    )
    res = engine.execute_match(
        match,
        epoch=1,
        node_map={11: skip_btn},
        executor=executor,
        control_mode=ControlMode.CONTROL,
        now_s=10.0,
    )
    assert res.executed is True
    assert driver.events == [("click", 1260, 740, "left", 1)]

    # 3. Within cooldown (500ms later), same Skip button is debounced (no double click!).
    assert engine.find_match(_delta(chrome, [skip_btn]), now_s=10.5) is None
    # After cooldown expires (2.0s later), a new Skip button can fire again.
    assert engine.find_match(_delta(chrome, [skip_btn]), now_s=12.0) is not None


def test_reflex_dismisses_benign_modals_and_respects_tutor_mode() -> None:
    edge = ActiveWindow("YouTube - Microsoft Edge", "msedge.exe", Rect(0, 0, 1920, 1020), hwnd=2)
    modal_btn = UiNode(21, "Button", "No thanks", Rect(860, 620, 110, 38), src="uia")
    engine = ReflexEngine()

    match = engine.find_match(_delta(edge, [modal_btn]), now_s=1.0)
    assert match is not None
    assert match.rule.name == "dismiss_modal"

    # In safe Tutor mode, reflex highlights ONLY — zero real OS clicks!
    clock = EpochClock(initial=1)
    driver = _RecordingDriver()
    executor = SpeculativeExecutor(epoch_clock=clock, driver=driver, get_active_window=lambda: edge)
    res = engine.execute_match(
        match,
        epoch=1,
        node_map={21: modal_btn},
        executor=executor,
        control_mode=ControlMode.TUTOR,
        now_s=1.0,
    )
    assert res.matched is True
    assert res.executed is False
    assert driver.events == []


def test_reflex_safety_blocks_top_chrome_close_sensitive_windows_and_disguised_pay_buttons() -> None:
    chrome = ActiveWindow("YouTube - Google Chrome", "chrome.exe", Rect(0, 0, 1920, 1020), hwnd=3)
    engine = ReflexEngine(
        ReflexConfig(
            skip_ads=True,
            dismiss_modals=True,
            custom_rules=(
                ReflexRule(
                    name="custom_test",
                    category="custom",
                    exact_labels=frozenset({"skip & pay now"}),
                ),
            ),
        )
    )

    # 1. Top window/tab chrome buttons (y < 95) are NEVER clicked!
    tab_close = UiNode(1, "Button", "Close", Rect(1863, 0, 57, 50), src="uia")
    tab_skip = UiNode(2, "Button", "Skip", Rect(320, 20, 60, 30), src="uia")
    assert engine.find_match(_delta(chrome, [tab_close, tab_skip]), now_s=1.0) is None

    # 2. Bare "Close" even inside page content is NEVER auto-clicked (too ambiguous).
    bare_close = UiNode(3, "Button", "Close", Rect(900, 500, 80, 32), src="uia")
    assert engine.find_match(_delta(chrome, [bare_close]), now_s=1.0) is None

    # 3. Sensitive windows (1Password / InPrivate / Online Banking) are completely excluded.
    bank = ActiveWindow("Online Banking - Google Chrome", "chrome.exe", Rect(0, 0, 1920, 1020), hwnd=4)
    no_thanks = UiNode(4, "Button", "No thanks", Rect(900, 500, 100, 36), src="uia")
    assert engine.find_match(_delta(bank, [no_thanks]), now_s=1.0) is None

    # 4. Disguised irreversible button ("Skip & Pay now") is blocked by hardcoded SafetyPolicy!
    disguised_pay = UiNode(5, "Button", "Skip & Pay now", Rect(900, 500, 140, 38), src="uia")
    assert engine.find_match(_delta(chrome, [disguised_pay]), now_s=1.0) is None
