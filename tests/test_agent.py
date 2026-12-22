"""End-to-end AgentLoop tests covering multi-turn observe->plan->execute->done and mode toggling."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal, Sequence

import httpx

from hyperdive.agent import AgentLoop
from hyperdive.brain import BrainRouter
from hyperdive.config import ResolvedProvider
from hyperdive.memory import ProceduralMemory
from hyperdive.protocol import (
    ActiveWindow,
    ControlMode,
    EpochClock,
    Rect,
    ScreenDelta,
    UiNode,
)


@dataclass
class _FakeStep:
    delta: ScreenDelta


class _FakeUia:
    _events = None


class _FakePerception:
    def __init__(self) -> None:
        self.clock = EpochClock(initial=1)
        self.hud = None
        self.killswitch = None
        self.uia = _FakeUia()
        self.step_calls = 0

    def step(self, *, force_full: bool = False, update_hud: bool = False) -> _FakeStep:
        self.step_calls += 1
        win = ActiveWindow("Settings — Chrome", "chrome.exe", Rect(0, 0, 1920, 1040), hwnd=10)
        n1 = UiNode(14, "Button", "Save changes", Rect(400, 300, 120, 36), src="uia")
        return _FakeStep(
            delta=ScreenDelta(
                epoch=self.clock.current,
                ts_ms=1797950123456,
                screen=(1920, 1080),
                active_window=win,
                mode="full" if force_full else "diff",
                added=[n1] if force_full else [],
            )
        )

    def close(self) -> None:
        pass


class _RecordingDriver:
    def __init__(self) -> None:
        self.actions: list[tuple] = []

    def click(self, x: int, y: int, *, button: Literal["left", "right", "middle"] = "left", clicks: int = 1) -> None:
        self.actions.append(("click", x, y, button, clicks))

    def type_text(self, text: str) -> None:
        self.actions.append(("type", text))

    def hotkey(self, keys: Sequence[str]) -> None:
        self.actions.append(("hotkey", tuple(keys)))

    def scroll(self, delta: int, *, x: int | None = None, y: int | None = None) -> None:
        self.actions.append(("scroll", delta))

    def clipboard_set(self, text: str) -> None:
        self.actions.append(("clipboard", text))

    def open_app(self, app: str) -> None:
        self.actions.append(("open_app", app))


def test_agent_loop_runs_two_turns_and_completes_with_mode_toggle() -> None:
    perception = _FakePerception()
    driver = _RecordingDriver()
    turn_counter = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        turn_counter["n"] += 1
        if turn_counter["n"] == 1:
            payload = {
                "epoch": 1,
                "mode": "act",
                "speech": "Clicking Save changes.",
                "preconditions": {"exe": "chrome.exe", "require_ids": [14]},
                "actions": [
                    {"op": "highlight", "id": 14, "label": "Save", "ms": 0},
                    {"op": "click", "id": 14, "button": "left"},
                ],
            }
        else:
            payload = {
                "epoch": 1,
                "mode": "done",
                "speech": "Settings saved.",
                "preconditions": {},
                "actions": [{"op": "done"}],
            }
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': json.dumps(payload)}}]})}\n\n"
            "data: [DONE]\n\n"
        ).encode("utf-8")
        return httpx.Response(200, content=sse)

    prov = ResolvedProvider(
        name="deepseek",
        api_style="openai",
        base_url="https://mock.local/v1",
        fast_model="deepseek-chat",
        slow_model="deepseek-reasoner",
        api_key_env=None,
    )
    brain = BrainRouter(prov, epoch_clock=perception.clock, transport=httpx.MockTransport(handler))
    fake_win = ActiveWindow("Settings — Chrome", "chrome.exe", Rect(0, 0, 1920, 1040), hwnd=10)
    agent = AgentLoop(
        brain=brain,
        perception=perception,  # type: ignore[arg-type]
        control_mode=ControlMode.TUTOR,
        driver=driver,
        enable_hud=False,
        enable_killswitch=False,
        get_active_window=lambda: fake_win,
        memory=ProceduralMemory(":memory:"),
    )
    try:
        # Starts in safe Tutor Mode by default; physical toggle switches to Control Mode.
        assert agent.control_mode == ControlMode.TUTOR
        assert agent.toggle_control_mode() == ControlMode.CONTROL
        assert agent.control_mode == ControlMode.CONTROL

        report = agent.run_goal("Save settings", max_turns=4, verbose=False)
        assert report.status == "done"
        assert report.final_message == "Settings saved."
        assert len(report.turns) == 2
        assert driver.actions == [("click", 460, 318, "left", 1)]
        assert turn_counter["n"] == 2

        # Second identical run replays directly from ProceduralMemory with ZERO LLM calls!
        report2 = agent.run_goal("Save settings", max_turns=4, verbose=False)
        assert report2.status == "done"
        assert report2.provider == "memory"
        assert len(report2.turns) == 1
        assert report2.turns[0].tier_used == "memory"
        assert turn_counter["n"] == 2  # LLM was NOT called!
        assert len(driver.actions) == 2
    finally:
        agent.close()
