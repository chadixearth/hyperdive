"""Local authenticated HTTP server and Edge app-mode launcher for the HyperDive Companion UI."""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlparse
import webbrowser

from hyperdive import __version__
from hyperdive.agent import AgentLoop
from hyperdive.brain import BrainRouter
from hyperdive.config import load_env_map, provider_statuses, resolve_provider
from hyperdive.dpi import get_foreground_window_info, get_primary_screen_size
from hyperdive.engine import PerceptionEngine
from hyperdive.executor import SpeculativeExecutor
from hyperdive.fast_intent import try_fast_intent
from hyperdive.live_omni import (
    GeminiLiveAdapter,
    LiveSessionConfig,
    OpenAiRealtimeOmniAdapter,
    PersistentLiveSession,
)
from hyperdive.mcp_server import HyperDiveMcpServer
from hyperdive.memory import ProceduralMemory
from hyperdive.pip_desktop import PipDesktopSession
from hyperdive.protocol import AbortReason, ControlMode, EpochClock
from hyperdive.recorder import MacroRecorder
from hyperdive.reflex import ReflexConfig, ReflexEngine, ReflexGuard
from hyperdive.spotlight import SpotlightBar
from hyperdive.voice import FullDuplexVoiceController, WinMmMicRecorder, WinMmPcmPlayer

STATIC_DIR = Path(__file__).resolve().parent / "ui_static"

_ui_u32 = ctypes.WinDLL("user32", use_last_error=True)
_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_ui_u32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
_ui_u32.EnumWindows.restype = wintypes.BOOL
_ui_u32.IsWindowVisible.argtypes = [wintypes.HWND]
_ui_u32.IsWindowVisible.restype = wintypes.BOOL
_ui_u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_ui_u32.GetWindowTextW.restype = ctypes.c_int
_ui_u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
_ui_u32.GetWindowTextLengthW.restype = ctypes.c_int
_ui_u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_ui_u32.ShowWindow.restype = wintypes.BOOL
_ui_u32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
_ui_u32.SetWindowDisplayAffinity.restype = wintypes.BOOL

_SW_MINIMIZE = 6
_SW_RESTORE = 9
_WDA_EXCLUDEFROMCAPTURE = 0x00000011


def _find_companion_hwnds() -> list[int]:
    """Locate visible HyperDive Companion browser/app windows so they never block target apps."""
    found: list[int] = []

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not _ui_u32.IsWindowVisible(hwnd):
            return True
        ln = int(_ui_u32.GetWindowTextLengthW(hwnd))
        if ln <= 0:
            return True
        buf = ctypes.create_unicode_buffer(ln + 2)
        _ui_u32.GetWindowTextW(hwnd, buf, ln + 1)
        if "hyperdive companion" in buf.value.lower():
            found.append(int(hwnd))
        return True

    _ui_u32.EnumWindows(_WNDENUMPROC(_cb), 0)
    return found


def _minimize_companion_windows() -> list[int]:
    """Exclude from capture and minimize HyperDive Companion so 100% of the screen is unobstructed."""
    hwnds = _find_companion_hwnds()
    for hwnd in hwnds:
        try:
            _ui_u32.SetWindowDisplayAffinity(hwnd, _WDA_EXCLUDEFROMCAPTURE)
            _ui_u32.ShowWindow(hwnd, _SW_MINIMIZE)
        except Exception:
            pass
    if hwnds:
        time.sleep(0.14)  # Let Windows hand foreground focus cleanly to the app underneath.
    return hwnds


def _restore_companion_windows(hwnds: list[int]) -> None:
    for hwnd in hwnds:
        try:
            _ui_u32.ShowWindow(hwnd, _SW_RESTORE)
        except Exception:
            pass

ALLOWED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY",
        "GROQ_API_KEY",
        "CEREBRAS_API_KEY",
        "OPENAI_API_KEY",
        "OLLAMA_BASE_URL",
        "OLLAMA_MODEL",
        "HYPERDIVE_PROVIDER",
        "HYPERDIVE_FAST_MODEL",
        "HYPERDIVE_SLOW_MODEL",
        "QWEN_OMNI_WS_URL",
        "QWEN_OMNI_MODEL",
        "QWEN_OMNI_API_KEY",
        "HYPERDIVE_LIVE_VOICE",
    }
)

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "connect-src 'self'; "
    "img-src 'self' data:; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'self'"
)


def save_dotenv_key(env_path: Path, key: str, value: str) -> None:
    """Safely update a single allowlisted key in a local git-ignored .env file."""
    clean_key = key.strip()
    if clean_key not in ALLOWED_ENV_KEYS:
        raise ValueError(f"Unsupported configuration key: {clean_key!r}")
    # Strip CR/LF to prevent newline injection into .env files.
    clean_val = value.replace("\r", "").replace("\n", "").strip()

    lines: list[str] = []
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8", errors="ignore").splitlines()

    updated = False
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            existing_k = stripped.split("=", 1)[0].strip()
            if existing_k == clean_key:
                new_lines.append(f"{clean_key}={clean_val}")
                updated = True
                continue
        new_lines.append(line)

    if not updated:
        new_lines.append(f"{clean_key}={clean_val}")

    tmp_path = env_path.with_suffix(".env.tmp")
    tmp_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    tmp_path.replace(env_path)


def build_mcp_snippets(repo_dir: Path) -> dict[str, dict[str, str]]:
    """Generate copy-ready, 100% ToS-compliant MCP subscription connector snippets."""
    repo_str = str(repo_dir.resolve())
    uv_bin = shutil.which("uv") or "uv"

    antigravity_json = json.dumps(
        {
            "mcpServers": {
                "hyperdive": {
                    "command": uv_bin,
                    "args": ["--directory", repo_str, "run", "hyperdive", "mcp"],
                }
            }
        },
        indent=2,
    )
    claude_cmd = f'claude mcp add hyperdive -- "{uv_bin}" --directory "{repo_str}" run hyperdive mcp'
    codex_toml = (
        "[mcp_servers.hyperdive]\n"
        f'command = "{uv_bin.replace("\\", "\\\\")}"\n'
        f'args = ["--directory", "{repo_str.replace("\\", "\\\\")}", "run", "hyperdive", "mcp"]'
    )
    gemini_json = json.dumps(
        {
            "mcpServers": {
                "hyperdive": {
                    "command": uv_bin,
                    "args": ["--directory", repo_str, "run", "hyperdive", "mcp"],
                }
            }
        },
        indent=2,
    )

    return {
        "antigravity": {
            "label": "Antigravity",
            "hint": "Paste into ~/.gemini/config/mcp_config.json (or Antigravity MCP settings).",
            "snippet": antigravity_json,
        },
        "claude_code": {
            "label": "Claude Code",
            "hint": "Run once in PowerShell to attach HyperDive to your official Claude Code CLI.",
            "snippet": claude_cmd,
        },
        "codex": {
            "label": "Codex CLI",
            "hint": "Append to ~/.codex/config.toml to connect your official Codex CLI.",
            "snippet": codex_toml,
        },
        "gemini_cli": {
            "label": "Gemini CLI",
            "hint": "Add to ~/.gemini/settings.json under mcpServers.",
            "snippet": gemini_json,
        },
    }


@dataclass(slots=True)
class UiRuntimeConfig:
    repo_dir: Path
    enable_hud: bool = True
    enable_killswitch: bool = True
    lazy_perception: bool = False


class HyperDiveUiController:
    """Thread-safe controller backing the local Companion UI HTTP/SSE endpoints."""

    def __init__(self, config: UiRuntimeConfig) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._control_mode = ControlMode.TUTOR
        self._input_mode = "chat_speak"  # "chat_speak" (type + AI talks back!) | "chat" (silent) | "voice"
        self._running = False
        self._active_goal = ""
        self._worker: threading.Thread | None = None
        self._events: deque[dict[str, Any]] = deque(maxlen=120)
        self._event_seq = 0
        self._shutdown = False
        self._event_cond = threading.Condition(self._lock)
        self._perception: PerceptionEngine | None = None
        self._fallback_clock = EpochClock(initial=1)
        self._voice = FullDuplexVoiceController(self._fallback_clock)
        self._memory = ProceduralMemory(db_path=config.repo_dir / ".hyperdive" / "memory.db")
        self._recorder = MacroRecorder()
        self._spotlight: SpotlightBar | None = None
        self._reflex_guard: ReflexGuard | None = None
        self._reflex_cfg = ReflexConfig(skip_ads=True, dismiss_modals=True, dismiss_cookies=False)
        self._live_session: PersistentLiveSession | None = None
        self._live_tool_srv: HyperDiveMcpServer | None = None
        self._live_audio_player: WinMmPcmPlayer | None = None
        self._live_mic: WinMmMicRecorder | None = None
        self._voice_live_active: bool = False
        self._live_provider_key: str = ""
        self._pip: PipDesktopSession | None = None
        self._last_snapshot: dict[str, Any] = {
            "active_window": {"title": "", "exe": "", "rect": [0, 0, 0, 0]},
            "uia_nodes": 0,
            "capture_backend": "standby",
            "uia_ms": 0.0,
            "capture_ms": 0.0,
        }

        if not config.lazy_perception:
            self._ensure_perception()

        self._push_event("system", "HyperDive Companion ready in safe Tutor Mode (read-only).")

    def _ensure_perception(self) -> PerceptionEngine:
        if self._perception is None:
            self._perception = PerceptionEngine(
                enable_hud=self._config.enable_hud,
                enable_killswitch=self._config.enable_killswitch,
                enable_ocr=True,
            )
            if self._perception.killswitch is not None:
                self._perception.killswitch._mode_toggle_callback = self.toggle_mode
                if self._spotlight is None and not self._config.lazy_perception:
                    try:
                        self._spotlight = SpotlightBar(
                            on_submit=self._submit_from_spotlight,
                            memory=self._memory,
                            exclude_from_capture=True,
                        )
                        self._spotlight.start()
                        self._perception.killswitch._spotlight_toggle_callback = self._spotlight.toggle
                    except Exception:
                        self._spotlight = None
            self._voice = FullDuplexVoiceController(self._perception.clock)
        return self._perception

    @property
    def clock(self) -> EpochClock:
        return self._perception.clock if self._perception is not None else self._fallback_clock

    def _push_event(self, kind: str, message: str, meta: dict[str, Any] | None = None) -> None:
        with self._event_cond:
            self._event_seq += 1
            entry: dict[str, Any] = {
                "seq": self._event_seq,
                "ts_ms": int(time.time() * 1000),
                "kind": kind,
                "message": message,
                "epoch": self.clock.current,
                "mode": self._control_mode.value,
            }
            if meta:
                entry["meta"] = meta
            self._events.append(entry)
            self._event_cond.notify_all()

    def wait_for_event_seq(self, since_seq: int, timeout: float = 15.0) -> tuple[int, bool]:
        """Block until a new event arrives or controller shuts down (<1ms wake latency)."""
        with self._event_cond:
            if self._shutdown or self._event_seq > since_seq:
                return self._event_seq, self._shutdown
            self._event_cond.wait_for(
                lambda: self._shutdown or self._event_seq > since_seq,
                timeout=timeout,
            )
            return self._event_seq, self._shutdown

    def notify_shutdown(self) -> None:
        with self._event_cond:
            self._shutdown = True
            self._event_cond.notify_all()

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            abort = self.clock.last_abort()
            pip_info: dict[str, Any] = {
                "active": bool(self._pip and self._pip.active),
                "desktop_path": self._pip.desktop_path if (self._pip and self._pip.active) else "",
                "pids": self._pip.pids if (self._pip and self._pip.active) else [],
                "window_count": len(self._pip.list_windows()) if (self._pip and self._pip.active) else 0,
            }
            return {
                "version": __version__,
                "running": self._running,
                "active_goal": self._active_goal,
                "control_mode": self._control_mode.value,
                "input_mode": self._input_mode,
                "epoch": self.clock.current,
                "last_abort": abort.reason.value if abort is not None else None,
                "hud_enabled": self._config.enable_hud,
                "snapshot": dict(self._last_snapshot),
                "pip": pip_info,
                "memory": {
                    "stats": self._memory.stats(),
                    "skills": [s.to_dict() for s in self._memory.list_skills(limit=8)],
                },
                "recording": {
                    "active": self._recorder.recording,
                    "steps": self._recorder.step_count,
                },
                "live_connected": bool(self._live_session and self._live_session.connected),
                "voice_live": {
                    "active": bool(self._voice_live_active and self._live_mic and self._live_mic.recording),
                    "level": self._live_mic.level if (self._live_mic and self._live_mic.recording) else 0,
                    "chunks": self._live_mic.chunks_captured if self._live_mic else 0,
                    "devices": WinMmMicRecorder.input_device_count(),
                },
                "spotlight_ready": bool(self._spotlight is not None),
                "reflex": (
                    self._reflex_guard.status()
                    if self._reflex_guard is not None
                    else {
                        "active": False,
                        "skip_ads": self._reflex_cfg.skip_ads,
                        "dismiss_modals": self._reflex_cfg.dismiss_modals,
                        "dismiss_cookies": self._reflex_cfg.dismiss_cookies,
                        "triggered_count": 0,
                        "last_action": None,
                    }
                ),
                "providers": provider_statuses(),
                "events": list(self._events)[-40:],
                "mcp_snippets": build_mcp_snippets(self._config.repo_dir),
            }

    def set_input_mode(self, mode_str: str) -> dict[str, Any]:
        clean = mode_str.strip().lower()
        if clean not in ("chat", "chat_speak", "voice"):
            raise ValueError("input_mode must be 'chat_speak', 'chat', or 'voice'")
        with self._lock:
            self._input_mode = clean
        msg_map = {
            "chat_speak": "Interaction mode: TEXT CHAT + SPOKEN AI VOICE (talks along the way).",
            "chat": "Interaction mode: SILENT TEXT CHAT (no mic, no speaker).",
            "voice": "Interaction mode: FULL-DUPLEX VOICE + CHAT.",
        }
        self._push_event("mode", msg_map[clean])
        return {"input_mode": clean}

    def start_pip(self, app: str = "notepad.exe") -> dict[str, Any]:
        clean_app = app.strip() or "notepad.exe"
        with self._lock:
            if self._pip is None or not self._pip.active:
                self._pip = PipDesktopSession()
                self._pip.start()
            pid = self._pip.launch_app(clean_app)
            desk = self._pip.desktop_path
        self._push_event("pip", f"Launched '{clean_app}' (PID {pid}) inside isolated desktop {desk}.")
        return {"active": True, "desktop_path": desk, "pid": pid}

    def stop_pip(self) -> dict[str, Any]:
        with self._lock:
            pip = self._pip
            self._pip = None
        if pip is not None:
            pip.close()
        self._push_event("pip", "Closed isolated PiP background desktop.")
        return {"active": False}

    def get_pip_preview_png(self) -> bytes | None:
        with self._lock:
            pip = self._pip
        if pip is None or not pip.active:
            return None
        return pip.capture_preview_png()

    def _ensure_live_tool_srv(self, perc: PerceptionEngine, mode: ControlMode) -> HyperDiveMcpServer:
        """Keep ONE persistent MCP tool server across chat + voice turns so session/window memory survives."""
        if self._live_tool_srv is None:
            self._live_tool_srv = HyperDiveMcpServer(
                perception=perc,
                control_mode=mode,
                enable_hud=False,
                enable_killswitch=False,
                memory=self._memory,
            )
        else:
            with self._live_tool_srv._mode_lock:
                self._live_tool_srv._control_mode = mode
        return self._live_tool_srv

    def set_mode(self, mode_str: str) -> dict[str, Any]:
        target = ControlMode(mode_str.strip().lower())
        with self._lock:
            self._control_mode = target
            live_srv = self._live_tool_srv
        if live_srv is not None:
            with live_srv._mode_lock:
                live_srv._control_mode = target
        if self._perception is not None and self._perception.hud is not None:
            self._perception.hud.set_boxes(
                [],
                banner=f"HyperDive {target.value.upper()} MODE (Ctrl+Shift+A | 2x Esc abort)",
            )
        self._push_event(
            "mode",
            f"Switched to {target.value.upper()} mode"
            + (" (read-only highlights)" if target == ControlMode.TUTOR else " (active OS control armed)"),
        )
        return {"control_mode": target.value}

    def toggle_mode(self) -> ControlMode:
        with self._lock:
            next_mode = (
                ControlMode.CONTROL if self._control_mode == ControlMode.TUTOR else ControlMode.TUTOR
            )
        self.set_mode(next_mode.value)
        return next_mode

    def stop_active(self) -> dict[str, Any]:
        evt = self.clock.bump(AbortReason.MANUAL, details="stopped from Companion UI")
        self.stop_voice_session(quiet=True)
        if self._live_session is not None:
            self._live_session.interrupt("stopped from Companion UI")
            self._live_session.close()
            self._live_session = None
            self._live_provider_key = ""
        if self._perception is not None and self._perception.hud is not None:
            self._perception.hud.clear()
        self._push_event("abort", f"Stopped active task (epoch -> {evt.epoch}).")
        return {"epoch": evt.epoch, "stopped": True}

    def start_voice_session(self, provider: str = "gemini_live") -> dict[str, Any]:
        """Start hands-free full-duplex Live Voice (16kHz WinMM mic -> Gemini 4 Live -> 24kHz speakers + 1FPS screen)."""
        if self._voice_live_active and self._live_mic is not None and self._live_mic.recording:
            return {"active": True, "provider": provider}

        env = load_env_map(cwd=self._config.repo_dir)
        api_key = (
            env.get("GEMINI_API_KEY", "").strip()
            if provider == "gemini_live"
            else env.get("QWEN_OMNI_API_KEY", "").strip()
        ) or None
        if provider == "gemini_live" and not api_key:
            raise RuntimeError("Missing GEMINI_API_KEY in Keys & MCP (.env) for Live Voice.")
        if WinMmMicRecorder.input_device_count() <= 0:
            raise RuntimeError("No Windows microphone detected.")

        ws_url = env.get("QWEN_OMNI_WS_URL", "").strip() if provider == "qwen_omni" else None
        perc = self._ensure_perception()
        with self._lock:
            cur_ctrl_mode = self._control_mode
            self._input_mode = "voice"

        cfg = LiveSessionConfig(
            provider="gemini_live" if provider == "gemini_live" else "qwen_omni",
            input_mode="voice",
            speak_audio=True,
            api_key=api_key,
            ws_url=ws_url or None,
            voice_name=env.get("HYPERDIVE_LIVE_VOICE", "Kore") or "Kore",
            language_code=env.get("HYPERDIVE_LIVE_LANGUAGE", "en-US") or "en-US",
            thinking_level="MINIMAL",
            proactive_video=False,
            video_fps=0.5,
        )

        if self._live_audio_player is None:
            try:
                self._live_audio_player = WinMmPcmPlayer()
            except Exception:
                self._live_audio_player = None

        tool_srv = self._ensure_live_tool_srv(perc, cur_ctrl_mode)

        in_tx_buf: list[str] = []
        out_tx_buf: list[str] = []

        def _on_voice_ev(ev) -> None:
            if ev.kind == "input_transcript" and ev.text:
                in_tx_buf.append(ev.text)
                if perc.hud is not None:
                    perc.hud.set_boxes([], banner=f"You: {''.join(in_tx_buf).strip()[-100:]}")
            elif ev.kind in ("text", "output_transcript") and ev.text:
                if in_tx_buf:
                    self._push_event("voice_in", f"You: {''.join(in_tx_buf).strip()}")
                    in_tx_buf.clear()
                out_tx_buf.append(ev.text)
                if perc.hud is not None:
                    perc.hud.set_boxes([], banner=f"HyperDive: {''.join(out_tx_buf).strip()[-110:]}")
            elif ev.kind == "turn_complete":
                if in_tx_buf:
                    self._push_event("voice_in", f"You: {''.join(in_tx_buf).strip()}")
                    in_tx_buf.clear()
                if out_tx_buf:
                    self._push_event("turn", f"HyperDive: {''.join(out_tx_buf).strip()}")
                    out_tx_buf.clear()
            elif ev.kind == "interrupted":
                out_tx_buf.clear()
                if perc.hud is not None:
                    perc.hud.set_boxes([], banner="HyperDive: Listening...")
            elif ev.kind == "tool_call":
                res = ev.tool_result or {}
                summary = (
                    f"Voice tool {ev.tool_name}: "
                    f"{', '.join(o.get('detail', o.get('op', '')) for o in (res.get('outcomes') or [])[:5]) or res.get('halted_reason') or res.get('error') or json.dumps(res)[:100]}"
                )
                if perc.hud is not None:
                    perc.hud.set_boxes([], banner=f"HyperDive · {summary[:100]}")
                self._push_event("turn", summary)

        def _changed_frame():
            try:
                fr = perc.capturer.grab(force_fresh=False)
                return fr.bgra if fr.changed else None
            except Exception:
                return None

        session_key = f"{cfg.provider}:{cfg.resolved_model()}:MINIMAL"
        if (
            self._live_session is not None
            and self._live_session.connected
            and self._live_provider_key == session_key
            and self._live_session.adapter.config.input_mode == "voice"
        ):
            # Preserve warm WebSocket + full conversation memory across Mute/Unmute and Chat<->Mic!
            session = self._live_session
            adapter = session.adapter
            adapter.config.speak_audio = True
            adapter.audio_player = self._live_audio_player
            adapter.playback._on_clear = self._live_audio_player.reset if self._live_audio_player is not None else None
            session._on_event = _on_voice_ev
        else:
            if self._live_session is not None:
                self._live_session.close()
                self._live_session = None
            adapter = (
                GeminiLiveAdapter(
                    cfg,
                    epoch_clock=perc.clock,
                    tool_server=tool_srv,
                    audio_player=self._live_audio_player,
                )
                if cfg.provider == "gemini_live"
                else OpenAiRealtimeOmniAdapter(
                    cfg,
                    epoch_clock=perc.clock,
                    tool_server=tool_srv,
                    audio_player=self._live_audio_player,
                )
            )
            session = PersistentLiveSession(
                adapter,
                frame_provider=_changed_frame,
                on_event=_on_voice_ev,
            )
            session.start(timeout_s=10.0)
            self._live_session = session
            self._live_provider_key = session_key

        # Send initial screen frame so Gemini sees your desktop the instant you start talking!
        try:
            init_frame = perc.capturer.grab(force_fresh=True).bgra
            if session._loop is not None and session._ws is not None:
                import asyncio
                asyncio.run_coroutine_threadsafe(adapter.send_video_frame(session._ws, init_frame), session._loop)
        except Exception:
            pass

        voice_start_epoch = perc.clock.current
        speech_tail_until = [0.0]

        def _on_mic_chunk(pcm: bytes, rms: float) -> None:
            # Double-Esc hardware kill-switch immediately silences AI playback and mutes mic.
            last_ab = perc.clock.last_abort()
            if (
                last_ab is not None
                and last_ab.reason == AbortReason.DOUBLE_ESC
                and last_ab.epoch > voice_start_epoch
            ):
                if self._live_audio_player is not None:
                    self._live_audio_player.reset()
                threading.Thread(
                    target=self.stop_voice_session,
                    name="hyperdive-voice-kill",
                    daemon=True,
                ).start()
                return
            # Soft echo gate while laptop speaker is outputting AI voice (headphones bypass easily).
            if self._live_audio_player is not None and self._live_audio_player.is_speaking and rms < 0.06:
                return
            # Gentle ambient noise squelch: zero out tiny steady room hiss (<0.008 RMS) outside a
            # 650ms speech tail so server VAD never hallucinates foreign words from mic static.
            now = time.perf_counter()
            if rms >= 0.008:
                speech_tail_until[0] = now + 0.65
                session.send_audio_pcm(pcm)
            elif now <= speech_tail_until[0]:
                session.send_audio_pcm(pcm)
            else:
                session.send_audio_pcm(b"\x00" * len(pcm))

        mic = WinMmMicRecorder(on_chunk=_on_mic_chunk)
        try:
            mic.start()
        except Exception:
            session.close()
            self._live_session = None
            self._live_provider_key = ""
            raise
        self._live_mic = mic
        self._voice_live_active = True
        if perc.hud is not None:
            perc.hud.set_boxes([], banner=f"HyperDive LIVE VOICE ({cur_ctrl_mode.value.upper()}) · Speak anytime | Esc Esc abort")
        self._push_event("voice", f"Full-duplex Live Voice ACTIVE ({cur_ctrl_mode.value.upper()} mode) — just speak!")
        return {"active": True, "provider": cfg.provider, "mode": cur_ctrl_mode.value}

    def stop_voice_session(self, *, quiet: bool = False) -> dict[str, Any]:
        self._voice_live_active = False
        if self._live_mic is not None:
            self._live_mic.stop()
            self._live_mic = None
        if self._live_session is not None:
            self._live_session.send_audio_end()
        if not quiet:
            if self._perception is not None and self._perception.hud is not None:
                self._perception.hud.clear()
            self._push_event("voice", "Live Voice microphone muted.")
        return {"active": False}

    def start_recording(self) -> dict[str, Any]:
        if self._recorder.recording:
            return {"recording": True, "steps": self._recorder.step_count}
        self._recorder.start()
        self._push_event("recorder", "Macro recording started — perform the workflow once, then click Save Macro.")
        return {"recording": True, "steps": 0}

    def stop_recording(self, goal: str = "") -> dict[str, Any]:
        clean_goal = goal.strip() or f"Recorded workflow {time.strftime('%H:%M:%S')}"
        skill = self._recorder.stop_and_save(self._memory, goal=clean_goal)
        if skill is None:
            self._push_event("recorder", "Macro recording stopped (no cacheable steps recorded).")
            return {"recording": False, "saved": False, "skill": None}
        self._push_event(
            "recorder",
            f"Saved 15ms skill '{skill.goal}' ({len(skill.steps)} steps for {skill.exe or 'any app'}).",
        )
        return {"recording": False, "saved": True, "skill": skill.to_dict()}

    def toggle_spotlight(self) -> dict[str, Any]:
        if self._spotlight is None:
            self._spotlight = SpotlightBar(
                on_submit=self._submit_from_spotlight,
                memory=self._memory,
                exclude_from_capture=True,
            )
            self._spotlight.start()
        self._spotlight.toggle()
        return {"visible": self._spotlight.visible}

    def set_reflex_guard(
        self,
        *,
        enabled: bool,
        skip_ads: bool = True,
        dismiss_modals: bool = True,
        dismiss_cookies: bool = False,
    ) -> dict[str, Any]:
        self._reflex_cfg = ReflexConfig(
            skip_ads=skip_ads,
            dismiss_modals=dismiss_modals,
            dismiss_cookies=dismiss_cookies,
        )
        if not enabled:
            if self._reflex_guard is not None:
                self._reflex_guard.stop()
            self._push_event("reflex", "Auto-Skip Ads & Modals Guard paused.")
            return self.get_state()["reflex"]

        if self._config.lazy_perception and self._perception is None:
            # In headless/test lazy mode, record desired config without booting Win32 capture.
            self._push_event("reflex", "Auto-Skip Ads & Modals Guard configured (standby).")
            return {
                "active": False,
                "skip_ads": skip_ads,
                "dismiss_modals": dismiss_modals,
                "dismiss_cookies": dismiss_cookies,
                "triggered_count": 0,
                "last_action": None,
            }

        perc = self._ensure_perception()
        if self._reflex_guard is not None:
            self._reflex_guard.stop()
        executor = SpeculativeExecutor(
            epoch_clock=perc.clock,
            hud=perc.hud,
            killswitch=perc.killswitch,
        )

        def _on_reflex(res) -> None:
            if res.matched:
                verb = "Auto-clicked" if res.executed else "Highlighted (Tutor)"
                self._push_event(
                    "reflex",
                    f"{verb} [{res.rule_name}] '{res.target_name}' in {res.elapsed_ms:.1f}ms.",
                )

        self._reflex_guard = ReflexGuard(
            perception=perc,
            executor=executor,
            get_control_mode=lambda: self._control_mode,
            engine=ReflexEngine(self._reflex_cfg),
            on_action=_on_reflex,
        )
        self._reflex_guard.start()
        self._push_event(
            "reflex",
            f"Auto-Skip Ads & Modals Guard ACTIVE ({self._control_mode.value.upper()} mode).",
        )
        return self._reflex_guard.status()

    def _submit_from_spotlight(self, goal: str) -> None:
        try:
            self.start_run(goal=goal, provider="auto", tier="auto")
        except Exception as exc:
            self._push_event("error", f"Spotlight error: {exc}")

    def get_memory(self) -> dict[str, Any]:
        return {
            "stats": self._memory.stats(),
            "skills": [s.to_dict() for s in self._memory.list_skills(limit=25)],
            "anchors": [a.to_dict() for a in self._memory.search_anchors(limit=25)],
        }

    def delete_memory(self, *, skill_id: str = "", clear_all: bool = False) -> dict[str, Any]:
        if clear_all:
            self._memory.clear()
            self._push_event("memory", "Cleared all learned procedural skills and app landmarks.")
            return {"cleared": True, "stats": self._memory.stats()}
        if not skill_id.strip():
            raise ValueError("Provide skill_id or clear_all=true.")
        deleted = self._memory.delete_skill(skill_id)
        if deleted:
            self._push_event("memory", f"Forgot learned skill {skill_id[:8]}.")
        return {"deleted": deleted, "stats": self._memory.stats()}

    def clear_hud(self) -> dict[str, Any]:
        if self._perception is not None and self._perception.hud is not None:
            self._perception.hud.clear()
        self._push_event("hud", "Cleared desktop HUD highlights.")
        return {"cleared": True}

    def refresh_snapshot(self) -> dict[str, Any]:
        if self._config.lazy_perception and self._perception is None:
            win = get_foreground_window_info()
            snap = {
                "active_window": win.to_dict(),
                "uia_nodes": 0,
                "capture_backend": "standby",
                "uia_ms": 0.0,
                "capture_ms": 0.0,
            }
            with self._lock:
                self._last_snapshot = snap
            self._push_event("snapshot", f"Window: {win.title or win.exe or '(desktop)'}")
            return snap

        perc = self._ensure_perception()
        step = perc.step(force_full=True, update_hud=False)
        snap = {
            "active_window": step.delta.active_window.to_dict(),
            "uia_nodes": step.uia_node_count,
            "ocr_nodes": step.ocr_node_count,
            "capture_backend": step.frame.backend,
            "uia_ms": round(step.uia_ms, 2),
            "capture_ms": round(step.capture_ms, 2),
        }
        with self._lock:
            self._last_snapshot = snap
        self._push_event(
            "snapshot",
            f"Captured {step.uia_node_count} UIA nodes ({step.uia_ms:.1f}ms) via {step.frame.backend.upper()} ({step.capture_ms:.1f}ms).",
            meta=snap,
        )
        return snap

    def save_key(self, key: str, value: str) -> dict[str, Any]:
        env_path = self._config.repo_dir / ".env"
        save_dotenv_key(env_path, key, value)
        # Never put the value into the event log!
        action = "Cleared" if not value.strip() else "Saved"
        self._push_event("config", f"{action} {key} in local .env.")
        return {"ok": True, "providers": provider_statuses()}

    def test_mcp_handshake(self) -> dict[str, Any]:
        """Run an in-process MCP JSON-RPC initialize + tools/list self-check."""
        from hyperdive.protocol import ActiveWindow, Rect, ScreenDelta

        class _StubPerc:
            clock = EpochClock(initial=1)
            hud = None
            killswitch = None

            class capturer:
                backend = "winrt"

            class uia:
                _events = None

            def step(self, **_kw):
                raise NotImplementedError

        srv = HyperDiveMcpServer(
            perception=_StubPerc(),  # type: ignore[arg-type]
            enable_hud=False,
            enable_killswitch=False,
            enable_memory=False,
        )
        init_res = srv.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}
        )
        list_res = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools = [t["name"] for t in ((list_res or {}).get("result") or {}).get("tools", [])]
        ok = bool(init_res and "result" in init_res and len(tools) >= 4)
        self._push_event(
            "mcp",
            f"MCP handshake verified ({len(tools)} tools: {', '.join(tools)}).",
        )
        return {"ok": ok, "tools": tools, "serverInfo": (init_res or {}).get("result", {}).get("serverInfo")}

    def start_run(
        self,
        *,
        goal: str,
        provider: str = "auto",
        tier: str = "auto",
        max_turns: int = 8,
        input_mode: str | None = None,
    ) -> dict[str, Any]:
        clean_goal = goal.strip()
        if not clean_goal:
            raise ValueError("Goal cannot be empty.")

        if input_mode in ("chat", "chat_speak", "voice"):
            with self._lock:
                self._input_mode = input_mode

        # Sub-20ms Local Intent Fast-Path (0 LLM calls for window/tab switches, scroll, pause, known apps, macros).
        if not self._config.lazy_perception or self._perception is not None:
            try:
                perc = self._ensure_perception()
                tool_srv = self._ensure_live_tool_srv(perc, self._control_mode)
                fast = try_fast_intent(clean_goal, tool_srv)
                if fast is not None and fast.handled:
                    self._push_event(
                        "run_end",
                        f"⚡ {fast.summary} ({fast.elapsed_ms:.1f}ms · local 0-LLM)",
                        meta={"status": "done", "fast_intent": fast.intent, "ttfa_ms": round(fast.elapsed_ms, 1)},
                    )
                    return {
                        "started": False,
                        "fast_handled": True,
                        "intent": fast.intent,
                        "summary": fast.summary,
                        "elapsed_ms": round(fast.elapsed_ms, 2),
                    }
            except Exception:
                pass

        if provider in ("gemini_live", "qwen_omni"):
            return self._start_live_omni_run(goal=clean_goal, provider=provider, tier=tier)

        with self._lock:
            if self._running:
                # Chat barge-in: bump epoch to abort prior run cleanly before reporting busy.
                self._voice.submit_chat_message(clean_goal, interrupt_active=True)
                raise RuntimeError("Interrupted previous task — click Run again once idle.")
            resolved = resolve_provider(provider)
            self._running = True
            self._active_goal = clean_goal
            mode = self._control_mode

        self._push_event(
            "run_start",
            f"Starting task via {resolved.name} ({resolved.fast_model}) in {mode.value.upper()} mode: {clean_goal}",
        )

        def _worker() -> None:
            hidden_hwnds = _minimize_companion_windows()
            perc = self._ensure_perception()
            brain = BrainRouter(resolved, epoch_clock=perc.clock)
            agent = AgentLoop(
                brain=brain,
                perception=perc,
                control_mode=self._control_mode,
                memory=self._memory,
            )
            try:
                report = agent.run_goal(
                    clean_goal,
                    max_turns=max(1, min(20, int(max_turns))),
                    tier=tier if tier in ("auto", "fast", "slow") else "auto",  # type: ignore[arg-type]
                    verbose=False,
                )
                for turn in report.turns:
                    step_summary = ""
                    if turn.execution is not None:
                        step_summary = ", ".join(f"{o.op.value}:{o.status}" for o in turn.execution.outcomes)
                    self._push_event(
                        "turn",
                        turn.speech or turn.error or f"Turn {turn.turn}",
                        meta={
                            "turn": turn.turn,
                            "model": turn.model,
                            "tier": turn.tier_used,
                            "ttfa_ms": round(turn.ttfa_ms, 1),
                            "steps": step_summary,
                            "error": turn.error,
                        },
                    )
                self._push_event(
                    "run_end",
                    f"Finished [{report.status}]: {report.final_message}",
                    meta={"status": report.status},
                )
            except Exception as exc:
                self._push_event("error", f"Run error: {type(exc).__name__}: {exc}")
            finally:
                agent.close()
                _restore_companion_windows(hidden_hwnds)
                with self._lock:
                    self._running = False
                    self._active_goal = ""

        self._worker = threading.Thread(target=_worker, name="hyperdive-ui-run", daemon=True)
        self._worker.start()
        return {"started": True, "provider": resolved.name, "model": resolved.fast_model}

    def _start_live_omni_run(self, *, goal: str, provider: str, tier: str = "auto") -> dict[str, Any]:
        env = load_env_map(cwd=self._config.repo_dir)
        api_key = (
            env.get("GEMINI_API_KEY", "").strip()
            if provider == "gemini_live"
            else env.get("QWEN_OMNI_API_KEY", "").strip()
        ) or None
        if provider == "gemini_live" and not api_key:
            raise RuntimeError(
                "Missing API key for Gemini 4 Live: set GEMINI_API_KEY in Subscriptions & Keys (.env)."
            )
        ws_url = env.get("QWEN_OMNI_WS_URL", "").strip() if provider == "qwen_omni" else None
        with self._lock:
            if self._running:
                if self._live_session is not None:
                    self._live_session.interrupt("chat barge-in")
                raise RuntimeError("Interrupted previous Live turn — click Run again once idle.")
            self._running = True
            self._active_goal = goal
            cur_input_mode = self._input_mode
            cur_ctrl_mode = self._control_mode

        # Live-verified on gemini-4-live: MINIMAL is reliable + sub-400ms with tools (LOW/MEDIUM trigger
        # server-side errors on tool calls); deep reasoning routes through the `smart_plan` tool.
        # Keep input_mode="voice" on gemini_live so switching seamlessly between Chat and Talk (Mic)
        # reuses the EXACT same warm WebSocket with full conversation memory!
        thinking_lvl = "MINIMAL"
        speak_out = cur_input_mode in ("chat_speak", "voice")
        cfg = LiveSessionConfig(
            provider="gemini_live" if provider == "gemini_live" else "qwen_omni",
            input_mode="voice" if provider == "gemini_live" else ("voice" if cur_input_mode == "voice" else "chat"),
            speak_audio=speak_out,
            api_key=api_key,
            ws_url=ws_url or None,
            voice_name=env.get("HYPERDIVE_LIVE_VOICE", "Kore") or "Kore",
            language_code=env.get("HYPERDIVE_LIVE_LANGUAGE", "en-US") or "en-US",
            thinking_level=thinking_lvl,  # type: ignore[arg-type]
            proactive_video=False,
            video_fps=0.5,
        )
        session_key = f"{cfg.provider}:{cfg.resolved_model()}:{thinking_lvl}"
        reused = bool(self._live_session and self._live_session.connected and self._live_provider_key == session_key)
        self._push_event(
            "run_start",
            f"{'Reusing warm' if reused else 'Opening persistent'} Live Omni WS "
            f"({cfg.provider} | {'VOICE OUT' if speak_out else 'SILENT'}): {goal}",
        )

        def _live_worker() -> None:
            hidden_hwnds = _minimize_companion_windows()
            perc = self._ensure_perception()
            live_stream_buf: list[str] = []
            had_tool_error = False

            def _on_live_event(ev) -> None:
                nonlocal had_tool_error
                if ev.kind in ("text", "output_transcript") and ev.text:
                    live_stream_buf.append(ev.text)
                    caption = "".join(live_stream_buf).strip()
                    if perc.hud is not None and caption:
                        perc.hud.set_boxes([], banner=f"HyperDive: {caption[-110:]}")
                elif ev.kind == "tool_call":
                    res = ev.tool_result or {}
                    if res.get("error") or (ev.tool_name == "act_batch" and res.get("completed") is False):
                        had_tool_error = True
                    delta = res.get("delta") if isinstance(res.get("delta"), dict) else None
                    if delta is not None:
                        tm = res.get("timings_ms") or {}
                        with self._lock:
                            self._last_snapshot = {
                                "active_window": delta.get("active_window") or {},
                                "uia_nodes": len(delta.get("added") or []),
                                "capture_backend": perc.capturer.backend,
                                "uia_ms": float(tm.get("uia", 0.0)),
                                "capture_ms": float(tm.get("capture", 0.0)),
                            }
                    summary = (
                        f"Live tool {ev.tool_name}: "
                        f"{', '.join(o.get('detail', o.get('op', '')) for o in (res.get('outcomes') or [])[:5]) or res.get('halted_reason') or res.get('error') or json.dumps(res)[:100]}"
                    )
                    if perc.hud is not None:
                        perc.hud.set_boxes([], banner=f"HyperDive · {summary[:100]}")
                    self._push_event(
                        "error" if (res.get("error") or res.get("completed") is False) else "turn",
                        summary,
                        meta={"steps": json.dumps(res)[:140]},
                    )

            def _changed_frame_provider():
                try:
                    fr = perc.capturer.grab(force_fresh=False)
                    return fr.bgra if fr.changed else None
                except Exception:
                    return None

            try:
                tool_srv = self._ensure_live_tool_srv(perc, cur_ctrl_mode)
                if speak_out and self._live_audio_player is None:
                    try:
                        self._live_audio_player = WinMmPcmPlayer()
                    except Exception:
                        self._live_audio_player = None

                if (
                    self._live_session is not None
                    and self._live_session.connected
                    and self._live_provider_key == session_key
                ):
                    # Reuse warm WebSocket & full conversation memory; update speaker mute dynamically!
                    ad = self._live_session.adapter
                    ad.config.speak_audio = speak_out
                    ad.audio_player = self._live_audio_player if speak_out else None
                    ad.playback._on_clear = (
                        self._live_audio_player.reset if (speak_out and self._live_audio_player is not None) else None
                    )
                else:
                    if self._voice_live_active:
                        self.stop_voice_session(quiet=True)
                    if self._live_session is not None:
                        self._live_session.close()
                    adapter = (
                        GeminiLiveAdapter(
                            cfg,
                            epoch_clock=perc.clock,
                            tool_server=tool_srv,
                            audio_player=self._live_audio_player if speak_out else None,
                        )
                        if cfg.provider == "gemini_live"
                        else OpenAiRealtimeOmniAdapter(cfg, epoch_clock=perc.clock, tool_server=tool_srv)
                    )
                    self._live_session = PersistentLiveSession(
                        adapter,
                        frame_provider=_changed_frame_provider,
                    )
                    self._live_session.start(timeout_s=10.0)
                    self._live_provider_key = session_key

                # Attach this turn's real-time streaming callback (HUD subtitles + live SSE!).
                prev_on_event = self._live_session._on_event
                self._live_session._on_event = _on_live_event
                if perc.hud is not None:
                    perc.hud.set_boxes([], banner=f"HyperDive: Working on '{goal[:60]}'...")

                frame = perc.capturer.grab(force_fresh=True).bgra
                events = self._live_session.send_prompt(goal, frame_bgra=frame, timeout_s=35.0)
                text_out = "".join(e.text for e in events if e.kind in ("text", "output_transcript"))
                end_msg = text_out.strip() or "Live turn complete."
                if had_tool_error:
                    end_msg = f"[Check tool error above] {end_msg}"
                self._push_event("run_end", end_msg)
            except Exception as exc:
                self._push_event("error", f"Live Omni error: {type(exc).__name__}: {exc}")
            finally:
                if self._voice_live_active and self._live_session is not None and prev_on_event is not None:
                    self._live_session._on_event = prev_on_event
                _restore_companion_windows(hidden_hwnds)
                with self._lock:
                    self._running = False
                    self._active_goal = ""

        self._worker = threading.Thread(target=_live_worker, name="hyperdive-ui-live", daemon=True)
        self._worker.start()
        return {"started": True, "provider": cfg.provider, "model": cfg.resolved_model(), "persistent_ws": True}

    def close(self) -> None:
        self.notify_shutdown()
        self.stop_voice_session(quiet=True)
        self.stop_pip()
        if self._reflex_guard is not None:
            self._reflex_guard.stop()
            self._reflex_guard = None
        if self._recorder.recording:
            self._recorder.stop()
        if self._spotlight is not None:
            self._spotlight.stop()
            self._spotlight = None
        if self._live_session is not None:
            self._live_session.close()
            self._live_session = None
        if self._live_audio_player is not None:
            self._live_audio_player.close()
            self._live_audio_player = None
        self._memory.close()
        if self._perception is not None:
            self._perception.close()
            self._perception = None


class HyperDiveUiServer:
    """Hardened 127.0.0.1 HTTP server with Host allow-list, CSRF token, and strict CSP."""

    def __init__(
        self,
        controller: HyperDiveUiController,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
    ) -> None:
        if host != "127.0.0.1":
            raise ValueError("HyperDive Companion UI may only bind to 127.0.0.1")
        self.controller = controller
        self.csrf_token = secrets.token_urlsafe(32)
        self._httpd = self._build_server(host, port)
        self.host, self.port = self._httpd.server_address[:2]
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    def _build_server(self, host: str, port: int) -> ThreadingHTTPServer:
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return  # Keep terminal output quiet and leak-free.

            def _allowed_hosts(self) -> set[str]:
                p = parent.port
                return {f"127.0.0.1:{p}", f"localhost:{p}"}

            def _check_host(self) -> bool:
                host_hdr = (self.headers.get("Host") or "").strip().lower()
                if host_hdr not in self._allowed_hosts():
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid Host header"})
                    return False
                return True

            def _check_csrf_and_origin(self) -> bool:
                origin = (self.headers.get("Origin") or "").strip().lower()
                if origin:
                    parsed = urlparse(origin)
                    if parsed.scheme != "http" or parsed.netloc not in self._allowed_hosts():
                        self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin request denied"})
                        return False
                token = (self.headers.get("X-HyperDive-Token") or "").strip()
                if not token or not hmac.compare_digest(token, parent.csrf_token):
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Missing or invalid X-HyperDive-Token"})
                    return False
                return True

            def _write_security_headers(self, *, no_store: bool = False) -> None:
                self.send_header("Content-Security-Policy", CSP_HEADER)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
                if no_store:
                    self.send_header("Cache-Control", "no-store")

            def _send_bytes(
                self,
                status: HTTPStatus,
                body: bytes,
                content_type: str,
                *,
                no_store: bool = False,
            ) -> None:
                if int(status) >= 400 and getattr(self, "command", "") == "POST" and not getattr(self, "_body_drained", False):
                    try:
                        rem = int(self.headers.get("Content-Length") or "0")
                        if 0 < rem <= 65_536:
                            self.rfile.read(rem)
                    except Exception:
                        pass
                    self._body_drained = True
                self.send_response(int(status))
                self._write_security_headers(no_store=no_store)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send_bytes(status, raw, "application/json; charset=utf-8", no_store=True)

            def _read_json_body(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or "0")
                self._body_drained = True
                if length <= 0 or length > 65_536:
                    return {}
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}

            def do_GET(self) -> None:  # noqa: N802
                if not self._check_host():
                    return
                path = urlparse(self.path).path

                if path == "/":
                    html_template = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
                    boot_json = json.dumps(
                        {
                            "csrfToken": parent.csrf_token,
                            "version": __version__,
                        },
                        separators=(",", ":"),
                    ).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
                    rendered = html_template.replace("__HYPERDIVE_BOOT_JSON__", boot_json)
                    self._send_bytes(
                        HTTPStatus.OK,
                        rendered.encode("utf-8"),
                        "text/html; charset=utf-8",
                        no_store=True,
                    )
                    return

                if path == "/styles.css":
                    css = (STATIC_DIR / "styles.css").read_bytes()
                    self._send_bytes(HTTPStatus.OK, css, "text/css; charset=utf-8")
                    return

                if path == "/app.js":
                    js = (STATIC_DIR / "app.js").read_bytes()
                    self._send_bytes(HTTPStatus.OK, js, "application/javascript; charset=utf-8")
                    return

                if path == "/api/state":
                    self._send_json(HTTPStatus.OK, parent.controller.get_state())
                    return

                if path == "/api/events":
                    self.send_response(int(HTTPStatus.OK))
                    self._write_security_headers(no_store=True)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache, no-store")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    seq = 0
                    try:
                        while True:
                            state = parent.controller.get_state()
                            evts = state.get("events") or []
                            if evts:
                                seq = max(seq, int(evts[-1].get("seq", seq)))
                            payload = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
                            self.wfile.write(f"event: state\ndata: {payload}\n\n".encode("utf-8"))
                            self.wfile.flush()
                            new_seq, is_down = parent.controller.wait_for_event_seq(seq, timeout=15.0)
                            if is_down:
                                break
                            if new_seq == seq:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                            else:
                                seq = new_seq
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        pass
                    self.close_connection = True
                    return

                if path == "/api/memory":
                    self._send_json(HTTPStatus.OK, parent.controller.get_memory())
                    return

                if path == "/api/pip/preview.png":
                    png = parent.controller.get_pip_preview_png()
                    if not png:
                        self._send_bytes(HTTPStatus.NO_CONTENT, b"", "image/png", no_store=True)
                    else:
                        self._send_bytes(HTTPStatus.OK, png, "image/png", no_store=True)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

            def do_POST(self) -> None:  # noqa: N802
                self._body_drained = False
                if not self._check_host():
                    return
                if not self._check_csrf_and_origin():
                    return

                path = urlparse(self.path).path
                try:
                    body = self._read_json_body()
                    if path == "/api/mode":
                        res = parent.controller.set_mode(str(body.get("mode", "tutor")))
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if path == "/api/input-mode":
                        res = parent.controller.set_input_mode(str(body.get("input_mode", "chat")))
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if path == "/api/pip/start":
                        res = parent.controller.start_pip(str(body.get("app", "notepad.exe")))
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if path == "/api/pip/stop":
                        res = parent.controller.stop_pip()
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if path == "/api/stop":
                        self._send_json(HTTPStatus.OK, parent.controller.stop_active())
                        return
                    if path == "/api/hud/clear":
                        self._send_json(HTTPStatus.OK, parent.controller.clear_hud())
                        return
                    if path == "/api/snapshot":
                        self._send_json(HTTPStatus.OK, parent.controller.refresh_snapshot())
                        return
                    if path == "/api/keys":
                        res = parent.controller.save_key(
                            str(body.get("key", "")),
                            str(body.get("value", "")),
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if path == "/api/mcp/test":
                        self._send_json(HTTPStatus.OK, parent.controller.test_mcp_handshake())
                        return
                    if path == "/api/memory/delete":
                        res = parent.controller.delete_memory(
                            skill_id=str(body.get("skill_id", "")),
                            clear_all=bool(body.get("clear_all", False)),
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if path == "/api/record/start":
                        self._send_json(HTTPStatus.OK, parent.controller.start_recording())
                        return
                    if path == "/api/record/stop":
                        res = parent.controller.stop_recording(goal=str(body.get("goal", "")))
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if path == "/api/spotlight":
                        self._send_json(HTTPStatus.OK, parent.controller.toggle_spotlight())
                        return
                    if path == "/api/reflex":
                        res = parent.controller.set_reflex_guard(
                            enabled=bool(body.get("enabled", False)),
                            skip_ads=bool(body.get("skip_ads", True)),
                            dismiss_modals=bool(body.get("dismiss_modals", True)),
                            dismiss_cookies=bool(body.get("dismiss_cookies", False)),
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if path == "/api/voice/start":
                        res = parent.controller.start_voice_session(
                            provider=str(body.get("provider", "gemini_live")),
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if path == "/api/voice/stop":
                        self._send_json(HTTPStatus.OK, parent.controller.stop_voice_session())
                        return
                    if path == "/api/run":
                        res = parent.controller.start_run(
                            goal=str(body.get("goal", "")),
                            provider=str(body.get("provider", "auto")),
                            tier=str(body.get("tier", "auto")),
                            max_turns=int(body.get("max_turns", 8)),
                            input_mode=str(body.get("input_mode", "")) or None,
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                except (ValueError, RuntimeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"{type(exc).__name__}: {exc}"},
                    )

        return ThreadingHTTPServer((host, port), _Handler)

    def start_background(self) -> None:
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="hyperdive-ui-http", daemon=True)
        self._thread.start()

    def serve_forever(self) -> None:
        self._httpd.serve_forever()

    def close(self) -> None:
        self.controller.notify_shutdown()
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)


def open_companion_window(url: str) -> str:
    """Open the Companion UI as a compact bottom-right floating dock (never blocks center screen)."""
    sw, sh = get_primary_screen_size()
    dock_w, dock_h = 460, 440
    pos_x = max(20, sw - dock_w - 24)
    pos_y = max(20, sh - dock_h - 64)
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("ProgramFiles", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    ]
    for edge in candidates:
        if edge.is_file():
            subprocess.Popen(
                [
                    str(edge),
                    f"--app={url}",
                    f"--window-size={dock_w},{dock_h}",
                    f"--window-position={pos_x},{pos_y}",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return "edge-app"
    webbrowser.open(url)
    return "browser"


def run_ui(
    *,
    port: int = 8765,
    no_open: bool = False,
    no_hud: bool = False,
    repo_dir: Path | None = None,
) -> int:
    root = repo_dir or Path.cwd()
    controller = HyperDiveUiController(
        UiRuntimeConfig(
            repo_dir=root,
            enable_hud=not no_hud,
            enable_killswitch=True,
            lazy_perception=False,
        )
    )
    server = HyperDiveUiServer(controller, host="127.0.0.1", port=port)
    print(f"HyperDive Companion UI running at {server.url}")
    print("Press Ctrl+C here (or double-tap Esc on desktop) to stop.")
    if not no_open:
        mode = open_companion_window(server.url)
        print(f"Opened Companion window via {mode}.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down HyperDive Companion UI...")
    finally:
        try:
            server.close()
        except KeyboardInterrupt:
            pass
        try:
            controller.close()
        except KeyboardInterrupt:
            pass
    return 0
