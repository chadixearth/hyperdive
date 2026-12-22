"""Unit tests for SpeculativeExecutor: micro-batches, drift/epoch aborts, Tutor mode, and Confirm Gate."""

from __future__ import annotations

from typing import Literal, Sequence

from hyperdive.executor import SpeculativeExecutor
from hyperdive.protocol import (
    AbortReason,
    ActionBatch,
    ActionOp,
    ActionStep,
    ActiveWindow,
    BatchPreconditions,
    ControlMode,
    EpochClock,
    Rect,
    UiNode,
)


class _RecordingDriver:
    def __init__(self, on_action=None) -> None:
        self.events: list[tuple] = []
        self._on_action = on_action

    def click(self, x: int, y: int, *, button: Literal["left", "right", "middle"] = "left", clicks: int = 1) -> None:
        self.events.append(("click", x, y, button, clicks))
        if self._on_action:
            self._on_action(len(self.events))

    def drag_path(self, points, *, button: Literal["left", "right", "middle"] = "left", **_kw) -> None:
        self.events.append(("drag", tuple(points), button))
        if self._on_action:
            self._on_action(len(self.events))

    def type_text(self, text: str) -> None:
        self.events.append(("type", text))
        if self._on_action:
            self._on_action(len(self.events))

    def hotkey(self, keys: Sequence[str]) -> None:
        self.events.append(("hotkey", tuple(keys)))

    def scroll(self, delta: int, *, x: int | None = None, y: int | None = None) -> None:
        self.events.append(("scroll", delta, x, y))

    def clipboard_set(self, text: str) -> None:
        self.events.append(("clipboard", text))

    def open_app(self, app: str) -> None:
        self.events.append(("open_app", app))


def _fixture():
    win = ActiveWindow("Settings — Chrome", "chrome.exe", Rect(0, 0, 1920, 1040), hwnd=55)
    n1 = UiNode(10, "Edit", "Search", Rect(200, 100, 300, 30), src="uia")
    n2 = UiNode(11, "Button", "Save changes", Rect(600, 400, 120, 36), src="uia")
    n_del = UiNode(12, "Button", "Delete account", Rect(600, 460, 140, 36), src="uia")
    return win, {10: n1, 11: n2, 12: n_del}


def test_speculative_micro_batch_executes_all_steps_in_control_mode() -> None:
    win, nodes = _fixture()
    clock = EpochClock(initial=3)
    driver = _RecordingDriver()
    ex = SpeculativeExecutor(
        epoch_clock=clock,
        driver=driver,
        get_active_window=lambda: win,
    )
    batch = ActionBatch(
        epoch=3,
        mode="act",
        speech="Search and save.",
        preconditions=BatchPreconditions(
            exe="chrome.exe",
            require_ids=(10, 11),
            require_hashes={10: nodes[10].signature(), 11: nodes[11].signature()},
        ),
        actions=(
            ActionStep(op=ActionOp.HIGHLIGHT, id=10, label="Search", ms=0),
            ActionStep(op=ActionOp.CLICK, id=10),
            ActionStep(op=ActionOp.TYPE, text="dark mode"),
            ActionStep(op=ActionOp.CLICK, id=11),
        ),
    )

    res = ex.execute_batch(
        batch,
        node_map=nodes,
        active_window=win,
        control_mode=ControlMode.CONTROL,
        skip_highlight_sleep=True,
    )
    assert res.completed
    assert res.precondition_ok
    assert driver.events == [
        ("click", 350, 115, "left", 1),
        ("type", "dark mode"),
        ("click", 660, 418, "left", 1),
    ]


def test_tutor_mode_executes_zero_os_inputs() -> None:
    win, nodes = _fixture()
    clock = EpochClock(initial=1)
    driver = _RecordingDriver()
    ex = SpeculativeExecutor(epoch_clock=clock, driver=driver, get_active_window=lambda: win)
    batch = ActionBatch(
        epoch=1,
        mode="act",
        speech="Click Save.",
        preconditions=BatchPreconditions(exe="chrome.exe", require_ids=(11,)),
        actions=(ActionStep(op=ActionOp.CLICK, id=11), ActionStep(op=ActionOp.TYPE, text="hi")),
    )

    res = ex.execute_batch(batch, node_map=nodes, active_window=win, control_mode=ControlMode.TUTOR)
    assert res.completed
    assert driver.events == []
    assert [o.status for o in res.outcomes] == ["highlighted_tutor", "highlighted_tutor"]


def test_precondition_hash_drift_halts_before_first_click() -> None:
    win, nodes = _fixture()
    clock = EpochClock(initial=1)
    driver = _RecordingDriver()
    ex = SpeculativeExecutor(epoch_clock=clock, driver=driver, get_active_window=lambda: win)
    batch = ActionBatch(
        epoch=1,
        mode="act",
        speech="Click Save.",
        preconditions=BatchPreconditions(exe="chrome.exe", require_hashes={11: "deadbeef"}),
        actions=(ActionStep(op=ActionOp.CLICK, id=11),),
    )

    res = ex.execute_batch(batch, node_map=nodes, active_window=win, control_mode=ControlMode.CONTROL)
    assert not res.completed
    assert not res.precondition_ok
    assert res.halted_reason.startswith("hash_drift")
    assert driver.events == []


def test_mid_batch_epoch_bump_prevents_ghost_clicks() -> None:
    win, nodes = _fixture()
    clock = EpochClock(initial=8)

    def interrupt_after_first_action(count: int) -> None:
        if count == 1:
            clock.bump(AbortReason.PHYSICAL_MOUSE, details="user moved mouse mid-batch")

    driver = _RecordingDriver(on_action=interrupt_after_first_action)
    ex = SpeculativeExecutor(epoch_clock=clock, driver=driver, get_active_window=lambda: win)
    batch = ActionBatch(
        epoch=8,
        mode="act",
        speech="Click, type, save.",
        preconditions=BatchPreconditions(exe="chrome.exe", require_ids=(10, 11)),
        actions=(
            ActionStep(op=ActionOp.CLICK, id=10),
            ActionStep(op=ActionOp.TYPE, text="should never type"),
            ActionStep(op=ActionOp.CLICK, id=11),
        ),
    )

    res = ex.execute_batch(batch, node_map=nodes, active_window=win, control_mode=ControlMode.CONTROL)
    assert not res.completed
    assert res.halted_reason == "epoch_interrupted"
    assert len(driver.events) == 1  # Zero ghost actions after epoch bump!


def test_confirm_gate_blocks_denied_irreversible_click_and_allows_approved() -> None:
    win, nodes = _fixture()
    clock = EpochClock(initial=4)
    driver = _RecordingDriver()

    batch = ActionBatch(
        epoch=4,
        mode="act",
        speech="Delete account.",
        preconditions=BatchPreconditions(exe="chrome.exe", require_ids=(12,)),
        actions=(ActionStep(op=ActionOp.CLICK, id=12),),
    )

    # Denied -> 0 clicks
    ex_deny = SpeculativeExecutor(
        epoch_clock=clock,
        driver=driver,
        confirm_callback=lambda _r: False,
        get_active_window=lambda: win,
    )
    r_deny = ex_deny.execute_batch(batch, node_map=nodes, active_window=win, control_mode=ControlMode.CONTROL)
    assert not r_deny.completed
    assert r_deny.halted_reason == "user_denied:keyword:delete"
    assert driver.events == []

    # Approved -> executes click
    ex_allow = SpeculativeExecutor(
        epoch_clock=clock,
        driver=driver,
        confirm_callback=lambda _r: True,
        get_active_window=lambda: win,
    )
    r_allow = ex_allow.execute_batch(batch, node_map=nodes, active_window=win, control_mode=ControlMode.CONTROL)
    assert r_allow.completed
    assert len(driver.events) == 1


def test_drag_path_executes_in_control_mode_and_is_highlighted_in_tutor_mode() -> None:
    paint_win = ActiveWindow("Untitled - Paint", "mspaint.exe", Rect(100, 60, 1200, 800), hwnd=77)
    clock = EpochClock(initial=1)
    driver = _RecordingDriver()
    ex = SpeculativeExecutor(epoch_clock=clock, driver=driver, get_active_window=lambda: paint_win)
    batch = ActionBatch.from_dict(
        {
            "epoch": 1,
            "mode": "act",
            "speech": "Draw stroke.",
            "preconditions": {"exe": "mspaint.exe"},
            "actions": [{"op": "drag", "points": [[400, 300], [500, 400], [600, 300]]}],
        }
    )

    r_tutor = ex.execute_batch(batch, node_map={}, active_window=paint_win, control_mode=ControlMode.TUTOR)
    assert r_tutor.completed is True
    assert r_tutor.outcomes[0].status == "highlighted_tutor"
    assert driver.events == []

    r_ctrl = ex.execute_batch(batch, node_map={}, active_window=paint_win, control_mode=ControlMode.CONTROL)
    assert r_ctrl.completed is True
    assert driver.events == [("drag", ((400, 300), (500, 400), (600, 300)), "left")]

    # Geometric shape shorthand (circle + smile) generates smooth multi-point strokes automatically!
    shape_batch = ActionBatch.from_dict(
        {
            "epoch": 1,
            "mode": "act",
            "speech": "Draw face.",
            "actions": [
                {"op": "drag", "shape": "circle", "x": 700, "y": 420, "radius": 45},
                {"op": "drag", "shape": "smile", "x": 700, "y": 430, "radius": 20},
            ],
        }
    )
    assert len(shape_batch.actions[0].points) == 25
    assert len(shape_batch.actions[1].points) == 13
    r_shape = ex.execute_batch(shape_batch, node_map={}, active_window=paint_win, control_mode=ControlMode.CONTROL)
    assert r_shape.completed is True

    # Missing target node returns structured halted_reason instead of crashing with uncaught ValueError.
    bad_click = ActionBatch.from_dict({"epoch": 1, "actions": [{"op": "click", "id": 999}]})
    r_bad = ex.execute_batch(bad_click, node_map={}, active_window=paint_win, control_mode=ControlMode.CONTROL)
    assert r_bad.completed is False
    assert r_bad.halted_reason.startswith("step_error:")
