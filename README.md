# HyperDive

**A sub-second, model-agnostic, full-duplex Windows desktop computer-use agent.**

HyperDive is an open-source, Windows-first alternative to OpenAI Skydive built around native Win32/WinRT APIs, epoch-guarded speculative micro-batches, **local procedural skill memory** (with an optional [`gorus`](https://github.com/chadixearth/gorus) semantic bridge), hardcoded client-side safety gates, a minimalist Companion UI, a ToS-clean MCP stdio server, and an isolated PiP background desktop.

## Measured Local Performance (Windows 11, 1920×1080 @ 125% DPI)

| Subsystem | Measured (`p95`) | Target | Notes |
|---|---:|---:|---|
| WGC / DXGI Screen Capture | **2.32 ms** | `<= 6 ms` | 120fps ring-buffer (`DXGI -> WinRT WGC -> GDI`) |
| 64×64 Dirty-Rect Diff (1080p) | **5.29 ms** | `<= 6 ms` | Vectorized `uint64` tile diff + `PrivacyMask` |
| Event-Driven Tier-0 UIA Delta | **0.06 ms** | `<= 20 ms` | `SetWinEventHook` invalidation + cached `FindAllBuildCache` |
| Dirty-Rect WinRT OCR | **3.92 ms** | `<= 35 ms` | In-memory `Windows.Media.Ocr` (zero disk I/O) |
| Combined Tier-0 Local Loop | **9.74 ms** | `<= 25 ms` | Compact `~200–400` text tokens vs. full screenshots |
| Speculative Micro-Action Step | **0.04 ms** | `<= 25 ms` | Local precondition + 8-char hash + epoch verification |
| Procedural Memory Lookup & Re-Bind | **< 1.0 ms** | `<= 15 ms` | Zero-LLM replay on repeat tasks (still safety-gated) |
| Voice / Chat Barge-In & Kill-Switch | **0.01–0.12 ms** | `<= 15 ms` | `0` ghost clicks; double-`Esc` or `>35px` physical mouse |
| 1080p → 1280px Live JPEG Encode | **7.64 ms** | `<= 15 ms` | Zero-copy Pillow `BGRX` for Gemini 4 Live / Qwen-Omni |
| HUD Self-Capture Leakage | **0.00%** | `0%` | Native `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` |

## Core Capabilities

- **3-Tier Cascade Perception:** Event-driven Windows UIA text deltas first (`0` image tokens), active-window WinRT OCR fallback for Canvas/Electron, and optional cropped pixel-grid visual grounding (`inspect_screen`) or 1–2 FPS Live Omni streaming.
- **Two-Tier Procedural + Semantic Memory (`src/hyperdive/memory.py`):**
  - **Hot Replay (Local SQLite, `<1 ms`):** Automatically learns successful multi-step workflows and window-relative app landmarks. On repeat runs, re-binds targets to live UIA nodes or scaled window coordinates and replays locally with **zero LLM calls** — automatically decaying and falling back to the LLM if the UI drifts.
  - **Optional [`gorus`](https://github.com/chadixearth/gorus) Semantic Bridge:** When `gorus` is on `PATH`, newly learned non-sensitive skill summaries mirror asynchronously to namespace `hyperdive`, and `gorus` supplies cross-project entity-graph hints on novel LLM turns.
- **Ultra-Fast Direct APIs + Streaming Action Execution:** Supports **Cerebras** (`~100–200 ms` TTFA), **Groq**, **Gemini** (REST + persistent **Gemini 4 Live** WebSocket in Chat or Voice mode), **DeepSeek**, **OpenRouter**, **Anthropic Claude**, **OpenAI**, **Qwen3.5-Omni / MiniCPM-o 4.5**, and local **Ollama / vLLM** — with TLS keep-alive pre-warming and incremental streaming action extraction (`actions[0]` fires before `[DONE]`).
- **Native Hybrid Vision Grounding:** Standalone `AgentLoop` automatically crops the active window with a physical-pixel coordinate grid whenever an app has sparse UIA nodes (2D games, Canvas, Figma, Electron) on vision-capable providers (`Gemini`, `Claude`, `OpenAI`, `OpenRouter`).
- **"Show Me Once, Replay in 15 ms" Macro Recorder (`src/hyperdive/recorder.py`):** Click **Record** (or run `hyperdive record "<skill>"`), demonstrate a workflow once, and save it into `ProceduralMemory` (automatically scrubbing secrets and sensitive windows) for instant zero-LLM replay.
- **Global Spotlight Mini-Bar (`Ctrl+Shift+Space`, `src/hyperdive/spotlight.py`):** Native Win32 capture-excluded (`WDA_EXCLUDEFROMCAPTURE`) floating command bar that pops up in `< 5 ms` over any app or game, previews instant memory matches as you type, and executes on `Enter`.
- **Local `< 5 ms` Auto-Skip Ads & Modal Dismiss Reflex (`src/hyperdive/reflex.py`):** Deterministic event-driven UIA watcher (0 LLM calls) that clicks `"Skip"` / `"Skip Ad"` buttons and benign modals (`"No thanks"`, `"Not now"`, `"Dismiss"`) the instant they appear — while excluding browser tab/window chrome, sensitive windows, countdowns (`Skip in 5`), and any `SafetyPolicy`-protected buttons. Available automatically inside `AgentLoop`, as a Companion UI toggle, as MCP `watch_reflex`, and via `hyperdive guard --control`.
- **Sub-20 ms Local Intent Fast-Path (`src/hyperdive/fast_intent.py`):** Deterministic commands (*"go back to ChatGPT"*, *"open camera"*, *"scroll down"*, *"close tab"*, *"pause"*, *"undo"*, *"skip ad"*, learned macros) execute locally in **`< 20 ms` with zero LLM round-trips** (all still routed through Tutor/Control + `SafetyPolicy`), while multi-step or creative requests escalate seamlessly to Gemini 4 Live.
- **Zero-Fail Universal Browser Control (`browser_action`, CDP + Native Windows UIA Tab Strip):** Works on **every normal Chrome/Edge/Brave window with zero special flags** via `22–58 ms` native Windows UIA `TabItem` extraction (automatically upgrading to CDP when `--remote-debugging-port=9222` is open via `Launch-Chrome-CDP.cmd`). Supports `list_tabs`, `switch_tab`, **`close_tabs` (`query` or `keep` via right-to-left middle-clicks)**, `navigate`, `read_page`, `click`, and `fill` — all guarded by `SafetyPolicy` + Confirm Gate.
- **Hallucination-Free Full-Duplex Live Voice (`Talk (Mic)` & `hyperdive talk --control [--ptt]`):** Zero-dependency Windows `winmm.dll` 16 kHz mic capture gated through **`VoiceMicGate`** (adaptive `LocalVad` + `240 ms` pre-roll ring + `START_SENSITIVITY_LOW` per Gemini Live docs + `en-US` lock + optional **`--ptt` Push-to-Talk** holding Right Ctrl/F9 for 0% YouTube/speaker bleed), client-owned concurrency `epoch` (zero `stale_epoch` errors), self-healing `click(label)`, `NON_BLOCKING` + `SILENT` scheduling (`~406 ms` live window switches), pre-tool `waveOutReset` flush, and double-`Esc` kill-switch.
- **Session Working Memory, `focus_window`, & Anti-Duplicate `open_app` (`src/hyperdive/dpi.py`, `src/hyperdive/mcp_server.py`):** Tracks open/minimized top-level windows, past window titles per HWND, and recent actions across the entire session (preserving the warm Live WebSocket across Tutor↔Control toggles and Chat↔Mic switches). Returning to an earlier app/tab (e.g., *"go back to ChatGPT"*) focuses the existing window in `< 5 ms` and auto-clicks background browser tabs via UIA instead of spawning duplicate Chrome windows.
- **Compact Auto-Hiding Co-Pilot Dock (`hyperdive ui`):** Bottom-right `460×440` floating dock with one-click **Talk (Mic)** / **Mute Mic** toggle, instant `< 5 ms` SSE updates, automatic Win32 minimize + `WDA_EXCLUDEFROMCAPTURE` while executing so your screen stays 100% unobstructed, strict CSP without `'unsafe-inline'`, DNS-rebinding Host guard, CSRF token, zero `.innerHTML`, Chat + Voice Out / Silent Chat / Full Voice modes, masked `.env` editor, learned memory telemetry, and live PiP preview.
- **Dual-Brain Smart Planning + Declarative Vector Canvas (`src/hyperdive/canvas_draw.py`):** Pairs `~400 ms` `gemini-4-live` (`MINIMAL` thinking + coordinate-gridded live video + general ambiguity observation) with a `smart_plan` deep-planner tool (`gemini-3.8-flash`) and `draw_on_canvas` (safe declarative Pillow vector renderer + native Win32 `CF_DIB` clipboard paste for crisp chessboards, diagrams, and illustrations in Paint/Figma/Word in `< 20 ms`).
- **ToS-Clean MCP Server (`hyperdive mcp`):** Connects directly to **Antigravity, Claude Code, Codex CLI, and Gemini CLI** over local stdio with 15 tools (`focus_window`, `browser_action`, `get_screen_delta`, `inspect_screen`, `highlight`, `act_batch`, `draw_on_canvas`, `smart_plan`, `wait_for_change`, `get_status`, `clear_hud`, `recall_memory`, `save_memory`, `replay_memory`, `watch_reflex`) — zero OAuth scraping or token proxying.
- **UFO2-Style Background PiP Desktop (`hyperdive pip`):** Runs background apps inside an isolated Win32 secondary desktop (`CreateDesktopW`) so your primary mouse cursor is never hijacked.
- **Hardcoded Client-Side Safety:** Starts in read-only **Tutor Mode** by default; physical-only `Ctrl+Shift+A` toggles Control Mode; irreversible actions (`pay`, `checkout`, `delete`, `send`, `publish`, passwords, UAC, destructive terminal commands) trigger a topmost Win32 Confirm Gate defaulting to **No**.

## Quick Start (Windows 10/11)

Requires **Python 3.12** and [`uv`](https://docs.astral.sh/uv/).

```powershell
# 1. Clone and install dependencies
git clone https://github.com/chadixearth/hyperdive.git
cd hyperdive
uv sync --python 3.12 --extra dev

# 2. Launch the Desktop Companion UI (or double-click Launch-HyperDive.cmd)
uv run hyperdive ui
```

### CLI Workflows

```powershell
# Run a standalone desktop goal (starts in safe Tutor Mode; add --control to act)
uv run hyperdive run "Open Notepad and draft a checklist" --provider gemini --control

# Hands-free full-duplex Live Voice (adaptive LocalVad pre-roll gate)
uv run hyperdive talk --control

# Push-to-Talk Live Voice (hold Right Ctrl or F9 — 0% YouTube/speaker bleed!)
uv run hyperdive talk --control --ptt

# True realtime Persistent Live Omni (Chat-only without mic, or --mode voice)
uv run hyperdive live --provider gemini_live --mode chat

# Show-Me-Once Macro Recorder: demonstrate once, replay in ~15ms with 0 LLM calls
uv run hyperdive record "Save Chrome settings"

# Global Spotlight Mini-Bar (Ctrl+Shift+Space from any app)
uv run hyperdive spotlight --provider cerebras --control

# Background Auto-Skip Ads & Modal Dismiss Guard (<5ms, 0 LLM calls)
uv run hyperdive guard --control

# Run as an MCP stdio server for Antigravity / Claude Code / Codex / Gemini CLI
uv run hyperdive mcp

# Inspect or clear learned procedural skill memory
uv run hyperdive memory list
uv run hyperdive memory clear

# Run an isolated PiP background desktop
uv run hyperdive pip --app notepad.exe --duration 5
```

### Connect to MCP Clients (Antigravity / Claude Code / Codex / Gemini CLI)

```json
{
  "mcpServers": {
    "hyperdive": {
      "command": "uv",
      "args": ["--directory", "C:/path/to/hyperdive", "run", "hyperdive", "mcp"]
    }
  }
}
```
*(Add `"--control"` to `args` if you want the MCP server to start in active Control Mode instead of read-only Tutor Mode, or press `Ctrl+Shift+A` at any time.)*

## Verification & Benchmarks

```powershell
uv run pytest -v
uv run hyperdive verify-all --iterations 40
uv run hyperdive bench-phase2
uv run hyperdive bench-phase3
```

## Documentation

- [Architecture & Safety Model](docs/ARCHITECTURE.md)
- [Original Research Blueprint](OPEN_SKYDIVE_BLUEPRINT.md)

## License

[MIT](LICENSE)
