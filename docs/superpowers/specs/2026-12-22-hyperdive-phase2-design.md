# HyperDive Phase 2 Design Specification
**Date:** 2026-12-22  
**Workspace:** `c:\Users\richa\OneDrive\Desktop\DeepDive`  
**Depends On:** Phase 1 (`5047771`) — Perception (`capture.py`, `uia.py`, `ocr.py`), HUD (`hud.py`), Kill-Switch (`safety.py`), Protocol (`protocol.py`)

---

## 1. Goal & Measurable Proofs

Turn Phase 1's sub-10ms local perception/HUD/kill-switch into a **model-agnostic, safe desktop co-pilot** that works with any LLM (**DeepSeek, Gemini, Claude, OpenRouter, Groq, OpenAI, local Ollama/vLLM**):

| Target | Proof Check |
|---|---|
| Speculative micro-action step `<= 25 ms` | `uv run hyperdive bench-phase2` measures per-step precondition + policy + dispatch overhead (`p95 <= 25 ms`) |
| Precondition & epoch check `<= 3 ms` | Unit + benchmark assertions (`p95 <= 3 ms`) |
| Mid-stream / mid-batch epoch abort `<= 10 ms` | Streaming HTTP mock + live `EpochClock` bump cancels in-flight stream and halts queued clicks with `0` ghost actions |
| Zero LLM bypass of Tutor Mode & Confirm Gate | Unit tests prove: Tutor default converts clicks/typing to highlights; irreversible keywords (`pay`, `checkout`, `delete`, `send`, `publish`), sensitive/password fields, UAC/banking windows trigger Confirm Gate; synthetic `LLKHF_INJECTED` `Ctrl+Shift+A` cannot toggle Control Mode |
| Multi-LLM provider streaming | Mocked SSE tests verify OpenAI-compat (DeepSeek/Gemini/OpenRouter/Groq/Ollama) and Anthropic Messages streaming + Fast->Slow escalation + TTFA measurement |

---

## 2. Module Map

- `src/hyperdive/protocol.py` — Extend with `ControlMode`, `ActionOp`, `ActionStep`, `BatchPreconditions`, `ActionBatch` (strict JSON + code-fence parser), and `UiNode.signature()`.
- `src/hyperdive/config.py` — Values-free `.env` loader + masked provider status (`DEEPSEEK_API_KEY`, `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY`, `GROQ_API_KEY`, `OPENAI_API_KEY`, `OLLAMA_BASE_URL`). Never logs or prints secret values.
- `src/hyperdive/policy.py` — Deterministic client-side `SafetyPolicy` + Win32 `MessageBoxW` (`MB_DEFBUTTON2`) `NativeConfirmGate`. Runs strictly outside the LLM.
- `src/hyperdive/input_os.py` — Native Win32 `SendInput` (`click`, `double_click`, `right_click`, `type_text`, `hotkey`, `scroll`), `clipboard_set`, and `open_app` behind a clean `InputDriver` protocol. Tags every synthetic input with `HYPERDIVE_INPUT_TAG` (`LLMHF_INJECTED` / `LLKHF_INJECTED` automatically set by Windows).
- `src/hyperdive/brain.py` — Streaming `BrainRouter` (`httpx`) supporting OpenAI-compatible SSE (DeepSeek, Gemini OpenAI endpoint, OpenRouter, Groq, OpenAI, Ollama/vLLM) + Anthropic Messages SSE, Fast/Slow escalation, TTFA measurement, and per-chunk `EpochClock` cancellation.
- `src/hyperdive/executor.py` — `SpeculativeExecutor` verifying `epoch`, `exe`, `require_ids`, `require_hashes` before batch and every step, enforcing `SafetyPolicy`, arming `HardwareKillSwitch` physical mouse guard during active Control actions, highlighting targets on `HudOverlay`, and executing multi-step bundles with zero LLM wait between clicks.
- `src/hyperdive/safety.py` — Extend `KillSwitchStateMachine` & `HardwareKillSwitch` with physical-only `Ctrl+Shift+A` mode toggle callback (ignores `LLKHF_INJECTED`).
- `src/hyperdive/agent.py` — `AgentLoop` combining `PerceptionEngine`, `BrainRouter`, `SpeculativeExecutor`, `SafetyPolicy`, and `ControlMode` (default `TUTOR`).
- `src/hyperdive/cli.py` & `src/hyperdive/bench.py` — Add `hyperdive run`, `hyperdive providers`, and `hyperdive bench-phase2`.

---

## 3. Safety Invariants

1. **Default startup = `ControlMode.TUTOR`** — highlights targets visually without moving mouse or keyboard until the human explicitly passes `--control` or physically presses `Ctrl+Shift+A`.
2. **LLM cannot self-elevate to Control Mode** — `WH_KEYBOARD_LL` drops `LLKHF_INJECTED` `Ctrl+Shift+A` events.
3. **Hardcoded Confirm Gate** — irreversible keywords, password/sensitive controls, sensitive windows (password managers/banking/UAC), and destructive shell commands always prompt `MessageBoxW` with **No** (`MB_DEFBUTTON2`) as default.
4. **Zero credential leakage** — `.env*` is git-ignored; `providers` command prints masked status (`SET` / `missing`) only.
