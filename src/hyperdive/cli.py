"""Command-line entry point for HyperDive Phase 1 benchmarks, verifiers, and Tutor HUD."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
import time

from hyperdive.agent import AgentLoop
from hyperdive.bench import (
    run_benchmark,
    run_benchmark_phase2,
    run_benchmark_phase3,
    run_verify_hud,
    run_verify_killswitch,
    run_watch,
)
from hyperdive.brain import BrainRouter
from hyperdive.config import load_env_map, provider_statuses, resolve_provider
from hyperdive.live_omni import (
    GeminiLiveAdapter,
    LiveSessionConfig,
    OpenAiRealtimeOmniAdapter,
    PersistentLiveSession,
)
from hyperdive.mcp_server import HyperDiveMcpServer
from hyperdive.memory import ProceduralMemory
from hyperdive.pip_desktop import PipDesktopSession
from hyperdive.protocol import AbortReason, ControlMode
from hyperdive.recorder import MacroRecorder
from hyperdive.reflex import ReflexConfig, ReflexEngine, ReflexGuard
from hyperdive.spotlight import SpotlightBar
from hyperdive.ui_server import run_ui
from hyperdive.voice import VoiceMicGate, WinMmMicRecorder, WinMmPcmPlayer


def _print_bench_table(report) -> None:
    print(
        f"\nHyperDive Phase 1 Benchmark | Desktop: {report.desktop} | Screen: {report.screen[0]}x{report.screen[1]} "
        f"| Backend: {report.capture_backend.upper()}"
    )
    print(
        f"Active Window: '{report.active_window_title}' ({report.active_window_exe or 'unknown'}) "
        f"| UIA nodes: {report.uia_nodes_detected} "
        f"| Est tokens: full={report.delta_full_tokens_est}, diff={report.delta_diff_tokens_est}"
    )
    print("-" * 82)
    print(f"{'Metric':<30} {'p50 (ms)':>9} {'p95 (ms)':>9} {'p99 (ms)':>9} {'Target':>12} {'Status':>8}")
    print("-" * 82)
    rows = [
        ("DXGI Screen Capture", report.capture_ms, 6.0, "<= 6 ms"),
        ("64x64 Dirty-Rect Diff (1080p)", report.dirty_diff_mutated_ms, 6.0, "<= 6 ms"),
        ("UIA Cached Tree Delta", report.uia_ms, 20.0, "<= 20 ms"),
        ("Dirty-Rect WinRT OCR", report.ocr_dirty_rect_ms, 35.0, "<= 35 ms"),
        ("Combined Tier-0 Local Loop", report.tier0_loop_ms, 25.0, "<= 25 ms"),
    ]
    for label, st, target, target_str in rows:
        status = "PASS" if st.p95_ms <= target else "WARN"
        print(
            f"{label:<30} {st.p50_ms:>9.2f} {st.p95_ms:>9.2f} {st.p99_ms:>9.2f} "
            f"{target_str:>12} {status:>8}"
        )
    print("-" * 82)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hyperdive", description="HyperDive Windows Desktop Agent CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_bench = sub.add_parser("bench", help="Run live millisecond latency benchmark")
    p_bench.add_argument("--iterations", type=int, default=40)
    p_bench.add_argument("--ocr-iterations", type=int, default=10)
    p_bench.add_argument("--backend", choices=["auto", "dxgi", "winrt", "gdi"], default="auto")
    p_bench.add_argument("--json", action="store_true")

    p_hud = sub.add_parser("verify-hud", help="Prove 0%% HUD self-capture leakage (WDA_EXCLUDEFROMCAPTURE)")
    p_hud.add_argument("--backend", choices=["auto", "dxgi", "winrt", "gdi"], default="auto")
    p_hud.add_argument("--json", action="store_true")

    p_ks = sub.add_parser("verify-killswitch", help="Verify OS-level mouse/double-Esc kill-switch")
    p_ks.add_argument("--interactive", action="store_true")
    p_ks.add_argument("--timeout", type=float, default=15.0)
    p_ks.add_argument("--json", action="store_true")

    p_all = sub.add_parser("verify-all", help="Run verify-hud, verify-killswitch, and bench")
    p_all.add_argument("--iterations", type=int, default=40)
    p_all.add_argument("--backend", choices=["auto", "dxgi", "winrt", "gdi"], default="auto")
    p_all.add_argument("--json", action="store_true")

    p_watch = sub.add_parser("watch", help="Run live click-through Tutor HUD demo")
    p_watch.add_argument("--duration", type=float, default=10.0)
    p_watch.add_argument("--fps", type=float, default=8.0)

    p_prov = sub.add_parser("providers", help="Show supported LLM providers and masked key status")
    p_prov.add_argument("--json", action="store_true")

    p_b2 = sub.add_parser("bench-phase2", help="Benchmark Phase 2 speculative executor & SSE cancellation")
    p_b2.add_argument("--iterations", type=int, default=100)
    p_b2.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run", help="Run HyperDive agent loop on a desktop goal (Tutor default)")
    p_run.add_argument("goal", type=str, help="Natural language task goal")
    p_run.add_argument(
        "--provider",
        default="auto",
        help="auto | deepseek | gemini | groq | cerebras | openrouter | anthropic | openai | ollama",
    )
    p_run.add_argument("--tier", choices=["auto", "fast", "slow"], default="auto")
    p_run.add_argument("--fast-model", default=None)
    p_run.add_argument("--slow-model", default=None)
    p_run.add_argument("--max-turns", type=int, default=8)
    p_run.add_argument(
        "--control",
        action="store_true",
        help="Start in active Control Mode instead of safe read-only Tutor Mode",
    )
    p_run.add_argument("--no-hud", action="store_true")
    p_run.add_argument("--no-memory", action="store_true", help="Disable procedural skill memory replay/learning")

    p_mcp = sub.add_parser(
        "mcp",
        help="Run ToS-compliant JSON-RPC 2.0 MCP stdio server for Antigravity/Claude Code/Codex/Gemini CLI",
    )
    p_mcp.add_argument(
        "--control",
        action="store_true",
        help="Start MCP server in Control Mode (default is safe read-only Tutor Mode)",
    )
    p_mcp.add_argument("--no-hud", action="store_true")
    p_mcp.add_argument("--no-memory", action="store_true")

    p_mem = sub.add_parser("memory", help="Inspect or clear learned procedural skill memory")
    p_mem.add_argument("action", choices=["list", "clear"], nargs="?", default="list")
    p_mem.add_argument("--json", action="store_true")

    p_rec = sub.add_parser("record", help="Show-Me-Once Macro Recorder: demonstrate once, replay in ~15ms")
    p_rec.add_argument("goal", type=str, help="Skill name used to trigger instant replay later")

    p_spot = sub.add_parser("spotlight", help="Run global Ctrl+Shift+Space Spotlight mini-bar")
    p_spot.add_argument("--provider", default="auto")
    p_spot.add_argument("--control", action="store_true")

    p_guard = sub.add_parser(
        "guard",
        help="Run local <5ms background Auto-Skip Ads & Modal Dismiss Guard (0 LLM calls)",
    )
    p_guard.add_argument("--control", action="store_true", help="Click targets automatically (default Tutor highlights only)")
    p_guard.add_argument("--duration", type=float, default=0.0, help="Seconds to run (0 = until Ctrl+C)")
    p_guard.add_argument("--no-ads", action="store_true")
    p_guard.add_argument("--no-modals", action="store_true")
    p_guard.add_argument("--cookies", action="store_true", help="Also auto-click Reject/Essential cookie buttons")

    p_ui = sub.add_parser("ui", help="Launch the minimalist Desktop Companion UI")
    p_ui.add_argument("--port", type=int, default=8765)
    p_ui.add_argument("--no-open", action="store_true", help="Start HTTP server without opening window")
    p_ui.add_argument("--no-hud", action="store_true", help="Run UI without desktop overlay HUD")

    p_b3 = sub.add_parser("bench-phase3", help="Benchmark Phase 3 voice/chat barge-in, VAD & Live JPEG")
    p_b3.add_argument("--iterations", type=int, default=30)
    p_b3.add_argument("--json", action="store_true")

    p_live = sub.add_parser("live", help="Run Phase 3 Live Omni session (supports Chat-only or Voice mode)")
    p_live.add_argument("--provider", choices=["gemini_live", "qwen_omni"], default="gemini_live")
    p_live.add_argument("--mode", choices=["chat", "voice"], default="chat", help="chat (text only, no mic) or voice")
    p_live.add_argument("--prompt", default="", help="Single chat turn prompt (omit for interactive chat REPL)")
    p_live.add_argument("--ws-url", default=None)
    p_live.add_argument("--model", default="")
    p_live.add_argument("--control", action="store_true")
    p_live.add_argument("--no-hud", action="store_true")

    p_talk = sub.add_parser(
        "talk",
        help="Hands-free full-duplex Live Voice session (16kHz WinMM mic -> Gemini 4 Live -> 24kHz speakers)",
    )
    p_talk.add_argument("--provider", choices=["gemini_live", "qwen_omni"], default="gemini_live")
    p_talk.add_argument("--ws-url", default=None)
    p_talk.add_argument("--model", default="")
    p_talk.add_argument("--control", action="store_true", help="Start in active Control Mode (default Tutor)")
    p_talk.add_argument(
        "--ptt",
        action="store_true",
        help="Push-to-Talk mode: hold Right Ctrl or F9 while speaking (0%% speaker/YouTube bleed!)",
    )
    p_talk.add_argument(
        "--vad-threshold",
        type=float,
        default=0.032,
        help="Local VAD RMS speech threshold for hands-free mode (default 0.032; raise to 0.05 in loud rooms)",
    )
    p_talk.add_argument("--no-hud", action="store_true")

    p_pip = sub.add_parser("pip", help="Launch an app inside an isolated UFO2 PiP background Windows desktop")
    p_pip.add_argument("--app", default="notepad.exe", help="Executable command line to launch in PiP desktop")
    p_pip.add_argument("--duration", type=float, default=5.0)
    p_pip.add_argument("--screenshot", default="", help="Optional PNG path to save a PiP window capture")

    args = parser.parse_args(argv)

    if args.command == "bench":
        rep = run_benchmark(
            iterations=args.iterations,
            ocr_iterations=args.ocr_iterations,
            backend=args.backend,
        )
        if args.json:
            print(json.dumps(rep.to_dict(), indent=2))
        else:
            _print_bench_table(rep)
        return 0

    if args.command == "verify-hud":
        rep = run_verify_hud(backend=args.backend)
        if args.json:
            print(json.dumps(rep.to_dict(), indent=2))
        else:
            print(
                f"HUD Verify | desktop={rep.desktop} | backend={rep.capture_backend} "
                f"| affinity=0x{rep.affinity_value:02x} (expected 0x{rep.affinity_expected:02x}) "
                f"| WDA_NONE sentinel_px={rep.sentinel_pixels_without_exclusion} "
                f"| WDA_EXCLUDEFROMCAPTURE primary_px={rep.sentinel_pixels_with_exclusion_dxgi} "
                f"gdi_px={rep.sentinel_pixels_with_exclusion_gdi} "
                f"| leakage={rep.leakage_pct:.4f}% | {'PASS' if rep.passed else 'FAIL'}"
            )
            if rep.note:
                print(f"Note: {rep.note}")
        return 0 if rep.passed else 1

    if args.command == "verify-killswitch":
        rep = run_verify_killswitch(interactive=args.interactive, timeout_s=args.timeout)
        if args.json:
            print(json.dumps(rep.to_dict(), indent=2))
        else:
            print(
                f"Kill-Switch Verify | hooks_installed={rep.hooks_installed} "
                f"| injected_ignored={rep.injected_events_ignored} "
                f"| abort p50={rep.abort_latency.p50_ms:.2f}ms p95={rep.abort_latency.p95_ms:.2f}ms "
                f"p99={rep.abort_latency.p99_ms:.2f}ms | keyup_sweep={rep.modifier_release_ms:.2f}ms "
                f"| {'PASS' if rep.passed else 'FAIL'}"
            )
            if args.interactive:
                print(
                    f"Interactive result: triggered={rep.interactive_triggered} "
                    f"reason={rep.interactive_reason}"
                )
        return 0 if rep.passed else 1

    if args.command == "verify-all":
        hud_rep = run_verify_hud(backend=args.backend)
        ks_rep = run_verify_killswitch(interactive=False)
        bench_rep = run_benchmark(iterations=args.iterations, backend=args.backend)
        if args.json:
            print(
                json.dumps(
                    {
                        "hud": hud_rep.to_dict(),
                        "killswitch": ks_rep.to_dict(),
                        "bench": bench_rep.to_dict(),
                    },
                    indent=2,
                )
            )
        else:
            print(
                f"[1/3] HUD Verify: {'PASS' if hud_rep.passed else 'FAIL'} "
                f"(desktop={hud_rep.desktop}, backend={hud_rep.capture_backend}, "
                f"affinity=0x{hud_rep.affinity_value:02x}, "
                f"WDA_NONE={hud_rep.sentinel_pixels_without_exclusion}px -> "
                f"EXCLUDED primary={hud_rep.sentinel_pixels_with_exclusion_dxgi}px, "
                f"gdi={hud_rep.sentinel_pixels_with_exclusion_gdi}px, leakage={hud_rep.leakage_pct:.4f}%)"
            )
            if hud_rep.note:
                print(f"      Note: {hud_rep.note}")
            print(
                f"[2/3] Kill-Switch Verify: {'PASS' if ks_rep.passed else 'FAIL'} "
                f"(hooks={ks_rep.hooks_installed}, injected_ignored={ks_rep.injected_events_ignored}, "
                f"abort p95={ks_rep.abort_latency.p95_ms:.2f}ms)"
            )
            print("[3/3] Live Latency Benchmark:")
            _print_bench_table(bench_rep)
        return 0 if (hud_rep.passed and ks_rep.passed) else 1

    if args.command == "watch":
        run_watch(duration_s=args.duration, fps=args.fps)
        return 0

    if args.command == "providers":
        rows = provider_statuses()
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            print(f"{'Provider':<12} {'Status':<12} {'Key Env':<20} {'Fast Model':<28} {'Slow Model'}")
            print("-" * 98)
            for row in rows:
                print(
                    f"{row['provider']:<12} {row['status']:<12} {row['key_env']:<20} "
                    f"{row['fast_model']:<28} {row['slow_model']}"
                )
        return 0

    if args.command == "bench-phase2":
        rep = run_benchmark_phase2(iterations=args.iterations)
        if args.json:
            print(json.dumps(rep.to_dict(), indent=2))
        else:
            print("\nHyperDive Phase 2 Benchmark (Local Executor, Safety Policy & SSE Cancellation)")
            print("-" * 82)
            print(f"{'Metric':<34} {'p50 (ms)':>9} {'p95 (ms)':>9} {'p99 (ms)':>9} {'Target':>12}")
            print("-" * 82)
            print(
                f"{'Precondition + Hash Verification':<34} "
                f"{rep.precondition_check_ms.p50_ms:>9.3f} {rep.precondition_check_ms.p95_ms:>9.3f} "
                f"{rep.precondition_check_ms.p99_ms:>9.3f} {'<= 3 ms':>12}"
            )
            print(
                f"{'Hardcoded SafetyPolicy Eval':<34} "
                f"{rep.policy_eval_ms.p50_ms:>9.3f} {rep.policy_eval_ms.p95_ms:>9.3f} "
                f"{rep.policy_eval_ms.p99_ms:>9.3f} {'<= 1 ms':>12}"
            )
            print(
                f"{'Speculative Micro-Action Step':<34} "
                f"{rep.speculative_step_ms.p50_ms:>9.3f} {rep.speculative_step_ms.p95_ms:>9.3f} "
                f"{rep.speculative_step_ms.p99_ms:>9.3f} {'<= 25 ms':>12}"
            )
            print("-" * 82)
            print(
                f"Mid-Stream SSE Epoch Cancel: {rep.mid_stream_cancel_ms:.3f} ms (<= 10 ms) "
                f"| Ghost Actions: {rep.ghost_actions_after_cancel} "
                f"| {'PASS' if rep.passed else 'FAIL'}"
            )
        return 0 if rep.passed else 1

    if args.command == "run":
        try:
            prov = resolve_provider(
                args.provider,
                fast_model=args.fast_model,
                slow_model=args.slow_model,
            )
        except Exception as exc:
            print(f"Configuration error: {exc}", file=sys.stderr)
            return 2

        mode = ControlMode.CONTROL if args.control else ControlMode.TUTOR
        print(
            f"HyperDive starting | provider={prov.name} (fast={prov.fast_model}, slow={prov.slow_model}) "
            f"| mode={mode.value.upper()} | Press Ctrl+Shift+A to toggle mode | Double-Esc to abort"
        )
        from hyperdive.engine import PerceptionEngine

        perception = PerceptionEngine(
            enable_hud=not args.no_hud,
            enable_killswitch=True,
            enable_ocr=True,
        )
        brain = BrainRouter(prov, epoch_clock=perception.clock)
        brain.prewarm(async_mode=True)
        agent = AgentLoop(
            brain=brain,
            perception=perception,
            control_mode=mode,
            enable_memory=not args.no_memory,
        )
        try:
            report = agent.run_goal(args.goal, max_turns=args.max_turns, tier=args.tier, verbose=True)
            print(f"\nResult [{report.status}]: {report.final_message}")
            return 0 if report.status in ("done", "ask_user") else 1
        finally:
            agent.close()
            perception.close()

    if args.command == "mcp":
        mode = ControlMode.CONTROL if args.control else ControlMode.TUTOR
        server = HyperDiveMcpServer(
            control_mode=mode,
            enable_hud=not args.no_hud,
            enable_killswitch=True,
            enable_memory=not args.no_memory,
        )
        try:
            server.serve_stdio()
        finally:
            server.close()
        return 0

    if args.command == "memory":
        mem = ProceduralMemory()
        try:
            if args.action == "clear":
                mem.clear()
                print("Cleared HyperDive procedural memory.")
                return 0
            stats = mem.stats()
            skills = mem.list_skills(limit=30)
            if args.json:
                print(json.dumps({"stats": stats, "skills": [s.to_dict() for s in skills]}, indent=2))
            else:
                print(
                    f"HyperDive Procedural Memory ({mem.db_path}) | "
                    f"skills={stats['skills']} anchors={stats['anchors']} total_replays={stats['total_successes']}"
                )
                for s in skills:
                    print(
                        f"  [{s.skill_id[:8]}] {s.goal} (exe={s.exe or '*'}, "
                        f"steps={len(s.steps)}, ok={s.success_count}, fail={s.fail_count}, avg={s.avg_ms:.1f}ms)"
                    )
            return 0
        finally:
            mem.close()

    if args.command == "record":
        mem = ProceduralMemory()
        rec = MacroRecorder()
        try:
            rec.start()
            print(f"Recording macro '{args.goal}'... Perform your steps now, then press Enter here to save.")
            input()
            skill = rec.stop_and_save(mem, goal=args.goal)
            if skill is None:
                print("No cacheable steps recorded (sensitive/empty).")
                return 1
            print(f"Saved skill [{skill.skill_id[:8]}] '{skill.goal}' ({len(skill.steps)} steps, exe={skill.exe or '*'}).")
            return 0
        finally:
            if rec.recording:
                rec.stop()
            mem.close()

    if args.command == "spotlight":
        from hyperdive.engine import PerceptionEngine

        prov = resolve_provider(args.provider)
        mode = ControlMode.CONTROL if args.control else ControlMode.TUTOR
        perc = PerceptionEngine(enable_hud=True, enable_killswitch=True, enable_ocr=True)
        mem = ProceduralMemory()
        brain = BrainRouter(prov, epoch_clock=perc.clock)
        brain.prewarm(async_mode=True)
        agent = AgentLoop(brain=brain, perception=perc, control_mode=mode, memory=mem)

        def _on_goal(goal_text: str) -> None:
            rep = agent.run_goal(goal_text, max_turns=8, verbose=True)
            print(f"[Spotlight -> {rep.status}] {rep.final_message}")

        bar = SpotlightBar(on_submit=_on_goal, memory=mem, exclude_from_capture=True)
        try:
            bar.start()
            if perc.killswitch is not None:
                perc.killswitch._spotlight_toggle_callback = bar.toggle
            bar.show()
            print("HyperDive Spotlight running (Ctrl+Shift+Space to toggle, Ctrl+C here to exit).")
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            return 0
        finally:
            bar.stop()
            agent.close()
            mem.close()
            perc.close()

    if args.command == "guard":
        from hyperdive.engine import PerceptionEngine
        from hyperdive.executor import SpeculativeExecutor

        mode_holder = {"mode": ControlMode.CONTROL if args.control else ControlMode.TUTOR}
        perc = PerceptionEngine(enable_hud=True, enable_killswitch=True, enable_ocr=False)

        def _toggle() -> None:
            mode_holder["mode"] = (
                ControlMode.CONTROL if mode_holder["mode"] == ControlMode.TUTOR else ControlMode.TUTOR
            )
            print(f"[Guard] Switched to {mode_holder['mode'].value.upper()} mode.")

        if perc.killswitch is not None:
            perc.killswitch._mode_toggle_callback = _toggle

        executor = SpeculativeExecutor(
            epoch_clock=perc.clock,
            hud=perc.hud,
            killswitch=perc.killswitch,
        )
        cfg = ReflexConfig(
            skip_ads=not args.no_ads,
            dismiss_modals=not args.no_modals,
            dismiss_cookies=bool(args.cookies),
        )
        guard = ReflexGuard(
            perception=perc,
            executor=executor,
            get_control_mode=lambda: mode_holder["mode"],
            engine=ReflexEngine(cfg),
            on_action=lambda r: print(
                f"[Guard] {'CLICKED' if r.executed else 'HIGHLIGHTED'} [{r.rule_name}] "
                f"'{r.target_name}' ({r.elapsed_ms:.1f}ms)"
            ),
        )
        print(
            f"HyperDive Auto-Skip Guard running in {mode_holder['mode'].value.upper()} mode "
            f"(ads={cfg.skip_ads}, modals={cfg.dismiss_modals}, cookies={cfg.dismiss_cookies}) | "
            "Ctrl+Shift+A to toggle | Ctrl+C to exit"
        )
        try:
            if args.duration > 0:
                guard.watch_for(duration_s=args.duration, max_triggers=100)
            else:
                guard.start()
                while True:
                    time.sleep(0.5)
            return 0
        except KeyboardInterrupt:
            return 0
        finally:
            guard.stop()
            perc.close()

    if args.command == "ui":
        return run_ui(port=args.port, no_open=args.no_open, no_hud=args.no_hud)

    if args.command == "bench-phase3":
        rep = run_benchmark_phase3(iterations=args.iterations)
        if args.json:
            print(json.dumps(rep.to_dict(), indent=2))
        else:
            print("\nHyperDive Phase 3 Benchmark (Full-Duplex VAD, Voice/Chat Barge-In & Live JPEG)")
            print("-" * 82)
            print(f"{'Metric':<34} {'p50 (ms)':>9} {'p95 (ms)':>9} {'p99 (ms)':>9} {'Target':>12}")
            print("-" * 82)
            print(
                f"{'Local VAD (20ms 16kHz PCM)':<34} "
                f"{rep.vad_frame_ms.p50_ms:>9.3f} {rep.vad_frame_ms.p95_ms:>9.3f} "
                f"{rep.vad_frame_ms.p99_ms:>9.3f} {'<= 2 ms':>12}"
            )
            print(
                f"{'Mid-Click Voice Barge-In Abort':<34} "
                f"{rep.voice_barge_in_ms.p50_ms:>9.3f} {rep.voice_barge_in_ms.p95_ms:>9.3f} "
                f"{rep.voice_barge_in_ms.p99_ms:>9.3f} {'<= 15 ms':>12}"
            )
            print(
                f"{'Mid-Click Chat Barge-In Abort':<34} "
                f"{rep.chat_barge_in_ms.p50_ms:>9.3f} {rep.chat_barge_in_ms.p95_ms:>9.3f} "
                f"{rep.chat_barge_in_ms.p99_ms:>9.3f} {'<= 15 ms':>12}"
            )
            print(
                f"{'1080p -> 1280px Live JPEG Encode':<34} "
                f"{rep.jpeg_1080p_encode_ms.p50_ms:>9.3f} {rep.jpeg_1080p_encode_ms.p95_ms:>9.3f} "
                f"{rep.jpeg_1080p_encode_ms.p99_ms:>9.3f} {'<= 15 ms':>12}"
            )
            print("-" * 82)
            print(
                f"Ghost Clicks: voice={rep.ghost_clicks_on_voice_barge_in}, "
                f"chat={rep.ghost_clicks_on_chat_barge_in} | {'PASS' if rep.passed else 'FAIL'}"
            )
        return 0 if rep.passed else 1

    if args.command == "live":
        env = load_env_map()
        api_key = (
            env.get("GEMINI_API_KEY", "").strip()
            if args.provider == "gemini_live"
            else env.get("QWEN_OMNI_API_KEY", "").strip()
        ) or None
        ws_url = args.ws_url or (env.get("QWEN_OMNI_WS_URL", "").strip() if args.provider == "qwen_omni" else None) or None
        cfg = LiveSessionConfig(
            provider=args.provider,
            input_mode=args.mode,
            model=args.model or (env.get("QWEN_OMNI_MODEL", "") if args.provider == "qwen_omni" else ""),
            api_key=api_key,
            ws_url=ws_url,
            voice_name=env.get("HYPERDIVE_LIVE_VOICE", "Kore") or "Kore",
        )
        mode = ControlMode.CONTROL if args.control else ControlMode.TUTOR
        tool_srv = HyperDiveMcpServer(control_mode=mode, enable_hud=not args.no_hud, enable_killswitch=True)
        adapter = (
            GeminiLiveAdapter(cfg, epoch_clock=tool_srv.perception.clock, tool_server=tool_srv)
            if args.provider == "gemini_live"
            else OpenAiRealtimeOmniAdapter(cfg, epoch_clock=tool_srv.perception.clock, tool_server=tool_srv)
        )
        try:
            prompt = args.prompt.strip()
            if prompt:
                frame = tool_srv.perception.capturer.grab(force_fresh=False).bgra
                evts = asyncio.run(adapter.run_chat_turn(prompt, frame_bgra=frame))
                for ev in evts:
                    if ev.kind in ("text", "output_transcript"):
                        print(ev.text, end="", flush=True)
                    elif ev.kind == "tool_call":
                        print(f"\n[tool:{ev.tool_name}] {json.dumps(ev.tool_result)}")
                print()
                return 0

            # Interactive persistent WebSocket session (0ms reconnect across turns).
            session = PersistentLiveSession(adapter)
            session.start(timeout_s=10.0)
            print(
                f"HyperDive Persistent Live ({args.provider} | {args.mode.upper()} mode). "
                "Type prompts (or 'exit' to quit):"
            )
            try:
                while True:
                    line = input("> ").strip()
                    if not line or line.lower() in ("exit", "quit"):
                        break
                    frame = tool_srv.perception.capturer.grab(force_fresh=False).bgra
                    evts = session.send_prompt(line, frame_bgra=frame)
                    for ev in evts:
                        if ev.kind in ("text", "output_transcript"):
                            print(ev.text, end="", flush=True)
                        elif ev.kind == "tool_call":
                            print(f"\n[tool:{ev.tool_name}] {json.dumps(ev.tool_result)}")
                    print()
            finally:
                session.close()
            return 0
        except Exception as exc:
            print(f"Live session error: {exc}", file=sys.stderr)
            return 1
        finally:
            tool_srv.close()

    if args.command == "talk":
        env = load_env_map()
        api_key = (
            env.get("GEMINI_API_KEY", "").strip()
            if args.provider == "gemini_live"
            else env.get("QWEN_OMNI_API_KEY", "").strip()
        ) or None
        if args.provider == "gemini_live" and not api_key:
            print("Missing GEMINI_API_KEY in environment or .env.", file=sys.stderr)
            return 2
        if WinMmMicRecorder.input_device_count() <= 0:
            print("No Windows microphone input device detected.", file=sys.stderr)
            return 2

        ws_url = args.ws_url or (env.get("QWEN_OMNI_WS_URL", "").strip() if args.provider == "qwen_omni" else None) or None
        cfg = LiveSessionConfig(
            provider=args.provider,
            input_mode="voice",
            speak_audio=True,
            model=args.model or (env.get("QWEN_OMNI_MODEL", "") if args.provider == "qwen_omni" else ""),
            api_key=api_key,
            ws_url=ws_url,
            voice_name=env.get("HYPERDIVE_LIVE_VOICE", "Kore") or "Kore",
            language_code=env.get("HYPERDIVE_LIVE_LANGUAGE", "en-US") or "en-US",
            thinking_level="MINIMAL",
            proactive_video=False,
            video_fps=0.5,
        )
        mode = ControlMode.CONTROL if args.control else ControlMode.TUTOR
        tool_srv = HyperDiveMcpServer(control_mode=mode, enable_hud=not args.no_hud, enable_killswitch=True)
        player: WinMmPcmPlayer | None = None
        try:
            player = WinMmPcmPlayer()
        except Exception:
            player = None

        in_buf: list[str] = []
        out_buf: list[str] = []

        def _on_talk_ev(ev) -> None:
            hud = tool_srv.perception.hud
            if ev.kind == "input_transcript" and ev.text:
                in_buf.append(ev.text)
                if hud is not None:
                    hud.set_boxes([], banner=f"You: {''.join(in_buf).strip()[-100:]}")
            elif ev.kind in ("text", "output_transcript") and ev.text:
                if in_buf:
                    print(f"\n[You] {''.join(in_buf).strip()}", flush=True)
                    in_buf.clear()
                out_buf.append(ev.text)
                print(ev.text, end="", flush=True)
                if hud is not None:
                    hud.set_boxes([], banner=f"HyperDive: {''.join(out_buf).strip()[-110:]}")
            elif ev.kind == "turn_complete":
                if in_buf:
                    print(f"\n[You] {''.join(in_buf).strip()}", flush=True)
                    in_buf.clear()
                if out_buf:
                    print(flush=True)
                    out_buf.clear()
            elif ev.kind == "interrupted":
                out_buf.clear()
                print("\n[Interrupted — listening]", flush=True)
                if hud is not None:
                    hud.set_boxes([], banner="HyperDive: Listening...")
            elif ev.kind == "tool_call":
                print(f"\n[tool:{ev.tool_name}] {json.dumps(ev.tool_result)[:160]}", flush=True)

        def _changed_frame():
            try:
                fr = tool_srv.perception.capturer.grab(force_fresh=False)
                return fr.bgra if fr.changed else None
            except Exception:
                return None

        adapter = (
            GeminiLiveAdapter(
                cfg,
                epoch_clock=tool_srv.perception.clock,
                tool_server=tool_srv,
                audio_player=player,
            )
            if args.provider == "gemini_live"
            else OpenAiRealtimeOmniAdapter(
                cfg,
                epoch_clock=tool_srv.perception.clock,
                tool_server=tool_srv,
                audio_player=player,
            )
        )
        session = PersistentLiveSession(adapter, frame_provider=_changed_frame, on_event=_on_talk_ev)
        mic: WinMmMicRecorder | None = None
        try:
            session.start(timeout_s=10.0)
            try:
                init_frame = tool_srv.perception.capturer.grab(force_fresh=True).bgra
                if session._loop is not None and session._ws is not None:
                    asyncio.run_coroutine_threadsafe(adapter.send_video_frame(session._ws, init_frame), session._loop)
            except Exception:
                pass

            mic_gate = VoiceMicGate(
                on_send_pcm=session.send_audio_pcm,
                on_speech_end=session.send_audio_end,
                is_ai_speaking=lambda: bool(player is not None and player.is_speaking),
                ptt=bool(args.ptt),
                rms_threshold=float(args.vad_threshold),
                onset_frames=3,
                hangover_frames=12,
                pre_roll_chunks=6,
            )

            def _on_mic_chunk(pcm: bytes, rms: float) -> None:
                mic_gate.feed(pcm, rms)

            mic = WinMmMicRecorder(on_chunk=_on_mic_chunk)
            mic.start()
            mode_hint = "HOLD Right-Ctrl or F9 to speak" if args.ptt else f"Speak clearly (LocalVad={args.vad_threshold:.3f})"
            if tool_srv.perception.hud is not None:
                tool_srv.perception.hud.set_boxes(
                    [],
                    banner=f"HyperDive LIVE VOICE ({mode.value.upper()}) · {mode_hint} | Esc Esc abort",
                )
            print(
                f"HyperDive Live Voice ACTIVE ({args.provider} | {mode.value.upper()} mode). "
                f"{mode_hint} | Ctrl+Shift+A toggles Control | Esc Esc flushes audio | Ctrl+C exits"
            )
            last_seen_abort_ep = tool_srv.perception.clock.current
            while session.connected:
                ab = tool_srv.perception.clock.last_abort()
                if ab is not None and ab.reason == AbortReason.DOUBLE_ESC and ab.epoch > last_seen_abort_ep:
                    last_seen_abort_ep = ab.epoch
                    if player is not None:
                        player.reset()
                    print("\n[Kill-Switch] Flushed AI audio. Keep speaking or press Ctrl+C to exit.", flush=True)
                time.sleep(0.1)
            return 0
        except KeyboardInterrupt:
            print("\nStopping HyperDive Live Voice...")
            return 0
        except Exception as exc:
            print(f"Live Voice error: {exc}", file=sys.stderr)
            return 1
        finally:
            try:
                if mic is not None:
                    mic.stop()
                session.send_audio_end()
                session.close()
                if player is not None:
                    player.close()
                tool_srv.close()
            except KeyboardInterrupt:
                pass

    if args.command == "pip":
        session = PipDesktopSession()
        try:
            session.start()
            pid = session.launch_app(args.app)
            print(f"PiP desktop '{session.desktop_path}' started | launched '{args.app}' (PID {pid})")
            time.sleep(min(1.0, max(0.2, args.duration)))
            wins = session.list_windows()
            print(f"Visible PiP windows: {[w.to_dict() for w in wins]}")
            if args.screenshot:
                png = session.capture_preview_png()
                if png:
                    Path(args.screenshot).write_bytes(png)
                    print(f"Saved PiP preview ({len(png)} bytes) to {args.screenshot}")
            remaining = max(0.0, args.duration - 1.0)
            if remaining > 0:
                time.sleep(remaining)
            return 0
        except Exception as exc:
            print(f"PiP error: {exc}", file=sys.stderr)
            return 1
        finally:
            session.close()

    return 2


if __name__ == "__main__":
    sys.exit(main())
