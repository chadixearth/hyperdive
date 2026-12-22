"""Unit tests for 64x64 dirty-rect diffing and PrivacyMask window redaction."""

from __future__ import annotations

import time

import numpy as np

from hyperdive.capture import PrivacyMask, compute_dirty_rects
from hyperdive.protocol import ActiveWindow, Rect


def test_dirty_rects_identical_frame_returns_empty() -> None:
    frame = np.full((1080, 1920, 4), 120, dtype=np.uint8)
    assert compute_dirty_rects(frame, frame.copy(), tile_size=64) == []


def test_dirty_rects_detects_single_patch_and_bottom_taskbar_strip() -> None:
    prev = np.zeros((1080, 1920, 4), dtype=np.uint8)
    curr = prev.copy()
    # Patch in main tile grid
    curr[130:170, 260:310, 0] = 255
    # Patch in bottom 56px remainder strip (1080 = 16*64 + 56)
    curr[1040:1075, 1800:1850, 2] = 255

    t0 = time.perf_counter()
    rects = compute_dirty_rects(prev, curr, tile_size=64, merge_pad=16)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert len(rects) == 2
    assert any(r.intersects(Rect(260, 130, 50, 40)) for r in rects)
    assert any(r.intersects(Rect(1800, 1040, 50, 35)) for r in rects)
    # 1080p uint32 tile diff should finish well under 15ms even in unoptimized test env.
    assert elapsed_ms < 25.0


def test_privacy_mask_redacts_sensitive_windows_and_clips_bounds() -> None:
    frame = np.full((1080, 1920, 4), 200, dtype=np.uint8)
    windows = [
        ActiveWindow(title="Editor - VS Code", exe="code.exe", rect=Rect(0, 0, 800, 600), hwnd=1),
        ActiveWindow(title="Vault - 1Password", exe="1password.exe", rect=Rect(100, 100, 300, 200), hwnd=2),
        ActiveWindow(
            title="Online Banking - Chrome",
            exe="chrome.exe",
            rect=Rect(1800, 950, 300, 250),  # overflows screen edges
            hwnd=3,
        ),
    ]

    mask = PrivacyMask()
    masked, redacted = mask.apply(frame, windows, in_place=False)

    assert len(redacted) == 2
    assert Rect(100, 100, 300, 200) in redacted
    assert Rect(1800, 950, 120, 130) in redacted

    # Original frame untouched
    assert int(frame[150, 150, 0]) == 200
    # Masked sensitive regions are zeroed RGB with opaque alpha
    assert np.all(masked[100:300, 100:400, :3] == 0)
    assert np.all(masked[100:300, 100:400, 3] == 255)
    assert np.all(masked[950:1080, 1800:1920, :3] == 0)
    # Non-sensitive window pixels preserved
    assert int(masked[50, 50, 0]) == 200
