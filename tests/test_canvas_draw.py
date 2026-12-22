"""Tests for declarative Pillow vector canvas renderer, CF_DIB encoder & MCP draw_on_canvas."""

from __future__ import annotations

import struct

from hyperdive.canvas_draw import image_to_cf_dib, render_vector_scene
from hyperdive.mcp_server import HyperDiveMcpServer
from hyperdive.memory import ProceduralMemory
from hyperdive.protocol import ActiveWindow, ControlMode, EpochClock, Rect


def test_render_checkerboard_and_vector_shapes_produces_valid_cf_dib() -> None:
    img = render_vector_scene(
        {
            "width": 640,
            "height": 640,
            "bg": "#ffffff",
            "elements": [
                {
                    "type": "checkerboard",
                    "rows": 8,
                    "cols": 8,
                    "size": 520,
                    "light": "#f0d9b5",
                    "dark": "#b58863",
                    "border": "#3e2723",
                    "labels": True,
                }
            ],
        }
    )
    assert img.size == (640, 640)
    # Sample adjacent chessboard squares (cell size = 65px starting at x=60, y=60): must alternate!
    sq_a1 = img.getpixel((60 + 32, 60 + 32))
    sq_b1 = img.getpixel((60 + 65 + 32, 60 + 32))
    assert sq_a1 == (0xF0, 0xD9, 0xB5)
    assert sq_b1 == (0xB5, 0x88, 0x63)

    dib = image_to_cf_dib(img)
    # Valid Windows BITMAPINFOHEADER starts with biSize == 40, biWidth == 640, biHeight == 640.
    bi_size, bi_w, bi_h = struct.unpack("<Iii", dib[:12])
    assert bi_size == 40
    assert bi_w == 640
    assert bi_h == 640


def test_mcp_draw_on_canvas_respects_tutor_mode_and_pastes_in_control_mode() -> None:
    class _StubPerc:
        clock = EpochClock(initial=1)
        hud = None
        killswitch = None

        class capturer:
            backend = "winrt"

        class uia:
            _events = None

    class _Driver:
        def __init__(self) -> None:
            self.events: list[tuple] = []

        def click(self, x: int, y: int, **kw) -> None:
            self.events.append(("click", x, y))

        def drag_path(self, pts, **kw) -> None:
            self.events.append(("drag", len(pts)))

        def type_text(self, text: str) -> None:
            self.events.append(("type", text))

        def hotkey(self, keys) -> None:
            self.events.append(("hotkey", tuple(keys)))

        def scroll(self, delta: int, **kw) -> None:
            pass

        def clipboard_set(self, text: str) -> None:
            pass

        def clipboard_set_image_dib(self, dib: bytes) -> None:
            self.events.append(("clipboard_dib", len(dib)))

        def open_app(self, app: str) -> None:
            self.events.append(("open_app", app))

    paint_win = ActiveWindow("Untitled - Paint", "mspaint.exe", Rect(100, 50, 1200, 800), hwnd=1)
    drv = _Driver()
    srv = HyperDiveMcpServer(
        perception=_StubPerc(),  # type: ignore[arg-type]
        control_mode=ControlMode.TUTOR,
        driver=drv,  # type: ignore[arg-type]
        enable_hud=False,
        enable_killswitch=False,
        get_active_window=lambda: paint_win,
        memory=ProceduralMemory(":memory:"),
    )

    spec = {"width": 400, "height": 400, "elements": [{"type": "checkerboard", "rows": 8, "cols": 8, "size": 320}]}

    # Safe Tutor mode renders but NEVER touches clipboard or sends Ctrl+V!
    r_tutor = srv.call_tool("draw_on_canvas", spec)
    assert r_tutor["rendered"] is True
    assert r_tutor["pasted"] is False
    assert drv.events == []

    # Control mode sets CF_DIB clipboard, focuses canvas interior, and pastes with Ctrl+V!
    srv.toggle_control_mode()
    r_ctrl = srv.call_tool("draw_on_canvas", spec)
    assert r_ctrl["pasted"] is True
    assert drv.events[0][0] == "clipboard_dib"
    assert drv.events[0][1] > 100_000
    assert drv.events[-1] == ("hotkey", ("ctrl", "v"))
