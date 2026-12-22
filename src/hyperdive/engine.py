"""Phase 1 Tier 0 -> Tier 1 perception coordinator combining UIA, DXGI, WinRT OCR, HUD, and safety."""

from __future__ import annotations

from dataclasses import dataclass
import time

from hyperdive.capture import CaptureFrame, ScreenCapturer
from hyperdive.dpi import enable_per_monitor_dpi_v2, get_foreground_window_info
from hyperdive.hud import HudOverlay
from hyperdive.ocr import WinRtOcrEngine
from hyperdive.protocol import EpochClock, OverlayBox, Rect, ScreenDelta, UiNode
from hyperdive.safety import HardwareKillSwitch
from hyperdive.uia import UiaInspector


@dataclass(slots=True)
class PerceptionStep:
    """Measured output of one Tier 0 / Tier 1 perception cycle."""

    delta: ScreenDelta
    frame: CaptureFrame
    uia_node_count: int
    ocr_node_count: int
    uia_ms: float
    capture_ms: float
    diff_ms: float
    ocr_ms: float
    total_ms: float
    stale: bool


class PerceptionEngine:
    """Coordinates local eyes (UIA + DXGI + OCR), click-through HUD, and epoch safety."""

    def __init__(
        self,
        *,
        enable_hud: bool = False,
        enable_killswitch: bool = False,
        enable_ocr: bool = True,
        enable_privacy_mask: bool = True,
        ocr_fallback_threshold: int = 3,
    ) -> None:
        enable_per_monitor_dpi_v2()
        self.clock = EpochClock(initial=1)
        self._ocr_threshold = ocr_fallback_threshold
        self.hud: HudOverlay | None = HudOverlay(exclude_from_capture=True) if enable_hud else None
        self.killswitch: HardwareKillSwitch | None = (
            HardwareKillSwitch(self.clock) if enable_killswitch else None
        )
        self._exclude_hwnds: set[int] = set()
        if self.hud is not None:
            self.hud.start()
            if self.hud.hwnd:
                self._exclude_hwnds.add(self.hud.hwnd)
        if self.killswitch is not None:
            self.killswitch.start()

        self.capturer = ScreenCapturer(
            enable_privacy_mask=enable_privacy_mask,
            exclude_hwnds=self._exclude_hwnds,
        )
        self.uia = UiaInspector()
        self.ocr: WinRtOcrEngine | None = WinRtOcrEngine() if enable_ocr else None

    def step(
        self,
        *,
        force_full: bool = False,
        force_ocr: bool = False,
        update_hud: bool = False,
        max_hud_boxes: int = 24,
    ) -> PerceptionStep:
        t0 = time.perf_counter()
        epoch = self.clock.current
        active_window = get_foreground_window_info()

        delta, uia_count, uia_ms = self.uia.capture_delta(
            epoch=epoch,
            active_window=active_window,
            force_full=force_full,
        )
        frame = self.capturer.grab(force_fresh=False)

        ocr_nodes: list[UiNode] = []
        ocr_ms = 0.0
        if self.ocr is not None and (force_ocr or uia_count < self._ocr_threshold):
            regions: list[Rect] = []
            aw = active_window.rect
            for dr in frame.dirty_rects:
                if dr.intersects(aw):
                    # Clip dirty rect strictly to active_window so background apps aren't OCR'd.
                    clipped = Rect.from_ltrb(
                        max(dr.x, aw.x),
                        max(dr.y, aw.y),
                        min(dr.right, aw.right),
                        min(dr.bottom, aw.bottom),
                    )
                    if not clipped.is_empty:
                        regions.append(clipped)
            if not regions and not aw.is_empty:
                regions = [aw]
            ocr_nodes, ocr_ms = self.ocr.recognize_regions(frame.bgra, regions, start_id=1000)
            if ocr_nodes:
                delta = ScreenDelta(
                    epoch=delta.epoch,
                    ts_ms=delta.ts_ms,
                    screen=delta.screen,
                    active_window=delta.active_window,
                    mode=delta.mode,
                    added=[*delta.added, *ocr_nodes],
                    removed=delta.removed,
                    focused_id=delta.focused_id,
                    visual_patch_attached=True,
                )

        total_ms = (time.perf_counter() - t0) * 1000.0
        stale = not self.clock.is_current(epoch)

        if update_hud and self.hud is not None:
            boxes: list[OverlayBox] = []
            for node in delta.added[:max_hud_boxes]:
                color = (255, 196, 0) if node.src == "ocr" else (0, 229, 255)
                if node.sensitive:
                    color = (255, 82, 82)
                boxes.append(
                    OverlayBox(
                        rect=node.rect,
                        label=node.name[:24] or node.role,
                        badge_id=node.id,
                        color_rgb=color,
                        thickness=2,
                    )
                )
            banner = (
                f"HyperDive TUTOR | Ep {epoch} | {frame.backend.upper()} {frame.capture_ms:.1f}ms "
                f"| UIA {uia_ms:.1f}ms ({uia_count}) | OCR {ocr_ms:.1f}ms"
            )
            self.hud.set_boxes(boxes, banner=banner)

        return PerceptionStep(
            delta=delta,
            frame=frame,
            uia_node_count=uia_count,
            ocr_node_count=len(ocr_nodes),
            uia_ms=uia_ms,
            capture_ms=frame.capture_ms,
            diff_ms=frame.diff_ms,
            ocr_ms=ocr_ms,
            total_ms=total_ms,
            stale=stale,
        )

    def close(self) -> None:
        if self.hud is not None:
            self.hud.stop()
        if self.killswitch is not None:
            self.killswitch.stop()
        if self.ocr is not None:
            self.ocr.close()
        self.uia.close()
        self.capturer.close()
