# HyperDive Phase 1 Design Specification
**Date:** 2026-12-22  
**Workspace:** `c:\Users\richa\OneDrive\Desktop\DeepDive`  
**Target:** Native-Win32-backed Python 3.12 (`uv`) Phase 1 Local Perception, HUD Overlay & Hardware Kill-Switch Engine

---

## 1. Environment & Stack Rationale

Local probe on this Windows workstation established:
- **Installed:** Python 3.12.7, `uv 0.11.19`, `git 2.54`, Node 24.
- **Not installed:** `rustc`, `cargo`, MSVC `cl.exe` / Visual Studio Build Tools.
- **Display / GPU:** Hybrid laptop — **AMD Radeon(TM) Graphics** driving `1920x1080 @ 144Hz` at **125% DPI scaling** (logical `1536x864`), plus **NVIDIA GeForce RTX 2050** dGPU.

To deliver a real, live-benchmarked Phase 1 immediately without requiring a multi-gigabyte MSVC/Rustup setup, Phase 1 builds on **Python 3.12 + `uv`** while calling Windows' native low-latency subsystems directly:
- **DPI Bootstrap:** `SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)` at startup so capture, UIA, OCR, and overlay share 1:1 physical pixel coordinates (`1920x1080`).
- **Tier 1 Capture + Dirty-Rect Diff + Privacy Mask:** `dxcam` (DXGI Desktop Duplication with hybrid-GPU active-output probing + Win32 GDI/DIBSection fallback on access loss) + vectorized NumPy 64×64 tile diffing (`< 2 ms`) + window-denylist redaction.
- **Tier 0 UIA Tree Delta:** Direct `comtypes` COM wrapper over `UIAutomationCore.dll` using `IUIAutomation::CreateCacheRequest` + `FindAllBuildCache` (single cross-process COM call per snapshot) + diff engine outputting the exact `ScreenDelta` JSON schema from `OPEN_SKYDIVE_BLUEPRINT.md`.
- **On-Demand WinRT OCR:** Built-in `Windows.Media.Ocr` (`winrt-Windows.Media.Ocr` + `winrt-Windows.Graphics.Imaging`) fed directly from in-memory BGRA dirty-rect `SoftwareBitmap` buffers (zero disk I/O), triggered only when UIA yields `< 3` interactive nodes or explicitly requested.
- **60fps Click-Through HUD (`WDA_EXCLUDEFROMCAPTURE`):** Pure Win32 layered window (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`) with `SetLayeredWindowAttributes(LWA_COLORKEY)` + `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)` + GDI+ double-buffered rendering (avoids `UpdateLayeredWindow` / Qt translucency affinity failures).
- **Hardware Kill-Switch & Atomic Epoch Controller:** Dedicated Win32 `GetMessageW` thread installing `WH_MOUSE_LL` + `WH_KEYBOARD_LL`; filters `LLMHF_INJECTED` (`0x01`) / `LLKHF_INJECTED` (`0x10`); detects double-`Esc` (`<= 500 ms`) or physical pointer travel `> 35 px` while armed; atomically increments `state_epoch`, signals cancellation in `<= 10 ms`, and dispatches `SendInput` `KEYEVENTF_KEYUP` for held modifiers on a non-hook helper thread.

---

## 2. Architecture & Module Boundaries

```text
DeepDive/
├── OPEN_SKYDIVE_BLUEPRINT.md
├── pyproject.toml
├── src/hyperdive/
│   ├── __init__.py          # Package metadata & DPI bootstrap helper
│   ├── dpi.py               # Per-Monitor DPI v2 + active window metadata (title, exe, rect, HWND)
│   ├── protocol.py          # ScreenDelta, UiNode, Rect, ActiveWindow, OverlayBox, AbortEvent, EpochClock
│   ├── capture.py           # DXGI capture (dxcam + GDI fallback), 64x64 tile diff, PrivacyMask
│   ├── uia.py               # Single-call IUIAutomation FindAllBuildCache snapshot + delta differ
│   ├── ocr.py               # In-memory WinRT Windows.Media.Ocr over cropped dirty rects
│   ├── hud.py               # Click-through Win32/GDI+ overlay + WDA_EXCLUDEFROMCAPTURE
│   ├── safety.py            # WH_MOUSE_LL/WH_KEYBOARD_LL kill-switch state machine + modifier release
│   ├── engine.py            # Tier 0 -> Tier 1 cascade coordinator combining epoch, UIA, capture, OCR, HUD
│   ├── bench.py             # Live latency benchmark + verify-hud + verify-killswitch runners
│   └── cli.py               # CLI entry point (`hyperdive bench|verify-hud|verify-killswitch|watch`)
└── tests/
    ├── test_protocol.py     # ScreenDelta schema, EpochClock monotonicity & abort tagging
    ├── test_capture.py      # 64x64 dirty-rect diff accuracy/merging & PrivacyMask pixel redaction
    ├── test_uia_diff.py     # UIA delta diffing (added/removed/unchanged, sensitive password tagging)
    └── test_safety.py       # Kill-switch state machine (double-Esc, >35px physical move, injected filter)
```

---

## 3. Core Data Contracts & Invariants

1. **`ScreenDelta` JSON schema** matches Section 7A of `OPEN_SKYDIVE_BLUEPRINT.md`:
   `epoch`, `ts_ms`, `screen`, `active_window` (`title`, `exe`, `rect`), `mode` (`"full" | "diff"`), `added`, `removed`, `focused_id`, `visual_patch_attached`.
2. **Read-only Tutor Default:** Phase 1 never clicks or types into target apps. The only `SendInput` call permitted is `KEYEVENTF_KEYUP` for held modifier keys (`VK_CONTROL`, `VK_SHIFT`, `VK_MENU`, `VK_LWIN`, `VK_RWIN`) on kill-switch abort.
3. **Zero HUD Self-Capture Leakage (`0%`):** Proven by a two-phase live check (`verify-hud`):
   - Phase A (`WDA_NONE`): draw bright sentinel rectangle (`#FF00FF`) -> capture via DXGI -> confirm sentinel pixels ARE detected (proving the overlay actually rendered on screen).
   - Phase B (`WDA_EXCLUDEFROMCAPTURE`): apply `SetWindowDisplayAffinity(hwnd, 0x11)` -> capture via DXGI -> assert **0 sentinel pixels** appear in the captured buffer.
4. **Privacy Masking:** Before pixels leave `capture.py` (or enter OCR), visible top-level windows whose process name or title matches the sensitive denylist (`1password`, `bitwarden`, `keepass`, `lastpass`, `credential`, `vault`, `sign in`, `bank`, etc.) have their bounding rectangles zeroed in-place.
5. **Kill-Switch Determinism:** Hook callbacks never block on I/O, locks held by slow threads, or `SendInput`; modifier release runs asynchronously on a dedicated worker notified via `threading.Event`.

---

## 4. Acceptance Criteria & Proof Commands

| Check | Command | Pass Condition |
|---|---|---|
| Unit tests | `uv run pytest -v` | All protocol, tile-diff, privacy mask, UIA diff, and kill-switch tests pass |
| HUD capture exclusion | `uv run hyperdive verify-hud` | `WDA_NONE` detects sentinel > 0 px; `WDA_EXCLUDEFROMCAPTURE` captures exactly `0` sentinel px (`0%` leakage) |
| Kill-switch live test | `uv run hyperdive verify-killswitch --self-test` | Real `WH_MOUSE_LL` + `WH_KEYBOARD_LL` hooks installed; synthetic events ignored; abort latency `<= 10 ms` |
| Live latency benchmark | `uv run hyperdive bench --iterations 40` | Prints `p50`/`p95`/`p99` for DXGI capture (`<= 6 ms` target), tile diff, UIA delta (`<= 20 ms` target), dirty-rect WinRT OCR (`<= 35 ms` target), and combined perception loop |
