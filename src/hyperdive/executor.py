"""Speculative verified micro-batch executor with per-step epoch, precondition, and safety guards."""

from __future__ import annotations

from dataclasses import dataclass, field
import time
from typing import Callable, Mapping

from hyperdive.dpi import get_foreground_window_info
from hyperdive.hud import HudOverlay
from hyperdive.input_os import InputDriver, Win32InputDriver
from hyperdive.policy import (
    ConfirmCallback,
    PolicyDecision,
    SafetyPolicy,
    native_confirm_dialog,
)
from hyperdive.protocol import (
    ActionBatch,
    ActionOp,
    ActionStep,
    ActiveWindow,
    ControlMode,
    EpochClock,
    OverlayBox,
    Rect,
    UiNode,
)
from hyperdive.safety import HardwareKillSwitch


@dataclass(slots=True)
class StepOutcome:
    index: int
    op: ActionOp
    status: str  # executed | highlighted_tutor | aborted_epoch | drift | user_denied | blocked | error
    elapsed_ms: float
    detail: str = ""


@dataclass(slots=True)
class BatchExecutionResult:
    epoch: int
    completed: bool
    precondition_ok: bool
    precondition_ms: float
    total_ms: float
    halted_reason: str = ""
    outcomes: list[StepOutcome] = field(default_factory=list)


def verify_preconditions(
    batch: ActionBatch,
    *,
    active_window: ActiveWindow,
    node_map: Mapping[int, UiNode],
    epoch_clock: EpochClock,
) -> tuple[bool, str, float]:
    """Verify epoch, foreground exe/title, required node IDs, and node hashes in <3ms."""
    t0 = time.perf_counter()
    if not epoch_clock.is_current(batch.epoch):
        return (
            False,
            f"stale_epoch (batch={batch.epoch}, current={epoch_clock.current})",
            (time.perf_counter() - t0) * 1000.0,
        )

    pre = batch.preconditions
    if pre.exe and active_window.exe.lower() != pre.exe.lower():
        return (
            False,
            f"exe_mismatch (expected={pre.exe}, actual={active_window.exe})",
            (time.perf_counter() - t0) * 1000.0,
        )

    if pre.title_contains and pre.title_contains.lower() not in active_window.title.lower():
        return (
            False,
            f"title_mismatch (expected substring={pre.title_contains!r}, actual={active_window.title!r})",
            (time.perf_counter() - t0) * 1000.0,
        )

    for req_id in pre.require_ids:
        if req_id not in node_map:
            return (
                False,
                f"missing_node_id ({req_id})",
                (time.perf_counter() - t0) * 1000.0,
            )

    for req_id, expected_hash in pre.require_hashes.items():
        node = node_map.get(req_id)
        if node is None:
            return (
                False,
                f"missing_hashed_node ({req_id})",
                (time.perf_counter() - t0) * 1000.0,
            )
        actual_hash = node.signature()
        if actual_hash != expected_hash.lower():
            return (
                False,
                f"hash_drift (id={req_id}, expected={expected_hash}, actual={actual_hash})",
                (time.perf_counter() - t0) * 1000.0,
            )

    return True, "ok", (time.perf_counter() - t0) * 1000.0


class SpeculativeExecutor:
    """Executes verified multi-step ActionBatches with zero inter-step LLM wait."""

    def __init__(
        self,
        *,
        epoch_clock: EpochClock,
        policy: SafetyPolicy | None = None,
        driver: InputDriver | None = None,
        hud: HudOverlay | None = None,
        killswitch: HardwareKillSwitch | None = None,
        confirm_callback: ConfirmCallback = native_confirm_dialog,
        get_active_window: Callable[[], ActiveWindow] = get_foreground_window_info,
    ) -> None:
        self._clock = epoch_clock
        self._policy = policy or SafetyPolicy()
        self._driver: InputDriver = driver or Win32InputDriver()
        self._hud = hud
        self._killswitch = killswitch
        self._confirm = confirm_callback
        self._get_active_window = get_active_window

    def execute_batch(
        self,
        batch: ActionBatch,
        *,
        node_map: Mapping[int, UiNode],
        active_window: ActiveWindow,
        control_mode: ControlMode = ControlMode.TUTOR,
        wait_for_change_fn: Callable[[], bool] | None = None,
        skip_highlight_sleep: bool = False,
    ) -> BatchExecutionResult:
        t_batch = time.perf_counter()
        ok, pre_reason, pre_ms = verify_preconditions(
            batch,
            active_window=active_window,
            node_map=node_map,
            epoch_clock=self._clock,
        )
        if not ok:
            return BatchExecutionResult(
                epoch=batch.epoch,
                completed=False,
                precondition_ok=False,
                precondition_ms=pre_ms,
                total_ms=(time.perf_counter() - t_batch) * 1000.0,
                halted_reason=pre_reason,
            )

        outcomes: list[StepOutcome] = []
        armed_here = False
        expected_exe = (batch.preconditions.exe or active_window.exe).lower()

        try:
            for idx, step in enumerate(batch.actions):
                t_step = time.perf_counter()

                # 1. Epoch check before every single micro-action (<0.01ms).
                if not self._clock.is_current(batch.epoch):
                    outcomes.append(
                        StepOutcome(
                            index=idx,
                            op=step.op,
                            status="aborted_epoch",
                            elapsed_ms=(time.perf_counter() - t_step) * 1000.0,
                            detail=f"epoch advanced to {self._clock.current}",
                        )
                    )
                    return BatchExecutionResult(
                        epoch=batch.epoch,
                        completed=False,
                        precondition_ok=True,
                        precondition_ms=pre_ms,
                        total_ms=(time.perf_counter() - t_batch) * 1000.0,
                        halted_reason="epoch_interrupted",
                        outcomes=outcomes,
                    )

                # 2. Live window drift check (skipped after an explicit open_app step).
                live_win = active_window
                if idx > 0 and expected_exe and step.op not in (ActionOp.OPEN_APP, ActionOp.DONE, ActionOp.ASK_USER):
                    live_win = self._get_active_window()
                    if live_win.exe and live_win.exe.lower() != expected_exe:
                        outcomes.append(
                            StepOutcome(
                                index=idx,
                                op=step.op,
                                status="drift",
                                elapsed_ms=(time.perf_counter() - t_step) * 1000.0,
                                detail=f"foreground switched to {live_win.exe}",
                            )
                        )
                        return BatchExecutionResult(
                            epoch=batch.epoch,
                            completed=False,
                            precondition_ok=True,
                            precondition_ms=pre_ms,
                            total_ms=(time.perf_counter() - t_batch) * 1000.0,
                            halted_reason=f"window_drift:{live_win.exe}",
                            outcomes=outcomes,
                        )

                target_node = node_map.get(step.id) if step.id is not None else None
                check = self._policy.evaluate(
                    step,
                    target_node=target_node,
                    active_window=live_win,
                    control_mode=control_mode,
                )

                if check.decision == PolicyDecision.BLOCK:
                    outcomes.append(
                        StepOutcome(
                            index=idx,
                            op=step.op,
                            status="blocked",
                            elapsed_ms=(time.perf_counter() - t_step) * 1000.0,
                            detail=check.reason,
                        )
                    )
                    return BatchExecutionResult(
                        epoch=batch.epoch,
                        completed=False,
                        precondition_ok=True,
                        precondition_ms=pre_ms,
                        total_ms=(time.perf_counter() - t_batch) * 1000.0,
                        halted_reason=f"policy_blocked:{check.matched_rule}",
                        outcomes=outcomes,
                    )

                if check.decision == PolicyDecision.HIGHLIGHT_ONLY:
                    self._render_highlight(
                        step,
                        target_node,
                        color_rgb=(0, 229, 255),
                        banner=f"HyperDive TUTOR (Read-Only) | {batch.speech or step.op.value}",
                    )
                    outcomes.append(
                        StepOutcome(
                            index=idx,
                            op=step.op,
                            status="highlighted_tutor",
                            elapsed_ms=(time.perf_counter() - t_step) * 1000.0,
                            detail=check.reason,
                        )
                    )
                    continue

                if check.decision == PolicyDecision.CONFIRM_REQUIRED:
                    # Highlight warning box in amber and disarm mouse guard while user answers dialog.
                    self._render_highlight(
                        step,
                        target_node,
                        color_rgb=(255, 196, 0),
                        banner=f"HyperDive CONFIRM GATE | {check.matched_rule}",
                    )
                    if self._killswitch is not None and armed_here:
                        self._killswitch.disarm()
                        armed_here = False
                    approved = self._confirm(check)
                    if not approved:
                        outcomes.append(
                            StepOutcome(
                                index=idx,
                                op=step.op,
                                status="user_denied",
                                elapsed_ms=(time.perf_counter() - t_step) * 1000.0,
                                detail=check.reason,
                            )
                        )
                        return BatchExecutionResult(
                            epoch=batch.epoch,
                            completed=False,
                            precondition_ok=True,
                            precondition_ms=pre_ms,
                            total_ms=(time.perf_counter() - t_batch) * 1000.0,
                            halted_reason=f"user_denied:{check.matched_rule}",
                            outcomes=outcomes,
                        )
                    # Re-check epoch after user confirmation.
                    if not self._clock.is_current(batch.epoch):
                        outcomes.append(
                            StepOutcome(
                                index=idx,
                                op=step.op,
                                status="aborted_epoch",
                                elapsed_ms=(time.perf_counter() - t_step) * 1000.0,
                                detail="epoch changed during confirmation",
                            )
                        )
                        return BatchExecutionResult(
                            epoch=batch.epoch,
                            completed=False,
                            precondition_ok=True,
                            precondition_ms=pre_ms,
                            total_ms=(time.perf_counter() - t_batch) * 1000.0,
                            halted_reason="epoch_interrupted",
                            outcomes=outcomes,
                        )

                # Arm physical-mouse kill-switch before active OS mutations.
                if (
                    control_mode == ControlMode.CONTROL
                    and step.op
                    not in (ActionOp.HIGHLIGHT, ActionOp.WAIT_UI_CHANGE, ActionOp.DONE, ActionOp.ASK_USER)
                    and self._killswitch is not None
                    and not armed_here
                ):
                    self._killswitch.arm()
                    armed_here = True

                # 3. Execute primitive (catch missing-target / malformed-step errors cleanly without crashing).
                try:
                    detail = self._execute_step(
                        step,
                        target_node=target_node,
                        active_window=live_win,
                        batch=batch,
                        wait_for_change_fn=wait_for_change_fn,
                        skip_highlight_sleep=skip_highlight_sleep,
                    )
                except ValueError as exc:
                    outcomes.append(
                        StepOutcome(
                            index=idx,
                            op=step.op,
                            status="error",
                            elapsed_ms=(time.perf_counter() - t_step) * 1000.0,
                            detail=str(exc),
                        )
                    )
                    return BatchExecutionResult(
                        epoch=batch.epoch,
                        completed=False,
                        precondition_ok=True,
                        precondition_ms=pre_ms,
                        total_ms=(time.perf_counter() - t_batch) * 1000.0,
                        halted_reason=f"step_error:{exc}",
                        outcomes=outcomes,
                    )
                if step.op == ActionOp.OPEN_APP:
                    expected_exe = ""  # Focus intentionally moves to the launched app.

                outcomes.append(
                    StepOutcome(
                        index=idx,
                        op=step.op,
                        status="executed",
                        elapsed_ms=(time.perf_counter() - t_step) * 1000.0,
                        detail=detail,
                    )
                )
        finally:
            if self._killswitch is not None and armed_here:
                self._killswitch.disarm()

        return BatchExecutionResult(
            epoch=batch.epoch,
            completed=True,
            precondition_ok=True,
            precondition_ms=pre_ms,
            total_ms=(time.perf_counter() - t_batch) * 1000.0,
            outcomes=outcomes,
        )

    def _resolve_xy(self, step: ActionStep, node: UiNode | None) -> tuple[int, int]:
        if node is not None:
            return (node.rect.x + node.rect.w // 2, node.rect.y + node.rect.h // 2)
        if step.x is not None and step.y is not None:
            return (step.x, step.y)
        raise ValueError(f"Action '{step.op.value}' requires either a valid target node `id` or `(x, y)`")

    def _render_highlight(
        self,
        step: ActionStep,
        node: UiNode | None,
        *,
        color_rgb: tuple[int, int, int] = (0, 229, 255),
        banner: str = "",
    ) -> None:
        if self._hud is None:
            return
        if node is not None:
            rect = node.rect
            label = step.label or node.name or step.op.value
            badge_id = node.id
        elif step.x is not None and step.y is not None:
            rect = Rect(max(0, step.x - 18), max(0, step.y - 18), 36, 36)
            label = step.label or step.op.value
            badge_id = None
        else:
            self._hud.set_boxes([], banner=banner)
            return

        self._hud.set_boxes(
            [OverlayBox(rect=rect, label=label[:28], badge_id=badge_id, color_rgb=color_rgb, thickness=3)],
            banner=banner,
        )

    def _execute_step(
        self,
        step: ActionStep,
        *,
        target_node: UiNode | None,
        active_window: ActiveWindow,
        batch: ActionBatch,
        wait_for_change_fn: Callable[[], bool] | None,
        skip_highlight_sleep: bool,
    ) -> str:
        if step.op == ActionOp.HIGHLIGHT:
            self._render_highlight(step, target_node, banner=f"HyperDive | {batch.speech or step.label}")
            if not skip_highlight_sleep and step.ms > 0:
                self._clock.wait_for_change(batch.epoch, timeout=step.ms / 1000.0)
            return "highlighted"

        if step.op == ActionOp.CLICK:
            x, y = self._resolve_xy(step, target_node)
            self._driver.click(x, y, button=step.button, clicks=1)
            return f"click({x},{y},{step.button})"

        if step.op == ActionOp.DOUBLE_CLICK:
            x, y = self._resolve_xy(step, target_node)
            self._driver.click(x, y, button=step.button, clicks=2)
            return f"double_click({x},{y})"

        if step.op == ActionOp.RIGHT_CLICK:
            x, y = self._resolve_xy(step, target_node)
            self._driver.click(x, y, button="right", clicks=1)
            return f"right_click({x},{y})"

        if step.op == ActionOp.DRAG:
            if len(step.points) < 2:
                raise ValueError("Action 'drag' requires at least 2 [x, y] points")
            self._driver.drag_path(step.points, button=step.button)
            return f"drag({len(step.points)} pts)"

        if step.op == ActionOp.TYPE:
            if target_node is not None or (step.x is not None and step.y is not None):
                x, y = self._resolve_xy(step, target_node)
                self._driver.click(x, y, button="left", clicks=1)
            self._driver.type_text(step.text)
            return f"type({len(step.text)} chars)"

        if step.op == ActionOp.HOTKEY:
            self._driver.hotkey(step.keys)
            return f"hotkey({'+'.join(step.keys)})"

        if step.op == ActionOp.SCROLL:
            xy: tuple[int, int] | None = None
            if target_node is not None or (step.x is not None and step.y is not None):
                xy = self._resolve_xy(step, target_node)
            elif not active_window.rect.is_empty:
                # Always hover the center of the active window before wheel scrolling so Windows
                # sends MOUSEEVENTF_WHEEL to the active app (NOT the taskbar/terminal under the mouse!).
                xy = (
                    active_window.rect.x + active_window.rect.w // 2,
                    active_window.rect.y + active_window.rect.h // 2,
                )
            horiz = step.direction in ("left", "right")
            try:
                self._driver.scroll(
                    step.delta,
                    x=xy[0] if xy else None,
                    y=xy[1] if xy else None,
                    horizontal=horiz,
                )
            except TypeError:
                # Compatibility with simplified mock drivers whose scroll() omits `horizontal`.
                self._driver.scroll(step.delta, x=xy[0] if xy else None, y=xy[1] if xy else None)
            return f"scroll({step.direction or ('down' if step.delta < 0 else 'up')},{step.delta})"

        if step.op == ActionOp.CLIPBOARD_SET:
            self._driver.clipboard_set(step.text)
            return f"clipboard_set({len(step.text)} chars)"

        if step.op == ActionOp.OPEN_APP:
            self._driver.open_app(step.app)
            return f"open_app({step.app})"

        if step.op == ActionOp.WAIT_UI_CHANGE:
            deadline = time.perf_counter() + (step.timeout_ms / 1000.0)
            while time.perf_counter() < deadline:
                if not self._clock.is_current(batch.epoch):
                    return "wait_interrupted"
                if wait_for_change_fn is not None and wait_for_change_fn():
                    return "ui_changed"
                time.sleep(0.01)
            return "wait_timeout"

        if step.op == ActionOp.DONE:
            return "done"

        if step.op == ActionOp.ASK_USER:
            return f"ask_user:{batch.speech}"

        raise ValueError(f"Unhandled ActionOp: {step.op}")
