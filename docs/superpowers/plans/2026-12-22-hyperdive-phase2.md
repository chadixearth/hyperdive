# HyperDive Phase 2 Implementation Plan

**Goal:** Deliver Multi-LLM streaming routing, speculative verified micro-batch execution, hardcoded client-side Confirm Gate, and physical-only `Ctrl+Shift+A` Tutor/Control mode toggle on top of Phase 1.

**Tech Stack:** Python 3.12, `uv`, `httpx` (streaming SSE + `MockTransport` testing), Win32 `SendInput` + `MessageBoxW`, `pytest`.

## Global Constraints
- Default startup mode is always `ControlMode.TUTOR` (read-only highlight unless human enables Control Mode).
- Never print, log, or commit any API key value; `.env.example` contains variable names only.
- Every synthetic `SendInput` call runs outside hooks and releases modifiers inside `try/finally`.
- Every speculative step re-checks `EpochClock` and foreground window before execution.

---

### Task 1: Dependencies, Config & Action Protocol
- Add `httpx>=0.28.0` to `pyproject.toml`, create values-free `.env.example`, run `uv sync --python 3.12 --extra dev`.
- Extend `src/hyperdive/protocol.py` with `ControlMode`, `ActionOp`, `ActionStep`, `BatchPreconditions`, `ActionBatch`, `UiNode.signature()`.
- Create `src/hyperdive/config.py` for `.env` loading and provider preset resolution with masked status reporting.
- Test in `tests/test_protocol.py` and `tests/test_config.py`.

### Task 2: Hardcoded Safety Policy & Native Confirm Gate (`policy.py`) + Physical `Ctrl+Shift+A` (`safety.py`)
- Implement `src/hyperdive/policy.py` (`SafetyPolicy`, `PolicyDecision`, `NativeConfirmGate`).
- Extend `src/hyperdive/safety.py` with physical-only `Ctrl+Shift+A` toggle detection (rejects `LLKHF_INJECTED`).
- Test every irreversible keyword, password field, banking/password-manager window, destructive shell command, Tutor-mode conversion, and synthetic `Ctrl+Shift+A` rejection in `tests/test_policy.py` and `tests/test_safety.py`.

### Task 3: Win32 `SendInput` & Non-GUI Hands (`input_os.py`)
- Implement `src/hyperdive/input_os.py` (`InputDriver` protocol, `Win32InputDriver` with absolute virtual-desktop mouse coords, Unicode typing, hotkey press/release in `try/finally`, wheel scroll, Win32 clipboard, safe `open_app`).
- Unit test coordinate normalization, key-code mapping, and hotkey press/release ordering without sending disruptive OS input in `tests/test_input_os.py`.

### Task 4: Model-Agnostic Streaming Brain Router (`brain.py`)
- Implement `src/hyperdive/brain.py` supporting OpenAI-compat SSE (DeepSeek, Gemini, OpenRouter, Groq, OpenAI, Ollama) and Anthropic Messages SSE, Fast/Slow escalation, TTFA timing, and mid-stream `EpochClock` cancellation.
- Test OpenAI SSE, Anthropic SSE, Fast->Slow escalation, and mid-stream epoch abort using `httpx.MockTransport` in `tests/test_brain.py`.

### Task 5: Speculative Micro-Batch Executor & Agent Loop (`executor.py`, `agent.py`, `bench.py`, `cli.py`)
- Implement `src/hyperdive/executor.py` (`SpeculativeExecutor`) and `src/hyperdive/agent.py` (`AgentLoop`).
- Wire `hyperdive run`, `hyperdive providers`, and `hyperdive bench-phase2` in `src/hyperdive/cli.py` and `src/hyperdive/bench.py`.
- Test speculative multi-step execution, precondition drift abort, mid-batch epoch abort (0 ghost clicks), Tutor highlight fallback, and Confirm Gate deny/approve in `tests/test_executor.py`.
- Run full `uv run pytest -v` and `uv run hyperdive bench-phase2` and commit.
