"""Unit tests for the <20ms local fast-intent reflex router (0 LLM round-trips)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Sequence

from hyperdive.browser_cdp import BrowserCdpClient
from hyperdive.fast_intent import try_fast_intent
from hyperdive.mcp_server import HyperDiveMcpServer
from hyperdive.memory import ProceduralMemory
from hyperdive.protocol import ActiveWindow, ControlMode, EpochClock, Rect, ScreenDelta, UiNode


@dataclass
class _FakeStep:
    delta: ScreenDelta
    frame: object = None
    uia_ms: float = 0.1
    capture_ms: float = 0.5
    ocr_ms: float = 0.0
    total_ms: float = 0.6


class _FakePerc:
    def __init__(self) -> None:
        self.clock = EpochClock(initial=1)
        self.hud = None
        self.killswitch = None
        self.capturer = type("C", (), {"backend": "winrt"})()
        self.uia = type("U", (), {"_events": None})()
        self.win = ActiveWindow("Camera", "windowscamera.exe", Rect(0, 0, 1280, 720), hwnd=602)

    def step(self, **_kw) -> _FakeStep:
        delta = ScreenDelta(
            epoch=self.clock.current,
            ts_ms=1798000000000,
            screen=(1920, 1080),
            active_window=self.win,
            mode="full",
            added=[UiNode(1, "Button", "Save", Rect(100, 100, 80, 32), src="uia")],
        )
        return _FakeStep(delta=delta)


class _FakeDriver:
    def __init__(self) -> None:
        self.events: list[tuple] = []

    def click(self, x: int, y: int, *, button: Literal["left", "right", "middle"] = "left", clicks: int = 1) -> None:
        self.events.append(("click", x, y))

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


def test_fast_intent_executes_deterministic_commands_locally_and_escalates_complex_prompts() -> None:
    perc = _FakePerc()
    driver = _FakeDriver()
    focused: list[int] = []
    windows = [
        {"hwnd": 602, "exe": "windowscamera.exe", "title": "Camera", "minimized": False, "rect": [0, 0, 1280, 720]},
        {"hwnd": 501, "exe": "chrome.exe", "title": "ChatGPT - Google Chrome", "minimized": False, "rect": [0, 0, 1920, 1040]},
    ]
    offline_cdp = BrowserCdpClient(ports=(), negative_cache_s=60.0)
    srv = HyperDiveMcpServer(
        perception=perc,  # type: ignore[arg-type]
        control_mode=ControlMode.CONTROL,
        driver=driver,
        enable_hud=False,
        enable_killswitch=False,
        get_active_window=lambda: perc.win,
        list_windows_fn=lambda: windows,
        focus_hwnd_fn=lambda h: (focused.append(h), True)[1],
        cdp=offline_cdp,
        memory=ProceduralMemory(":memory:"),
    )

    # 1. "Go back to ChatGPT, the image you generated" -> instant focus_window HWND 501 (<100ms, 0 LLM calls!).
    r_back = try_fast_intent("Go back to ChatGPT, the image you generated", srv)
    assert r_back is not None and r_back.handled is True
    assert r_back.intent == "focus_window"
    assert focused == [501]

    # 2. "Open camera" -> focuses existing Camera HWND 602 without duplicate spawn!
    r_cam = try_fast_intent("Open camera", srv)
    assert r_cam is not None and r_cam.handled is True
    assert focused[-1] == 602

    # 3. "Open notepad" -> launches notepad directly via open_app!
    r_np = try_fast_intent("Open notepad", srv)
    assert r_np is not None and r_np.handled is True
    assert ("open_app", "notepad") in driver.events

    # 4. Hotkeys & scroll execute locally with 0 LLM round-trips.
    r_scroll = try_fast_intent("scroll down", srv)
    assert r_scroll is not None and r_scroll.intent == "scroll"
    assert ("scroll", -6) in driver.events

    r_vol = try_fast_intent("turn up the volume", srv)
    assert r_vol is not None and r_vol.intent == "volume_up"
    assert ("hotkey", ("volume_up",)) in driver.events

    r_tab = try_fast_intent("close tab", srv)
    assert r_tab is not None and r_tab.intent == "close_tab"
    assert ("hotkey", ("ctrl", "w")) in driver.events

    r_pause = try_fast_intent("pause video", srv)
    assert r_pause is not None and r_pause.intent == "play_pause"
    assert ("hotkey", ("space",)) in driver.events

    # 5. Multi-step, creative, or destructive prompts MUST return None (escalate to LLM + Confirm Gate!).
    for complex_prompt in [
        "Open Chrome and search MrBeast on YouTube",
        "Go back to ChatGPT and ask it to make the sky purple",
        "Draw a chessboard in Paint",
        "Delete my account",
        "Pay now",
        "What is on my screen right now?",
    ]:
        assert try_fast_intent(complex_prompt, srv) is None, f"Should escalate: {complex_prompt}"

    # 6. Browser CDP switch_tab fallback inside MCP tool when CDP is unavailable.
    fb = srv.call_tool("browser_action", {"action": "switch_tab", "query": "ChatGPT"})
    assert fb["cdp_available"] is False
    assert fb["fallback"] == "focus_window"
    assert fb["focused"] is True

    # 7. Local fast-intent "Close Twitch and the other tabs except Facebook" runs via UIA tabs!
    live_tabs = [
        {"hwnd": 501, "exe": "chrome.exe", "title": "Facebook", "rect": [40, 0, 200, 44], "cx": 140, "cy": 22},
        {"hwnd": 501, "exe": "chrome.exe", "title": "Twitch", "rect": [250, 0, 200, 44], "cx": 350, "cy": 22},
    ]
    orig_click = driver.click

    def _sim_close_click(x: int, y: int, *, button: Literal["left", "right", "middle"] = "left", clicks: int = 1) -> None:
        orig_click(x, y, button=button, clicks=clicks)
        if button == "middle":
            for i, t in enumerate(list(live_tabs)):
                if int(t["cx"]) == x and int(t["cy"]) == y:
                    live_tabs.pop(i)
                    break

    driver.click = _sim_close_click  # type: ignore[method-assign]
    srv._list_tabs_for_hwnd = lambda _h, _e: list(live_tabs)
    r_cl = try_fast_intent("Close Twitch and the other tabs except Facebook", srv)
    assert r_cl is not None and r_cl.handled is True
    assert r_cl.intent == "close_other_tabs"
    assert r_cl.tool_result and r_cl.tool_result["closed"] == 1 and r_cl.tool_result["completed"] is True
