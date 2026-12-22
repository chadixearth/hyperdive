# HyperDive Phase 1 Implementation Plan

> **For agentic workers:** Follow bite-sized TDD steps. Check off each step as verified with exact output.

**Goal:** Build and live-verify Phase 1 of HyperDive on Windows 11 (Python 3.12 + `uv`): sub-6ms DXGI capture + dirty-rect diff + privacy mask, single-call cached UIA delta tree, in-memory WinRT OCR fallback, `WDA_EXCLUDEFROMCAPTURE` click-through HUD, and `<= 10 ms` physical double-`Esc`/mouse kill-switch.

**Architecture:** Clean single Python package `src/hyperdive/` backed directly by Windows native APIs (`dxcam` DXGI, `comtypes` `IUIAutomation::FindAllBuildCache`, `winrt` `Windows.Media.Ocr`, `ctypes` Win32/GDI+ HUD, `ctypes` `WH_MOUSE_LL`/`WH_KEYBOARD_LL` hooks), communicating through frozen `ScreenDelta` / `EpochClock` protocol types.

**Tech Stack:** Python 3.12, `uv`, `dxcam`, `numpy`, `comtypes`, `winrt-Windows.Media.Ocr`, `winrt-Windows.Graphics.Imaging`, `winrt-Windows.Storage.Streams`, `winrt-Windows.Security.Cryptography`, `pytest`.

## Global Constraints
- Target OS: Windows 10 (2004+) / Windows 11 x86_64; Per-Monitor DPI v2 enabled at startup.
- Default mode is strictly read-only Tutor/Highlight (zero synthetic clicks/typing; only modifier `KEYEVENTF_KEYUP` on kill-switch abort).
- `ScreenDelta` JSON matches `OPEN_SKYDIVE_BLUEPRINT.md` Section 7A verbatim.
- `WDA_EXCLUDEFROMCAPTURE` must be proven with a two-stage sentinel test (`WDA_NONE` > 0 px, `WDA_EXCLUDEFROMCAPTURE` == 0 px).
- No blocking I/O or slow locks inside `WH_MOUSE_LL` / `WH_KEYBOARD_LL` callbacks.

---

### Task 1: Workspace Scaffold & Dependencies
- Create `.gitignore`, `pyproject.toml`, initialize git repo, run `uv sync` with Python 3.12.
- Verify `dxcam`, `numpy`, `comtypes`, `winrt.windows.media.ocr`, and `pytest` import cleanly inside `uv run python`.

### Task 2: Protocol, DPI Bootstrap & Epoch Clock (`dpi.py`, `protocol.py`)
- Write unit tests in `tests/test_protocol.py` for `Rect`, `UiNode`, `ScreenDelta` JSON serialization, and `EpochClock` atomic bump + abort tracking.
- Implement `dpi.py` (Per-Monitor DPI v2, `GetForegroundWindow` metadata: title, exe basename, physical rect, visible top-level window enumeration) and `protocol.py`.
- Run `uv run pytest tests/test_protocol.py -v`.

### Task 3: DXGI Capture, 64×64 Dirty-Rect Diff & Privacy Mask (`capture.py`)
- Write unit tests in `tests/test_capture.py` verifying 64×64 tile diffing (unchanged frame -> `[]`, changed patch -> tight merged bounding rect, sub-5ms speed on 1080p buffers) and `PrivacyMask` zeroing sensitive window rects with boundary clipping.
- Implement `capture.py` with hybrid-GPU `dxcam` output auto-detection, Win32 GDI/DIBSection fallback on DXGI loss, fast tile-diffing, and window privacy masking.
- Run `uv run pytest tests/test_capture.py -v`.

### Task 4: Cached UIA Tree & Delta Differ (`uia.py`)
- Write unit tests in `tests/test_uia_diff.py` verifying full vs diff `ScreenDelta`, stable ID retention, removed IDs, focused ID tracking, and sensitive password/credential field tagging.
- Implement `uia.py` using `comtypes` + `UIAutomationCore.dll` `CreateCacheRequest` + `FindAllBuildCache` on interactive control types with bounded node cap (`<= 250`) and COM STA lifecycle.
- Run `uv run pytest tests/test_uia_diff.py -v`.

### Task 5: In-Memory WinRT OCR Fallback (`ocr.py`)
- Implement `ocr.py` converting cropped BGRA NumPy dirty rects into in-memory WinRT `SoftwareBitmap` objects (`CryptographicBuffer` + `SoftwareBitmap.create_copy_from_buffer`) and running `OcrEngine.try_create_from_user_profile_languages()` -> `list[UiNode]` mapped to screen coordinates.
- Write and run a synthetic rendered-text OCR test in `tests/test_ocr.py`.

### Task 6: Click-Through Win32/GDI+ HUD with `WDA_EXCLUDEFROMCAPTURE` (`hud.py`)
- Implement `hud.py` on a dedicated Win32 message-pump thread: `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`, `SetLayeredWindowAttributes(LWA_COLORKEY)`, `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)`, double-buffered GDI+ rendering (boxes, ID badges, labels, sentinel mode), and clean runtime affinity toggle for two-stage capture verification.

### Task 7: Hardware Kill-Switch (`safety.py`)
- Write unit tests in `tests/test_safety.py` verifying double-`Esc` (`<= 500 ms` vs `> 500 ms`), physical mouse movement (`> 35 px` vs `<= 35 px` when armed vs disarmed), `LLMHF_INJECTED` / `LLKHF_INJECTED` filtering, and epoch bump latency.
- Implement `safety.py` with a dedicated `WH_MOUSE_LL` + `WH_KEYBOARD_LL` pump thread and non-hook modifier `KEYEVENTF_KEYUP` sweep worker.
- Run `uv run pytest tests/test_safety.py -v`.

### Task 8: Coordinator, Live Benchmark & Verification CLI (`engine.py`, `bench.py`, `cli.py`)
- Implement `engine.py` (Tier 0 UIA -> Tier 1 DXGI + dirty-rect WinRT OCR cascade + HUD overlay updates), `bench.py` (`bench`, `verify-hud`, `verify-killswitch`, `watch`), and `cli.py`.
- Run full unit test suite (`uv run pytest -v`) plus live `verify-hud`, `verify-killswitch --self-test`, and `bench --iterations 40` on this Windows 11 laptop and record verbatim results.
