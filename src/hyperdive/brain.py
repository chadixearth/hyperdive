"""Model-agnostic streaming BrainRouter (DeepSeek, Gemini, Claude, OpenRouter, Groq, OpenAI, Ollama)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import threading
import time
from typing import Any, Callable, Literal, Sequence

import httpx

from hyperdive.config import ResolvedProvider
from hyperdive.protocol import ActionBatch, ActionStep, EpochClock, ScreenDelta

BrainTier = Literal["auto", "fast", "slow"]

SYSTEM_PROMPT = """You are HyperDive, a sub-second Windows desktop agent.
You receive a user goal and a compact ScreenDelta JSON listing visible UI elements with numeric `id`s and `[x, y, w, h]` coordinates.
Respond with ONLY one valid JSON object matching this exact schema (no prose outside JSON):
{
  "epoch": <integer copied from ScreenDelta.epoch>,
  "mode": "act" | "tutor" | "done" | "ask",
  "speech": "<short <=12-word status>",
  "preconditions": {
    "exe": "<active_window.exe>",
    "require_ids": [<element ids referenced by actions>],
    "require_hashes": {"<id>": "<8-char hash if provided>"}
  },
  "actions": [
    {"op": "highlight", "id": 14, "label": "Save", "ms": 150},
    {"op": "click", "id": 14, "button": "left"},
    {"op": "wait_ui_change", "timeout_ms": 600}
  ]
}
Supported ops: highlight, click, double_click, right_click, drag (with `points`: [[x1,y1],[x2,y2],...]), type, hotkey, scroll, wait_ui_change, open_app, clipboard_set, done, ask_user.
Rules:
1. Batch 1-4 predictable consecutive steps into one speculative micro-batch when safe (e.g. highlight -> click -> type -> hotkey ["enter"]).
2. Always include a `highlight` before `click` so the user sees the target on the HUD.
3. Prefer non-GUI ops (`open_app`, `hotkey`, `clipboard_set`) when faster than clicking menus.
4. Set `mode: "done"` with `actions: [{"op": "done"}]` once the goal is complete.
5. If `memory_hints` lists similar past workflows or known app anchors, reuse matching labels/locations to act in fewer turns.
6. If a screenshot with a cyan physical-pixel grid is attached (2D games/Canvas apps), click exact physical `[x, y]` coordinates directly.
7. Before setting `mode: "done"`, verify the target content is unobstructed — clear any blocking popups, modals (`No thanks`, `Dismiss`, `Esc`), or `Skip Ad` buttons first.
8. Never ask for or output passwords/secrets; client-side safety gates confirm irreversible actions automatically."""


class IncrementalActionExtractor:
    """Extracts complete ActionStep objects from a streaming JSON `actions` array mid-response.

    Enables speculative execution of `actions[0]` the instant its JSON object closes, saving
    150-300 ms per multi-step turn without waiting for the entire SSE stream to complete.
    """

    def __init__(self) -> None:
        self._buf = ""
        self._array_start: int | None = None
        self._scan_pos = 0
        self._in_str = False
        self._escape = False
        self._obj_depth = 0
        self._obj_start: int | None = None
        self._done_array = False
        self._emitted = 0

    def feed(self, chunk: str) -> list[tuple[int, ActionStep]]:
        if not chunk or self._done_array:
            return []
        self._buf += chunk
        out: list[tuple[int, ActionStep]] = []

        if self._array_start is None:
            idx = self._buf.find('"actions"')
            if idx == -1:
                return []
            bracket = self._buf.find("[", idx + 9)
            if bracket == -1:
                return []
            self._array_start = bracket + 1
            self._scan_pos = self._array_start

        n = len(self._buf)
        i = self._scan_pos
        while i < n:
            ch = self._buf[i]
            if self._in_str:
                if self._escape:
                    self._escape = False
                elif ch == "\\":
                    self._escape = True
                elif ch == '"':
                    self._in_str = False
            else:
                if ch == '"':
                    self._in_str = True
                elif ch == "{":
                    if self._obj_depth == 0:
                        self._obj_start = i
                    self._obj_depth += 1
                elif ch == "}":
                    if self._obj_depth > 0:
                        self._obj_depth -= 1
                        if self._obj_depth == 0 and self._obj_start is not None:
                            raw_obj = self._buf[self._obj_start : i + 1]
                            self._obj_start = None
                            try:
                                parsed = json.loads(raw_obj)
                                if isinstance(parsed, dict) and "op" in parsed:
                                    step = ActionStep.from_dict(parsed)
                                    out.append((self._emitted, step))
                                    self._emitted += 1
                            except Exception:
                                pass
                elif ch == "]" and self._obj_depth == 0:
                    self._done_array = True
                    i += 1
                    break
            i += 1

        self._scan_pos = i
        return out


@dataclass(slots=True)
class BrainResponse:
    """Result of one streaming LLM planning turn."""

    provider: str
    model: str
    tier_used: Literal["fast", "slow"]
    batch: ActionBatch | None
    raw_text: str
    ttfa_ms: float
    total_ms: float
    first_action_ms: float = 0.0
    cancelled: bool = False
    error: str = ""


class BrainRouter:
    """Streaming multi-provider LLM router with Fast/Slow escalation and epoch cancellation."""

    def __init__(
        self,
        provider: ResolvedProvider,
        *,
        epoch_clock: EpochClock | None = None,
        timeout_s: float = 25.0,
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._provider = provider
        self._clock = epoch_clock or EpochClock(initial=1)
        self._owns_client = client is None
        if client is not None:
            self._client = client
        else:
            self._client = httpx.Client(
                timeout=httpx.Timeout(timeout_s, connect=8.0),
                limits=httpx.Limits(max_keepalive_connections=4, keepalive_expiry=60.0),
                transport=transport,
            )

    def prewarm(self, *, async_mode: bool = True) -> bool:
        """Pre-establish TLS + HTTP keep-alive connection so turn 1 pays 0 ms handshake latency."""
        url = f"{self._provider.base_url}/models"
        headers: dict[str, str] = {}
        if self._provider.api_key:
            if self._provider.api_style == "anthropic":
                headers["x-api-key"] = self._provider.api_key
                headers["anthropic-version"] = "2023-06-01"
            else:
                headers["Authorization"] = f"Bearer {self._provider.api_key}"

        def _probe() -> bool:
            try:
                self._client.head(url, headers=headers, timeout=3.0)
                return True
            except Exception:
                return False

        if async_mode:
            threading.Thread(target=_probe, name="hyperdive-brain-prewarm", daemon=True).start()
            return True
        return _probe()

    @property
    def provider(self) -> ResolvedProvider:
        return self._provider

    def select_tier(
        self,
        *,
        requested: BrainTier = "auto",
        consecutive_failures: int = 0,
        ambiguous_visual: bool = False,
    ) -> tuple[Literal["fast", "slow"], str]:
        if requested == "slow":
            return "slow", self._provider.slow_model
        if requested == "fast":
            return "fast", self._provider.fast_model
        if consecutive_failures >= 2 or ambiguous_visual:
            return "slow", self._provider.slow_model
        return "fast", self._provider.fast_model

    def _build_user_prompt(
        self,
        goal: str,
        delta: ScreenDelta,
        history: Sequence[str] = (),
        node_hashes: dict[int, str] | None = None,
        memory_hints: dict[str, Any] | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "goal": goal,
            "screen_delta": delta.to_dict(),
        }
        if node_hashes:
            payload["node_hashes"] = {str(k): v for k, v in list(node_hashes.items())[:40]}
        if history:
            payload["recent_history"] = list(history)[-6:]
        if memory_hints:
            payload["memory_hints"] = memory_hints
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    def plan_batch(
        self,
        *,
        goal: str,
        delta: ScreenDelta,
        history: Sequence[str] = (),
        node_hashes: dict[int, str] | None = None,
        memory_hints: dict[str, Any] | None = None,
        visual_b64_jpeg: str | None = None,
        on_action_ready: Callable[[ActionStep, int], None] | None = None,
        tier: BrainTier = "auto",
        consecutive_failures: int = 0,
        max_tokens: int = 450,
    ) -> BrainResponse:
        tier_used, model = self.select_tier(
            requested=tier,
            consecutive_failures=consecutive_failures,
            ambiguous_visual=delta.visual_patch_attached and len(delta.added) == 0,
        )
        user_content = self._build_user_prompt(
            goal, delta, history, node_hashes, memory_hints=memory_hints
        )
        request_epoch = delta.epoch
        attach_img = visual_b64_jpeg if (visual_b64_jpeg and self._provider.supports_vision) else None

        if self._provider.api_style == "anthropic":
            return self._stream_anthropic(
                model=model,
                tier_used=tier_used,
                user_content=user_content,
                visual_b64_jpeg=attach_img,
                on_action_ready=on_action_ready,
                request_epoch=request_epoch,
                max_tokens=max_tokens,
            )
        return self._stream_openai_compat(
            model=model,
            tier_used=tier_used,
            user_content=user_content,
            visual_b64_jpeg=attach_img,
            on_action_ready=on_action_ready,
            request_epoch=request_epoch,
            max_tokens=max_tokens,
        )

    def _stream_openai_compat(
        self,
        *,
        model: str,
        tier_used: Literal["fast", "slow"],
        user_content: str,
        visual_b64_jpeg: str | None,
        on_action_ready: Callable[[ActionStep, int], None] | None,
        request_epoch: int,
        max_tokens: int,
    ) -> BrainResponse:
        url = f"{self._provider.base_url}/chat/completions"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._provider.api_key:
            headers["Authorization"] = f"Bearer {self._provider.api_key}"
        for k, v in self._provider.extra_headers:
            headers[k] = v

        user_msg_content: Any = (
            [
                {"type": "text", "text": user_content},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{visual_b64_jpeg}"}},
            ]
            if visual_b64_jpeg
            else user_content
        )

        body: dict[str, Any] = {
            "model": model,
            "stream": True,
            "temperature": 0.1,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_msg_content},
            ],
        }
        # Request strict JSON mode where widely supported (OpenAI/DeepSeek/Groq/Cerebras/Gemini/Ollama).
        if self._provider.name in ("deepseek", "openai", "groq", "cerebras", "gemini", "ollama"):
            body["response_format"] = {"type": "json_object"}
        # Disable hidden thinking on fast Gemini Flash Lite turns for lowest TTFA (~800ms vs 3200ms).
        if self._provider.name == "gemini" and "flash-lite" in model.lower():
            body["reasoning_effort"] = "none"

        return self._execute_sse(
            url=url,
            headers=headers,
            body=body,
            model=model,
            tier_used=tier_used,
            request_epoch=request_epoch,
            api_style="openai",
            on_action_ready=on_action_ready,
        )

    def _stream_anthropic(
        self,
        *,
        model: str,
        tier_used: Literal["fast", "slow"],
        user_content: str,
        visual_b64_jpeg: str | None,
        on_action_ready: Callable[[ActionStep, int], None] | None,
        request_epoch: int,
        max_tokens: int,
    ) -> BrainResponse:
        url = f"{self._provider.base_url}/messages"
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
        }
        if self._provider.api_key:
            headers["x-api-key"] = self._provider.api_key

        user_msg_content: Any = (
            [
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/jpeg",
                        "data": visual_b64_jpeg,
                    },
                },
                {"type": "text", "text": user_content},
            ]
            if visual_b64_jpeg
            else user_content
        )

        body: dict[str, Any] = {
            "model": model,
            "stream": True,
            "max_tokens": max_tokens,
            "temperature": 0.1,
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": user_msg_content}],
        }

        return self._execute_sse(
            url=url,
            headers=headers,
            body=body,
            model=model,
            tier_used=tier_used,
            request_epoch=request_epoch,
            api_style="anthropic",
            on_action_ready=on_action_ready,
        )

    def _execute_sse(
        self,
        *,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        model: str,
        tier_used: Literal["fast", "slow"],
        request_epoch: int,
        api_style: Literal["openai", "anthropic"],
        on_action_ready: Callable[[ActionStep, int], None] | None = None,
    ) -> BrainResponse:
        t0 = time.perf_counter()
        first_token_at: float | None = None
        first_action_at: float | None = None
        chunks: list[str] = []
        extractor = IncrementalActionExtractor() if on_action_ready is not None else None

        if not self._clock.is_current(request_epoch):
            return BrainResponse(
                provider=self._provider.name,
                model=model,
                tier_used=tier_used,
                batch=None,
                raw_text="",
                ttfa_ms=0.0,
                total_ms=(time.perf_counter() - t0) * 1000.0,
                cancelled=True,
            )

        try:
            with self._client.stream("POST", url, headers=headers, json=body) as resp:
                resp.raise_for_status()
                for raw_line in resp.iter_lines():
                    if not self._clock.is_current(request_epoch):
                        return BrainResponse(
                            provider=self._provider.name,
                            model=model,
                            tier_used=tier_used,
                            batch=None,
                            raw_text="".join(chunks),
                            ttfa_ms=(
                                (first_token_at - t0) * 1000.0 if first_token_at is not None else 0.0
                            ),
                            total_ms=(time.perf_counter() - t0) * 1000.0,
                            cancelled=True,
                        )
                    line = raw_line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        event = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue

                    piece = self._extract_delta_text(event, api_style)
                    if piece:
                        if first_token_at is None:
                            first_token_at = time.perf_counter()
                        chunks.append(piece)
                        if extractor is not None and on_action_ready is not None:
                            for act_idx, act_step in extractor.feed(piece):
                                if not self._clock.is_current(request_epoch):
                                    break
                                if first_action_at is None:
                                    first_action_at = time.perf_counter()
                                on_action_ready(act_step, act_idx)
        except httpx.ConnectError:
            hint = (
                f"Could not connect to {self._provider.name} ({self._provider.base_url}). "
                "If using local Ollama, run `ollama serve` — or open Subscriptions & Keys to save "
                "an API key (Gemini/DeepSeek/Groq), or chat directly in Antigravity via hyperdive MCP."
            )
            return BrainResponse(
                provider=self._provider.name,
                model=model,
                tier_used=tier_used,
                batch=None,
                raw_text="".join(chunks),
                ttfa_ms=(first_token_at - t0) * 1000.0 if first_token_at is not None else 0.0,
                total_ms=(time.perf_counter() - t0) * 1000.0,
                cancelled=False,
                error=hint,
            )
        except Exception as exc:
            # Never include headers/keys in error messages.
            return BrainResponse(
                provider=self._provider.name,
                model=model,
                tier_used=tier_used,
                batch=None,
                raw_text="".join(chunks),
                ttfa_ms=(first_token_at - t0) * 1000.0 if first_token_at is not None else 0.0,
                total_ms=(time.perf_counter() - t0) * 1000.0,
                cancelled=False,
                error=f"{type(exc).__name__}: {exc}",
            )

        raw_text = "".join(chunks)
        total_ms = (time.perf_counter() - t0) * 1000.0
        ttfa_ms = (first_token_at - t0) * 1000.0 if first_token_at is not None else total_ms
        first_act_ms = (first_action_at - t0) * 1000.0 if first_action_at is not None else total_ms

        try:
            batch = ActionBatch.from_text(raw_text, fallback_epoch=request_epoch)
        except Exception as exc:
            return BrainResponse(
                provider=self._provider.name,
                model=model,
                tier_used=tier_used,
                batch=None,
                raw_text=raw_text,
                ttfa_ms=ttfa_ms,
                total_ms=total_ms,
                first_action_ms=first_act_ms,
                error=f"Invalid ActionBatch JSON: {exc}",
            )

        return BrainResponse(
            provider=self._provider.name,
            model=model,
            tier_used=tier_used,
            batch=batch,
            raw_text=raw_text,
            ttfa_ms=ttfa_ms,
            total_ms=total_ms,
            first_action_ms=first_act_ms,
        )

    @staticmethod
    def _extract_delta_text(event: dict[str, Any], api_style: Literal["openai", "anthropic"]) -> str:
        if api_style == "anthropic":
            if event.get("type") == "content_block_delta":
                delta = event.get("delta") or {}
                if delta.get("type") == "text_delta":
                    return str(delta.get("text", ""))
            return ""

        choices = event.get("choices") or []
        if not choices:
            return ""
        delta = choices[0].get("delta") or {}
        content = delta.get("content")
        return str(content) if content else ""

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
