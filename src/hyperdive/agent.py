"""Phase 2 end-to-end desktop AgentLoop combining PerceptionEngine, BrainRouter, Executor & Safety."""

from __future__ import annotations

from dataclasses import dataclass, field
import threading
import time

from hyperdive.brain import BrainResponse, BrainRouter, BrainTier
from hyperdive.capture import encode_visual_crop
from hyperdive.engine import PerceptionEngine
from hyperdive.executor import BatchExecutionResult, SpeculativeExecutor, StepOutcome
from hyperdive.input_os import InputDriver, Win32InputDriver
from hyperdive.memory import ProceduralMemory, RecordedStep
from hyperdive.policy import ConfirmCallback, SafetyPolicy, native_confirm_dialog
from hyperdive.protocol import ActionBatch, ActionOp, ActionStep, BatchPreconditions, ControlMode, UiNode
from hyperdive.reflex import ReflexEngine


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
        memory: ProceduralMemory | None = None,
        enable_memory: bool = True,
        streaming_exec: bool = True,
        auto_vision: bool = True,
        reflex: ReflexEngine | None = None,
        enable_reflex: bool = True,
    ) -> None:
        self._owns_perception = perception is None
        self.perception = perception or PerceptionEngine(
            enable_hud=enable_hud,
            enable_killswitch=enable_killswitch,
            enable_ocr=True,
        )
        self.brain = brain
        self.streaming_exec = streaming_exec
        self.auto_vision = auto_vision
        self.reflex: ReflexEngine | None = (
            reflex if reflex is not None else (ReflexEngine() if enable_reflex else None)
        )
        self._owns_memory = memory is None and enable_memory
        self.memory: ProceduralMemory | None = (
            memory if memory is not None else (ProceduralMemory() if enable_memory else None)
        )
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
        recorded_steps: list[RecordedStep] = []
        cacheable_run = True
        start_exe = ""
        start_title = ""
        total_exec_ms = 0.0

        # Fast-path: check Procedural Skill Memory before calling any LLM (<2 ms).
        first_step = self.perception.step(force_full=True, update_hud=False)
        first_hashes = self._update_node_map(first_step.delta)
        start_exe = first_step.delta.active_window.exe
        start_title = first_step.delta.active_window.title

        if self.memory is not None:
            matched_skill = self.memory.match_for_replay(
                goal,
                active_window=first_step.delta.active_window,
            )
            if matched_skill is not None:
                replay_batch = self.memory.build_replay_batch(
                    matched_skill,
                    epoch=first_step.delta.epoch,
                    node_map=self._node_map,
                    active_window=first_step.delta.active_window,
                )
                if replay_batch is not None:
                    win_hwnd = first_step.delta.active_window.hwnd
                    pre_ver = (
                        self.perception.uia._events.version_for(win_hwnd)
                        if (self.perception.uia._events is not None and win_hwnd)
                        else -1
                    )

                    def _replay_ui_changed() -> bool:
                        if self.perception.uia._events is not None and win_hwnd:
                            return self.perception.uia._events.version_for(win_hwnd) != pre_ver
                        return False

                    exec_res = self.executor.execute_batch(
                        replay_batch,
                        node_map=self._node_map,
                        active_window=first_step.delta.active_window,
                        control_mode=self.control_mode,
                        wait_for_change_fn=_replay_ui_changed,
                    )
                    turns.append(
                        TurnRecord(
                            turn=1,
                            epoch=first_step.delta.epoch,
                            tier_used="memory",
                            model=f"replay:{matched_skill.skill_id[:8]}",
                            ttfa_ms=0.0,
                            llm_total_ms=exec_res.total_ms,
                            speech=replay_batch.speech,
                            execution=exec_res,
                        )
                    )
                    if exec_res.halted_reason == "epoch_interrupted":
                        return AgentRunReport(
                            goal=goal,
                            provider="memory",
                            status="aborted",
                            control_mode=self.control_mode,
                            turns=turns,
                            final_message="Aborted mid-replay by hardware kill-switch/epoch change.",
                        )
                    if exec_res.halted_reason.startswith("user_denied"):
                        return AgentRunReport(
                            goal=goal,
                            provider="memory",
                            status="aborted",
                            control_mode=self.control_mode,
                            turns=turns,
                            final_message=f"Halted: {exec_res.halted_reason}",
                        )
                    if exec_res.completed:
                        if self.control_mode == ControlMode.CONTROL:
                            self.memory.record_outcome(
                                matched_skill.skill_id,
                                success=True,
                                elapsed_ms=exec_res.total_ms,
                            )
                        if verbose:
                            print(
                                f"[Memory Replay | {matched_skill.skill_id[:8]} | "
                                f"{exec_res.total_ms:.1f}ms | 0 LLM calls] {matched_skill.goal}"
                            )
                        return AgentRunReport(
                            goal=goal,
                            provider="memory",
                            status="done",
                            control_mode=self.control_mode,
                            turns=turns,
                            final_message=(
                                f"Replayed learned skill '{matched_skill.goal}' in "
                                f"{exec_res.total_ms:.1f}ms (0 LLM calls)."
                            ),
                        )
                    # Replay drifted or halted -> record failure so stale skills auto-decay and fall back to LLM.
                    self.memory.record_outcome(matched_skill.skill_id, success=False)
                    history.append(f"memory replay fallback: {exec_res.halted_reason}")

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

            if turn == 1 and not history:
                step = first_step
                node_hashes = first_hashes
            else:
                step = self.perception.step(force_full=(turn == 1), update_hud=False)
                node_hashes = self._update_node_map(step.delta)
            turn_epoch = step.delta.epoch

            # Sub-5ms local reflex: clear blocking ads or benign modals before paying an LLM turn.
            if self.reflex is not None and self.control_mode == ControlMode.CONTROL:
                reflex_match = self.reflex.find_match(step.delta, node_map=self._node_map)
                if reflex_match is not None:
                    r_res = self.reflex.execute_match(
                        reflex_match,
                        epoch=turn_epoch,
                        node_map=self._node_map,
                        executor=self.executor,
                        control_mode=self.control_mode,
                    )
                    turns.append(
                        TurnRecord(
                            turn=turn,
                            epoch=turn_epoch,
                            tier_used="reflex",
                            model=f"reflex:{reflex_match.rule.name}",
                            ttfa_ms=0.0,
                            llm_total_ms=r_res.elapsed_ms,
                            speech=f"Auto-cleared {reflex_match.rule.name}: {reflex_match.node.name}",
                            execution=r_res.execution,
                        )
                    )
                    if r_res.halted_reason == "epoch_interrupted":
                        return AgentRunReport(
                            goal=goal,
                            provider="reflex",
                            status="aborted",
                            control_mode=self.control_mode,
                            turns=turns,
                            final_message="Aborted mid-reflex by hardware kill-switch/epoch change.",
                        )
                    history.append(
                        f"turn {turn} local reflex cleared {reflex_match.rule.name} ({reflex_match.node.name})"
                    )
                    continue

            memory_hints = (
                self.memory.format_hints(
                    goal,
                    exe=step.delta.active_window.exe,
                    active_window=step.delta.active_window,
                )
                if self.memory is not None
                else None
            )

            # Native hybrid vision grounding: auto-attach cropped pixel-grid JPEG when UIA is sparse
            # (2D games, Canvas, Figma, Electron canvases) or after a failure, on vision-capable providers.
            visual_b64: str | None = None
            uia_cnt = getattr(step, "uia_node_count", len(step.delta.added))
            step_frame = getattr(step, "frame", None)
            if (
                self.auto_vision
                and self.brain.provider.supports_vision
                and (uia_cnt < 3 or consecutive_failures >= 1)
                and step_frame is not None
                and getattr(step_frame, "bgra", None) is not None
            ):
                visual_b64, _vw, _vh = encode_visual_crop(
                    step_frame.bgra,
                    step.delta.active_window.rect,
                    grid=True,
                    grid_step=150,
                    quality=72,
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

            # Streaming incremental action execution: fire each parsed action as its JSON closes
            # while still enforcing EpochClock, SafetyPolicy, Tutor Mode, and Confirm Gate.
            streamed_outcomes: list[StepOutcome] = []
            streamed_steps_count = 0
            stream_halted_reason = ""
            stream_exec_ms = 0.0

            def _on_streamed_action(act_step: ActionStep, act_idx: int) -> None:
                nonlocal streamed_steps_count, stream_halted_reason, stream_exec_ms
                if stream_halted_reason:
                    return
                if act_step.op in (ActionOp.DONE, ActionOp.ASK_USER):
                    return
                single_batch = ActionBatch(
                    epoch=turn_epoch,
                    mode="act",
                    speech="",
                    preconditions=BatchPreconditions(
                        exe=None if act_step.op == ActionOp.OPEN_APP else (step.delta.active_window.exe or None),
                        require_ids=(act_step.id,) if act_step.id is not None else (),
                    ),
                    actions=(act_step,),
                )
                sub_res = self.executor.execute_batch(
                    single_batch,
                    node_map=self._node_map,
                    active_window=step.delta.active_window,
                    control_mode=self.control_mode,
                    wait_for_change_fn=_ui_changed,
                )
                stream_exec_ms += sub_res.total_ms
                streamed_steps_count += 1
                for o in sub_res.outcomes:
                    streamed_outcomes.append(
                        StepOutcome(
                            index=act_idx,
                            op=o.op,
                            status=o.status,
                            elapsed_ms=o.elapsed_ms,
                            detail=o.detail,
                        )
                    )
                if not sub_res.completed:
                    stream_halted_reason = sub_res.halted_reason

            resp: BrainResponse = self.brain.plan_batch(
                goal=goal,
                delta=step.delta,
                history=history,
                node_hashes=node_hashes,
                memory_hints=memory_hints or None,
                visual_b64_jpeg=visual_b64,
                on_action_ready=_on_streamed_action if self.streaming_exec else None,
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
                if (
                    self.memory is not None
                    and self.control_mode == ControlMode.CONTROL
                    and cacheable_run
                    and recorded_steps
                ):
                    self.memory.remember_skill(
                        goal=goal,
                        exe=start_exe,
                        title_hint=start_title,
                        steps=recorded_steps,
                        elapsed_ms=total_exec_ms,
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

            if streamed_steps_count > 0:
                # Merge already-streamed actions and execute any remaining tail steps (zero duplicates).
                rem_actions = batch.actions[streamed_steps_count:]
                if stream_halted_reason or not rem_actions:
                    exec_res = BatchExecutionResult(
                        epoch=batch.epoch,
                        completed=not bool(stream_halted_reason),
                        precondition_ok=True,
                        precondition_ms=0.0,
                        total_ms=stream_exec_ms,
                        halted_reason=stream_halted_reason,
                        outcomes=streamed_outcomes,
                    )
                else:
                    tail_batch = ActionBatch(
                        epoch=batch.epoch,
                        mode=batch.mode,
                        speech=batch.speech,
                        preconditions=BatchPreconditions(),
                        actions=rem_actions,
                    )
                    tail_res = self.executor.execute_batch(
                        tail_batch,
                        node_map=self._node_map,
                        active_window=step.delta.active_window,
                        control_mode=self.control_mode,
                        wait_for_change_fn=_ui_changed,
                    )
                    merged_outcomes = list(streamed_outcomes)
                    for offset, o in enumerate(tail_res.outcomes):
                        merged_outcomes.append(
                            StepOutcome(
                                index=streamed_steps_count + offset,
                                op=o.op,
                                status=o.status,
                                elapsed_ms=o.elapsed_ms,
                                detail=o.detail,
                            )
                        )
                    exec_res = BatchExecutionResult(
                        epoch=batch.epoch,
                        completed=tail_res.completed,
                        precondition_ok=tail_res.precondition_ok,
                        precondition_ms=tail_res.precondition_ms,
                        total_ms=stream_exec_ms + tail_res.total_ms,
                        halted_reason=tail_res.halted_reason,
                        outcomes=merged_outcomes,
                    )
            else:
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
                total_exec_ms += exec_res.total_ms
                if self.memory is not None and self.control_mode == ControlMode.CONTROL:
                    for action_step, outcome in zip(batch.actions, exec_res.outcomes):
                        if outcome.status != "executed":
                            continue
                        if action_step.op in (ActionOp.DONE, ActionOp.ASK_USER):
                            continue
                        target_node = self._node_map.get(action_step.id) if action_step.id is not None else None
                        rec = RecordedStep.from_action_step(
                            action_step,
                            node=target_node,
                            active_window=step.delta.active_window,
                        )
                        if rec is None:
                            cacheable_run = False
                        else:
                            recorded_steps.append(rec)
                        if target_node is not None and not target_node.sensitive and target_node.name:
                            self.memory.remember_anchor(
                                exe=step.delta.active_window.exe,
                                label=target_node.name,
                                role=target_node.role,
                                rect=target_node.rect,
                                active_window=step.delta.active_window,
                                src=target_node.src,
                            )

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
        if self._owns_memory and self.memory is not None:
            self.memory.close()
        if self._owns_perception:
            self.perception.close()
