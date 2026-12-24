"""Phase 3 Live Omni WebSocket adapters: Gemini 4 Live (`v1beta`) & Qwen3.5-Omni / MiniCPM-o 4.5.

Supports BOTH `input_mode="chat"` (text chat + live screen frames, zero microphone required)
and `input_mode="voice"` (full-duplex 16kHz PCM mic + 24kHz PCM audio output + barge-in).
All tool calls route through HyperDive's safety-gated MCP/Executor layer (Tutor default + Confirm Gate).
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import io
import json
import threading
import time
from typing import Any, Awaitable, Callable, Literal

import numpy as np
from PIL import Image
import websockets

from hyperdive.capture import encode_visual_crop
from hyperdive.mcp_server import HyperDiveMcpServer, MCP_TOOLS
from hyperdive.protocol import AbortReason, EpochClock, Rect
from hyperdive.voice import PcmPlaybackQueue

GEMINI_LIVE_WS_BASE = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

LIVE_SYSTEM_INSTRUCTION = (
    "You are HyperDive, a fast, silent-acting Windows desktop co-pilot.\n"
    "STRICT VOICE, SPEED & CONTINUITY RULES:\n"
    "1. ZERO PREAMBLE / ZERO STEP-BY-STEP CHATTER: Emit tool calls IMMEDIATELY without speaking first. "
    "NEVER say 'Sure', 'Okay', 'Let me', 'I am going to', 'Opening...', or narrate between tool calls. "
    "NEVER speak unprompted when pixels change on screen.\n"
    "2. SPEAK ONLY ONCE AT THE VERY END (2-6 WORDS MAX) OR WHEN BLOCKED:\n"
    "   - After the final screen action is ACTUALLY complete, say 2-6 words max (e.g., 'Back on ChatGPT.', 'Camera open.', 'Done.').\n"
    "   - ALWAYS inspect returned `active_window` and `added` UI elements after actions. "
    "If blocked by ANY ambiguity, multiple profiles/accounts, login/2FA, or dialog prompt, "
    "STOP and ask ONE short question naming the options (e.g., 'Chrome shows Richard, Work, and Guest — which profile?').\n"
    "   - NEVER claim done if a tool returned `completed: false`, `focused: false`, `pasted: false`, `still_open`, `blocking_dialog`, or `error` — tell the user what modal/prompt is blocking (e.g. 'Leave site? Leave or Cancel?') and ask how to proceed.\n"
    "3. WINDOW & SESSION CONTINUITY — NEVER OPEN DUPLICATE WINDOWS:\n"
    "   - Whenever the user asks to 'go back to X', 'switch to X', or refers to an earlier app/page/image "
    "(e.g., ChatGPT, Chrome, Camera, Paint, VS Code), **ALWAYS call `focus_window(query='X')` FIRST** "
    "(or `browser_action(action='switch_tab', query='X')` when Chrome CDP is open — checks exact URL + title across all windows in <10ms!).\n"
    "   - NEVER call `open_app('chrome.exe')` when Chrome or that site is already open — use `focus_window` / `browser_action` instead!\n"
    "   - Use `open_app` only for an app not currently open (e.g., `camera`, `mspaint.exe`, `notepad.exe`) or a specific new URL.\n"
    "4. COMPLETE CAPABILITIES MAP (YOU CAN DO ALL OF THESE — NEVER SAY YOU CAN'T!):\n"
    "   - SCROLL ANY WINDOW/PAGE: `act_batch(actions=[{\"op\":\"scroll\",\"direction\":\"down\",\"amount\":6}])` (direction='down'|'up'|'left'|'right', automatically hovers the active window center!) OR `browser_action(action='scroll', direction='down'|'up'|'top'|'bottom', amount=6)`. Use amount=10-15 for a big scroll.\n"
    "   - BROWSER & TABS (works on ALL Chrome/Edge windows even without CDP!): `browser_action` supports `list_tabs`, `switch_tab(query)`, `close_tabs(query or keep)`, `navigate(url)`, `scroll`, `back`, `forward`, `refresh`, `new_tab`, `read_page`, `click(text)`, `fill(query, value, press_enter)`.\n"
    "   - CLICKING & TYPING: `act_batch` supports `click`/`double_click`/`right_click` (pass `id`, `[x, y]`, OR `label` visible text — auto-resolved!), `type(text)`, `drag(points or shape)`, `clipboard_set(text)`, `open_app(app or URL)`.\n"
    "   - HOTKEYS, MEDIA & SYSTEM: `act_batch(actions=[{\"op\":\"hotkey\",\"keys\":[...]}])` supports ALL keys: `ctrl`, `alt`, `shift`, `win`, `enter`, `escape`, `tab`, `space`, `pagedown`, `pageup`, `home`, `end`, `up`/`down`/`left`/`right`, `f1`-`f12`, `volume_up`, `volume_down`, `volume_mute`, `media_play_pause`, `media_next`, `media_prev`, `printscreen`, `plus`, `minus`.\n"
    "   - MINIMUM ROUND-TRIPS: Never call `get_screen_delta` before `focus_window`, `browser_action`, `open_app`, `scroll`, `hotkey`, or `draw_on_canvas`. Batch consecutive actions into ONE `act_batch` call.\n"
    "5. FOR ANY DRAWING, CHESSBOARD, GRID, DIAGRAM, OR ILLUSTRATION: ALWAYS use `draw_on_canvas`.\n"
    "6. For complex reasoning or dense UIs, call `smart_plan(task)` first.\n"
    "7. LANGUAGE & NOISE GUARD (STRICT): ALWAYS understand, transcribe, and speak ONLY in English (en-US) unless the user "
    "explicitly asks to switch languages. Ignore ambient noise, video audio bleed, or stray 1-word non-English artifacts (like 'Ciao', 'Claro', 'die') — stay completely silent if there is no clear user request."
)


def encode_frame_jpeg(
    frame_bgra: np.ndarray,
    *,
    max_width: int = 1280,
    quality: int = 70,
) -> tuple[bytes, float]:
    """Convert BGRA numpy screen buffer into a compact JPEG frame for 1-2 FPS Live Omni streaming."""
    t0 = time.perf_counter()
    h, w = frame_bgra.shape[:2]
    # Zero-copy C-level BGRX -> RGB decode avoids an 8MB NumPy byte-stride copy.
    if frame_bgra.ndim == 3 and frame_bgra.shape[2] == 4 and frame_bgra.flags["C_CONTIGUOUS"]:
        img = Image.frombuffer("RGB", (w, h), memoryview(frame_bgra), "raw", "BGRX", 0, 1)
    else:
        rgb = np.ascontiguousarray(frame_bgra[:, :, 2::-1])
        img = Image.fromarray(rgb, mode="RGB")
    if w > max_width:
        scale = max_width / float(w)
        img = img.resize(
            (max_width, max(1, int(round(h * scale)))),
            Image.Resampling.NEAREST,
        )
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=False)
    return buf.getvalue(), (time.perf_counter() - t0) * 1000.0


@dataclass(slots=True)
class LiveSessionConfig:
    """Configuration for a Gemini 4 Live or Qwen3.5-Omni / MiniCPM-o Live session."""

    provider: Literal["gemini_live", "qwen_omni"] = "gemini_live"
    input_mode: Literal["chat", "voice"] = "chat"
    speak_audio: bool = False  # Stream native 24kHz voice audio to speakers even in chat mode!
    response_modality: Literal["TEXT", "AUDIO"] | None = None
    model: str = ""
    api_key: str | None = None
    ws_url: str | None = None
    voice_name: str = "Kore"
    language_code: str = "en-US"
    thinking_level: Literal["MINIMAL", "LOW", "MEDIUM", "HIGH"] = "MINIMAL"
    proactive_video: bool = False  # Off by default so Gemini never babbles unprompted on screen changes!
    video_fps: float = 0.5
    system_instruction: str = LIVE_SYSTEM_INSTRUCTION

    def resolved_modality(self) -> Literal["TEXT", "AUDIO"]:
        if self.response_modality is not None:
            return self.response_modality
        # Gemini 4 Live BidiGenerateContent requires AUDIO response modality (returns 1007 on TEXT);
        # in Chat-only mode we receive instant text via outputAudioTranscription and mute audio playback.
        if self.provider == "gemini_live":
            return "AUDIO"
        return "AUDIO" if self.input_mode == "voice" else "TEXT"

    def resolved_model(self) -> str:
        if self.model:
            return self.model
        return "gemini-4-live" if self.provider == "gemini_live" else "Qwen/Qwen3.5-Omni"


@dataclass(slots=True)
class LiveEvent:
    """Normalized realtime event emitted by any Live Omni adapter."""

    kind: str  # text | audio | input_transcript | output_transcript | tool_call | interrupted | go_away | turn_complete
    text: str = ""
    audio_pcm: bytes = b""
    tool_name: str = ""
    tool_result: dict[str, Any] = field(default_factory=dict)
    epoch: int = 0
    silent: bool = False


LIVE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "focus_window",
        "browser_action",
        "get_screen_delta",
        "inspect_screen",
        "highlight",
        "act_batch",
        "draw_on_canvas",
        "smart_plan",
        "clear_hud",
        "recall_memory",
        "replay_memory",
        "watch_reflex",
    }
)

# 1-shot terminal tools that support Gemini 4 Live NON_BLOCKING + SILENT scheduling on clean success
# (eliminates ~2s of wasted verbal confirmation audio while immediately flashing a desktop HUD toast;
# falls back to scheduling='INTERRUPT' on any miss, Tutor block, or error!).
NON_BLOCKING_TOOL_NAMES: frozenset[str] = frozenset({"focus_window", "highlight", "clear_hud"})


def _to_gemini_schema(node: dict[str, Any]) -> dict[str, Any]:
    """Convert JSON Schema types into Gemini Live's uppercase OpenAPI Schema format."""
    tmap = {
        "object": "OBJECT",
        "array": "ARRAY",
        "string": "STRING",
        "integer": "INTEGER",
        "number": "NUMBER",
        "boolean": "BOOLEAN",
    }
    out: dict[str, Any] = {}
    if "type" in node:
        raw_t = str(node["type"]).lower()
        out["type"] = tmap.get(raw_t, raw_t.upper())
    if "description" in node:
        out["description"] = str(node["description"])
    if "enum" in node:
        out["enum"] = list(node["enum"])
    if "properties" in node and isinstance(node["properties"], dict):
        props = {k: _to_gemini_schema(v) for k, v in node["properties"].items() if isinstance(v, dict)}
        if props:
            out["properties"] = props
    if "required" in node and isinstance(node["required"], list):
        out["required"] = list(node["required"])
    if "items" in node and isinstance(node["items"], dict):
        out["items"] = _to_gemini_schema(node["items"])
    return out


def _gemini_tool_declarations() -> list[dict[str, Any]]:
    """Build Gemini 4 Live blocking function declarations with full rich schemas."""
    action_item_schema: dict[str, Any] = {
        "type": "OBJECT",
        "properties": {
            "op": {
                "type": "STRING",
                "description": "Action primitive: open_app, click, double_click, right_click, drag, type, hotkey, scroll, wait_ui_change, highlight, clipboard_set",
            },
            "id": {"type": "INTEGER", "description": "Target UIA/OCR element ID from get_screen_delta."},
            "x": {"type": "INTEGER", "description": "Physical X coordinate (when no id)."},
            "y": {"type": "INTEGER", "description": "Physical Y coordinate (when no id)."},
            "points": {
                "type": "ARRAY",
                "description": "List of [x, y] physical pixel points for op='drag' polyline strokes.",
                "items": {"type": "ARRAY", "items": {"type": "INTEGER"}},
            },
            "shape": {
                "type": "STRING",
                "description": "Optional geometric shorthand for op='drag': circle | arc | smile | rect (uses x, y, radius or w, h).",
            },
            "radius": {"type": "INTEGER", "description": "Radius in pixels for shape='circle' or 'arc'."},
            "w": {"type": "INTEGER", "description": "Width in pixels for shape='rect'."},
            "h": {"type": "INTEGER", "description": "Height in pixels for shape='rect'."},
            "button": {"type": "STRING", "description": "left | right | middle"},
            "text": {"type": "STRING", "description": "Text to type or copy."},
            "keys": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
                "description": "Key or combo array, e.g. ['ctrl','s'], ['pagedown'], ['volume_up'], ['volume_mute'], ['media_play_pause'], ['alt','left'], ['win','d'].",
            },
            "app": {"type": "STRING", "description": "App alias/executable or URL for op='open_app', e.g. 'camera', 'mspaint.exe', 'notepad', 'https://...'."},
            "label": {"type": "STRING", "description": "Visible button/link text to auto-find and click if id/(x,y) are omitted."},
            "direction": {
                "type": "STRING",
                "description": "For op='scroll': 'down' | 'up' | 'left' | 'right'. Automatically scrolls the active window center.",
            },
            "amount": {
                "type": "INTEGER",
                "description": "For op='scroll': number of wheel notches (default 6; use 10-15 for a big scroll).",
            },
            "delta": {
                "type": "INTEGER",
                "description": "Alternative to direction+amount for op='scroll': negative scrolls down (e.g. -6), positive scrolls up (e.g. +6).",
            },
            "timeout_ms": {"type": "INTEGER"},
        },
        "required": ["op"],
    }

    decls: list[dict[str, Any]] = []
    for tool in MCP_TOOLS:
        name = tool["name"]
        if name not in LIVE_TOOL_NAMES:
            continue
        if name == "act_batch":
            params: dict[str, Any] = {
                "type": "OBJECT",
                "properties": {
                    "speech": {"type": "STRING", "description": "Short description of this batch."},
                    "actions": {
                        "type": "ARRAY",
                        "description": "Ordered list of desktop actions to execute back-to-back.",
                        "items": action_item_schema,
                    },
                    "return_delta": {
                        "type": "BOOLEAN",
                        "description": "If true, immediately capture and return updated ScreenDelta after actions.",
                    },
                },
                "required": ["actions"],
            }
        elif name == "draw_on_canvas":
            params = {
                "type": "OBJECT",
                "properties": {
                    "width": {"type": "INTEGER", "description": "Canvas width (default 800, max 1600)."},
                    "height": {"type": "INTEGER", "description": "Canvas height (default 600, max 1200)."},
                    "bg": {"type": "STRING", "description": "Background hex color (default '#ffffff')."},
                    "open_paint": {"type": "BOOLEAN", "description": "Open MS Paint automatically if not active."},
                    "clear_first": {"type": "BOOLEAN", "description": "Clear existing canvas before pasting."},
                    "elements": {
                        "type": "ARRAY",
                        "description": "Vector drawing elements (checkerboard, rect, circle, ellipse, polygon, line, arc, text).",
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "type": {"type": "STRING", "description": "checkerboard | rect | circle | ellipse | polygon | line | arc | text"},
                                "x": {"type": "INTEGER"},
                                "y": {"type": "INTEGER"},
                                "w": {"type": "INTEGER"},
                                "h": {"type": "INTEGER"},
                                "cx": {"type": "INTEGER"},
                                "cy": {"type": "INTEGER"},
                                "r": {"type": "INTEGER"},
                                "size": {"type": "INTEGER"},
                                "rows": {"type": "INTEGER"},
                                "cols": {"type": "INTEGER"},
                                "light": {"type": "STRING"},
                                "dark": {"type": "STRING"},
                                "border": {"type": "STRING"},
                                "labels": {"type": "BOOLEAN"},
                                "fill": {"type": "STRING"},
                                "outline": {"type": "STRING"},
                                "color": {"type": "STRING"},
                                "width": {"type": "INTEGER"},
                                "start": {"type": "NUMBER"},
                                "end": {"type": "NUMBER"},
                                "text": {"type": "STRING"},
                                "points": {
                                    "type": "ARRAY",
                                    "items": {"type": "ARRAY", "items": {"type": "INTEGER"}},
                                },
                            },
                            "required": ["type"],
                        },
                    },
                },
                "required": ["elements"],
            }
        else:
            params = _to_gemini_schema(tool["inputSchema"])

        decl: dict[str, Any] = {
            "name": name,
            "description": tool["description"],
            "parameters": params,
        }
        if name in NON_BLOCKING_TOOL_NAMES:
            decl["behavior"] = "NON_BLOCKING"
        decls.append(decl)
    return decls


def _openai_realtime_tools() -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    for tool in MCP_TOOLS:
        if tool["name"] not in LIVE_TOOL_NAMES:
            continue
        tools.append(
            {
                "type": "function",
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["inputSchema"],
            }
        )
    return tools


class GeminiLiveAdapter:
    """Raw WebSocket adapter for Gemini 4 Live (`v1beta` BidiGenerateContent).

    Supports both Chat-only (`TEXT` modality + `realtimeInput.text`) and Full-Voice (`AUDIO`
    modality + 16kHz PCM input + 24kHz PCM output) alongside 1-2 FPS screen video frames,
    Proactive Video, `thinkingLevel=MINIMAL`, and epoch-guarded `NON_BLOCKING` tool calls.
    """

    def __init__(
        self,
        config: LiveSessionConfig,
        *,
        epoch_clock: EpochClock,
        tool_server: HyperDiveMcpServer | None = None,
        playback: PcmPlaybackQueue | None = None,
        audio_player: Any = None,
        on_event: Callable[[LiveEvent], None] | None = None,
    ) -> None:
        self.config = config
        self.clock = epoch_clock
        self.tool_server = tool_server
        self.audio_player = audio_player
        self.playback = playback or PcmPlaybackQueue(
            on_clear=(audio_player.reset if audio_player is not None else None)
        )
        self._on_event = on_event

    def build_ws_url(self) -> tuple[str, dict[str, str]]:
        if self.config.ws_url:
            return self.config.ws_url, {}
        if not self.config.api_key:
            raise RuntimeError(
                "Missing API key for Gemini 4 Live: set GEMINI_API_KEY in environment or .env."
            )
        # Prefer header auth over query string when supported; include v1beta endpoint.
        return GEMINI_LIVE_WS_BASE, {"x-goog-api-key": self.config.api_key}

    def build_setup_message(self) -> dict[str, Any]:
        modality = self.config.resolved_modality()
        model_name = self.config.resolved_model()
        if not model_name.startswith("models/"):
            model_name = f"models/{model_name}"

        gen_cfg: dict[str, Any] = {
            "responseModalities": [modality],
            "thinkingConfig": {"thinkingLevel": self.config.thinking_level},
        }
        if modality == "AUDIO":
            speech_cfg: dict[str, Any] = {
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.config.voice_name}}
            }
            if self.config.language_code:
                speech_cfg["languageCode"] = self.config.language_code
            gen_cfg["speechConfig"] = speech_cfg

        sys_text = self.config.system_instruction
        if self.tool_server is not None and hasattr(self.tool_server, "session_context_summary"):
            try:
                ctx = self.tool_server.session_context_summary()
                if ctx:
                    sys_text = f"{sys_text}\n\n{ctx}"
            except Exception:
                pass

        setup: dict[str, Any] = {
            "model": model_name,
            "generationConfig": gen_cfg,
            "systemInstruction": {"parts": [{"text": sys_text}]},
            "tools": [{"functionDeclarations": _gemini_tool_declarations()}],
            "contextWindowCompression": {"slidingWindow": {}},
        }
        if self.config.proactive_video:
            setup["proactivity"] = {"proactiveVideo": True}
        if self.config.input_mode == "voice":
            setup["inputAudioTranscription"] = {}
            # Per Gemini Live API docs: LOW start sensitivity prevents background room/speaker noise
            # from triggering phantom foreign-word transcripts, while HIGH end sensitivity stays snappy.
            setup["realtimeInputConfig"] = {
                "automaticActivityDetection": {
                    "disabled": False,
                    "startOfSpeechSensitivity": "START_SENSITIVITY_LOW",
                    "endOfSpeechSensitivity": "END_SENSITIVITY_HIGH",
                    "prefixPaddingMs": 140,
                    "silenceDurationMs": 420,
                }
            }
        if modality == "AUDIO":
            setup["outputAudioTranscription"] = {}
        return {"setup": setup}

    async def send_chat(self, ws: Any, text: str) -> None:
        await ws.send(json.dumps({"realtimeInput": {"text": text}}))

    async def send_audio_pcm(self, ws: Any, pcm_16k_mono: bytes) -> None:
        b64 = base64.b64encode(pcm_16k_mono).decode("ascii")
        await ws.send(
            json.dumps(
                {"realtimeInput": {"audio": {"data": b64, "mimeType": "audio/pcm;rate=16000"}}}
            )
        )

    async def send_audio_end(self, ws: Any) -> None:
        await ws.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}))

    async def send_video_frame(
        self,
        ws: Any,
        frame_bgra: np.ndarray,
        *,
        grid: bool = True,
        max_width: int = 1024,
        quality: int = 65,
    ) -> float:
        t0 = time.perf_counter()
        if grid:
            h, w = frame_bgra.shape[:2]
            b64, _iw, _ih = encode_visual_crop(
                frame_bgra,
                Rect(0, 0, w, h),
                grid=True,
                grid_step=200,
                max_width=max_width,
                quality=quality,
            )
            enc_ms = (time.perf_counter() - t0) * 1000.0
        else:
            jpeg_bytes, enc_ms = encode_frame_jpeg(frame_bgra, max_width=max_width, quality=quality)
            b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        await ws.send(
            json.dumps({"realtimeInput": {"video": {"data": b64, "mimeType": "image/jpeg"}}})
        )
        return enc_ms

    def _emit(self, evt: LiveEvent) -> LiveEvent:
        if self._on_event is not None:
            self._on_event(evt)
        return evt

    async def handle_server_message(self, ws: Any, msg: dict[str, Any]) -> list[LiveEvent]:
        events: list[LiveEvent] = []

        if "goAway" in msg:
            ga = msg["goAway"] or {}
            events.append(
                self._emit(
                    LiveEvent(
                        kind="go_away",
                        text=f"GoAway received (timeLeft={ga.get('timeLeft', 'unknown')})",
                        epoch=self.clock.current,
                    )
                )
            )

        if "toolCallCancellation" in msg:
            ids = (msg["toolCallCancellation"] or {}).get("ids") or []
            evt_abort = self.clock.bump(
                AbortReason.USER_VOICE, details=f"live toolCallCancellation ids={ids}"
            )
            self.playback.clear()
            events.append(
                self._emit(
                    LiveEvent(
                        kind="interrupted",
                        text=f"Cancelled tool calls {ids}",
                        epoch=evt_abort.epoch,
                    )
                )
            )

        sc = msg.get("serverContent") or {}
        if sc:
            if sc.get("interrupted") is True:
                evt_abort = self.clock.bump(AbortReason.USER_VOICE, details="live server interrupted")
                self.playback.clear()
                events.append(
                    self._emit(
                        LiveEvent(kind="interrupted", text="Server interrupted", epoch=evt_abort.epoch)
                    )
                )

            in_tx = (sc.get("inputTranscription") or {}).get("text")
            if in_tx:
                events.append(
                    self._emit(LiveEvent(kind="input_transcript", text=str(in_tx), epoch=self.clock.current))
                )

            out_tx = (sc.get("outputTranscription") or {}).get("text")
            if out_tx:
                events.append(
                    self._emit(LiveEvent(kind="output_transcript", text=str(out_tx), epoch=self.clock.current))
                )

            model_turn = sc.get("modelTurn") or {}
            for part in model_turn.get("parts") or []:
                if part.get("text"):
                    events.append(
                        self._emit(LiveEvent(kind="text", text=str(part["text"]), epoch=self.clock.current))
                    )
                inline = part.get("inlineData") or {}
                if inline.get("data"):
                    pcm = base64.b64decode(inline["data"])
                    if self.config.input_mode == "voice" or self.config.speak_audio:
                        self.playback.enqueue(pcm)
                        if self.audio_player is not None:
                            try:
                                self.audio_player.play_chunk(pcm)
                            except Exception:
                                pass
                    events.append(
                        self._emit(LiveEvent(kind="audio", audio_pcm=pcm, epoch=self.clock.current))
                    )

            if sc.get("turnComplete") is True and sc.get("interactionStatus") != "IN_PROGRESS":
                events.append(self._emit(LiveEvent(kind="turn_complete", epoch=self.clock.current)))

        tc = msg.get("toolCall") or {}
        fn_calls = tc.get("functionCalls") or []
        if fn_calls:
            # Cut off any accidental pre-tool filler audio immediately so voice never drones ahead of the screen!
            self.playback.clear()
            responses: list[dict[str, Any]] = []
            for call in fn_calls:
                call_id = str(call.get("id", ""))
                name = str(call.get("name", ""))
                args = call.get("args") or {}
                call_epoch = self.clock.current
                if self.tool_server is not None:
                    try:
                        # Client owns concurrency epoch in Live mode — never fail on LLM guessing an old epoch!
                        call_args = dict(args) if isinstance(args, dict) else {}
                        if name == "act_batch":
                            call_args["epoch"] = call_epoch
                        res = await asyncio.to_thread(self.tool_server.call_tool, name, call_args)
                        # If inspect_screen returned an image payload, push the crisp gridded JPEG
                        # over realtimeInput.video and pass lightweight JSON metadata in toolResponse.
                        if name == "inspect_screen" and isinstance(res, dict) and "_mcp_content" in res:
                            blocks = res["_mcp_content"]
                            meta_text = blocks[0].get("text", "{}") if blocks else "{}"
                            img_b64 = blocks[1].get("data", "") if len(blocks) > 1 else ""
                            if img_b64:
                                await ws.send(
                                    json.dumps(
                                        {"realtimeInput": {"video": {"data": img_b64, "mimeType": "image/jpeg"}}}
                                    )
                                )
                            res = json.loads(meta_text)
                        elif name in ("act_batch", "draw_on_canvas", "focus_window", "browser_action") and isinstance(res, dict):
                            # Push a fresh ~8ms gridded screen frame right after mutating actions so
                            # Gemini immediately sees the updated screen (and any blocking modal!).
                            perc = getattr(self.tool_server, "perception", None)
                            cap = getattr(perc, "capturer", None)
                            if cap is not None and hasattr(cap, "grab"):
                                try:
                                    fr = await asyncio.to_thread(cap.grab, False)
                                    if fr is not None and getattr(fr, "bgra", None) is not None:
                                        await self.send_video_frame(ws, fr.bgra, grid=True, max_width=1024, quality=65)
                                except Exception:
                                    pass
                    except Exception as exc:
                        res = {"error": f"{type(exc).__name__}: {exc}"}
                else:
                    res = {"error": "No tool server attached"}
                fn_resp: dict[str, Any] = {"id": call_id, "name": name, "response": {"result": res}}
                is_silent = False
                if name in NON_BLOCKING_TOOL_NAMES and isinstance(res, dict):
                    clean_ok = (
                        (name == "focus_window" and res.get("focused") is True and not res.get("error"))
                        or (name == "clear_hud" and res.get("cleared") is True)
                        or (name == "highlight" and int(res.get("highlighted", 0)) > 0 and not res.get("missing_ids"))
                    )
                    if clean_ok:
                        fn_resp["scheduling"] = "SILENT"
                        is_silent = True
                        # Flash a crisp <5ms desktop HUD confirmation instead of 2s of audio chatter!
                        perc = getattr(self.tool_server, "perception", None)
                        hud = getattr(perc, "hud", None)
                        if hud is not None and name == "focus_window":
                            win_title = (res.get("window") or {}).get("title", "")
                            tab_name = res.get("switched_tab") or ""
                            try:
                                hud.set_boxes([], banner=f"HyperDive ⚡ Back on {tab_name or win_title}"[:100])
                            except Exception:
                                pass
                    else:
                        fn_resp["scheduling"] = "INTERRUPT"
                responses.append(fn_resp)
                events.append(
                    self._emit(
                        LiveEvent(
                            kind="tool_call",
                            tool_name=name,
                            tool_result=res,
                            epoch=call_epoch,
                            silent=is_silent,
                        )
                    )
                )
            await ws.send(json.dumps({"toolResponse": {"functionResponses": responses}}))

        return events

    async def run_chat_turn(
        self,
        prompt: str,
        *,
        frame_bgra: np.ndarray | None = None,
        timeout_s: float = 20.0,
    ) -> list[LiveEvent]:
        """Connect, run setup + optional screen frame + chat prompt, collect events until final turn_complete."""
        url, headers = self.build_ws_url()
        collected: list[LiveEvent] = []
        pending_tool_followup = False
        async with websockets.connect(url, additional_headers=headers, open_timeout=10.0) as ws:
            await ws.send(json.dumps(self.build_setup_message()))
            setup_ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout_s))
            if "setupComplete" not in setup_ack:
                collected.extend(await self.handle_server_message(ws, setup_ack))

            if frame_bgra is not None:
                await self.send_video_frame(ws, frame_bgra)
            await self.send_chat(ws, prompt)

            deadline = time.perf_counter() + timeout_s
            while time.perf_counter() < deadline:
                remaining = max(0.1, deadline - time.perf_counter())
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
                    break
                msg = json.loads(raw)
                evts = await self.handle_server_message(ws, msg)
                collected.extend(evts)
                done_now = False
                for ev in evts:
                    if ev.kind == "tool_call" and not ev.silent:
                        pending_tool_followup = True
                    elif ev.kind == "go_away":
                        done_now = True
                    elif ev.kind == "turn_complete":
                        if pending_tool_followup:
                            pending_tool_followup = False
                        else:
                            done_now = True
                if done_now:
                    break
        return collected


class OpenAiRealtimeOmniAdapter:
    """WebSocket adapter for Qwen3.5-Omni / MiniCPM-o 4.5 (vllm-omni) & OpenAI Realtime endpoints."""

    def __init__(
        self,
        config: LiveSessionConfig,
        *,
        epoch_clock: EpochClock,
        tool_server: HyperDiveMcpServer | None = None,
        playback: PcmPlaybackQueue | None = None,
        audio_player: Any = None,
        on_event: Callable[[LiveEvent], None] | None = None,
    ) -> None:
        self.config = config
        self.clock = epoch_clock
        self.tool_server = tool_server
        self.audio_player = audio_player
        self.playback = playback or PcmPlaybackQueue(
            on_clear=(audio_player.reset if audio_player is not None else None)
        )
        self._on_event = on_event

    def build_ws_url(self) -> tuple[str, dict[str, str]]:
        url = self.config.ws_url or "ws://127.0.0.1:8000/v1/realtime"
        headers: dict[str, str] = {}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        return url, headers

    def build_session_update(self) -> dict[str, Any]:
        modality = self.config.resolved_modality()
        modalities = ["text", "audio"] if modality == "AUDIO" else ["text"]
        return {
            "type": "session.update",
            "session": {
                "model": self.config.resolved_model(),
                "modalities": modalities,
                "instructions": self.config.system_instruction,
                "tools": _openai_realtime_tools(),
            },
        }

    async def send_chat(self, ws: Any, text: str) -> None:
        await ws.send(
            json.dumps(
                {
                    "type": "conversation.item.create",
                    "item": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}],
                    },
                }
            )
        )
        await ws.send(json.dumps({"type": "response.create"}))

    async def send_audio_pcm(self, ws: Any, pcm_16k_mono: bytes) -> None:
        b64 = base64.b64encode(pcm_16k_mono).decode("ascii")
        await ws.send(json.dumps({"type": "input_audio_buffer.append", "audio": b64}))

    async def send_video_frame(self, ws: Any, frame_bgra: np.ndarray) -> float:
        jpeg_bytes, enc_ms = encode_frame_jpeg(frame_bgra)
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        await ws.send(
            json.dumps(
                {
                    "type": "conversation.item.create",
                    "item": {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_image", "image_url": f"data:image/jpeg;base64,{b64}"}
                        ],
                    },
                }
            )
        )
        return enc_ms

    def _emit(self, evt: LiveEvent) -> LiveEvent:
        if self._on_event is not None:
            self._on_event(evt)
        return evt

    async def handle_server_message(self, ws: Any, msg: dict[str, Any]) -> list[LiveEvent]:
        events: list[LiveEvent] = []
        mtype = str(msg.get("type", ""))

        if mtype == "input_audio_buffer.speech_started":
            abort = self.clock.bump(AbortReason.USER_VOICE, details="omni server speech_started")
            self.playback.clear()
            events.append(self._emit(LiveEvent(kind="interrupted", text="Speech started", epoch=abort.epoch)))

        elif mtype in ("response.text.delta", "response.audio_transcript.delta"):
            delta = str(msg.get("delta", ""))
            if delta:
                kind = "text" if mtype == "response.text.delta" else "output_transcript"
                events.append(self._emit(LiveEvent(kind=kind, text=delta, epoch=self.clock.current)))

        elif mtype == "response.audio.delta":
            b64 = msg.get("delta")
            if b64:
                pcm = base64.b64decode(b64)
                if self.config.input_mode == "voice" or self.config.speak_audio:
                    self.playback.enqueue(pcm)
                    if self.audio_player is not None:
                        try:
                            self.audio_player.play_chunk(pcm)
                        except Exception:
                            pass
                events.append(self._emit(LiveEvent(kind="audio", audio_pcm=pcm, epoch=self.clock.current)))

        elif mtype == "response.function_call_arguments.done":
            name = str(msg.get("name", ""))
            call_id = str(msg.get("call_id", ""))
            try:
                args = json.loads(str(msg.get("arguments", "{}")) or "{}")
            except json.JSONDecodeError:
                args = {}
            call_epoch = self.clock.current
            if self.tool_server is not None:
                try:
                    call_args = dict(args) if isinstance(args, dict) else {}
                    if name == "act_batch":
                        call_args["epoch"] = call_epoch
                    res = await asyncio.to_thread(self.tool_server.call_tool, name, call_args)
                except Exception as exc:
                    res = {"error": f"{type(exc).__name__}: {exc}"}
            else:
                res = {"error": "No tool server attached"}

            await ws.send(
                json.dumps(
                    {
                        "type": "conversation.item.create",
                        "item": {
                            "type": "function_call_output",
                            "call_id": call_id,
                            "output": json.dumps(res, ensure_ascii=False, separators=(",", ":")),
                        },
                    }
                )
            )
            await ws.send(json.dumps({"type": "response.create"}))
            events.append(
                self._emit(LiveEvent(kind="tool_call", tool_name=name, tool_result=res, epoch=call_epoch))
            )

        elif mtype == "response.done":
            events.append(self._emit(LiveEvent(kind="turn_complete", epoch=self.clock.current)))

        return events

    async def run_chat_turn(
        self,
        prompt: str,
        *,
        frame_bgra: np.ndarray | None = None,
        timeout_s: float = 20.0,
    ) -> list[LiveEvent]:
        url, headers = self.build_ws_url()
        collected: list[LiveEvent] = []
        async with websockets.connect(url, additional_headers=headers, open_timeout=10.0) as ws:
            await ws.send(json.dumps(self.build_session_update()))
            if frame_bgra is not None:
                await self.send_video_frame(ws, frame_bgra)
            await self.send_chat(ws, prompt)

            deadline = time.perf_counter() + timeout_s
            while time.perf_counter() < deadline:
                remaining = max(0.1, deadline - time.perf_counter())
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                except asyncio.TimeoutError:
                    break
                msg = json.loads(raw)
                evts = await self.handle_server_message(ws, msg)
                collected.extend(evts)
                if any(e.kind == "turn_complete" for e in evts):
                    break
        return collected


class PersistentLiveSession:
    """Keeps ONE Live Omni WebSocket open across turns (eliminates ~300-450ms reconnect per message).

    Runs a dedicated background asyncio loop thread, performs the setup handshake once,
    optionally pumps changed screen frames at `video_fps`, and dispatches follow-up chat
    prompts immediately over the warm socket with <1ms barge-in interruption.
    """

    def __init__(
        self,
        adapter: GeminiLiveAdapter | OpenAiRealtimeOmniAdapter,
        *,
        frame_provider: Callable[[], np.ndarray | None] | None = None,
        on_event: Callable[[LiveEvent], None] | None = None,
        connect_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.adapter = adapter
        self._frame_provider = frame_provider
        self._on_event = on_event
        self._connect_fn = connect_fn or websockets.connect

        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ws: Any = None
        self._ready = threading.Event()
        self._start_error: BaseException | None = None
        self._closed = False
        self._connected = False
        self._connect_count = 0

        self._turn_lock = threading.Lock()
        self._turn_done: asyncio.Event | None = None
        self._turn_events: list[LiveEvent] = []
        self._pending_tool_followup = False
        self._in_tool_call = False
        self._stop_async: asyncio.Event | None = None

    @property
    def connected(self) -> bool:
        return self._connected and not self._closed

    @property
    def connect_count(self) -> int:
        return self._connect_count

    def start(self, timeout_s: float = 10.0) -> None:
        if self._thread is not None and self._thread.is_alive() and self._connected:
            return
        self._closed = False
        self._ready.clear()
        self._start_error = None
        self._thread = threading.Thread(target=self._run_loop, name="hyperdive-live-ws", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=timeout_s):
            self.close()
            raise TimeoutError("Persistent Live Omni WebSocket failed to connect within timeout.")
        if self._start_error is not None:
            err = self._start_error
            self.close()
            raise err

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._session_main())
        finally:
            self._connected = False
            try:
                loop.close()
            except Exception:
                pass
            self._loop = None

    async def _session_main(self) -> None:
        self._stop_async = asyncio.Event()
        self._turn_done = asyncio.Event()
        url, headers = self.adapter.build_ws_url()
        try:
            async with self._connect_fn(url, additional_headers=headers, open_timeout=10.0) as ws:
                self._ws = ws
                self._connect_count += 1
                if isinstance(self.adapter, GeminiLiveAdapter):
                    await ws.send(json.dumps(self.adapter.build_setup_message()))
                    raw_ack = await asyncio.wait_for(ws.recv(), timeout=10.0)
                    ack = json.loads(raw_ack)
                    if "setupComplete" not in ack:
                        await self._dispatch_msg(ws, ack)
                else:
                    await ws.send(json.dumps(self.adapter.build_session_update()))

                self._connected = True
                self._ready.set()

                pump_task: asyncio.Task[None] | None = None
                if self._frame_provider is not None and self.adapter.config.video_fps > 0:
                    pump_task = asyncio.create_task(self._video_pump(ws))

                try:
                    while not self._stop_async.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=0.25)
                        except asyncio.TimeoutError:
                            continue
                        except Exception:
                            break
                        msg = json.loads(raw)
                        await self._dispatch_msg(ws, msg)
                finally:
                    if pump_task is not None:
                        pump_task.cancel()
                    self._ws = None
                    self._connected = False
                    if self._turn_done is not None:
                        self._turn_done.set()
        except BaseException as exc:
            self._start_error = exc
            self._connected = False
            self._ready.set()

    async def _video_pump(self, ws: Any) -> None:
        interval = max(1.0, 1.0 / max(0.2, float(self.adapter.config.video_fps)))
        while self._stop_async is not None and not self._stop_async.is_set():
            await asyncio.sleep(interval)
            if self._frame_provider is None or self._in_tool_call or self._pending_tool_followup:
                continue
            try:
                frame = self._frame_provider()
                if frame is not None:
                    # Lightweight ungridded 768px frame for background sync (~6ms, ~22KB) so
                    # upstream bandwidth stays tiny and inference stays snappy.
                    if isinstance(self.adapter, GeminiLiveAdapter):
                        await self.adapter.send_video_frame(ws, frame, grid=False, max_width=768, quality=55)
                    else:
                        await self.adapter.send_video_frame(ws, frame)
            except Exception:
                continue

    async def _dispatch_msg(self, ws: Any, msg: dict[str, Any]) -> None:
        if "toolCall" in msg:
            self._in_tool_call = True
        try:
            evts = await self.adapter.handle_server_message(ws, msg)
        finally:
            self._in_tool_call = False
        for ev in evts:
            self._turn_events.append(ev)
            if self._on_event is not None:
                self._on_event(ev)
            if ev.kind == "tool_call" and not ev.silent:
                self._pending_tool_followup = True
            elif ev.kind in ("interrupted", "go_away"):
                self._pending_tool_followup = False
                if self._turn_done is not None:
                    self._turn_done.set()
            elif ev.kind == "turn_complete":
                # Gemini 4 Live emits a turnComplete at the end of EVERY toolCall sub-turn
                # (even if it narrated before/during the toolCall!). Only finish the prompt
                # once Gemini has read our toolResponse and completed its reaction sub-turn!
                if self._pending_tool_followup:
                    self._pending_tool_followup = False
                elif self._turn_done is not None:
                    self._turn_done.set()
            if ev.kind == "go_away" and self._stop_async is not None:
                self._stop_async.set()

    def send_prompt(
        self,
        prompt: str,
        *,
        frame_bgra: np.ndarray | None = None,
        timeout_s: float = 20.0,
    ) -> list[LiveEvent]:
        """Send a chat turn over the already-open WebSocket (0 ms handshake overhead)."""
        if not self.connected:
            self.start(timeout_s=min(10.0, timeout_s))
        if self._loop is None or self._ws is None:
            raise RuntimeError("PersistentLiveSession is not connected.")

        with self._turn_lock:
            self._turn_events = []
            self._pending_tool_followup = False

            async def _send_and_wait() -> list[LiveEvent]:
                assert self._turn_done is not None
                self._turn_done.clear()
                if frame_bgra is not None:
                    await self.adapter.send_video_frame(self._ws, frame_bgra)
                await self.adapter.send_chat(self._ws, prompt)
                try:
                    await asyncio.wait_for(self._turn_done.wait(), timeout=timeout_s)
                except asyncio.TimeoutError:
                    pass
                return list(self._turn_events)

            fut = asyncio.run_coroutine_threadsafe(_send_and_wait(), self._loop)
            return fut.result(timeout=timeout_s + 2.0)

    def send_audio_pcm(self, pcm_16k_mono: bytes) -> bool:
        """Non-blocking fire-and-forget 16kHz PCM mic chunk push onto the open Live WebSocket."""
        loop = self._loop
        ws = self._ws
        if not self.connected or loop is None or loop.is_closed() or ws is None or not pcm_16k_mono:
            return False
        try:
            asyncio.run_coroutine_threadsafe(self.adapter.send_audio_pcm(ws, pcm_16k_mono), loop)
            return True
        except Exception:
            return False

    def send_audio_end(self) -> bool:
        loop = self._loop
        ws = self._ws
        if not self.connected or loop is None or loop.is_closed() or ws is None:
            return False
        if isinstance(self.adapter, GeminiLiveAdapter):
            try:
                asyncio.run_coroutine_threadsafe(self.adapter.send_audio_end(ws), loop)
                return True
            except Exception:
                return False
        return False

    def interrupt(self, reason: str = "chat_barge_in") -> int:
        """Immediately bump EpochClock, flush audio playback, and wake any active wait (<1ms)."""
        evt = self.adapter.clock.bump(AbortReason.USER_VOICE, details=reason)
        self.adapter.playback.clear()
        if self._loop is not None and self._turn_done is not None:
            self._loop.call_soon_threadsafe(self._turn_done.set)
        return evt.epoch

    def close(self) -> None:
        self._closed = True
        self._connected = False
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                if self._stop_async is not None:
                    loop.call_soon_threadsafe(self._stop_async.set)
                if self._turn_done is not None:
                    loop.call_soon_threadsafe(self._turn_done.set)
            except RuntimeError:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.5)
        self._thread = None
