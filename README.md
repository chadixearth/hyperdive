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

## Quick Start (Windows PowerShell)

```powershell
# 1. Sync Python 3.12 environment
uv sync --python 3.12 --extra dev

# 2. Run full unit & live Windows integration test suite
uv run pytest -v

# 3. Run Phase 1 & Phase 2 local benchmarks and verifiers
uv run hyperdive verify-all --iterations 40
uv run hyperdive bench-phase2

# 4. Configure any LLM provider (copy .env.example -> .env and set one key, or run Ollama locally)
Copy-Item .env.example .env
uv run hyperdive providers

# 5. Run HyperDive on a desktop task
#    - Safe Tutor Mode by default (highlights only; press physical Ctrl+Shift+A to toggle Control Mode)
#    - Pass --control to start in active Control Mode (double-tap Esc or move mouse >35px to abort)
uv run hyperdive run "Open Notepad and type Hello HyperDive" --provider auto
```
