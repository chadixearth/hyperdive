"""Command-line entry point for HyperDive Phase 1 benchmarks, verifiers, and Tutor HUD."""

from __future__ import annotations

import argparse
import json
import sys

from hyperdive.bench import (
    run_benchmark,
    run_verify_hud,
    run_verify_killswitch,
    run_watch,
)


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
    parser = argparse.ArgumentParser(prog="hyperdive", description="HyperDive Phase 1 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_bench = sub.add_parser("bench", help="Run live millisecond latency benchmark")
    p_bench.add_argument("--iterations", type=int, default=40)
    p_bench.add_argument("--ocr-iterations", type=int, default=10)
    p_bench.add_argument("--backend", choices=["auto", "dxgi", "winrt", "gdi"], default="auto")
    p_bench.add_argument("--json", action="store_true")

    p_hud = sub.add_parser("verify-hud", help="Prove 0% HUD self-capture leakage (WDA_EXCLUDEFROMCAPTURE)")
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

    return 2


if __name__ == "__main__":
    sys.exit(main())
