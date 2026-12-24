"""Tests for the JSON-RPC 2.0 MCP stdio server (`hyperdive mcp`)."""

from __future__ import annotations

from dataclasses import dataclass
import io
import json
from typing import Literal, Sequence

import numpy as np

from hyperdive.mcp_server import HyperDiveMcpServer
from hyperdive.memory import ProceduralMemory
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
        memory=ProceduralMemory(":memory:"),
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
    assert {
        "get_screen_delta",
        "highlight",
        "act_batch",
        "wait_for_change",
        "get_status",
        "clear_hud",
        "inspect_screen",
        "recall_memory",
        "save_memory",
        "replay_memory",
        "watch_reflex",
    } <= tool_names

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

    # Procedural memory tools: save_memory -> recall_memory -> replay_memory in Control mode!
    save_res = srv.call_tool(
        "save_memory",
        {
            "goal": "Save settings fast",
            "exe": "chrome.exe",
            "steps": [{"op": "click", "target_role": "Button", "target_name": "Save changes", "target_src": "uia"}],
            "anchors": [{"label": "Save button", "x": 460, "y": 318, "src": "visual"}],
        },
    )
    assert save_res["saved"] is True
    skill_id = save_res["skill"]["skill_id"]

    rec_res = srv.call_tool("recall_memory", {"query": "save", "exe": "chrome.exe"})
    assert len(rec_res["skills"]) == 1
    assert len(rec_res["anchors"]) == 1
    assert rec_res["anchors"][0]["live_xy"] == [460, 318]

    rep_res = srv.call_tool("replay_memory", {"skill_id": skill_id})
    assert rep_res["replayed"] is True
    assert driver.events == [("click", 460, 318, "left", 1)]

    # Even a manually saved skill targeting an irreversible button STILL hits hardcoded Confirm Gate!
    danger_save = srv.call_tool(
        "save_memory",
        {
            "goal": "Danger delete",
            "exe": "chrome.exe",
            "steps": [{"op": "click", "target_role": "Button", "target_name": "Delete account", "target_src": "uia"}],
        },
    )
    danger_rep = srv.call_tool("replay_memory", {"skill_id": danger_save["skill"]["skill_id"]})
    assert danger_rep["replayed"] is False
    assert danger_rep["halted_reason"] == "user_denied:keyword:delete"
    assert len(driver.events) == 1  # No extra OS click!

    # watch_reflex tool runs locally and returns clean structured summary.
    rfx_res = srv.call_tool("watch_reflex", {"duration_s": 0.25, "max_triggers": 1})
    assert rfx_res["control_mode"] == "control"
    assert isinstance(rfx_res["actions"], list)

    # Last line was malformed JSON -> JSON-RPC -32700 Parse error
    assert replies[6]["error"]["code"] == -32700


def test_focus_window_session_memory_tab_recovery_and_anti_duplicate_open_app() -> None:
    perc = _FakePerception()
    driver = _RecordingDriver()
    focused_hwnds: list[int] = []

    # Simulate Chrome HWND 501 currently showing "New Tab" (after previously showing ChatGPT!),
    # plus Camera HWND 602 in foreground.
    windows = [
        {"hwnd": 602, "exe": "windowscamera.exe", "title": "Camera", "minimized": False, "rect": [0, 0, 1280, 720]},
        {"hwnd": 501, "exe": "chrome.exe", "title": "New Tab - Google Chrome", "minimized": True, "rect": [0, 0, 1920, 1040]},
    ]

    # When HWND 501 is focused, perception sees the Chrome window with a ChatGPT TabItem!
    def _step_with_tabs(**_kw):
        if focused_hwnds and focused_hwnds[-1] == 501:
            win = ActiveWindow("New Tab - Google Chrome", "chrome.exe", Rect(0, 0, 1920, 1040), hwnd=501)
            nodes = [
                UiNode(31, "TabItem", "ChatGPT", Rect(100, 10, 160, 32), src="uia"),
                UiNode(32, "TabItem", "New Tab", Rect(270, 10, 140, 32), src="uia"),
            ]
        else:
            win = ActiveWindow("ChatGPT - Google Chrome", "chrome.exe", Rect(0, 0, 1920, 1040), hwnd=501)
            nodes = [UiNode(10, "Document", "ChatGPT", Rect(0, 80, 1920, 960), src="uia")]
        delta = ScreenDelta(
            epoch=perc.clock.current,
            ts_ms=1797950123456,
            screen=(1920, 1080),
            active_window=win,
            mode="full",
            added=nodes,
        )
        return _FakeStep(delta=delta, frame=_FakeFrame())

    perc.step = _step_with_tabs  # type: ignore[method-assign]

    srv = HyperDiveMcpServer(
        perception=perc,  # type: ignore[arg-type]
        control_mode=ControlMode.CONTROL,
        driver=driver,
        enable_hud=False,
        enable_killswitch=False,
        get_active_window=lambda: ActiveWindow("Camera", "windowscamera.exe", Rect(0, 0, 1280, 720), hwnd=602),
        list_windows_fn=lambda: windows,
        focus_hwnd_fn=lambda h: (focused_hwnds.append(h), True)[1],
        memory=ProceduralMemory(":memory:"),
    )

    # Step 1: Observe ChatGPT on HWND 501 earlier in the session -> stored in _window_memory!
    d1 = srv.call_tool("get_screen_delta", {"force_full": True})
    assert len(d1["open_windows"]) == 2
    assert 501 in srv._window_memory

    # Step 2: Later, while on Camera, Chrome switched to "New Tab". Asking focus_window("ChatGPT")
    # finds HWND 501 via _window_memory, focuses it, AND clicks the "ChatGPT" TabItem!
    res_focus = srv.call_tool("focus_window", {"query": "ChatGPT"})
    assert res_focus["focused"] is True
    assert focused_hwnds[-1] == 501
    assert res_focus["switched_tab"] == "ChatGPT"
    assert ("click", 180, 26, "left", 1) in driver.events

    # Step 3: Anti-duplicate open_app — calling open_app("chrome.exe") or open_app("https://chatgpt.com")
    # focuses existing HWND 501 instead of spawning a duplicate Chrome window!
    prev_events = len(driver.events)
    res_dup = srv.call_tool(
        "act_batch",
        {"epoch": perc.clock.current, "actions": [{"op": "open_app", "app": "chrome.exe"}]},
    )
    assert res_dup["completed"] is True
    assert res_dup["reused_existing_window"] is True
    assert len(driver.events) == prev_events  # ZERO ShellExecuteW open_app calls!

    res_dup_url = srv.call_tool(
        "act_batch",
        {"epoch": perc.clock.current, "actions": [{"op": "open_app", "app": "https://chatgpt.com"}]},
    )
    assert res_dup_url["completed"] is True
    assert res_dup_url["reused_existing_window"] is True
    assert len(driver.events) == prev_events

    # Step 4: Deep search URL still launches normally via open_app (NOT intercepted as duplicate!).
    res_search = srv.call_tool(
        "act_batch",
        {
            "epoch": perc.clock.current,
            "actions": [{"op": "open_app", "app": "https://www.youtube.com/results?search_query=MrBeast"}],
        },
    )
    assert res_search["completed"] is True
    assert res_search.get("reused_existing_window") is not True
    assert driver.events[-1] == ("open_app", "https://www.youtube.com/results?search_query=MrBeast")

    # Step 5: Session context summary preserves open windows & recent history across reconnects.
    ctx = srv.session_context_summary()
    assert "OPEN WINDOWS RIGHT NOW" in ctx
    assert "RECENT ACTIONS THIS SESSION" in ctx


def test_browser_action_uia_tabs_close_tabs_navigate_and_self_healing_label_click() -> None:
    from hyperdive.browser_cdp import BrowserCdpClient

    perc = _FakePerception()
    driver = _RecordingDriver()
    focused: list[int] = []
    windows = [
        {"hwnd": 801, "exe": "chrome.exe", "title": "Facebook - Google Chrome", "minimized": False, "rect": [0, 0, 1920, 1040]},
    ]
    uia_tabs = [
        {"hwnd": 801, "exe": "chrome.exe", "title": "Facebook", "rect": [40, 0, 200, 44], "cx": 140, "cy": 22},
        {"hwnd": 801, "exe": "chrome.exe", "title": "Twitch", "rect": [250, 0, 200, 44], "cx": 350, "cy": 22},
        {"hwnd": 801, "exe": "chrome.exe", "title": "YouTube", "rect": [460, 0, 200, 44], "cx": 560, "cy": 22},
    ]
    srv = HyperDiveMcpServer(
        perception=perc,  # type: ignore[arg-type]
        control_mode=ControlMode.CONTROL,
        driver=driver,
        enable_hud=False,
        enable_killswitch=False,
        get_active_window=lambda: perc.win,
        list_windows_fn=lambda: windows,
        focus_hwnd_fn=lambda h: (focused.append(h), True)[1],
        list_tabs_fn=lambda _h, _e: list(uia_tabs),
        cdp=BrowserCdpClient(ports=(), negative_cache_s=60.0),
        memory=ProceduralMemory(":memory:"),
    )

    # 1. list_tabs works via UIA even with zero CDP!
    lt = srv.call_tool("browser_action", {"action": "list_tabs"})
    assert lt["backend"] == "uia"
    assert [t["title"] for t in lt["tabs"]] == ["Facebook", "Twitch", "YouTube"]

    # 2. switch_tab clicks the exact UIA TabItem!
    sw = srv.call_tool("browser_action", {"action": "switch_tab", "query": "Twitch"})
    assert sw["backend"] == "uia" and sw["switched"] is True
    assert ("click", 350, 22, "left", 1) in driver.events

    # Simulate real browser removing a tab when middle-clicked (proving post-close verification!).
    orig_click = driver.click

    def _closing_click(x: int, y: int, *, button: Literal["left", "right", "middle"] = "left", clicks: int = 1) -> None:
        orig_click(x, y, button=button, clicks=clicks)
        if button == "middle":
            for i, t in enumerate(list(uia_tabs)):
                if int(t["cx"]) == x and int(t["cy"]) == y:
                    uia_tabs.pop(i)
                    break

    driver.click = _closing_click  # type: ignore[method-assign]

    # 3. close_tabs(keep="Facebook") middle-clicks YouTube THEN Twitch RIGHT-TO-LEFT and verifies both closed!
    driver.events.clear()
    cl = srv.call_tool("browser_action", {"action": "close_tabs", "keep": "Facebook"})
    assert cl["backend"] == "uia" and cl["completed"] is True and cl["closed"] == 2
    assert cl["closed_titles"] == ["YouTube", "Twitch"]  # Right-to-left order!
    assert cl["still_open"] == []
    assert cl["remaining_tabs"] == ["Facebook"]
    assert driver.events == [
        ("click", 560, 22, "middle", 1),
        ("click", 350, 22, "middle", 1),
    ]

    # 4. navigate without CDP falls back cleanly to open_app (never returns dead navigated=False!).
    nav = srv.call_tool("browser_action", {"action": "navigate", "url": "youtube.com/results?search_query=Coco+Martin"})
    assert nav["navigated"] is True
    assert ("open_app", "https://youtube.com/results?search_query=Coco+Martin") in driver.events

    # 5. Self-healing click(label="Save changes") inside act_batch resolves node 14 automatically!
    driver.events.clear()
    heal = srv.call_tool(
        "act_batch",
        {"epoch": perc.clock.current, "actions": [{"op": "click", "label": "Save changes"}]},
    )
    assert heal["completed"] is True
    assert ("click", 460, 318, "left", 1) in driver.events

    # 6. browser_action scroll/top/back work reliably and target active window center!
    scroll_calls: list[tuple] = []
    driver.scroll = lambda d, x=None, y=None, **_kw: scroll_calls.append((d, x, y))  # type: ignore[method-assign]
    sc_down = srv.call_tool("browser_action", {"action": "scroll", "direction": "down", "amount": 8})
    assert sc_down["scrolled"] is True
    assert scroll_calls == [(-8, 960, 520)]  # Centered on 1920x1040 active window!

    driver.events.clear()
    sc_top = srv.call_tool("browser_action", {"action": "scroll", "direction": "top"})
    assert sc_top["scrolled"] is True
    assert ("hotkey", ("ctrl", "home")) in driver.events

    bk = srv.call_tool("browser_action", {"action": "back"})
    assert bk["completed"] is True
    assert ("hotkey", ("alt", "left")) in driver.events


def test_close_tabs_detects_leave_site_modal_and_refuses_to_lie() -> None:
    from hyperdive.browser_cdp import BrowserCdpClient

    perc = _FakePerception()
    driver = _RecordingDriver()
    # Tabs NEVER disappear when middle-clicked because Chrome popped a "Leave site?" modal!
    stuck_tabs = [
        {"hwnd": 801, "exe": "chrome.exe", "title": "Facebook", "rect": [40, 0, 200, 44], "cx": 140, "cy": 22},
        {"hwnd": 801, "exe": "chrome.exe", "title": "Twitch", "rect": [250, 0, 200, 44], "cx": 350, "cy": 22},
        {"hwnd": 801, "exe": "chrome.exe", "title": "YouTube Draft", "rect": [460, 0, 200, 44], "cx": 560, "cy": 22},
    ]

    def _modal_step(**_kw):
        win = ActiveWindow("Leave site?", "chrome.exe", Rect(600, 300, 500, 200), hwnd=999)
        delta = ScreenDelta(
            epoch=perc.clock.current,
            ts_ms=1798000000000,
            screen=(1920, 1080),
            active_window=win,
            mode="full",
            added=[
                UiNode(1, "Button", "Leave", Rect(880, 440, 80, 34), src="uia"),
                UiNode(2, "Button", "Cancel", Rect(970, 440, 80, 34), src="uia"),
            ],
        )
        return _FakeStep(delta=delta, frame=_FakeFrame())

    perc.step = _modal_step  # type: ignore[method-assign]
    srv = HyperDiveMcpServer(
        perception=perc,  # type: ignore[arg-type]
        control_mode=ControlMode.CONTROL,
        driver=driver,
        enable_hud=False,
        enable_killswitch=False,
        get_active_window=lambda: perc.win,
        list_windows_fn=lambda: [{"hwnd": 801, "exe": "chrome.exe", "title": "YouTube Draft - Google Chrome", "minimized": False, "rect": [0, 0, 1920, 1040]}],
        focus_hwnd_fn=lambda _h: True,
        list_tabs_fn=lambda _h, _e: list(stuck_tabs),
        cdp=BrowserCdpClient(ports=(), negative_cache_s=60.0),
        memory=ProceduralMemory(":memory:"),
    )

    res = srv.call_tool("browser_action", {"action": "close_tabs", "keep": "Facebook"})
    assert res["completed"] is False
    assert res["closed"] == 0
    assert res["still_open"] == ["YouTube Draft", "Twitch"]
    assert res["blocking_dialog"]["detected"] is True
    assert "Leave" in res["blocking_dialog"]["buttons"]
    assert "Cancel" in res["blocking_dialog"]["buttons"]
    # Stopped immediately on the modal instead of blindly clicking Twitch!
    assert driver.events == [("click", 560, 22, "middle", 1)]
