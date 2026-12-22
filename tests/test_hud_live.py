"""Live Windows integration test for HudOverlay Win32 styles and WDA_EXCLUDEFROMCAPTURE affinity."""

from __future__ import annotations

import ctypes
from ctypes import wintypes

from hyperdive.hud import (
    HudOverlay,
    WDA_EXCLUDEFROMCAPTURE,
    WDA_NONE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
)
from hyperdive.protocol import OverlayBox, Rect

_user32 = ctypes.WinDLL("user32", use_last_error=True)
GWL_EXSTYLE = -20
_user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t


def test_hud_overlay_applies_clickthrough_styles_and_display_affinity() -> None:
    hud = HudOverlay(exclude_from_capture=True)
    hud.start()
    try:
        assert hud.hwnd != 0
        ex_style = int(_user32.GetWindowLongPtrW(hud.hwnd, GWL_EXSTYLE))
        required = (
            WS_EX_LAYERED
            | WS_EX_TRANSPARENT
            | WS_EX_TOPMOST
            | WS_EX_TOOLWINDOW
            | WS_EX_NOACTIVATE
        )
        assert (ex_style & required) == required

        # Verify OS actually stored WDA_EXCLUDEFROMCAPTURE (0x11).
        assert hud.get_display_affinity() == WDA_EXCLUDEFROMCAPTURE

        # Draw boxes & toggle affinity cleanly across owning UI thread.
        hud.set_boxes(
            [OverlayBox(rect=Rect(100, 100, 180, 50), label="Save", badge_id=1)],
            banner="HyperDive TUTOR",
        )
        assert hud.set_capture_excluded(False)
        assert hud.get_display_affinity() == WDA_NONE
        assert hud.set_capture_excluded(True)
        assert hud.get_display_affinity() == WDA_EXCLUDEFROMCAPTURE
    finally:
        hud.stop()
