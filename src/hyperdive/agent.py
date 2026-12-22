"""Phase 2 end-to-end desktop AgentLoop combining PerceptionEngine, BrainRouter, Executor & Safety."""

from __future__ import annotations

from dataclasses import dataclass, field
import threading
import time

from hyperdive.brain import BrainResponse, BrainRouter, BrainTier
from hyperdive.engine import PerceptionEngine
from hyperdive.executor import BatchExecutionResult, SpeculativeExecutor
from hyperdive.input_os import InputDriver, Win32InputDriver
from hyperdive.policy import ConfirmCallback, SafetyPolicy, native_confirm_dialog
from hyperdive.protocol import ActionOp, ControlMode, UiNode


@dataclass(slots=True)
class TurnRecord:
    turn: int
    epoch: int
    tier_used: str
    model: str
    ttfa_ms: float
    llm_total_ms: float
    speech: str
    execution: BatchExecutionResult | None
    error: str = ""


@dataclass(slots=True)
class AgentRunReport:
    goal: str
    provider: str
    status: str  # done | ask_user | aborted | max_turns | error
    control_mode: ControlMode
    turns: list[TurnRecord] = field(default_factory=list)
    final_message: str = ""


class AgentLoop:
    """Full Phase 2 observe -> plan -> verify -> execute loop (starts in Tutor Mode by default)."""

    def __init__(
        self,
        *,
        brain: BrainRouter,
        perception: PerceptionEngine | None = None,
        control_mode: ControlMode = ControlMode.TUTOR,
        driver: InputDriver | None = None,
        policy: SafetyPolicy | None = None,
        confirm_callback: ConfirmCallback = native_confirm_dialog,
        enable_hud: bool = True,
        enable_killswitch: bool = True,
        get_active_window=None,
    ) -> None:
        self._owns_perception = perception is None
        self.perception = perception or PerceptionEngine(
            enable_hud=enable_hud,
            enable_killswitch=enable_killswitch,
            enable_ocr=True,
        )
        self.brain = brain
        self._mode_lock = threading.Lock()
        self._control_mode = control_mode
        self._node_map: dict[int, UiNode] = {}

        # Wire physical-only Ctrl+Shift+A toggle into the OS LL keyboard hook if active.
        if self.perception.killswitch is not None:
            self.perception.killswitch._mode_toggle_callback = self.toggle_control_mode

        exec_kwargs: dict = dict(
            epoch_clock=self.perception.clock,
            policy=policy or SafetyPolicy(),
            driver=driver or Win32InputDriver(),
            hud=self.perception.hud,
            killswitch=self.perception.killswitch,
            confirm_callback=confirm_callback,
        )
        if get_active_window is not None:
            exec_kwargs["get_active_window"] = get_active_window
        self.executor = SpeculativeExecutor(**exec_kwargs)

    @property
    def control_mode(self) -> ControlMode:
        with self._mode_lock:
            return self._control_mode

    def toggle_control_mode(self) -> ControlMode:
        """Toggle between read-only TUTOR mode and active CONTROL mode (physical Ctrl+Shift+A)."""
        with self._mode_lock:
            self._control_mode = (
                ControlMode.CONTROL if self._control_mode == ControlMode.TUTOR else ControlMode.TUTOR
            )
            new_mode = self._control_mode
        if self.perception.hud is not None:
            self.perception.hud.set_boxes(
                [],
                banner=f"HyperDive {new_mode.value.upper()} MODE (Ctrl+Shift+A to toggle | 2x Esc abort)",
            )
        return new_mode

    def _update_node_map(self, step_delta) -> dict[int, str]:
        if step_delta.mode == "full":
            self._node_map.clear()
        for rem_id in step_delta.removed:
            self._node_map.pop(rem_id, None)
        for node in step_delta.added:
            self._node_map[node.id] = node
        return {nid: node.signature() for nid, node in self._node_map.items()}

    def run_goal(
        self,
        goal: str,
        *,
        max_turns: int = 8,
        tier: BrainTier = "auto",
        verbose: bool = True,
    ) -> AgentRunReport:
        history: list[str] = []
        turns: list[TurnRecord] = []
        consecutive_failures = 0
        start_epoch = self.perception.clock.current

        for turn in range(1, max_turns + 1):
            if self.perception.clock.current != start_epoch and turn > 1:
                abort = self.perception.clock.last_abort()
                if abort is not None:
                    return AgentRunReport(
                        goal=goal,
                        provider=self.brain.provider.name,
                        status="aborted",
                        control_mode=self.control_mode,
                        turns=turns,
                        final_message=f"Aborted by {abort.reason.value}: {abort.details}",
                    )

            step = self.perception.step(force_full=(turn == 1), update_hud=False)
            node_hashes = self._update_node_map(step.delta)
            turn_epoch = step.delta.epoch

            resp: BrainResponse = self.brain.plan_batch(
                goal=goal,
                delta=step.delta,
                history=history,
                node_hashes=node_hashes,
                tier=tier,
                consecutive_failures=consecutive_failures,
            )

            if resp.cancelled:
                abort = self.perception.clock.last_abort()
                return AgentRunReport(
                    goal=goal,
                    provider=self.brain.provider.name,
                    status="aborted",
                    control_mode=self.control_mode,
                    turns=turns,
                    final_message=f"Cancelled mid-stream ({abort.reason.value if abort else 'epoch'})",
                )

            if resp.error or resp.batch is None:
                consecutive_failures += 1
                turns.append(
                    TurnRecord(
                        turn=turn,
                        epoch=turn_epoch,
                        tier_used=resp.tier_used,
                        model=resp.model,
                        ttfa_ms=resp.ttfa_ms,
                        llm_total_ms=resp.total_ms,
                        speech="",
                        execution=None,
                        error=resp.error or "No ActionBatch returned",
                    )
                )
                history.append(f"turn {turn} error: {resp.error}")
                if consecutive_failures >= 3:
                    return AgentRunReport(
                        goal=goal,
                        provider=self.brain.provider.name,
                        status="error",
                        control_mode=self.control_mode,
                        turns=turns,
                        final_message=resp.error,
                    )
                continue

            batch = resp.batch
            if verbose:
                print(
                    f"[Turn {turn} | {resp.tier_used}:{resp.model} | TTFA {resp.ttfa_ms:.0f}ms | "
                    f"{self.control_mode.value.upper()}] {batch.speech or '(no speech)'}"
                )

            if batch.mode == "done" or (len(batch.actions) == 1 and batch.actions[0].op == ActionOp.DONE):
                turns.append(
                    TurnRecord(
                        turn=turn,
                        epoch=turn_epoch,
                        tier_used=resp.tier_used,
                        model=resp.model,
                        ttfa_ms=resp.ttfa_ms,
                        llm_total_ms=resp.total_ms,
                        speech=batch.speech,
                        execution=None,
                    )
                )
                return AgentRunReport(
                    goal=goal,
                    provider=self.brain.provider.name,
                    status="done",
                    control_mode=self.control_mode,
                    turns=turns,
                    final_message=batch.speech or "Goal completed.",
                )

            if batch.mode == "ask":
                turns.append(
                    TurnRecord(
                        turn=turn,
                        epoch=turn_epoch,
                        tier_used=resp.tier_used,
                        model=resp.model,
                        ttfa_ms=resp.ttfa_ms,
                        llm_total_ms=resp.total_ms,
                        speech=batch.speech,
                        execution=None,
                    )
                )
                return AgentRunReport(
                    goal=goal,
                    provider=self.brain.provider.name,
                    status="ask_user",
                    control_mode=self.control_mode,
                    turns=turns,
                    final_message=batch.speech or "User input requested.",
                )

            win_hwnd = step.delta.active_window.hwnd
            pre_ver = (
                self.perception.uia._events.version_for(win_hwnd)
                if (self.perception.uia._events is not None and win_hwnd)
                else -1
            )

            def _ui_changed() -> bool:
                if self.perception.uia._events is not None and win_hwnd:
                    return self.perception.uia._events.version_for(win_hwnd) != pre_ver
                return False

            exec_res = self.executor.execute_batch(
                batch,
                node_map=self._node_map,
                active_window=step.delta.active_window,
                control_mode=self.control_mode,
                wait_for_change_fn=_ui_changed,
            )
            turns.append(
                TurnRecord(
                    turn=turn,
                    epoch=turn_epoch,
                    tier_used=resp.tier_used,
                    model=resp.model,
                    ttfa_ms=resp.ttfa_ms,
                    llm_total_ms=resp.total_ms,
                    speech=batch.speech,
                    execution=exec_res,
                )
            )

            if exec_res.halted_reason == "epoch_interrupted":
                return AgentRunReport(
                    goal=goal,
                    provider=self.brain.provider.name,
                    status="aborted",
                    control_mode=self.control_mode,
                    turns=turns,
                    final_message="Aborted mid-batch by hardware kill-switch/epoch change.",
                )

            if exec_res.halted_reason.startswith("user_denied"):
                return AgentRunReport(
                    goal=goal,
                    provider=self.brain.provider.name,
                    status="aborted",
                    control_mode=self.control_mode,
                    turns=turns,
                    final_message=f"Halted: {exec_res.halted_reason}",
                )

            if not exec_res.completed:
                consecutive_failures += 1
                history.append(f"turn {turn} halted: {exec_res.halted_reason}")
            else:
                consecutive_failures = 0
                ops_done = ", ".join(f"{o.op.value}:{o.status}" for o in exec_res.outcomes)
                history.append(f"turn {turn} ok ({ops_done})")

            # In Tutor mode, pause briefly after highlighting so the user can see the visual guidance.
            if self.control_mode == ControlMode.TUTOR:
                time.sleep(0.25)

        return AgentRunReport(
            goal=goal,
            provider=self.brain.provider.name,
            status="max_turns",
            control_mode=self.control_mode,
            turns=turns,
            final_message=f"Reached max_turns ({max_turns}).",
        )

    def close(self) -> None:
        self.brain.close()
        if self._owns_perception:
            self.perception.close()
