"""Tests for the JSON-RPC 2.0 MCP stdio server (`hyperdive mcp`)."""

from __future__ import annotations

from dataclasses import dataclass
import io
import json
from typing import Literal, Sequence

import numpy as np

from hyperdive.mcp_server import HyperDiveMcpServer
from hyperdive.protocol import (
    ActiveWindow,
    ControlMode,
    EpochClock,
    Rect,
    ScreenDelta,
    UiNode,
)


@dataclass
class _FakeFrame:
    backend: str = "winrt"


@dataclass
class _FakeStep:
    delta: ScreenDelta
    frame: _FakeFrame
    uia_ms: float = 0.2
    capture_ms: float = 1.9
    ocr_ms: float = 0.0
    total_ms: float = 2.1


class _FakeCapturer:
    backend = "winrt"

    def grab(self, force_fresh: bool = False):
        class _F:
            bgra = np.full((600, 800, 4), 120, dtype=np.uint8)
            capture_ms = 1.8
            backend = "winrt"

        return _F()


class _FakeUia:
    _events = None


class _FakePerception:
    def __init__(self) -> None:
        self.clock = EpochClock(initial=5)
        self.hud = None
        self.killswitch = None
        self.capturer = _FakeCapturer()
        self.uia = _FakeUia()
        self.win = ActiveWindow("Settings — Chrome", "chrome.exe", Rect(0, 0, 1920, 1040), hwnd=88)

    def step(self, *, force_full: bool = False, force_ocr: bool = False, update_hud: bool = False) -> _FakeStep:
        nodes = [
            UiNode(14, "Button", "Save changes", Rect(400, 300, 120, 36), src="uia"),
            UiNode(15, "Button", "Delete account", Rect(400, 360, 140, 36), src="uia"),
        ]
        delta = ScreenDelta(
            epoch=self.clock.current,
            ts_ms=1797950123456,
            screen=(1920, 1080),
            active_window=self.win,
            mode="full",
            added=nodes,
        )
        return _FakeStep(delta=delta, frame=_FakeFrame())

    def close(self) -> None:
        pass


class _RecordingDriver:
    def __init__(self) -> None:
        self.events: list[tuple] = []

    def click(self, x: int, y: int, *, button: Literal["left", "right", "middle"] = "left", clicks: int = 1) -> None:
        self.events.append(("click", x, y, button, clicks))

    def type_text(self, text: str) -> None:
        self.events.append(("type", text))

    def hotkey(self, keys: Sequence[str]) -> None:
        self.events.append(("hotkey", tuple(keys)))

    def scroll(self, delta: int, *, x: int | None = None, y: int | None = None) -> None:
        self.events.append(("scroll", delta))

    def clipboard_set(self, text: str) -> None:
        self.events.append(("clipboard", text))

    def open_app(self, app: str) -> None:
        self.events.append(("open_app", app))


def test_mcp_stdio_handshake_tools_and_safety_gates() -> None:
    perc = _FakePerception()
    driver = _RecordingDriver()
    srv = HyperDiveMcpServer(
        perception=perc,  # type: ignore[arg-type]
        control_mode=ControlMode.TUTOR,
        driver=driver,
        confirm_callback=lambda _r: False,
        enable_hud=False,
        enable_killswitch=False,
        get_active_window=lambda: perc.win,
    )

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_screen_delta", "arguments": {"force_full": True}}},
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "act_batch",
                "arguments": {
                    "epoch": 5,
                    "preconditions": {"exe": "chrome.exe", "require_ids": [14]},
                    "actions": [{"op": "click", "id": 14}],
                },
            },
        },
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "get_status", "arguments": {}}},
    ]

    stdin = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n{bad json\n")
    stdout = io.StringIO()
    srv.serve_stdio(stdin=stdin, stdout=stdout)

    replies = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    # 6 requests + 1 parse error (notification produces no reply)
    assert len(replies) == 7

    assert replies[0]["result"]["serverInfo"]["name"] == "hyperdive"
    assert replies[1]["result"] == {}
    tool_names = {t["name"] for t in replies[2]["result"]["tools"]}
    assert {"get_screen_delta", "highlight", "act_batch", "wait_for_change", "get_status", "clear_hud", "inspect_screen"} <= tool_names

    # Verify inspect_screen returns both text metadata and an MCP image/jpeg block!
    img_reply = srv.handle_message(
        {"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": "inspect_screen", "arguments": {"region": [0, 0, 400, 300], "grid": True}}}
    )
    assert img_reply is not None
    content = img_reply["result"]["content"]
    assert content[0]["type"] == "text"
    assert content[1]["type"] == "image"
    assert content[1]["mimeType"] == "image/jpeg"
    assert len(content[1]["data"]) > 100

    delta_payload = json.loads(replies[3]["result"]["content"][0]["text"])
    assert delta_payload["control_mode"] == "tutor"
    assert len(delta_payload["delta"]["added"]) == 2

    # In default Tutor mode, act_batch converts click to highlight_only (0 real OS clicks!)
    act_payload = json.loads(replies[4]["result"]["content"][0]["text"])
    assert act_payload["completed"] is True
    assert act_payload["outcomes"][0]["status"] == "highlighted_tutor"
    assert driver.events == []

    # Even after toggling to Control Mode, Delete click is STILL intercepted by hardcoded Confirm Gate!
    assert srv.toggle_control_mode() == ControlMode.CONTROL
    del_res = srv.call_tool(
        "act_batch",
        {
            "epoch": 5,
            "preconditions": {"exe": "chrome.exe", "require_ids": [15]},
            "actions": [{"op": "click", "id": 15}],
        },
    )
    assert del_res["completed"] is False
    assert del_res["halted_reason"] == "user_denied:keyword:delete"
    assert driver.events == []

    # Last line was malformed JSON -> JSON-RPC -32700 Parse error
    assert replies[6]["error"]["code"] == -32700
