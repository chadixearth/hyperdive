"""End-to-end WebSocket tests for Gemini 4 Live (chat & voice) and Qwen3.5-Omni adapters."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import json

import numpy as np
import websockets

from hyperdive.live_omni import (
    GeminiLiveAdapter,
    LiveSessionConfig,
    OpenAiRealtimeOmniAdapter,
    PersistentLiveSession,
    encode_frame_jpeg,
)
from hyperdive.mcp_server import HyperDiveMcpServer
from hyperdive.protocol import (
    AbortReason,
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
    capture_ms: float = 1.5
    ocr_ms: float = 0.0
    total_ms: float = 1.7


class _FakePerception:
    def __init__(self) -> None:
        self.clock = EpochClock(initial=1)
        self.hud = None
        self.killswitch = None

        class _Cap:
            backend = "winrt"

        class _Uia:
            _events = None

        self.capturer = _Cap()
        self.uia = _Uia()
        self.win = ActiveWindow("Editor", "notepad.exe", Rect(0, 0, 1200, 800), hwnd=12)

    def step(self, **_kw) -> _FakeStep:
        delta = ScreenDelta(
            epoch=self.clock.current,
            ts_ms=1797950123456,
            screen=(1920, 1080),
            active_window=self.win,
            mode="full",
            added=[UiNode(7, "Edit", "Text Editor", Rect(40, 80, 600, 400), src="uia")],
        )
        return _FakeStep(delta=delta, frame=_FakeFrame())

    def close(self) -> None:
        pass


def test_encode_frame_jpeg_resizes_and_outputs_valid_jpeg() -> None:
    frame = np.full((1080, 1920, 4), 180, dtype=np.uint8)
    jpeg, ms = encode_frame_jpeg(frame, max_width=1280, quality=70)
    assert jpeg[:2] == b"\xff\xd8"  # JPEG SOI
    assert jpeg[-2:] == b"\xff\xd9"  # JPEG EOI
    assert ms < 200.0


def test_gemini_live_chat_mode_websocket_tools_and_interruption() -> None:
    async def _run() -> None:
        received_client_msgs: list[dict] = []

        async def mock_gemini_server(ws) -> None:
            setup_msg = json.loads(await ws.recv())
            received_client_msgs.append(setup_msg)
            await ws.send(json.dumps({"setupComplete": {}}))

            # Receive video frame + chat text
            m1 = json.loads(await ws.recv())
            m2 = json.loads(await ws.recv())
            received_client_msgs.extend([m1, m2])

            # Ask client to execute NON_BLOCKING get_screen_delta tool
            await ws.send(
                json.dumps(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {"id": "fc-1", "name": "get_screen_delta", "args": {"force_full": True}}
                            ]
                        }
                    }
                )
            )
            tool_resp = json.loads(await ws.recv())
            received_client_msgs.append(tool_resp)

            # Simulate server interruption signal (must bump EpochClock!) then text reply + turnComplete
            await ws.send(json.dumps({"serverContent": {"interrupted": True}}))
            await ws.send(
                json.dumps(
                    {
                        "serverContent": {
                            "modelTurn": {"parts": [{"text": "I see Notepad open."}]},
                            "turnComplete": True,
                        }
                    }
                )
            )

        async with websockets.serve(mock_gemini_server, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            perc = _FakePerception()
            tool_srv = HyperDiveMcpServer(
                perception=perc,  # type: ignore[arg-type]
                control_mode=ControlMode.TUTOR,
                enable_hud=False,
                enable_killswitch=False,
                get_active_window=lambda: perc.win,
            )
            cfg = LiveSessionConfig(
                provider="gemini_live",
                input_mode="chat",
                ws_url=f"ws://127.0.0.1:{port}",
            )
            adapter = GeminiLiveAdapter(cfg, epoch_clock=perc.clock, tool_server=tool_srv)
            frame = np.full((360, 640, 4), 100, dtype=np.uint8)
            events = await adapter.run_chat_turn("What is on screen?", frame_bgra=frame)

        # Verify Gemini 4 Live setup schema for Chat-only mode (AUDIO + outputAudioTranscription
        # because live v1beta rejects TEXT-only with 1007; playback stays muted in chat mode).
        setup = received_client_msgs[0]["setup"]
        assert setup["model"] == "models/gemini-4-live"
        assert setup["generationConfig"]["responseModalities"] == ["AUDIO"]
        assert setup["generationConfig"]["speechConfig"]["languageCode"] == "en-US"
        assert "outputAudioTranscription" in setup
        assert setup["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "MINIMAL"
        # Proactive video is disabled by default so Gemini never babbles unprompted on pixel changes!
        assert "proactivity" not in setup
        decl_names = {d["name"] for d in setup["tools"][0]["functionDeclarations"]}
        assert {"focus_window", "browser_action", "get_screen_delta", "act_batch", "highlight", "watch_reflex"} <= decl_names
        # Blocking tools (get_screen_delta, act_batch) omit behavior; 1-shot focus_window uses NON_BLOCKING!
        decls_by_name = {d["name"]: d for d in setup["tools"][0]["functionDeclarations"]}
        assert "behavior" not in decls_by_name["get_screen_delta"]
        assert "behavior" not in decls_by_name["act_batch"]
        assert "epoch" not in decls_by_name["act_batch"]["parameters"]["properties"]
        assert decls_by_name["focus_window"]["behavior"] == "NON_BLOCKING"

        # Verify realtimeInput used `video` and `text` (never deprecated `media`)
        assert "video" in received_client_msgs[1]["realtimeInput"]
        assert received_client_msgs[2]["realtimeInput"]["text"] == "What is on screen?"

        # Verify toolResponse was sent back with real UIA delta
        fn_res = received_client_msgs[3]["toolResponse"]["functionResponses"][0]["response"]["result"]
        assert fn_res["delta"]["active_window"]["exe"] == "notepad.exe"

        # Verify serverContent.interrupted bumped epoch and text reply arrived
        assert perc.clock.current == 2
        assert any(e.kind == "interrupted" for e in events)
        assert any(e.kind == "text" and "Notepad" in e.text for e in events)
        assert any(e.kind == "turn_complete" for e in events)

    asyncio.run(_run())


def test_qwen_omni_realtime_adapter_websocket_flow() -> None:
    async def _run() -> None:
        client_msgs: list[dict] = []

        async def mock_qwen_server(ws) -> None:
            # session.update + image item + chat item + response.create
            for _ in range(4):
                client_msgs.append(json.loads(await ws.recv()))

            # Trigger speech_started barge-in + tool call + final text + done
            await ws.send(json.dumps({"type": "input_audio_buffer.speech_started"}))
            await ws.send(
                json.dumps(
                    {
                        "type": "response.function_call_arguments.done",
                        "call_id": "call-9",
                        "name": "get_screen_delta",
                        "arguments": json.dumps({"force_full": True}),
                    }
                )
            )
            client_msgs.append(json.loads(await ws.recv()))  # function_call_output
            client_msgs.append(json.loads(await ws.recv()))  # response.create

            await ws.send(json.dumps({"type": "response.text.delta", "delta": "Ready in Tutor mode."}))
            await ws.send(
                json.dumps(
                    {
                        "type": "response.audio.delta",
                        "delta": base64.b64encode(b"\x00\x01" * 160).decode("ascii"),
                    }
                )
            )
            await ws.send(json.dumps({"type": "response.done"}))

        async with websockets.serve(mock_qwen_server, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            perc = _FakePerception()
            tool_srv = HyperDiveMcpServer(
                perception=perc,  # type: ignore[arg-type]
                control_mode=ControlMode.TUTOR,
                enable_hud=False,
                enable_killswitch=False,
                get_active_window=lambda: perc.win,
            )
            cfg = LiveSessionConfig(
                provider="qwen_omni",
                input_mode="voice",
                ws_url=f"ws://127.0.0.1:{port}",
            )
            adapter = OpenAiRealtimeOmniAdapter(cfg, epoch_clock=perc.clock, tool_server=tool_srv)
            frame = np.full((240, 320, 4), 90, dtype=np.uint8)
            events = await adapter.run_chat_turn("Check window", frame_bgra=frame)

        assert client_msgs[0]["type"] == "session.update"
        assert client_msgs[0]["session"]["modalities"] == ["text", "audio"]
        assert client_msgs[4]["item"]["type"] == "function_call_output"
        assert perc.clock.current == 2
        assert adapter.playback.buffered_bytes == 320
        assert any(e.kind == "text" and "Tutor mode" in e.text for e in events)
        assert any(e.kind == "turn_complete" for e in events)

    asyncio.run(_run())


def test_persistent_live_session_reuses_single_websocket_across_turns() -> None:
    import threading

    turn_counter = {"n": 0}

    async def mock_gemini_persistent(ws) -> None:
        setup = json.loads(await ws.recv())
        assert "setup" in setup
        await ws.send(json.dumps({"setupComplete": {}}))
        async for raw in ws:
            msg = json.loads(raw)
            ri = msg.get("realtimeInput") or {}
            if "text" in ri:
                turn_counter["n"] += 1
                await ws.send(
                    json.dumps(
                        {
                            "serverContent": {
                                "modelTurn": {"parts": [{"text": f"Reply #{turn_counter['n']}: {ri['text']}"}]},
                                "turnComplete": True,
                            }
                        }
                    )
                )

    async def _start_server():
        srv = await websockets.serve(mock_gemini_persistent, "127.0.0.1", 0)
        return srv, srv.sockets[0].getsockname()[1]

    srv_loop = asyncio.new_event_loop()
    srv_ready = threading.Event()
    srv_holder: dict = {}

    def _run_srv() -> None:
        asyncio.set_event_loop(srv_loop)
        srv, port = srv_loop.run_until_complete(_start_server())
        srv_holder["srv"] = srv
        srv_holder["port"] = port
        srv_ready.set()
        srv_loop.run_forever()

    t = threading.Thread(target=_run_srv, daemon=True)
    t.start()
    assert srv_ready.wait(timeout=3.0)

    clock = EpochClock(initial=1)
    cfg = LiveSessionConfig(
        provider="gemini_live",
        input_mode="chat",
        ws_url=f"ws://127.0.0.1:{srv_holder['port']}",
    )
    adapter = GeminiLiveAdapter(cfg, epoch_clock=clock)
    session = PersistentLiveSession(adapter)
    try:
        session.start(timeout_s=5.0)
        ev1 = session.send_prompt("First prompt")
        ev2 = session.send_prompt("Second prompt")
        assert session.connect_count == 1  # Zero reconnects between turns!
        assert "Reply #1: First prompt" in "".join(e.text for e in ev1 if e.kind == "text")
        assert "Reply #2: Second prompt" in "".join(e.text for e in ev2 if e.kind == "text")
        new_ep = session.interrupt("barge_in")
        assert new_ep == 2

        # Verify interactionStatus='IN_PROGRESS' suppresses premature turn_complete!
        ev_in_prog = asyncio.run(
            adapter.handle_server_message(
                None,
                {"serverContent": {"turnComplete": True, "interactionStatus": "IN_PROGRESS"}},
            )
        )
        assert not any(e.kind == "turn_complete" for e in ev_in_prog)
    finally:
        session.close()
        async def _shutdown_srv() -> None:
            srv_holder["srv"].close()
            await srv_holder["srv"].wait_closed()

        fut = asyncio.run_coroutine_threadsafe(_shutdown_srv(), srv_loop)
        fut.result(timeout=2.0)
        srv_loop.call_soon_threadsafe(srv_loop.stop)
        t.join(timeout=2.0)


def test_persistent_live_session_streams_16khz_pcm_audio_and_audio_end() -> None:
    import threading

    received_audio: list[dict] = []
    got_end = threading.Event()

    async def mock_gemini_voice(ws) -> None:
        setup = json.loads(await ws.recv())
        assert "setup" in setup
        assert "inputAudioTranscription" in setup["setup"]
        vad_cfg = (setup["setup"].get("realtimeInputConfig") or {}).get("automaticActivityDetection") or {}
        assert vad_cfg.get("startOfSpeechSensitivity") == "START_SENSITIVITY_LOW"
        assert vad_cfg.get("endOfSpeechSensitivity") == "END_SENSITIVITY_HIGH"
        assert vad_cfg.get("silenceDurationMs") == 420
        await ws.send(json.dumps({"setupComplete": {}}))
        async for raw in ws:
            msg = json.loads(raw)
            ri = msg.get("realtimeInput") or {}
            if "audio" in ri:
                received_audio.append(ri["audio"])
            elif ri.get("audioStreamEnd") is True:
                got_end.set()

    async def _start_server():
        srv = await websockets.serve(mock_gemini_voice, "127.0.0.1", 0)
        return srv, srv.sockets[0].getsockname()[1]

    srv_loop = asyncio.new_event_loop()
    srv_ready = threading.Event()
    srv_holder: dict = {}

    def _run_srv() -> None:
        asyncio.set_event_loop(srv_loop)
        srv, port = srv_loop.run_until_complete(_start_server())
        srv_holder["srv"] = srv
        srv_holder["port"] = port
        srv_ready.set()
        srv_loop.run_forever()

    t = threading.Thread(target=_run_srv, daemon=True)
    t.start()
    assert srv_ready.wait(timeout=3.0)

    clock = EpochClock(initial=1)
    cfg = LiveSessionConfig(
        provider="gemini_live",
        input_mode="voice",
        speak_audio=True,
        ws_url=f"ws://127.0.0.1:{srv_holder['port']}",
    )
    adapter = GeminiLiveAdapter(cfg, epoch_clock=clock)
    session = PersistentLiveSession(adapter)
    try:
        session.start(timeout_s=5.0)
        chunk = b"\x00\x01" * 320
        assert session.send_audio_pcm(chunk) is True
        assert session.send_audio_end() is True
        assert got_end.wait(timeout=2.0)
        assert len(received_audio) == 1
        assert received_audio[0]["mimeType"] == "audio/pcm;rate=16000"
        assert base64.b64decode(received_audio[0]["data"]) == chunk

        # Verify pre-tool audio flush + NON_BLOCKING SILENT vs INTERRUPT scheduling!
        adapter.playback.enqueue(b"\x01\x02" * 500)
        assert adapter.playback.buffered_bytes > 0

        class _FakeWs:
            def __init__(self) -> None:
                self.sent: list[dict] = []

            async def send(self, payload: str) -> None:
                self.sent.append(json.loads(payload))

        class _StubFocusSrv:
            def __init__(self, ok: bool) -> None:
                self.ok = ok
                self.perception = None

            def call_tool(self, _name: str, _args: dict) -> dict:
                return {"focused": self.ok, "window": {"title": "ChatGPT"}}

        fake_ws = _FakeWs()
        adapter.tool_server = _StubFocusSrv(ok=True)  # type: ignore[assignment]
        ev_ok = asyncio.run(
            adapter.handle_server_message(
                fake_ws,
                {"toolCall": {"functionCalls": [{"id": "c1", "name": "focus_window", "args": {"query": "ChatGPT"}}]}},
            )
        )
        assert adapter.playback.buffered_bytes == 0
        assert ev_ok[0].silent is True
        assert fake_ws.sent[-1]["toolResponse"]["functionResponses"][0]["scheduling"] == "SILENT"

        adapter.tool_server = _StubFocusSrv(ok=False)  # type: ignore[assignment]
        ev_miss = asyncio.run(
            adapter.handle_server_message(
                fake_ws,
                {"toolCall": {"functionCalls": [{"id": "c2", "name": "focus_window", "args": {"query": "Missing"}}]}},
            )
        )
        assert ev_miss[0].silent is False
        assert fake_ws.sent[-1]["toolResponse"]["functionResponses"][0]["scheduling"] == "INTERRUPT"

        # Verify GeminiLiveAdapter always stamps live client epoch on act_batch (zero stale_epoch errors!).
        clock.bump(AbortReason.DOUBLE_ESC, details="test bump")  # clock.current is now 2
        seen_epochs: list[int] = []

        class _EpochSpySrv:
            perception = None

            def call_tool(self, _name: str, args: dict) -> dict:
                seen_epochs.append(int(args.get("epoch", -1)))
                return {"completed": True}

        adapter.tool_server = _EpochSpySrv()  # type: ignore[assignment]
        asyncio.run(
            adapter.handle_server_message(
                fake_ws,
                {"toolCall": {"functionCalls": [{"id": "c3", "name": "act_batch", "args": {"epoch": 999, "actions": []}}]}},
            )
        )
        assert seen_epochs == [clock.current]
    finally:
        session.close()
        async def _shutdown_srv() -> None:
            srv_holder["srv"].close()
            await srv_holder["srv"].wait_closed()

        fut = asyncio.run_coroutine_threadsafe(_shutdown_srv(), srv_loop)
        fut.result(timeout=2.0)
        srv_loop.call_soon_threadsafe(srv_loop.stop)
        t.join(timeout=2.0)
