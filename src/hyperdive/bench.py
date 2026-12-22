"""Live millisecond latency benchmarks, HUD leakage verifier, and kill-switch verifier."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import asdict, dataclass
import threading
import time
from typing import Sequence

import numpy as np

from hyperdive.capture import GdiCapturer, ScreenCapturer, compute_dirty_rects
from hyperdive.dpi import (
    enable_per_monitor_dpi_v2,
    get_current_desktop_name,
    get_foreground_window_info,
    get_primary_screen_size,
    get_window_info,
)
from hyperdive.engine import PerceptionEngine
from hyperdive.hud import HudOverlay, WDA_EXCLUDEFROMCAPTURE
from hyperdive.ocr import WinRtOcrEngine
from hyperdive.protocol import EpochClock, OverlayBox, Rect
from hyperdive.safety import HardwareKillSwitch, VK_ESCAPE, release_held_modifiers
from hyperdive.uia import UiaInspector


@dataclass(slots=True)
class LatencyStats:
    samples: int
    min_ms: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float


def summarize_latencies(values_ms: Sequence[float]) -> LatencyStats:
    if not values_ms:
        return LatencyStats(0, 0.0, 0.0, 0.0, 0.0, 0.0)
    arr = np.asarray(values_ms, dtype=np.float64)
    return LatencyStats(
        samples=len(values_ms),
        min_ms=round(float(np.min(arr)), 3),
        p50_ms=round(float(np.percentile(arr, 50)), 3),
        p95_ms=round(float(np.percentile(arr, 95)), 3),
        p99_ms=round(float(np.percentile(arr, 99)), 3),
        max_ms=round(float(np.max(arr)), 3),
    )


@dataclass(slots=True)
class HudVerifyReport:
    desktop: str
    interactive_desktop: bool
    affinity_value: int
    affinity_expected: int
    sentinel_rect: list[int]
    sentinel_pixels_without_exclusion: int
    sentinel_pixels_with_exclusion_dxgi: int
    sentinel_pixels_with_exclusion_gdi: int
    leakage_pct: float
    capture_backend: str
    passed: bool
    note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _count_magenta_sentinel(frame_bgra: np.ndarray, rect: Rect) -> int:
    h, w = frame_bgra.shape[:2]
    r = rect.clip(w, h)
    patch = frame_bgra[r.y : r.bottom, r.x : r.right]
    # Sentinel RGB(255, 0, 255) -> BGRA(255, 0, 255, *)
    mask = (patch[:, :, 0] >= 240) & (patch[:, :, 1] <= 15) & (patch[:, :, 2] >= 240)
    return int(np.count_nonzero(mask))


def run_verify_hud(backend: str = "auto") -> HudVerifyReport:
    """Two-phase scientific proof of 0% HUD self-capture leakage under WDA_EXCLUDEFROMCAPTURE.

    Phase A (WDA_NONE): Draws a solid #FF00FF sentinel box and confirms capture DOES see it.
    Phase B (WDA_EXCLUDEFROMCAPTURE): Enables capture exclusion and confirms BOTH primary and GDI
    capture paths see exactly 0 sentinel pixels.
    """
    enable_per_monitor_dpi_v2()
    desktop = get_current_desktop_name()
    interactive_desktop = desktop.lower().endswith("\\default")
    sentinel = Rect(120, 120, 240, 120)
    hud = HudOverlay(exclude_from_capture=False)
    capturer = ScreenCapturer(enable_privacy_mask=False, backend=backend)
    gdi = GdiCapturer()

    try:
        hud.start()
        hud.set_boxes(
            [
                OverlayBox(
                    rect=sentinel,
                    label="",
                    color_rgb=(255, 0, 255),
                    fill_rgb=(255, 0, 255),
                    thickness=2,
                )
            ]
        )
        time.sleep(0.12)

        # Phase A: verify sentinel is visible on screen before exclusion.
        frame_before = capturer.grab(force_fresh=True)
        px_before_dxgi = _count_magenta_sentinel(frame_before.bgra, sentinel)
        px_before_gdi = _count_magenta_sentinel(gdi.grab(), sentinel)
        px_before = max(px_before_dxgi, px_before_gdi)

        # Phase B: enable WDA_EXCLUDEFROMCAPTURE and verify 0 leaked pixels.
        ok = hud.set_capture_excluded(True)
        affinity = hud.get_display_affinity()
        time.sleep(0.12)

        frame_after = capturer.grab(force_fresh=True)
        px_after_dxgi = _count_magenta_sentinel(frame_after.bgra, sentinel)
        px_after_gdi = _count_magenta_sentinel(gdi.grab(), sentinel)

        denom = max(1, px_before)
        leakage_pct = round((max(px_after_dxgi, px_after_gdi) / denom) * 100.0, 4)
        note = ""
        if px_before == 0 and not interactive_desktop:
            note = (
                f"Running on non-active Win32 desktop '{desktop}'; DWM does not composite "
                "scanout pixels here. Run `uv run hyperdive verify-hud` in your regular "
                "interactive PowerShell session (WinSta0\\Default) for live pixel proof."
            )
        passed = (
            ok
            and affinity == WDA_EXCLUDEFROMCAPTURE
            and px_before > 5000
            and px_after_dxgi == 0
            and px_after_gdi == 0
        )
        return HudVerifyReport(
            desktop=desktop,
            interactive_desktop=interactive_desktop,
            affinity_value=affinity,
            affinity_expected=WDA_EXCLUDEFROMCAPTURE,
            sentinel_rect=sentinel.to_list(),
            sentinel_pixels_without_exclusion=px_before,
            sentinel_pixels_with_exclusion_dxgi=px_after_dxgi,
            sentinel_pixels_with_exclusion_gdi=px_after_gdi,
            leakage_pct=leakage_pct,
            capture_backend=frame_after.backend,
            passed=passed,
            note=note,
        )
    finally:
        hud.stop()
        capturer.close()
        gdi.close()


@dataclass(slots=True)
class KillSwitchVerifyReport:
    hooks_installed: bool
    injected_events_ignored: bool
    abort_latency: LatencyStats
    modifier_release_ms: float
    interactive_triggered: bool
    interactive_reason: str
    passed: bool

    def to_dict(self) -> dict:
        return asdict(self)


def run_verify_killswitch(interactive: bool = False, timeout_s: float = 15.0) -> KillSwitchVerifyReport:
    """Verify OS WH_MOUSE_LL + WH_KEYBOARD_LL installation, injected filtering, and <=10ms abort."""
    enable_per_monitor_dpi_v2()
    clock = EpochClock(initial=1)
    ks = HardwareKillSwitch(clock, double_esc_window_ms=500.0, mouse_threshold_px=35.0)
    interactive_triggered = False
    interactive_reason = ""

    try:
        ks.start()
        hooks_ok = ks.hooks_active

        # 1. Confirm synthetic/injected input cannot self-trigger aborts.
        start_epoch = clock.current
        ks.state.arm(anchor_pos=(500, 500))
        ks.state.on_key_event(VK_ESCAPE, True, is_injected=True)
        ks.state.on_key_event(VK_ESCAPE, False, is_injected=True)
        ks.state.on_key_event(VK_ESCAPE, True, is_injected=True)
        ks.state.on_mouse_move(700, 700, is_injected=True)
        injected_ignored = clock.current == start_epoch and ks.state.armed
        ks.state.disarm()

        # 2. Measure thread wake-up + epoch cancellation latency across 20 triggers.
        latencies_ms: list[float] = []
        for i in range(20):
            base_epoch = clock.current
            woke_ns: list[int] = []
            ready_evt = threading.Event()

            def _consumer() -> None:
                ready_evt.set()
                if clock.wait_for_change(base_epoch, timeout=1.0):
                    woke_ns.append(time.perf_counter_ns())

            t = threading.Thread(target=_consumer)
            t.start()
            ready_evt.wait(timeout=0.5)
            time.sleep(0.002)

            t_trigger = time.perf_counter_ns()
            if i % 2 == 0:
                ks.state.on_key_event(VK_ESCAPE, True, False, now_ns=t_trigger - 100_000_000)
                ks.state.on_key_event(VK_ESCAPE, False, False, now_ns=t_trigger - 50_000_000)
                ks.state.on_key_event(VK_ESCAPE, True, False, now_ns=t_trigger)
                ks.state.on_key_event(VK_ESCAPE, False, False, now_ns=t_trigger + 1_000)
            else:
                ks.state.arm(anchor_pos=(100, 100))
                ks.state.on_mouse_move(160, 100, False, now_ns=t_trigger)

            t.join(timeout=1.0)
            if woke_ns:
                latencies_ms.append((woke_ns[0] - t_trigger) / 1_000_000.0)

        t_rel = time.perf_counter()
        release_held_modifiers()
        rel_ms = round((time.perf_counter() - t_rel) * 1000.0, 3)

        if interactive:
            ks.arm()
            since = clock.current
            print(
                f"Interactive kill-switch armed (timeout {timeout_s:.0f}s): "
                "double-tap Esc or move mouse >35px..."
            )
            if clock.wait_for_change(since, timeout=timeout_s):
                abort = clock.last_abort()
                if abort is not None:
                    interactive_triggered = True
                    interactive_reason = f"{abort.reason.value} ({abort.details})"

        stats = summarize_latencies(latencies_ms)
        passed = (
            hooks_ok
            and injected_ignored
            and stats.samples == 20
            and stats.p95_ms <= 10.0
            and (not interactive or interactive_triggered)
        )
        return KillSwitchVerifyReport(
            hooks_installed=hooks_ok,
            injected_events_ignored=injected_ignored,
            abort_latency=stats,
            modifier_release_ms=rel_ms,
            interactive_triggered=interactive_triggered,
            interactive_reason=interactive_reason,
            passed=passed,
        )
    finally:
        ks.stop()


@dataclass(slots=True)
class BenchmarkReport:
    desktop: str
    screen: list[int]
    capture_backend: str
    active_window_title: str
    active_window_exe: str
    uia_nodes_detected: int
    delta_full_tokens_est: int
    delta_diff_tokens_est: int
    capture_ms: LatencyStats
    dirty_diff_mutated_ms: LatencyStats
    uia_ms: LatencyStats
    ocr_dirty_rect_ms: LatencyStats
    tier0_loop_ms: LatencyStats

    def to_dict(self) -> dict:
        return asdict(self)


class _BenchWin32Fixture:
    """Native Win32 window with 16 interactive controls for UIA benchmarking when desktop has no foreground HWND."""

    def __init__(self) -> None:
        self._u32 = ctypes.WinDLL("user32", use_last_error=True)
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.hwnd = 0
        self._ready = threading.Event()
        self._class_name = f"HyperDiveBenchWin_{time.perf_counter_ns()}"
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._wndproc_ref = None

    def start(self) -> int:
        self._thread.start()
        self._ready.wait(timeout=3.0)
        return self.hwnd

    def stop(self) -> None:
        if self.hwnd:
            self._u32.PostMessageW(self.hwnd, 0x0010, 0, 0)  # WM_CLOSE
        self._thread.join(timeout=2.0)

    def _run(self) -> None:
        WNDPROC = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        )

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
                ("hIconSm", wintypes.HICON),
            ]

        self._u32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        self._u32.RegisterClassExW.restype = wintypes.ATOM
        self._u32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        self._u32.UnregisterClassW.restype = wintypes.BOOL
        self._u32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        self._u32.CreateWindowExW.restype = wintypes.HWND
        self._u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self._u32.DefWindowProcW.restype = ctypes.c_ssize_t
        self._u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self._u32.PostMessageW.restype = wintypes.BOOL
        self._u32.PostQuitMessage.argtypes = [ctypes.c_int]
        self._u32.PostQuitMessage.restype = None
        self._u32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        self._u32.GetMessageW.restype = wintypes.BOOL
        self._u32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        self._u32.TranslateMessage.restype = wintypes.BOOL
        self._u32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        self._u32.DispatchMessageW.restype = ctypes.c_ssize_t
        self._k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        self._k32.GetModuleHandleW.restype = wintypes.HMODULE

        hinst = self._k32.GetModuleHandleW(None)

        def _proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == 0x0002:  # WM_DESTROY
                self._u32.PostQuitMessage(0)
                return 0
            return self._u32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(_proc)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = self._class_name
        self._u32.RegisterClassExW(ctypes.byref(wc))

        hwnd = self._u32.CreateWindowExW(
            0, self._class_name, "HyperDive UIA Benchmark Fixture",
            0x00CF0000 | 0x10000000, 120, 120, 640, 420, None, None, hinst, None,
        )
        for idx in range(12):
            row, col = divmod(idx, 3)
            self._u32.CreateWindowExW(
                0, "BUTTON", f"Action {idx + 1}", 0x40000000 | 0x10000000,
                20 + col * 190, 20 + row * 48, 170, 36, hwnd, 100 + idx, hinst, None,
            )
        for idx in range(4):
            style = 0x40000000 | 0x10000000 | 0x00800000 | (0x0020 if idx == 3 else 0)
            self._u32.CreateWindowExW(
                0, "EDIT", f"Field {idx + 1}", style,
                20 + (idx % 2) * 280, 230 + (idx // 2) * 44, 260, 32, hwnd, 200 + idx, hinst, None,
            )

        self.hwnd = int(hwnd)
        self._ready.set()

        msg = wintypes.MSG()
        while self._u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            self._u32.TranslateMessage(ctypes.byref(msg))
            self._u32.DispatchMessageW(ctypes.byref(msg))

        self._u32.UnregisterClassW(self._class_name, hinst)


def run_benchmark(
    iterations: int = 40,
    ocr_iterations: int = 10,
    backend: str = "auto",
) -> BenchmarkReport:
    """Measure live p50/p95/p99 latency for capture, tile diff, UIA delta, and dirty-rect WinRT OCR."""
    enable_per_monitor_dpi_v2()
    desktop = get_current_desktop_name()
    screen_w, screen_h = get_primary_screen_size()
    capturer = ScreenCapturer(enable_privacy_mask=True, backend=backend)
    uia = UiaInspector()
    ocr = WinRtOcrEngine()
    fixture: _BenchWin32Fixture | None = None

    try:
        active_win = get_foreground_window_info()
        if not active_win.hwnd:
            fixture = _BenchWin32Fixture()
            fh = fixture.start()
            finfo = get_window_info(fh)
            if finfo is not None:
                active_win = finfo

        # Warmup COM, DXGI/WGC, and WinRT OCR pipelines.
        for _ in range(3):
            capturer.grab(force_fresh=False)
            uia.capture_delta(epoch=1, active_window=active_win, force_full=False)

        full_delta, uia_count, _ = uia.capture_delta(epoch=1, active_window=active_win, force_full=True)
        full_tokens = max(1, len(full_delta.to_json()) // 4)
        diff_delta, _, _ = uia.capture_delta(epoch=1, active_window=active_win, force_full=False)
        diff_tokens = max(1, len(diff_delta.to_json()) // 4)

        cap_times: list[float] = []
        diff_times: list[float] = []
        uia_times: list[float] = []
        tier0_times: list[float] = []

        base_frame = capturer.grab(force_fresh=True).bgra.copy()
        mutated_frame = base_frame.copy()
        mutated_frame[200:260, 200:360, :3] ^= 0x33

        for i in range(iterations):
            t_loop = time.perf_counter()
            _, _, u_ms = uia.capture_delta(epoch=i + 2, active_window=active_win, force_full=False)
            cframe = capturer.grab(force_fresh=False)
            loop_ms = (time.perf_counter() - t_loop) * 1000.0

            uia_times.append(u_ms)
            cap_times.append(cframe.capture_ms)
            tier0_times.append(loop_ms)

            # Worst-case full-resolution 64x64 dirty-rect diff timing on a real changed patch.
            t_d = time.perf_counter()
            compute_dirty_rects(base_frame, mutated_frame, tile_size=64)
            diff_times.append((time.perf_counter() - t_d) * 1000.0)

        # Measure real WinRT OCR over a cropped 480x160 dirty region on the current desktop.
        ocr_rect = Rect(80, 60, min(480, screen_w - 80), min(160, screen_h - 60))
        ocr.recognize_region(base_frame, ocr_rect)  # warmup
        ocr_times: list[float] = []
        for _ in range(ocr_iterations):
            _, o_ms = ocr.recognize_region(base_frame, ocr_rect)
            ocr_times.append(o_ms)

        return BenchmarkReport(
            desktop=desktop,
            screen=[screen_w, screen_h],
            capture_backend=capturer.backend,
            active_window_title=active_win.title,
            active_window_exe=active_win.exe,
            uia_nodes_detected=uia_count,
            delta_full_tokens_est=full_tokens,
            delta_diff_tokens_est=diff_tokens,
            capture_ms=summarize_latencies(cap_times),
            dirty_diff_mutated_ms=summarize_latencies(diff_times),
            uia_ms=summarize_latencies(uia_times),
            ocr_dirty_rect_ms=summarize_latencies(ocr_times),
            tier0_loop_ms=summarize_latencies(tier0_times),
        )
    finally:
        if fixture is not None:
            fixture.stop()
        uia.close()
        ocr.close()
        capturer.close()


def run_watch(duration_s: float = 10.0, fps: float = 8.0) -> None:
    """Run live Tutor Mode HUD highlighting focused window nodes until timeout or double-Esc."""
    engine = PerceptionEngine(enable_hud=True, enable_killswitch=True, enable_ocr=True)
    interval = 1.0 / max(1.0, fps)
    deadline = time.perf_counter() + duration_s
    start_epoch = engine.clock.current
    print(
        f"HyperDive Tutor HUD active for {duration_s:.1f}s "
        "(double-tap Esc anytime to abort immediately)..."
    )
    try:
        while time.perf_counter() < deadline:
            if not engine.clock.is_current(start_epoch):
                abort = engine.clock.last_abort()
                print(f"Kill-switch triggered: {abort}")
                break
            engine.step(update_hud=True)
            time.sleep(interval)
    finally:
        engine.close()


@dataclass(slots=True)
class Phase2BenchReport:
    precondition_check_ms: LatencyStats
    policy_eval_ms: LatencyStats
    speculative_step_ms: LatencyStats
    mid_stream_cancel_ms: float
    ghost_actions_after_cancel: int
    passed: bool

    def to_dict(self) -> dict:
        return asdict(self)


def run_benchmark_phase2(iterations: int = 100) -> Phase2BenchReport:
    """Benchmark Phase 2 local hot paths: preconditions, safety policy, speculative steps, and SSE abort."""
    import httpx
    from hyperdive.brain import BrainRouter
    from hyperdive.config import ResolvedProvider
    from hyperdive.executor import SpeculativeExecutor, verify_preconditions
    from hyperdive.policy import SafetyPolicy
    from hyperdive.protocol import (
        AbortReason,
        ActionBatch,
        ActionOp,
        ActionStep,
        ActiveWindow,
        BatchPreconditions,
        ControlMode,
        ScreenDelta,
        UiNode,
    )

    class _NoopDriver:
        def __init__(self) -> None:
            self.calls = 0

        def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
            self.calls += 1

        def type_text(self, text: str) -> None:
            self.calls += 1

        def hotkey(self, keys: Sequence[str]) -> None:
            self.calls += 1

        def scroll(self, delta: int, *, x: int | None = None, y: int | None = None) -> None:
            self.calls += 1

        def clipboard_set(self, text: str) -> None:
            self.calls += 1

        def open_app(self, app: str) -> None:
            self.calls += 1

    clock = EpochClock(initial=10)
    win = ActiveWindow("Settings — Chrome", "chrome.exe", Rect(0, 0, 1920, 1040), hwnd=999)
    n1 = UiNode(14, "Edit", "Search settings", Rect(400, 120, 320, 34), src="uia")
    n2 = UiNode(15, "Button", "Save changes", Rect(1410, 880, 132, 38), src="uia")
    node_map = {14: n1, 15: n2}
    batch = ActionBatch(
        epoch=10,
        mode="act",
        speech="Search and save.",
        preconditions=BatchPreconditions(
            exe="chrome.exe",
            require_ids=(14, 15),
            require_hashes={14: n1.signature(), 15: n2.signature()},
        ),
        actions=(
            ActionStep(op=ActionOp.HIGHLIGHT, id=14, label="Search", ms=0),
            ActionStep(op=ActionOp.CLICK, id=14),
            ActionStep(op=ActionOp.TYPE, text="theme"),
            ActionStep(op=ActionOp.CLICK, id=15),
        ),
    )

    policy = SafetyPolicy()
    driver = _NoopDriver()
    executor = SpeculativeExecutor(
        epoch_clock=clock,
        policy=policy,
        driver=driver,
        hud=None,
        killswitch=None,
        confirm_callback=lambda _r: False,
        get_active_window=lambda: win,
    )

    pre_times: list[float] = []
    pol_times: list[float] = []
    step_times: list[float] = []

    for _ in range(iterations):
        ok, _, p_ms = verify_preconditions(batch, active_window=win, node_map=node_map, epoch_clock=clock)
        assert ok
        pre_times.append(p_ms)

        t_pol = time.perf_counter()
        policy.evaluate(batch.actions[3], target_node=n2, active_window=win, control_mode=ControlMode.CONTROL)
        pol_times.append((time.perf_counter() - t_pol) * 1000.0)

        res = executor.execute_batch(
            batch,
            node_map=node_map,
            active_window=win,
            control_mode=ControlMode.CONTROL,
            skip_highlight_sleep=True,
        )
        assert res.completed
        for out in res.outcomes:
            step_times.append(out.elapsed_ms)

    # Measure mid-stream SSE epoch cancellation with zero ghost actions.
    cancel_trigger_ns: list[int] = []

    class _CancelStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"content":"{\\"epoch\\":10,"}}]}\n\n'
            cancel_trigger_ns.append(time.perf_counter_ns())
            clock.bump(AbortReason.DOUBLE_ESC, details="bench-phase2-cancel")
            yield b'data: {"choices":[{"delta":{"content":"\\"mode\\":\\"act\\"}"}}]}\n\n'
            yield b"data: [DONE]\n\n"

    transport = httpx.MockTransport(lambda _req: httpx.Response(200, stream=_CancelStream()))
    provider = ResolvedProvider(
        name="deepseek",
        api_style="openai",
        base_url="https://mock.local/v1",
        fast_model="deepseek-chat",
        slow_model="deepseek-reasoner",
        api_key_env=None,
    )
    router = BrainRouter(provider, epoch_clock=clock, transport=transport)
    delta = ScreenDelta(
        epoch=10,
        ts_ms=int(time.time() * 1000),
        screen=(1920, 1080),
        active_window=win,
        mode="full",
        added=[n1, n2],
    )
    resp = router.plan_batch(goal="Save settings", delta=delta)
    cancel_done_ns = time.perf_counter_ns()
    router.close()
    cancel_ms = round((cancel_done_ns - cancel_trigger_ns[0]) / 1_000_000.0, 3)

    # Confirm stale batch executes 0 ghost clicks after cancellation.
    before_calls = driver.calls
    stale_res = executor.execute_batch(
        batch,
        node_map=node_map,
        active_window=win,
        control_mode=ControlMode.CONTROL,
        skip_highlight_sleep=True,
    )
    ghost_actions = driver.calls - before_calls

    pre_stats = summarize_latencies(pre_times)
    pol_stats = summarize_latencies(pol_times)
    step_stats = summarize_latencies(step_times)
    passed = (
        resp.cancelled
        and not stale_res.completed
        and ghost_actions == 0
        and pre_stats.p95_ms <= 3.0
        and step_stats.p95_ms <= 25.0
        and cancel_ms <= 10.0
    )
    return Phase2BenchReport(
        precondition_check_ms=pre_stats,
        policy_eval_ms=pol_stats,
        speculative_step_ms=step_stats,
        mid_stream_cancel_ms=cancel_ms,
        ghost_actions_after_cancel=ghost_actions,
        passed=passed,
    )


@dataclass(slots=True)
class Phase3BenchReport:
    vad_frame_ms: LatencyStats
    voice_barge_in_ms: LatencyStats
    chat_barge_in_ms: LatencyStats
    jpeg_1080p_encode_ms: LatencyStats
    ghost_clicks_on_voice_barge_in: int
    ghost_clicks_on_chat_barge_in: int
    passed: bool

    def to_dict(self) -> dict:
        return asdict(self)


def run_benchmark_phase3(iterations: int = 30) -> Phase3BenchReport:
    """Benchmark Phase 3 DuplexGUI voice & chat barge-in (<=15ms, 0 ghost clicks), VAD, and Live JPEG."""
    from hyperdive.executor import SpeculativeExecutor
    from hyperdive.live_omni import encode_frame_jpeg
    from hyperdive.protocol import (
        ActionBatch,
        ActionOp,
        ActionStep,
        ActiveWindow,
        BatchPreconditions,
        ControlMode,
        UiNode,
    )
    from hyperdive.voice import FullDuplexVoiceController, LocalVad, PCM_FRAME_SAMPLES, PCM_INPUT_RATE

    # Synthesize realistic 20ms silence and voiced 440Hz speech PCM frames.
    t_axis = np.arange(PCM_FRAME_SAMPLES, dtype=np.float32) / float(PCM_INPUT_RATE)
    silence_pcm = np.zeros(PCM_FRAME_SAMPLES, dtype=np.int16).tobytes()
    speech_pcm = (0.35 * np.sin(2.0 * np.pi * 440.0 * t_axis) * 32767.0).astype(np.int16).tobytes()

    vad_times: list[float] = []
    voice_abort_times: list[float] = []
    chat_abort_times: list[float] = []
    jpeg_times: list[float] = []

    vad = LocalVad()
    for _ in range(iterations):
        r1 = vad.process_frame(silence_pcm)
        r2 = vad.process_frame(speech_pcm)
        vad_times.append(r1.elapsed_ms)
        vad_times.append(r2.elapsed_ms)
        vad.reset()

    win = ActiveWindow("Settings — Chrome", "chrome.exe", Rect(0, 0, 1920, 1040), hwnd=10)
    n1 = UiNode(1, "Edit", "Search", Rect(200, 100, 300, 32), src="uia")
    n2 = UiNode(2, "Button", "Save changes", Rect(500, 300, 120, 36), src="uia")
    nodes = {1: n1, 2: n2}

    ghost_voice = 0
    ghost_chat = 0

    for _ in range(iterations):
        # 1. Mid-click voice barge-in test
        clock = EpochClock(initial=1)
        voice = FullDuplexVoiceController(clock)
        voice.playback.enqueue(b"\x01\x02" * 4000)

        class _VoiceInterruptDriver:
            def __init__(self) -> None:
                self.count = 0
                self.barge_ms = 0.0

            def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
                self.count += 1
                if self.count == 1:
                    ev = voice.feed_pcm(speech_pcm)
                    if ev.barge_in_latency_ms is not None:
                        self.barge_ms = ev.barge_in_latency_ms

            def type_text(self, text: str) -> None:
                self.count += 1

            def hotkey(self, keys: Sequence[str]) -> None:
                self.count += 1

            def scroll(self, delta: int, *, x: int | None = None, y: int | None = None) -> None:
                self.count += 1

            def clipboard_set(self, text: str) -> None:
                self.count += 1

            def open_app(self, app: str) -> None:
                self.count += 1

        drv = _VoiceInterruptDriver()
        ex = SpeculativeExecutor(epoch_clock=clock, driver=drv, get_active_window=lambda: win)
        batch = ActionBatch(
            epoch=1,
            mode="act",
            speech="Click and type.",
            preconditions=BatchPreconditions(exe="chrome.exe", require_ids=(1, 2)),
            actions=(
                ActionStep(op=ActionOp.CLICK, id=1),
                ActionStep(op=ActionOp.TYPE, text="must not type"),
                ActionStep(op=ActionOp.CLICK, id=2),
            ),
        )
        res = ex.execute_batch(batch, node_map=nodes, active_window=win, control_mode=ControlMode.CONTROL)
        assert not res.completed and res.halted_reason == "epoch_interrupted"
        assert voice.playback.buffered_bytes == 0
        ghost_voice += max(0, drv.count - 1)
        voice_abort_times.append(drv.barge_ms)

        # 2. Mid-click chat-only barge-in test
        clock_c = EpochClock(initial=1)
        voice_c = FullDuplexVoiceController(clock_c)

        class _ChatInterruptDriver(_VoiceInterruptDriver):
            def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
                self.count += 1
                if self.count == 1:
                    t0 = time.perf_counter_ns()
                    voice_c.submit_chat_message("stop, open calendar instead", interrupt_active=True)
                    self.barge_ms = (time.perf_counter_ns() - t0) / 1_000_000.0

        drv_c = _ChatInterruptDriver()
        ex_c = SpeculativeExecutor(epoch_clock=clock_c, driver=drv_c, get_active_window=lambda: win)
        res_c = ex_c.execute_batch(batch, node_map=nodes, active_window=win, control_mode=ControlMode.CONTROL)
        assert not res_c.completed and res_c.halted_reason == "epoch_interrupted"
        ghost_chat += max(0, drv_c.count - 1)
        chat_abort_times.append(drv_c.barge_ms)

    # 3. 1080p BGRA -> 1280px JPEG Live Omni frame encode latency
    dummy_1080p = np.full((1080, 1920, 4), 140, dtype=np.uint8)
    dummy_1080p[100:400, 200:900, 0] = 220
    encode_frame_jpeg(dummy_1080p)  # warmup
    for _ in range(min(15, iterations)):
        _, enc_ms = encode_frame_jpeg(dummy_1080p, max_width=1280, quality=70)
        jpeg_times.append(enc_ms)

    vad_stats = summarize_latencies(vad_times)
    voice_stats = summarize_latencies(voice_abort_times)
    chat_stats = summarize_latencies(chat_abort_times)
    jpeg_stats = summarize_latencies(jpeg_times)
    passed = (
        ghost_voice == 0
        and ghost_chat == 0
        and vad_stats.p95_ms <= 2.0
        and voice_stats.p95_ms <= 15.0
        and chat_stats.p95_ms <= 15.0
    )
    return Phase3BenchReport(
        vad_frame_ms=vad_stats,
        voice_barge_in_ms=voice_stats,
        chat_barge_in_ms=chat_stats,
        jpeg_1080p_encode_ms=jpeg_stats,
        ghost_clicks_on_voice_barge_in=ghost_voice,
        ghost_clicks_on_chat_barge_in=ghost_chat,
        passed=passed,
    )
