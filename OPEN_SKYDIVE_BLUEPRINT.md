# Project Blueprint: Open-Skydive ("HyperDive")
## A Sub-Second, Model-Agnostic, Full-Duplex Desktop Computer-Use Agent for Windows

> **Purpose:** Self-contained late-2026 research synthesis, architectural specification, and phased build plan designed to be dropped into a fresh repository as the primary context file for implementation (Antigravity, OpenCode/DeepSeek, Claude Code, or Codex).

---

## 1. Executive Goal & North-Star Metrics

Build a **native Windows-first, open-source alternative to OpenAI Skydive** that works with **any LLM** (DeepSeek, Gemini, Claude, OpenRouter, Groq/Cerebras, local Ollama/vLLM, and native Live Omni models) while matching or beating Skydive's near-realtime responsiveness, live on-screen annotations, and safety—at a fraction of the API cost.

| Metric | Target | Why It Matters |
|---|---|---|
| Local 1080p DXGI screen capture | `<= 6 ms` | Zero perceived capture overhead |
| Local UIA tree / dirty-rect diff | `<= 20 ms` | Eliminates slow full-image upload on 80%+ of steps |
| Fast-brain turn (text-delta mode) | `250 – 550 ms` | Near-realtime feel with DeepSeek Flash / Gemini Flash / Groq |
| Live-omni mode (voice + video stream) | `350 – 550 ms` | Matches Skydive (`~390ms` Gemini 4 Live / `~507ms` Qwen-Omni) |
| Speculative micro-action step | `<= 25 ms` | Fires predictable multi-step UI sequences without extra LLM round trips |
| Physical mouse / double-`Esc` kill-switch | `<= 10 ms` | Hard OS-level abort, guaranteed key-release, unbypassable by LLM |
| HUD self-capture leakage | `0%` | Windows `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` |

---

## 2. Prior Art: Existing Open-Source "Skydive Clones" (Dec 2026)

Learn directly from the real open-source projects launched around OpenAI Skydive:

| Project | Stack | What It Nails | Key Limitations We Can Beat |
|---|---|---|---|
| **DeskDive** (`lymvista/DeskDive`) | Single native **Rust** binary (~16 MB) | Blazing capture (~5–6ms), ~10–15ms OS actions, Fast/Slow Brain router, physical mouse takeover + double-`Esc` kill-switch, hardcoded client-side Confirm Gate, HUD capture exclusion, built-in **MCP stdio server**. | Still leans heavily on pixel loops outside MCP; lacks UIA event-diff streaming, verified speculative micro-batches, and optional PiP background desktop. |
| **Freefall** (`walidboulanouar/freefall`) | Python + Swift (macOS-first; Win/Linux preview) | Clean BYO-key decoupling (Anthropic, Gemini, OpenRouter, Ollama); simple UX. | macOS-first ergonomics; turn-based screenshot lag; limited speculative batching. |
| **MiniSkydive** (Nanjing Univ. MIG, Apache-2.0) | Python + local **SenseVoice-Small** ASR | ~320ms voice-to-action baseline; full-duplex local ASR; works with any OpenAI-compatible VLM (incl. DeepSeek/local). | Python overhead; screenshot-centric grounding struggles on dense pro Windows apps (*ScreenSpot-Pro*). |
| **Spacedive** (`abuzar0013/spacedive`) | Native Swift (macOS) | True Skydive feel via **Gemini 4 Live** WebSocket (`gemini-4-live`) with live voice + screen function calling. | macOS-only and locked strictly to Gemini Live API. |
| **Dive Makeup** (`web-casa`) | Pure Go (~30 MB, Win/Mac) | Safe **read-only visual tutor by default** (highlights UI without moving mouse until user opts in). | Primarily visual guidance; lighter autonomous multi-step execution. |
| **OpenClicky** (`prasanthsasikumar/openclicky`) | TypeScript + Electron | Cross-platform UI + local Whisper dictation. | Electron RAM/latency overhead; slower step loop. |

---

## 3. Landmark Research Papers to Incorporate (2025–2026)

1. **Microsoft `UFO2: The Desktop AgentOS`** (`arXiv:2504.14603`, Apr 2025)
   - **Unified GUI–API Action Layer:** Fuse Windows UI Automation (UIA), Win32/COM, CLI, and MCP APIs with vision parsing. Use deterministic APIs/UIA first; fall back to vision only when necessary.
   - **Speculative Multi-Action Planning:** Batch predictable consecutive UI actions into one LLM turn instead of pausing for a screenshot after every click.
   - **Picture-in-Picture (PiP) Virtual Desktop:** Run background automation inside an isolated Windows desktop/loopback session so the agent never hijacks your real cursor.
2. **Simular `Agent S2` (`arXiv:2504.00906`) & `Agent S3`** (2025–2026)
   - **Mixture-of-Grounding:** Decouple high-level reasoning from specialized pixel/element grounders so *any* strong reasoning LLM gets high precision on dense UIs.
   - **Proactive Hierarchical Planning:** Continuously re-evaluate sub-goals rather than rigidly replaying stale plans.
3. **ByteDance `UI-TARS-2`** (`arXiv:2509.02544`, Sep 2025)
   - **Hybrid GUI + Terminal + Filesystem:** Drop into shell/file operations whenever clicking through GUI menus is slower or error-prone.
4. **`Speculative Actions`** (`arXiv:2510.04371`, Ye et al., Oct 2025) & **`Speculative Interaction Agents`** (May 2026)
   - Decouple I/O from reasoning; predict likely next steps with a fast model and commit only when screen pre-conditions verify (~20% to `2.2x` latency reduction, lossless correctness).
5. **`DuplexGUI: Benchmarking Full-Duplex Interaction for GUI Agents`** (Dec 2026)
   - **Critical Finding:** Live GUI agents frequently *understand* mid-task user voice interruptions yet fail to cleanly cancel/re-ground in-flight GUI executions. Requires an explicit **epoch-based full-duplex transaction state machine**.
6. **`BlinkAgent`** (Dec 2026) & **`GUI-PRISM`** (Nov 2026)
   - **UI-Aware Token Reduction:** Group visual regions via accessibility trees and compress history into compact delta tokens instead of re-sending raw frames (`2.2x–3.9x` speedup).
7. **Microsoft `OmniParser v2`** & **`ScreenSpot-Pro`** (2025)
   - Raw MLLMs collapse on high-res professional desktop UIs (`<5%` without parsing). Stamping numbered IDs (`[1]`, `[2]`, ...) via fast local YOLO + OCR enables *any* LLM to click tiny icons accurately (~60% lower latency than v1).
8. **Native Live Omni Models (2026):**
   - **Gemini 4 Live (`gemini-4-live`)**: ~`390ms` TTFA, native **Proactive Video** (speaks/reacts unprompted to visual changes), configurable `thinking_level=MINIMAL`, async function calling.
   - **Qwen3 / Qwen3.5-Omni** (open weights): ~`234ms` audio / ~`507ms` audio-video first-packet latency.
   - **MiniCPM-o 4.5** (open weights via `vllm-omni`): Native full-duplex barge-in for local/self-hosted GPUs.

---

## 4. The 6 Unfair Advantages: How Our Version Beats Existing Clones

No existing open-source Skydive alternative combines all six in one Windows-first engine:

1. **3-Tier Cascade Perception (No Blind Screenshot Spam):**
   - **Tier 0 (`2–5 ms`, `0` image tokens):** Native Windows `IUIAutomation` event hooks + compact focused-window accessibility delta (`~150–400` text tokens). Lets **DeepSeek Flash**, **Groq**, **Claude**, or **Ollama** react in `<500ms` for pennies.
   - **Tier 1 (`15–35 ms`):** **DXGI Desktop Duplication** (`IDXGIOutputDuplication`) with **dirty-rect pixel diffing** -> runs fast local **WinRT OCR** or **ONNX OmniParser v2** *only* on changed pixel rectangles (handles Electron/Canvas/games where UIA is blind).
   - **Tier 2 (`390–507 ms`):** Optional **Live Omni WebSocket passthrough** (**Gemini 4 Live** / **Qwen3.5-Omni** / **MiniCPM-o 4.5**) for true Skydive continuous video+voice watching.
2. **Epoch-Guarded Full-Duplex Interruption Engine (Solves `DuplexGUI`):**
   - Every user utterance, physical mouse nudge, or unexpected focus change atomically increments `state_epoch`.
   - Any in-flight LLM call or queued click tagged with an older `epoch` is dropped in `<10ms`—zero ghost clicks after you interrupt.
3. **Speculative Verified Micro-Batches (`UFO2` + `Speculative Actions`):**
   - Fast Brain emits short multi-step action bundles with lightweight **local preconditions** (e.g., `assert active_window == "Chrome"`, `assert elem[14].hash == "a9f2"`).
   - Steps execute back-to-back in `15ms` locally with zero LLM wait between clicks; any failed precondition halts cleanly and fetches a fresh delta.
4. **Unified GUI + CLI/MCP Action Layer (`UFO2` + `UI-TARS-2`):**
   - Exposes OS primitives (`click`, `type`, `hotkey`, `scroll`, `highlight_only`) **plus** instant non-GUI tools (`open_app`, `clipboard`, `shell_readonly`, `browser_cdp`, connected **MCP tools**). Also runs as an **MCP stdio server** so OpenCode / Antigravity / Claude Code can drive desktop apps natively.
5. **Dual Mode: Co-Pilot Overlay + Optional PiP Background Desktop:**
   - **Tutor Mode (safe default startup, like Dive Makeup):** Draws crisp 60fps click-through glowing boxes, arrows, and step hints over your screen *without* moving your mouse.
   - **Co-Pilot Control Mode:** Active mouse/keyboard control with instant physical-mouse takeover.
   - **Background PiP Mode (Phase 4, like UFO2):** Runs autonomous jobs inside an isolated secondary Windows desktop/sandbox window while you keep using your primary cursor.
6. **Hardcoded Client-Side Safety Policy (Zero Trust in LLM Self-Policing):**
   - Local deterministic policy interceptor inspects every target UIA node/OCR label + process name **outside** the LLM before calling `SendInput`.
   - Irreversible/sensitive targets (`Pay`, `Checkout`, `Purchase`, `Delete`, `Remove`, `Send`, `Publish`, password inputs, UAC prompts, banking domains) always trigger a **native OS Confirm Gate** unbypassable by prompt injection.
   - Privacy mask automatically redacts sensitive windows (password managers, credential editors, banking tabs) from capture frames.

---

## 5. System Architecture

```mermaid
flowchart TB
    subgraph Client["Native Windows Core (Rust Recommended — or Python Prototype)"]
        CAP["DXGI Screen Capture (<=6ms)\n+ Dirty-Rect Diff + Privacy Mask"]
        UIA["Win32 IUIAutomation\nEvent Hooks & Delta Tree (<=5ms)"]
        OCR["On-Demand Local Grounder\nWinRT OCR / ONNX OmniParser v2"]
        MIC["Full-Duplex Voice Pipe\nSilero VAD + SenseVoice-Small / Live PCM"]
        EPOCH["Full-Duplex Epoch Controller\n(Atomic Cancel + State Snapshot)"]
        OVL["60fps Click-Through HUD Overlay\nDirect2D / Win32 (WDA_EXCLUDEFROMCAPTURE)"]
        SAFE["Hardcoded Local Safety Gate\nConfirm Dialog + Mouse/Esc Kill-Switch"]
        HANDS["Hybrid Executor\nWin32 SendInput + UIA Invoke + CLI/MCP"]
    end

    subgraph Router["Model-Agnostic Brain Router"]
        FAST["Fast Reflex Brain (200-450ms)\nDeepSeek Flash / Gemini Flash / Groq / Ollama"]
        SLOW["Async Deep Planner\nDeepSeek Pro / Claude / Gemini Pro"]
        LIVE["Optional Live Omni Adapter (390-507ms)\nGemini 4 Live / Qwen3.5-Omni / MiniCPM-o"]
    end

    CAP --> OCR
    UIA --> EPOCH
    OCR --> EPOCH
    MIC --> EPOCH
    EPOCH -->|"Tiny Text Delta (~300 tok)\nor Cropped Dirty Region"| FAST
    EPOCH -->|"Complex Multi-Step Goal"| SLOW
    CAP -.->|"1-2 FPS Stream (Live Mode)"| LIVE
    MIC -.->|"PCM Audio Stream (Live Mode)"| LIVE
    FAST -->|"Verified Micro-Batch\n+ Highlight Coords"| SAFE
    SLOW -->|"Sub-Goal Queue"| FAST
    LIVE -->|"Async Tool Calls + Voice"| SAFE
    SAFE -->|"Draw Box/Arrow"| OVL
    SAFE -->|"Approved Actions"| HANDS
    HANDS -->|"State Mutated"| UIA
```

---

## 6. Recommended Tech Stack (Windows-First)

### Option 1 (Recommended Production Stack): **Rust Core + Native Win32/Direct2D HUD**
*Inspired by `DeskDive`'s ~16 MB binary & sub-10ms overhead.*
- **Screen Capture:** `windows-capture` / `scap` (Windows Graphics Capture / DXGI Desktop Duplication, ~3–6ms).
- **UI Tree:** `uiautomation` crate (`windows-rs` COM bindings to `IUIAutomation`) on a dedicated STA thread pushing throttled JSON deltas.
- **Fast Local OCR Fallback:** Built-in Windows `Windows.Media.Ocr` (WinRT OCR via `windows-rs`, zero external model download, ~15–25ms on dirty rects) + optional ONNX Runtime (`ort`) sidecar for OmniParser v2 icons.
- **Click-Through Overlay:** Native Win32 layered transparent window (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE`) + `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)` rendered via **Direct2D** or **Tauri v2**.
- **OS Input & Kill-Switch:** `windows-rs` `SendInput` + low-level hooks (`WH_MOUSE_LL`, `WH_KEYBOARD_LL`) so physical mouse motion (`>35px` human velocity) or double-`Esc` aborts in `<5ms` and sends `KEYEVENTF_KEYUP` for all held modifiers.
- **Full-Duplex Voice:** `cpal` mic capture + `silero-vad` (ONNX) + `SenseVoice-Small` / `sherpa-onnx` streaming ASR (or stream PCM directly to **Gemini 4 Live** WebSocket).
- **LLM Router:** `reqwest` + `tokio-tungstenite` supporting OpenAI-compatible streaming (**DeepSeek**, **OpenRouter**, **Groq**, **Cerebras**, **Ollama**, **vLLM**), **Claude**, **Gemini 4 Live**, and **Qwen-Omni / MiniCPM-o**.
- **MCP Server:** Built-in stdio JSON-RPC MCP server (`hyperdive mcp`) exposing `get_screen_delta`, `highlight`, `act_batch`, `wait_for_change`.

### Option 2 (Fastest 48-Hour Benchmark Prototype): **Python Core (`dxcam` + `uiautomation` + `PyQt6`)**
- Ideal for proving millisecond latency on your actual Windows machine on day 1 before porting the hot path to Rust.
- Packages: `dxcam`, `comtypes`/`uiautomation`, `winsdk` (WinRT OCR), `PyQt6` (click-through overlay + `SetWindowDisplayAffinity`), `pynput`/`ctypes` `SendInput`, `httpx`, `websockets`, `google-genai`.

---

## 7. Core Protocol Schemas (Keep Every Brain Swappable)

### A. Compact Screen Delta (~150–400 text tokens vs. ~2,000 image tokens)
```json
{
  "epoch": 42,
  "ts_ms": 1797950123456,
  "screen": [1920, 1080],
  "active_window": { "title": "Settings — Chrome", "exe": "chrome.exe", "rect": [0, 0, 1920, 1040] },
  "mode": "diff",
  "added": [
    { "id": 14, "role": "Button", "name": "Save changes", "rect": [1410, 880, 132, 38], "src": "uia" },
    { "id": 15, "role": "Edit", "name": "API Key", "rect": [420, 310, 560, 36], "sensitive": true, "src": "uia" }
  ],
  "removed": [9, 10],
  "focused_id": 15,
  "visual_patch_attached": false
}
```
*Rule:* Attach a cropped dirty-rect JPEG (`visual_patch_attached: true`) only when UIA returns `<3` interactive elements (canvas/games/Blender/Roblox Studio) or the model explicitly calls `inspect_region(rect)`.

### B. Speculative Verified Action Batch
```json
{
  "epoch": 42,
  "mode": "act",
  "speech": "Opening settings and saving.",
  "preconditions": { "exe": "chrome.exe", "require_ids": [14] },
  "actions": [
    { "op": "highlight", "id": 14, "label": "Save", "ms": 180 },
    { "op": "click", "id": 14, "button": "left" },
    { "op": "wait_ui_change", "timeout_ms": 600 }
  ]
}
```
*Rule:* Re-check `current_epoch == 42` and element bounding box/hash in `<3ms` before every step; abort immediately on drift, speech, or mouse movement.

### C. Hardcoded Client-Side Safety Rules (Outside the LLM)
1. **Default Startup = Tutor / Highlight Only:** Never moves mouse/keyboard until user toggles **Control Mode** (`Ctrl+Shift+A` or UI pill).
2. **Confirm Gate Triggers:** Mandatory native OS confirmation dialog for irreversible keywords (`pay`, `buy`, `checkout`, `place order`, `delete`, `permanently`, `transfer`, `send`, `publish`, `uninstall`, `format`, `run as administrator`), UAC/elevated shells, and password fields.
3. **Hardware Kill-Switch:** Physical mouse movement `>35px` or double-`Esc` within `500ms` immediately cancels LLM requests, stops execution, and releases all virtual modifier keys.

---

## 8. Phased Build Roadmap

- **Phase 1 — Sub-20ms Local Eyes + 60fps Overlay + Kill-Switch:** DXGI capture + dirty-rect diff + Windows UIA delta tree + WinRT OCR fallback + `WDA_EXCLUDEFROMCAPTURE` click-through overlay + double-`Esc`/mouse kill-switch. *(Proof benchmark: `<25ms` local loop across Chrome, VS Code, Explorer, and a Canvas app.)*
- **Phase 2 — Multi-LLM Router + Speculative Micro-Batch Executor:** Unified streaming `BrainProvider` (DeepSeek Flash/Pro, OpenRouter, Groq, Ollama, Claude) + verified micro-batches + hardcoded Confirm Gate + Tutor/Control toggle. *(Proof benchmark: `<500ms` TTFA on text-delta tasks.)*
- **Phase 3 — Full-Duplex Voice + Live Omni Adapter:** Silero VAD + `SenseVoice-Small` / `sherpa-onnx` local ASR + `DuplexGUI`-grade epoch cancellation + **Gemini 4 Live** (`proactive_video=true`, `thinking_level=MINIMAL`) and **Qwen3.5-Omni** WebSocket adapters. *(Proof benchmark: `<15ms` mid-click voice abort with zero ghost clicks.)*
- **Phase 4 — MCP Server + Background PiP Desktop:** Stdio MCP server (`hyperdive mcp`) + optional UFO2-style Windows PiP virtual desktop so long tasks never hijack your mouse.

---

## 9. Starter Prompt for Your Fresh Project Folder

Paste this file as `OPEN_SKYDIVE_BLUEPRINT.md` inside a new folder and start your fresh session with:

> Read `OPEN_SKYDIVE_BLUEPRINT.md` completely. Let's build **Phase 1** first on Windows. Recommend whether we should build Phase 1 directly in **Rust** (single fast binary like DeskDive) or prototype Phase 1 in **Python (`dxcam` + `uiautomation` + `PyQt6`)** first to benchmark latency on my machine, then scaffold the Phase 1 workspace with a live millisecond latency benchmark script and verify `WDA_EXCLUDEFROMCAPTURE` + double-`Esc` kill-switch.
