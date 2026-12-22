"""On-demand local WinRT OCR (`Windows.Media.Ocr`) over in-memory BGRA dirty rectangles."""

from __future__ import annotations

import asyncio
import time
from typing import Sequence

import numpy as np

from hyperdive.protocol import Rect, UiNode
from hyperdive.uia import is_sensitive_field


class WinRtOcrEngine:
    """Zero-disk-I/O wrapper around Windows built-in `Windows.Media.Ocr`."""

    def __init__(self, max_regions: int = 4) -> None:
        from winrt.windows.graphics.imaging import (
            BitmapAlphaMode,
            BitmapPixelFormat,
            SoftwareBitmap,
        )
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.security.cryptography import CryptographicBuffer

        self._SoftwareBitmap = SoftwareBitmap
        self._BitmapPixelFormat = BitmapPixelFormat
        self._BitmapAlphaMode = BitmapAlphaMode
        self._CryptographicBuffer = CryptographicBuffer
        self._max_regions = max_regions

        engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            raise RuntimeError(
                "Windows.Media.Ocr engine unavailable: ensure at least one Windows OCR language pack is installed."
            )
        self._engine = engine
        self._loop = asyncio.new_event_loop()

    async def _recognize_crop_async(self, crop_bgra: np.ndarray):
        h, w = crop_bgra.shape[:2]
        contiguous = np.ascontiguousarray(crop_bgra, dtype=np.uint8)
        ibuf = self._CryptographicBuffer.create_from_byte_array(contiguous.tobytes())
        sb = self._SoftwareBitmap.create_copy_from_buffer(
            ibuf,
            self._BitmapPixelFormat.BGRA8,
            w,
            h,
            self._BitmapAlphaMode.PREMULTIPLIED,
        )
        return await self._engine.recognize_async(sb)

    def recognize_region(
        self,
        frame_bgra: np.ndarray,
        region: Rect,
        start_id: int = 1000,
        max_ocr_width: int = 1100,
    ) -> tuple[list[UiNode], float]:
        """Run WinRT OCR on a single cropped rectangle of `frame_bgra` (auto-decimates large 1080p regions)."""
        t0 = time.perf_counter()
        h, w = frame_bgra.shape[:2]
        clipped = region.clip(w, h)
        if clipped.w < 8 or clipped.h < 8:
            return [], (time.perf_counter() - t0) * 1000.0

        crop = frame_bgra[clipped.y : clipped.bottom, clipped.x : clipped.right]
        if crop.ndim != 3 or crop.shape[2] != 4:
            if crop.ndim == 3 and crop.shape[2] == 3:
                alpha = np.full((crop.shape[0], crop.shape[1], 1), 255, dtype=np.uint8)
                crop = np.concatenate([crop, alpha], axis=2)
            else:
                raise ValueError(f"Expected HxWx4 BGRA frame, got shape {crop.shape}")

        # 2x integer decimation on large (>1100px) regions cuts WinRT OCR time ~3-4x (~160ms -> ~40ms).
        scale = 1
        if clipped.w > max_ocr_width and clipped.h >= 32:
            crop = crop[::2, ::2]
            scale = 2

        result = self._loop.run_until_complete(self._recognize_crop_async(crop))
        nodes: list[UiNode] = []
        next_id = start_id

        for line in result.lines:
            text = (line.text or "").strip()
            if not text:
                continue
            words = list(line.words)
            if not words:
                continue
            left = min(w_item.bounding_rect.x for w_item in words) * scale
            top = min(w_item.bounding_rect.y for w_item in words) * scale
            right = max(w_item.bounding_rect.x + w_item.bounding_rect.width for w_item in words) * scale
            bottom = max(w_item.bounding_rect.y + w_item.bounding_rect.height for w_item in words) * scale
            box = Rect.from_ltrb(
                clipped.x + int(round(left)),
                clipped.y + int(round(top)),
                clipped.x + int(round(right)),
                clipped.y + int(round(bottom)),
            ).clip(w, h)
            if box.is_empty:
                continue

            nodes.append(
                UiNode(
                    id=next_id,
                    role="Text",
                    name=text[:120],
                    rect=box,
                    src="ocr",
                    sensitive=is_sensitive_field(text, "", False),
                    stable_key=f"ocr:{box.x},{box.y}:{text[:32]}",
                )
            )
            next_id += 1

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return nodes, elapsed_ms

    def recognize_regions(
        self,
        frame_bgra: np.ndarray,
        regions: Sequence[Rect],
        start_id: int = 1000,
    ) -> tuple[list[UiNode], float]:
        """Run OCR across up to `max_regions` dirty rectangles, prioritized by area."""
        t0 = time.perf_counter()
        if not regions:
            return [], 0.0
        ordered = sorted(regions, key=lambda r: r.area, reverse=True)[: self._max_regions]
        all_nodes: list[UiNode] = []
        cur_id = start_id
        for reg in ordered:
            nodes, _ = self.recognize_region(frame_bgra, reg, start_id=cur_id)
            all_nodes.extend(nodes)
            cur_id += len(nodes)
        return all_nodes, (time.perf_counter() - t0) * 1000.0

    def close(self) -> None:
        if getattr(self, "_loop", None) is not None and not self._loop.is_closed():
            self._loop.close()
