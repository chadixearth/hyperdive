# HyperDive (Open-Skydive) — Phase 1

Windows-first, sub-20ms local perception, capture-excluded click-through HUD, and OS-level hardware kill-switch core for **Open-Skydive ("HyperDive")** (see [OPEN_SKYDIVE_BLUEPRINT.md](./OPEN_SKYDIVE_BLUEPRINT.md)).

## What Phase 1 Delivers

- **Per-Monitor DPI v2 Bootstrap (`src/hyperdive/dpi.py`)**: Aligns GPU capture, UI Automation, WinRT OCR, and HUD overlay coordinates 1:1 in physical pixels (even under 125%/150% display scaling).
- **Tier 1 GPU Capture + 64×64 Dirty-Rect Diff + Privacy Mask (`src/hyperdive/capture.py`)**: Cascades `DXGI Desktop Duplication` -> `WinRT Windows Graphics Capture (WGC)` -> `GDI` using a threaded 120fps ring buffer, vectorized `uint64` tile diffing, and automatic pixel redaction over password managers / credential / banking windows.
- **Tier 0 Event-Driven Windows UIA Delta (`src/hyperdive/uia.py`)**: `SetWinEventHook` (`EVENT_SYSTEM_FOREGROUND`, `EVENT_OBJECT_CREATE..VALUECHANGE`) invalidation + cached `IUIAutomation::FindAllBuildCache` emitting compact blueprint-schema `ScreenDelta` JSON with automatic sensitive-field detection.
- **On-Demand In-Memory WinRT OCR (`src/hyperdive/ocr.py`)**: Built-in `Windows.Media.Ocr` running directly on cropped BGRA dirty rects via `SoftwareBitmap` (zero disk I/O), triggered automatically when UIA yields `< 3` interactive controls (Canvas/games/Electron).
- **60fps Click-Through HUD (`src/hyperdive/hud.py`)**: Pure Win32 layered colorkey overlay (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`) protected by `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`.
- **Hardware Kill-Switch & Atomic Epoch Controller (`src/hyperdive/safety.py`, `src/hyperdive/protocol.py`)**: Dedicated `WH_MOUSE_LL` + `WH_KEYBOARD_LL` hook thread filtering `LLMHF_INJECTED`/`LLKHF_INJECTED`, detecting physical double-`Esc` (`<= 500 ms`) or physical mouse takeover (`> 35 px`), atomically bumping `EpochClock`, and releasing held modifier keys asynchronously via `SendInput`.

## Quick Start (Windows PowerShell)

```powershell
# 1. Sync environment (Python 3.12 + uv)
uv sync --python 3.12 --extra dev

# 2. Run unit & live Windows integration tests
uv run pytest -v

# 3. Run full Phase 1 verification (HUD 0% leakage + Kill-Switch + Latency Benchmark)
uv run hyperdive verify-all --iterations 40

# 4. Optional interactive checks on your desktop:
uv run hyperdive verify-hud                         # Two-phase WDA_NONE -> WDA_EXCLUDEFROMCAPTURE pixel proof
uv run hyperdive verify-killswitch --interactive    # Test physical double-Esc or >35px mouse abort live
uv run hyperdive watch --duration 15                # Live read-only Tutor HUD (double-tap Esc to exit)
```
