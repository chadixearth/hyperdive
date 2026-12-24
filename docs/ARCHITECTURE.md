# HyperDive Architecture

HyperDive is a Windows-first, model-agnostic desktop computer-use engine combining millisecond native perception, epoch-guarded speculative execution, procedural skill memory, full-duplex Live Omni adapters, a hardened local Companion UI, an MCP stdio server, and an isolated PiP background desktop.

## 1. Execution Pipeline

```mermaid
flowchart TB
    subgraph Local["Native Windows Core (<10 ms)"]
        CAP["WGC / DXGI Capture + 64x64 Dirty-Rect Diff + PrivacyMask"]
        UIA["Event-Driven IUIAutomation Delta + WinRT OCR Fallback"]
        MEM["Procedural Skill & App-Landmark Memory (SQLite <1 ms)"]
        GORUS["Optional gorus Semantic Bridge (LLM-fallback hints)"]
        EPOCH["Atomic EpochClock + OS LL Kill-Switch"]
        SAFE["Hardcoded SafetyPolicy + Win32 Confirm Gate"]
        EXEC["SpeculativeExecutor + Win32 SendInput + WDA_EXCLUDEFROMCAPTURE HUD"]
    end

    subgraph Brains["Swappable Brains"]
        FAST["Standalone BrainRouter (DeepSeek / Gemini / Groq / Claude / OpenRouter / Ollama)"]
        LIVE["Live Omni WebSockets (Gemini 4 Live / Qwen3.5-Omni — Chat or Voice)"]
        MCP["MCP Clients (Antigravity / Claude Code / Codex / Gemini CLI)"]
    end

    CAP --> UIA --> EPOCH
    EPOCH --> MEM
    MEM -->|"High-confidence hit (0 LLM calls)"| SAFE
    MEM -.->|"Miss / drift"| FAST
    GORUS -.->|"Cross-project notes"| FAST
    MCP --> SAFE
    LIVE --> SAFE
    FAST --> SAFE --> EXEC
```

## 2. Module Map

| Module | Role |
|---|---|
| `src/hyperdive/dpi.py` | Per-Monitor DPI Awareness v2, physical-pixel window bounds, app window enumeration (incl. minimized), and `<5 ms` Win32 `focus_window_hwnd` |
| `src/hyperdive/capture.py` | `DXGI -> WinRT WGC -> GDI` 120fps ring-buffer capture, vectorized `uint64` 64×64 dirty-rect diffing, and sensitive-window `PrivacyMask` |
| `src/hyperdive/uia.py` | `SetWinEventHook`-invalidated `IUIAutomation::FindAllBuildCache` emitting compact `ScreenDelta` JSON + `list_browser_tabs` (`TabItem` strip in ~22–58 ms, zero CDP) |
| `src/hyperdive/ocr.py` | Zero-disk-I/O in-memory `Windows.Media.Ocr` over active-window dirty rectangles |
| `src/hyperdive/hud.py` | Click-through Win32 layered overlay guarded by `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` |
| `src/hyperdive/safety.py` | OS `WH_MOUSE_LL` / `WH_KEYBOARD_LL` kill-switch (double-`Esc`, `>35px` physical mouse takeover, physical-only `Ctrl+Shift+A`) |
| `src/hyperdive/policy.py` | Deterministic client-side `SafetyPolicy` + topmost Win32 `MessageBoxW` (`MB_DEFBUTTON2`) Confirm Gate |
| `src/hyperdive/input_os.py` | Virtual-desktop `SendInput` mouse/Unicode keyboard/hotkey driver + `clipboard_set`, `clipboard_set_image_dib`, & UWP/URL-aware `open_app` |
| `src/hyperdive/executor.py` | Speculative verified micro-batch executor with `<1 ms` precondition/hash/epoch checks |
| `src/hyperdive/memory.py` | Local SQLite **Procedural Skill & App-Landmark Memory** + optional [`gorus`](https://github.com/chadixearth/gorus) semantic bridge |
| `src/hyperdive/brain.py` | Streaming OpenAI-compatible (incl. Cerebras/Groq) & Anthropic SSE router, TLS prewarm, multipart vision, incremental mid-stream action extraction, and epoch cancellation |
| `src/hyperdive/agent.py` | End-to-end `AgentLoop` with zero-LLM procedural replay fast-path, streaming action execution, auto-vision grid grounding, and auto-learning |
| `src/hyperdive/voice.py` | Zero-dependency Windows `winmm.dll` 16 kHz mic streamer (`WinMmMicRecorder`), `VoiceMicGate` (adaptive `LocalVad` + 240 ms pre-roll + Win32 Push-to-Talk), 24 kHz `WinMmPcmPlayer`, pluggable ASR, and `<15 ms` barge-in |
| `src/hyperdive/live_omni.py` | Gemini 4 Live (`v1beta`, `thinkingLevel=MINIMAL`, `languageCode=en-US`, `START_SENSITIVITY_LOW`, `proactive_video=False`, client-owned `epoch`, `NON_BLOCKING` + `SILENT`/`INTERRUPT`, pre-tool audio flush), Qwen3.5-Omni adapters, and `PersistentLiveSession` |
| `src/hyperdive/fast_intent.py` | Sub-20 ms local deterministic intent fast-path (0 LLM calls for window/tab switching, `close_tabs`, known apps, scroll, media/browser hotkeys, ad skip, saved macros) with strict multi-step escalation |
| `src/hyperdive/browser_cdp.py` | Zero-dependency Chrome/Edge DevTools Protocol (CDP) client (`list_tabs`, `switch_tab`, `close_tabs`, `navigate`, `read_page`, `click`, `fill`) guarded by `SafetyPolicy` + Confirm Gate |
| `src/hyperdive/canvas_draw.py` | Safe declarative Pillow vector canvas renderer + Win32 `CF_DIB` clipboard paste for precision drawings in Paint/Figma/Word |
| `src/hyperdive/recorder.py` | Show-Me-Once low-level Win32 `MacroRecorder` coalescing clicks, double-clicks, typing, and hotkeys into `ProceduralMemory` with privacy scrubbing |
| `src/hyperdive/reflex.py` | Sub-5ms local `ReflexEngine` & `ReflexGuard` for auto-skipping video ads and dismissing benign modals with top-chrome & `SafetyPolicy` guards |
| `src/hyperdive/spotlight.py` | Native Win32 `<5 ms` floating Spotlight bar (`Ctrl+Shift+Space`, `WDA_EXCLUDEFROMCAPTURE`) with live memory replay hints |
| `src/hyperdive/mcp_server.py` | ToS-clean JSON-RPC 2.0 MCP stdio server (`15` tools incl. `focus_window`, zero-fail CDP+UIA `browser_action` w/ `close_tabs`, self-healing `click(label)`, session working memory, anti-duplicate `open_app`, `inspect_screen`, `draw_on_canvas`, `smart_plan`, `watch_reflex`, memory tools) |
| `src/hyperdive/ui_server.py` | Hardened `127.0.0.1` Companion UI dock (`460×440`, strict CSP, Host check, CSRF token, `<5 ms` SSE push, unified Chat+Voice WebSocket continuity, zero `.innerHTML`, masked `.env` editor) |
| `src/hyperdive/pip_desktop.py` | UFO2-style isolated Win32 secondary desktop (`CreateDesktopW` + `PrintWindow` preview) |

## 3. Two-Tier Memory Design

1. **Hot Replay Path (`ProceduralMemory`, SQLite `.hyperdive/memory.db`, `<1 ms`):**
   - Stores verified `RecordedStep` sequences anchored by UIA `stable_key`, `(role, name)`, and window-relative `[0.0..1.0]` geometry (resilient to window movement and changing numeric UIA IDs).
   - Never caches sensitive controls, password managers, banking pages, or secret patterns (`sk-`, `gho_`, `AIza`, card numbers).
   - Every replayed batch executes through `SpeculativeExecutor`, so `SafetyPolicy`, native `ConfirmGate`, Tutor Mode, and hardware kill-switches remain unbypassable.
   - Automatically decays failing/drifted skills (`success_rate < 0.6`) and falls back seamlessly to the LLM.
2. **Semantic Knowledge Layer (`GorusBridge`, optional):**
   - When [`gorus`](https://github.com/chadixearth/gorus) is installed on `PATH`, newly learned non-sensitive workflow summaries are mirrored asynchronously to the `hyperdive` namespace, and `gorus search` enriches LLM fallback turns with cross-project notes and entity-graph links without adding latency to the hot replay path.

## 4. Non-Negotiable Safety Invariants

- **Safe Default = Tutor Mode (Read-Only):** Highlights targets without sending mouse or keyboard input until explicitly switched to Control Mode (physical `Ctrl+Shift+A`, UI toggle, or `--control`).
- **Physical-Only Hotkey Toggle:** `WH_KEYBOARD_LL` drops `LLKHF_INJECTED` mode toggles so an LLM cannot grant itself Control Mode.
- **Hardcoded Confirm Gate:** Irreversible keywords (`pay`, `checkout`, `delete`, `send`, `publish`, `uninstall`, etc.), sensitive nodes/windows, elevated apps, and destructive terminal commands always trigger a native Win32 confirmation dialog defaulting to **No**.
- **Zero Credential Scraping:** Subscription harnesses connect strictly over local MCP stdio (`hyperdive mcp`). API keys live only in git-ignored `.env` files.
