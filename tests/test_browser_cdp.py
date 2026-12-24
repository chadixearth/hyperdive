"""End-to-end tests for zero-dependency Chrome/Edge CDP client and SafetyPolicy DOM guards."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any

import websockets

from hyperdive.browser_cdp import BrowserCdpClient
from hyperdive.protocol import ControlMode


def _start_mock_cdp():
    state: dict[str, Any] = {
        "activated": [],
        "ws_commands": [],
        "eval_result": None,
    }

    async def ws_handler(ws) -> None:
        async for raw in ws:
            msg = json.loads(raw)
            mid = msg["id"]
            method = msg["method"]
            params = msg.get("params") or {}
            state["ws_commands"].append((method, params))
            if method == "Runtime.evaluate":
                await ws.send(json.dumps({"id": mid, "result": {"result": {"value": state["eval_result"]}}}))
            else:
                await ws.send(json.dumps({"id": mid, "result": {}}))

    ws_loop = asyncio.new_event_loop()
    ws_ready = threading.Event()
    ws_holder: dict[str, Any] = {}

    def _run_ws() -> None:
        asyncio.set_event_loop(ws_loop)

        async def _boot():
            srv = await websockets.serve(ws_handler, "127.0.0.1", 0)
            return srv, srv.sockets[0].getsockname()[1]

        srv, port = ws_loop.run_until_complete(_boot())
        ws_holder["srv"] = srv
        ws_holder["port"] = port
        ws_ready.set()
        ws_loop.run_forever()

    ws_thread = threading.Thread(target=_run_ws, daemon=True)
    ws_thread.start()
    assert ws_ready.wait(timeout=3.0)
    ws_url = f"ws://127.0.0.1:{ws_holder['port']}/devtools/page/tab-gpt"

    tabs_payload = [
        {"id": "tab-yt", "type": "page", "title": "MrBeast - YouTube", "url": "https://www.youtube.com/watch?v=1", "webSocketDebuggerUrl": ws_url},
        {"id": "tab-gpt", "type": "page", "title": "Neon Cyberpunk Cat", "url": "https://chatgpt.com/c/abc123", "webSocketDebuggerUrl": ws_url},
        {"id": "ext-1", "type": "page", "title": "Extension", "url": "chrome-extension://xyz/bg.html", "webSocketDebuggerUrl": ws_url},
        {"id": "sw-1", "type": "service_worker", "title": "SW", "url": "https://chatgpt.com/sw.js"},
    ]

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/json/version":
                body = json.dumps({"Browser": "Chrome/132.0"}).encode("utf-8")
            elif self.path == "/json/list":
                body = json.dumps(tabs_payload).encode("utf-8")
            elif self.path.startswith("/json/activate/"):
                state["activated"].append(self.path.split("/")[-1])
                body = b"Target activated"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    http_port = httpd.server_address[1]
    http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    http_thread.start()

    def _close() -> None:
        httpd.shutdown()
        httpd.server_close()
        http_thread.join(timeout=2.0)

        async def _stop_ws() -> None:
            ws_holder["srv"].close()
            await ws_holder["srv"].wait_closed()

        asyncio.run_coroutine_threadsafe(_stop_ws(), ws_loop).result(timeout=2.0)
        ws_loop.call_soon_threadsafe(ws_loop.stop)
        ws_thread.join(timeout=2.0)

    return f"http://127.0.0.1:{http_port}", state, _close


def test_cdp_list_switch_by_url_read_click_fill_and_safety_gate() -> None:
    base_url, state, close_mock = _start_mock_cdp()
    confirm_reasons: list[str] = []
    try:
        cdp = BrowserCdpClient(
            base_url=base_url,
            confirm_callback=lambda r: (confirm_reasons.append(r), False)[1],
        )
        cdp._focus_browser_os_window = lambda _hint="": True  # type: ignore[method-assign]

        # 1. list_tabs filters out service workers & chrome-extension pages.
        tabs = cdp.list_tabs()
        assert [t.id for t in tabs] == ["tab-yt", "tab-gpt"]

        # 2. switch_tab("ChatGPT") finds the tab via its URL even though title was renamed to "Neon Cyberpunk Cat"!
        res_sw = cdp.switch_tab("ChatGPT", control_mode=ControlMode.CONTROL)
        assert res_sw["switched"] is True
        assert res_sw["tab"]["id"] == "tab-gpt"
        assert state["activated"] == ["tab-gpt"]
        assert any(m == "Page.bringToFront" for m, _ in state["ws_commands"])

        # Tutor mode never activates or clicks tabs.
        res_tut = cdp.switch_tab("YouTube", control_mode=ControlMode.TUTOR)
        assert res_tut["switched"] is False
        assert res_tut["tutor_mode"] is True

        # 3. read_page returns DOM text & interactive elements.
        state["eval_result"] = {
            "title": "Neon Cyberpunk Cat",
            "url": "https://chatgpt.com/c/abc123",
            "text": "Here is your generated cyberpunk cat image.",
            "interactive": [{"idx": 0, "tag": "button", "text": "Download", "x": 420, "y": 510}],
        }
        page = cdp.read_page(tab_query="chatgpt")
        assert page["cdp_available"] is True
        assert "cyberpunk cat" in page["text"]

        # 4. Safe click dispatches CDP mousePressed + mouseReleased.
        state["ws_commands"].clear()
        state["eval_result"] = {
            "x": 420,
            "y": 510,
            "label": "Download image",
            "sensitive": False,
            "title": "ChatGPT",
            "url": "https://chatgpt.com/c/abc123",
        }
        res_ok = cdp.click_element("Download", tab_query="chatgpt", control_mode=ControlMode.CONTROL)
        assert res_ok["clicked"] is True
        assert [m for m, _ in state["ws_commands"] if m == "Input.dispatchMouseEvent"] == [
            "Input.dispatchMouseEvent",
            "Input.dispatchMouseEvent",
            "Input.dispatchMouseEvent",
        ]

        # 5. Irreversible button ("Pay $99 now") is BLOCKED by hardcoded SafetyPolicy Confirm Gate!
        state["ws_commands"].clear()
        state["eval_result"] = {
            "x": 500,
            "y": 600,
            "label": "Pay $99 now",
            "sensitive": False,
            "title": "Checkout",
            "url": "https://shop.example/checkout",
        }
        res_pay = cdp.click_element("Pay $99 now", control_mode=ControlMode.CONTROL)
        assert res_pay["clicked"] is False
        assert res_pay["halted_reason"].startswith("user_denied:keyword:pay")
        assert not any(m == "Input.dispatchMouseEvent" for m, _ in state["ws_commands"])
        assert len(confirm_reasons) == 1

        # 6. fill_element inserts text + Enter, and blocks password inputs via Confirm Gate.
        state["ws_commands"].clear()
        state["eval_result"] = {
            "label": "Message ChatGPT",
            "sensitive": False,
            "title": "ChatGPT",
            "url": "https://chatgpt.com/c/abc123",
        }
        res_fill = cdp.fill_element(
            "Message ChatGPT",
            "Make the background neon purple",
            press_enter=True,
            control_mode=ControlMode.CONTROL,
        )
        assert res_fill["filled"] is True
        assert ("Input.insertText", {"text": "Make the background neon purple"}) in state["ws_commands"]
        assert any(m == "Input.dispatchKeyEvent" for m, _ in state["ws_commands"])

        state["ws_commands"].clear()
        state["eval_result"] = {
            "label": "Password",
            "sensitive": True,
            "title": "Sign in",
            "url": "https://example.com/login",
        }
        res_pass = cdp.fill_element("Password", "secret", control_mode=ControlMode.CONTROL)
        assert res_pass["filled"] is False
        assert res_pass["halted_reason"].startswith("user_denied:sensitive_node")
    finally:
        close_mock()
