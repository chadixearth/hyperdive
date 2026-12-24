"""Tier 1 screen capture (DXGI via dxcam + GDI fallback), 64x64 dirty-rect diff, and privacy masking."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import io
import threading
import time
from typing import Iterable, Sequence

import numpy as np
from PIL import Image, ImageDraw

from hyperdive.dpi import (
    enable_per_monitor_dpi_v2,
    enumerate_visible_windows,
    get_primary_screen_size,
)
from hyperdive.protocol import ActiveWindow, Rect

DEFAULT_SENSITIVE_PROCESSES: tuple[str, ...] = (
    "1password.exe",
    "bitwarden.exe",
    "keepass.exe",
    "keepassxc.exe",
    "lastpass.exe",
    "dashlane.exe",
    "enpass.exe",
    "nordpass.exe",
    "roboform.exe",
    "credentialuibroker.exe",
)

DEFAULT_SENSITIVE_TITLE_KEYWORDS: tuple[str, ...] = (
    "1password",
    "bitwarden",
    "keepass",
    "lastpass",
    "password manager",
    "windows security",
    "credential manager",
    "online banking",
    "incognito",
    "inprivate",
    "private browsing",
)


@dataclass(slots=True)
class CaptureFrame:
    """Result of a single screen capture pass."""

    bgra: np.ndarray
    dirty_rects: list[Rect]
    redacted_rects: list[Rect]
    backend: str
    changed: bool
    capture_ms: float
    diff_ms: float


def _merge_rects(rects: list[Rect], pad: int = 16) -> list[Rect]:
    """Merge overlapping or nearby dirty rectangles into minimal bounding boxes."""
    if len(rects) <= 1:
        return rects
    merged = list(rects)
    changed = True
    while changed:
        changed = False
        next_merged: list[Rect] = []
        used = [False] * len(merged)
        for i, base in enumerate(merged):
            if used[i]:
                continue
            cur = base
            used[i] = True
            for j in range(i + 1, len(merged)):
                if not used[j] and cur.intersects(merged[j], pad=pad):
                    cur = cur.union(merged[j])
                    used[j] = True
                    changed = True
            next_merged.append(cur)
        merged = next_merged
    return merged


def compute_dirty_rects(
    prev_bgra: np.ndarray | None,
    curr_bgra: np.ndarray,
    tile_size: int = 64,
    merge_pad: int = 16,
) -> list[Rect]:
    """Compute merged dirty rectangles between two BGRA frames using vectorized uint64/uint32 tile diffing."""
    h, w = curr_bgra.shape[:2]
    if prev_bgra is None or prev_bgra.shape != curr_bgra.shape:
        return [Rect(0, 0, w, h)]

    # Fast full-frame identity check on C-contiguous uint32 view (4 bytes per BGRA pixel).
    prev_u32 = np.ascontiguousarray(prev_bgra).view(np.uint32).reshape(h, w)
    curr_u32 = np.ascontiguousarray(curr_bgra).view(np.uint32).reshape(h, w)

    if np.array_equal(prev_u32, curr_u32):
        return []

    dirty_tiles: list[Rect] = []
    full_rows = h // tile_size
    full_cols = w // tile_size
    rem_h = h - full_rows * tile_size
    rem_w = w - full_cols * tile_size

    if full_rows > 0 and full_cols > 0:
        if tile_size % 2 == 0:
            # 64-bit comparison (2 BGRA pixels per word) halves memory bandwidth & boolean allocation.
            half_tile = tile_size // 2
            a64 = (
                prev_u32[: full_rows * tile_size, : full_cols * tile_size]
                .view(np.uint64)
                .reshape(full_rows, tile_size, full_cols, half_tile)
            )
            b64 = (
                curr_u32[: full_rows * tile_size, : full_cols * tile_size]
                .view(np.uint64)
                .reshape(full_rows, tile_size, full_cols, half_tile)
            )
            diff_mask = np.any(a64 != b64, axis=(1, 3))
        else:
            a = prev_u32[: full_rows * tile_size, : full_cols * tile_size].reshape(
                full_rows, tile_size, full_cols, tile_size
            )
            b = curr_u32[: full_rows * tile_size, : full_cols * tile_size].reshape(
                full_rows, tile_size, full_cols, tile_size
            )
            diff_mask = np.any(a != b, axis=(1, 3))

        ys, xs = np.nonzero(diff_mask)
        for ty, tx in zip(ys.tolist(), xs.tolist()):
            dirty_tiles.append(Rect(tx * tile_size, ty * tile_size, tile_size, tile_size))

    # Bottom remainder strip (e.g., 56px taskbar strip on 1080p with 64px tiles)
    if rem_h > 0 and full_cols > 0:
        y0 = full_rows * tile_size
        a_bot = prev_u32[y0:, : full_cols * tile_size].reshape(rem_h, full_cols, tile_size)
        b_bot = curr_u32[y0:, : full_cols * tile_size].reshape(rem_h, full_cols, tile_size)
        bot_mask = np.any(a_bot != b_bot, axis=(0, 2))
        for tx in np.nonzero(bot_mask)[0].tolist():
            dirty_tiles.append(Rect(tx * tile_size, y0, tile_size, rem_h))

    # Right remainder strip
    if rem_w > 0 and full_rows > 0:
        x0 = full_cols * tile_size
        a_right = prev_u32[: full_rows * tile_size, x0:].reshape(full_rows, tile_size, rem_w)
        b_right = curr_u32[: full_rows * tile_size, x0:].reshape(full_rows, tile_size, rem_w)
        right_mask = np.any(a_right != b_right, axis=(1, 2))
        for ty in np.nonzero(right_mask)[0].tolist():
            dirty_tiles.append(Rect(x0, ty * tile_size, rem_w, tile_size))

    # Bottom-right corner remainder
    if rem_h > 0 and rem_w > 0:
        y0 = full_rows * tile_size
        x0 = full_cols * tile_size
        if not np.array_equal(prev_u32[y0:, x0:], curr_u32[y0:, x0:]):
            dirty_tiles.append(Rect(x0, y0, rem_w, rem_h))

    return _merge_rects(dirty_tiles, pad=merge_pad)


class PrivacyMask:
    """Redacts sensitive desktop windows from captured pixel buffers before OCR/model handoff."""

    def __init__(
        self,
        sensitive_processes: Iterable[str] = DEFAULT_SENSITIVE_PROCESSES,
        sensitive_title_keywords: Iterable[str] = DEFAULT_SENSITIVE_TITLE_KEYWORDS,
    ) -> None:
        self._processes = {p.lower() for p in sensitive_processes}
        self._keywords = tuple(k.lower() for k in sensitive_title_keywords)

    def is_sensitive(self, window: ActiveWindow) -> bool:
        exe = window.exe.lower()
        if exe and exe in self._processes:
            return True
        title = window.title.lower()
        return any(kw in title for kw in self._keywords)

    def apply(
        self,
        frame_bgra: np.ndarray,
        windows: Sequence[ActiveWindow],
        in_place: bool = False,
    ) -> tuple[np.ndarray, list[Rect]]:
        h, w = frame_bgra.shape[:2]
        redacted: list[Rect] = []
        for win in windows:
            if self.is_sensitive(win):
                clipped = win.rect.clip(w, h)
                if not clipped.is_empty:
                    redacted.append(clipped)

        if not redacted:
            return frame_bgra, []

        target = frame_bgra if in_place else frame_bgra.copy()
        for r in redacted:
            target[r.y : r.bottom, r.x : r.right, :3] = 0
            if target.shape[2] == 4:
                target[r.y : r.bottom, r.x : r.right, 3] = 255
        return target, redacted


def encode_visual_crop(
    frame_bgra: np.ndarray,
    crop_rect: Rect,
    *,
    grid: bool = True,
    grid_step: int = 150,
    max_width: int = 1280,
    quality: int = 72,
) -> tuple[str, int, int]:
    """Crop a BGRA frame to crop_rect, optionally overlay a physical-pixel coordinate grid, return base64 JPEG."""
    h, w = frame_bgra.shape[:2]
    r = crop_rect.clip(w, h)
    if r.is_empty:
        r = Rect(0, 0, w, h)
    patch = np.ascontiguousarray(frame_bgra[r.y : r.bottom, r.x : r.right, :])
    img = Image.frombuffer("RGB", (r.w, r.h), memoryview(patch), "raw", "BGRX", 0, 1).copy()

    if grid:
        draw = ImageDraw.Draw(img)
        step = max(50, int(grid_step))
        first_x = ((r.x + step - 1) // step) * step
        for sx in range(first_x, r.right, step):
            lx = sx - r.x
            draw.line([(lx, 0), (lx, r.h)], fill=(0, 229, 255), width=1)
            draw.rectangle([(lx + 2, 2), (lx + 38, 15)], fill=(15, 23, 42))
            draw.text((lx + 4, 3), str(sx), fill=(0, 229, 255))
        first_y = ((r.y + step - 1) // step) * step
        for sy in range(first_y, r.bottom, step):
            ly = sy - r.y
            draw.line([(0, ly), (r.w, ly)], fill=(0, 229, 255), width=1)
            draw.rectangle([(2, ly + 2), (38, ly + 15)], fill=(15, 23, 42))
            draw.text((4, ly + 3), str(sy), fill=(0, 229, 255))

    if max_width > 0 and img.width > max_width:
        scale = max_width / float(img.width)
        img = img.resize((max_width, max(1, int(round(img.height * scale)))), Image.Resampling.BILINEAR)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=False)
    return base64.b64encode(buf.getvalue()).decode("ascii"), img.width, img.height


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


class GdiCapturer:
    """Fast reusable-DIBSection Win32 GDI fallback capturer (BGRA)."""

    SRCCOPY = 0x00CC0020
    CAPTUREBLT = 0x40000000

    def __init__(self) -> None:
        enable_per_monitor_dpi_v2()
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self._user32.GetDC.argtypes = [wintypes.HWND]
        self._user32.GetDC.restype = wintypes.HDC
        self._user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        self._user32.ReleaseDC.restype = ctypes.c_int
        self._gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        self._gdi32.CreateCompatibleDC.restype = wintypes.HDC
        self._gdi32.DeleteDC.argtypes = [wintypes.HDC]
        self._gdi32.DeleteDC.restype = wintypes.BOOL
        self._gdi32.CreateDIBSection.argtypes = [
            wintypes.HDC,
            ctypes.POINTER(_BITMAPINFO),
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.HANDLE,
            wintypes.DWORD,
        ]
        self._gdi32.CreateDIBSection.restype = wintypes.HBITMAP
        self._gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        self._gdi32.SelectObject.restype = wintypes.HGDIOBJ
        self._gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        self._gdi32.DeleteObject.restype = wintypes.BOOL
        self._gdi32.BitBlt.argtypes = [
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.DWORD,
        ]
        self._gdi32.BitBlt.restype = wintypes.BOOL

        self._w, self._h = get_primary_screen_size()
        self._screen_dc = self._user32.GetDC(0)
        self._mem_dc = self._gdi32.CreateCompatibleDC(self._screen_dc)
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = self._w
        bmi.bmiHeader.biHeight = -self._h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB
        self._bits_ptr = ctypes.c_void_p()
        self._hbmp = self._gdi32.CreateDIBSection(
            self._mem_dc,
            ctypes.byref(bmi),
            0,
            ctypes.byref(self._bits_ptr),
            None,
            0,
        )
        self._old_obj = self._gdi32.SelectObject(self._mem_dc, self._hbmp)
        buf_type = ctypes.c_ubyte * (self._w * self._h * 4)
        self._view = np.ctypeslib.as_array(buf_type.from_address(self._bits_ptr.value)).reshape(
            self._h, self._w, 4
        )

    def grab(self) -> np.ndarray:
        self._gdi32.BitBlt(
            self._mem_dc,
            0,
            0,
            self._w,
            self._h,
            self._screen_dc,
            0,
            0,
            self.SRCCOPY | self.CAPTUREBLT,
        )
        return self._view.copy()

    def close(self) -> None:
        if getattr(self, "_mem_dc", None):
            if getattr(self, "_old_obj", None):
                self._gdi32.SelectObject(self._mem_dc, self._old_obj)
                self._old_obj = None
            if getattr(self, "_hbmp", None):
                self._gdi32.DeleteObject(self._hbmp)
                self._hbmp = None
            self._gdi32.DeleteDC(self._mem_dc)
            self._mem_dc = None
        if getattr(self, "_screen_dc", None):
            self._user32.ReleaseDC(0, self._screen_dc)
            self._screen_dc = None


class ScreenCapturer:
    """DXGI Desktop Duplication -> WinRT WGC -> GDI capturer with dirty-rect diff and privacy mask."""

    def __init__(
        self,
        tile_size: int = 64,
        merge_pad: int = 16,
        privacy_mask: PrivacyMask | None = None,
        enable_privacy_mask: bool = True,
        exclude_hwnds: set[int] | None = None,
        prefer_dxgi: bool = True,
        backend: str = "auto",
        threaded: bool = True,
        target_fps: int = 120,
    ) -> None:
        enable_per_monitor_dpi_v2()
        self._tile_size = tile_size
        self._merge_pad = merge_pad
        self._privacy_mask = privacy_mask or PrivacyMask()
        self._enable_privacy_mask = enable_privacy_mask
        self._exclude_hwnds = exclude_hwnds or set()
        self._threaded = threaded
        self._target_fps = target_fps
        self._camera = None
        self._gdi: GdiCapturer | None = None
        self._backend = "gdi"
        self._last_raw_frame: np.ndarray | None = None

        requested = backend.lower()
        if not prefer_dxgi and requested == "auto":
            requested = "gdi"

        if requested == "auto":
            self._init_dxcam_cascade(("dxgi", "winrt"))
        elif requested in ("dxgi", "winrt"):
            self._init_dxcam_cascade((requested,))

        if self._camera is None:
            self._gdi = GdiCapturer()
            self._backend = "gdi"

    def _init_dxcam_cascade(self, backends: Sequence[str]) -> None:
        try:
            import dxcam
        except Exception:
            return

        for candidate in backends:
            try:
                cam = dxcam.create(
                    output_color="BGRA",
                    backend=candidate,
                    processor_backend="numpy",
                )
                if cam is not None:
                    if self._threaded:
                        cam.start(target_fps=self._target_fps, video_mode=True)
                        # Wait briefly for the first frame to populate the ring buffer.
                        deadline = time.perf_counter() + 0.25
                        while time.perf_counter() < deadline:
                            if cam.grab(copy=False) is not None:
                                break
                            time.sleep(0.002)
                    self._camera = cam
                    self._backend = candidate
                    return
            except Exception:
                continue

    @property
    def backend(self) -> str:
        return self._backend

    def _grab_raw_dxgi(self, force_fresh: bool = False, timeout_ms: float = 40.0) -> tuple[np.ndarray | None, bool]:
        """Return (frame, is_new). In threaded mode reads straight from dxcam's ring buffer."""
        if self._camera is None:
            return None, False
        if getattr(self._camera, "is_capturing", False):
            if force_fresh:
                frame = self._camera.get_latest_frame()
                return (frame.copy() if frame is not None else None), frame is not None
            frame = self._camera.grab(copy=True)
            if frame is not None:
                return frame, True
            return self._last_raw_frame, False

        deadline = time.perf_counter() + (timeout_ms / 1000.0)
        while True:
            frame = self._camera.grab(copy=True, new_frame_only=force_fresh)
            if frame is not None:
                return frame, True
            if not force_fresh and self._last_raw_frame is not None:
                return self._last_raw_frame, False
            if time.perf_counter() >= deadline:
                return None, False
            time.sleep(0.001)

    def grab(self, force_fresh: bool = False) -> CaptureFrame:
        """Capture the primary screen, compute dirty rectangles, and apply the privacy mask."""
        t0 = time.perf_counter()
        backend_used = self._backend
        is_new = True

        frame: np.ndarray | None = None
        if self._camera is not None:
            try:
                frame, is_new = self._grab_raw_dxgi(force_fresh=force_fresh)
            except Exception:
                frame = None

        if frame is None:
            if self._gdi is None:
                self._gdi = GdiCapturer()
            frame = self._gdi.grab()
            backend_used = "gdi"
            is_new = True

        t_cap = time.perf_counter()

        if not is_new and self._last_raw_frame is not None:
            dirty_rects: list[Rect] = []
            changed = False
        else:
            dirty_rects = compute_dirty_rects(
                self._last_raw_frame,
                frame,
                tile_size=self._tile_size,
                merge_pad=self._merge_pad,
            )
            changed = len(dirty_rects) > 0
            self._last_raw_frame = frame

        t_diff = time.perf_counter()

        redacted_rects: list[Rect] = []
        out_frame = frame
        if self._enable_privacy_mask:
            windows = enumerate_visible_windows(exclude_hwnds=self._exclude_hwnds)
            out_frame, redacted_rects = self._privacy_mask.apply(frame, windows, in_place=False)

        return CaptureFrame(
            bgra=out_frame,
            dirty_rects=dirty_rects,
            redacted_rects=redacted_rects,
            backend=backend_used,
            changed=changed,
            capture_ms=(t_cap - t0) * 1000.0,
            diff_ms=(t_diff - t_cap) * 1000.0,
        )

    def reset_diff_state(self) -> None:
        self._last_raw_frame = None

    def close(self) -> None:
        cam = self._camera
        self._camera = None
        if cam is not None:
            # dxcam.stop() internally joins its capture thread for up to 10s, which makes Ctrl+C
            # feel frozen on Windows WGC/DXGI; bound teardown to 0.5s on a daemon thread.
            def _stop_cam() -> None:
                try:
                    if getattr(cam, "is_capturing", False):
                        cam.stop()
                    cam.release()
                except BaseException:
                    pass

            t = threading.Thread(target=_stop_cam, name="hyperdive-cap-close", daemon=True)
            t.start()
            t.join(timeout=0.5)
        if self._gdi is not None:
            try:
                self._gdi.close()
            except Exception:
                pass
            self._gdi = None
