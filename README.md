# HyperDive (Open-Skydive) — Phases 1 & 2

Windows-first, sub-second, model-agnostic desktop computer-use engine implementing **Phase 1 (Local Eyes + HUD + Kill-Switch)** and **Phase 2 (Multi-LLM Router + Speculative Micro-Batch Executor + Hardcoded Confirm Gate)** from [OPEN_SKYDIVE_BLUEPRINT.md](./OPEN_SKYDIVE_BLUEPRINT.md).

## Implemented Subsystems

### Phase 1 — Sub-10ms Local Eyes, 60fps HUD & OS Kill-Switch
- **Per-Monitor DPI v2 (`src/hyperdive/dpi.py`)**: Physical pixel alignment across 125%/150% DPI scaling.
- **GPU Capture + 64×64 Dirty-Rect Diff + Privacy Mask (`src/hyperdive/capture.py`)**: `DXGI -> WinRT WGC -> GDI` cascade with 120fps ring buffer, vectorized `uint64` tile diffing, and password-manager/banking redaction.
- **Event-Driven Tier-0 UIA Delta (`src/hyperdive/uia.py`)**: `SetWinEventHook` invalidation + cached `IUIAutomation::FindAllBuildCache` emitting compact blueprint `ScreenDelta` JSON.
- **On-Demand WinRT OCR (`src/hyperdive/ocr.py`)**: In-memory `Windows.Media.Ocr` on cropped dirty rects (`SoftwareBitmap`, zero disk I/O).
- **Click-Through Capture-Excluded HUD (`src/hyperdive/hud.py`)**: Win32 layered colorkey overlay with `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`.
- **Hardware Kill-Switch (`src/hyperdive/safety.py`)**: OS `WH_MOUSE_LL` + `WH_KEYBOARD_LL` filtering `LLMHF_INJECTED`/`LLKHF_INJECTED`, double-`Esc` (`<= 500 ms`), physical mouse takeover (`> 35 px`), physical-only `Ctrl+Shift+A` mode toggle, and async modifier `KEYEVENTF_KEYUP` sweep.

### Phase 2 — Multi-LLM Streaming Router, Speculative Executor & Confirm Gate
- **Model-Agnostic Streaming Router (`src/hyperdive/brain.py`, `src/hyperdive/config.py`)**: OpenAI-compatible SSE (**DeepSeek, Gemini, OpenRouter, Groq, OpenAI, local Ollama/vLLM**) + native **Anthropic Claude** Messages SSE, Fast -> Slow auto-escalation, TTFA measurement, and per-chunk `EpochClock` cancellation.
- **Speculative Verified Micro-Batch Executor (`src/hyperdive/executor.py`)**: Pre-batch and per-step `epoch`, `exe`, `require_ids`, and `require_hashes` verification with zero LLM wait between clicks.
- **Hardcoded Client-Side Safety Policy (`src/hyperdive/policy.py`)**: Safe read-only **Tutor Mode** default, plus an unbypassable Win32 `MessageBoxW` (`MB_DEFBUTTON2`, defaulting to **No**) **Confirm Gate** for irreversible keywords (`pay`, `checkout`, `delete`, `send`, `publish`, etc.), password/sensitive fields, banking/password-manager windows, elevated tools, and destructive shell commands.
- **Native Win32 Hands (`src/hyperdive/input_os.py`)**: Virtual-desktop `SendInput` mouse/Unicode keyboard/hotkey driver (`try/finally` modifier release) + instant `clipboard_set` & `open_app`.

### Phase 3 — Full-Duplex Voice, Chat-Only Mode & Live Omni WebSockets
- **Full-Duplex VAD, ASR & Barge-In (`src/hyperdive/voice.py`)**: Pure-NumPy sub-millisecond adaptive VAD, WinMM PCM audio player with instant `waveOutReset` barge-in flush, pluggable Whisper HTTP / optional `sherpa-onnx` SenseVoice-Small ASR, and unified **`< 15 ms` voice & chat barge-in** (`0` ghost clicks).
- **Live Omni Adapters (`src/hyperdive/live_omni.py`)**: Raw WebSocket adapters for **Gemini 4 Live (`gemini-4-live`, `v1beta`, `thinkingLevel=MINIMAL`, `proactiveVideo=True`, `NON_BLOCKING` tools)** and **Qwen3.5-Omni / MiniCPM-o 4.5** — supporting **both Chat-only (`--mode chat`, no mic required) and Full-Voice (`--mode voice`)**.

### Phase 4 — Desktop Companion UI, ToS-Clean MCP Server & Background PiP Desktop
- **Desktop Companion UI (`hyperdive ui`, `src/hyperdive/ui_server.py`)**: Hardened `127.0.0.1` HTTP app (Edge `--app` floating window with strict CSP, DNS-rebinding Host check, CSRF token, zero `.innerHTML`, Chat/Voice selector, masked `.env` key editor, and live PiP preview).
- **MCP Stdio Server (`hyperdive mcp`, `src/hyperdive/mcp_server.py`)**: Standard JSON-RPC 2.0 MCP server exposing `get_screen_delta`, `highlight`, `act_batch`, `wait_for_change`, `get_status`, and `clear_hud` so your official subscribed tools (**Antigravity, Claude Code, Codex CLI, Gemini CLI**) drive HyperDive cleanly without OAuth scraping or token proxying.
- **UFO2-Style Background PiP Desktop (`hyperdive pip`, `src/hyperdive/pip_desktop.py`)**: Launches autonomous jobs inside an isolated Win32 secondary desktop (`CreateDesktopW` + `CreateProcessW(lpDesktop)` + `PrintWindow` preview) so your real cursor is never hijacked.

## Quick Start (Windows PowerShell)

```powershell
# 1. Sync Python 3.12 environment
uv sync --python 3.12 --extra dev

# 2. Launch the user-friendly Desktop Companion UI (opens floating Edge app window)
uv run hyperdive ui

# 3. Or run as a ToS-clean MCP stdio server for Antigravity / Claude Code / Codex / Gemini CLI
uv run hyperdive mcp

# 4. Run Phase 3 Live Omni in Chat-only mode (no mic needed) or Voice mode
uv run hyperdive live --provider gemini_live --mode chat --prompt "What is on my screen?"

# 5. Launch an app inside an isolated PiP background desktop
uv run hyperdive pip --app notepad.exe --duration 5

# 6. Run full test suite and Phase 1 / 2 / 3 benchmarks
uv run pytest -v
uv run hyperdive verify-all --iterations 40
uv run hyperdive bench-phase2
uv run hyperdive bench-phase3
```
