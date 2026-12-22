"""Unit tests for BrainRouter streaming SSE (OpenAI-compat + Anthropic), escalation, and epoch cancel."""

from __future__ import annotations

import json
import httpx

from hyperdive.brain import BrainRouter
from hyperdive.config import ResolvedProvider
from hyperdive.protocol import (
    AbortReason,
    ActionOp,
    ActiveWindow,
    EpochClock,
    Rect,
    ScreenDelta,
    UiNode,
)


def _sample_delta(epoch: int = 5) -> ScreenDelta:
    return ScreenDelta(
        epoch=epoch,
        ts_ms=1797950123456,
        screen=(1920, 1080),
        active_window=ActiveWindow("Settings — Chrome", "chrome.exe", Rect(0, 0, 1920, 1040), hwnd=1),
        mode="full",
        added=[UiNode(14, "Button", "Save changes", Rect(1410, 880, 132, 38), src="uia")],
    )


def test_openai_compat_sse_streaming_and_fast_slow_escalation() -> None:
    seen_requests: list[dict] = []
    batch_json = json.dumps(
        {
            "epoch": 5,
            "mode": "act",
            "speech": "Clicking Save changes.",
            "preconditions": {"exe": "chrome.exe", "require_ids": [14]},
            "actions": [
                {"op": "highlight", "id": 14, "label": "Save", "ms": 150},
                {"op": "click", "id": 14, "button": "left"},
            ],
        }
    )
    # Split across SSE chunks wrapped in a markdown fence to test resilient parsing.
    wrapped = f"```json\n{batch_json}\n```"
    chunk1, chunk2 = wrapped[:45], wrapped[45:]

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': chunk1}}]})}\n\n"
            f"data: {json.dumps({'choices': [{'delta': {'content': chunk2}}]})}\n\n"
            "data: [DONE]\n\n"
        ).encode("utf-8")
        return httpx.Response(200, content=sse)

    prov = ResolvedProvider(
        name="deepseek",
        api_style="openai",
        base_url="https://api.deepseek.com/v1",
        fast_model="deepseek-chat",
        slow_model="deepseek-reasoner",
        api_key_env="DEEPSEEK_API_KEY",
        api_key="test-token",
    )
    router = BrainRouter(prov, epoch_clock=EpochClock(initial=5), transport=httpx.MockTransport(handler))
    try:
        r_fast = router.plan_batch(goal="Save settings", delta=_sample_delta(5), consecutive_failures=0)
        assert not r_fast.error
        assert not r_fast.cancelled
        assert r_fast.tier_used == "fast"
        assert r_fast.model == "deepseek-chat"
        assert r_fast.batch is not None
        assert [a.op for a in r_fast.batch.actions] == [ActionOp.HIGHLIGHT, ActionOp.CLICK]
        assert r_fast.ttfa_ms >= 0.0

        # 2+ consecutive failures automatically escalate to Slow Brain.
        r_slow = router.plan_batch(goal="Save settings", delta=_sample_delta(5), consecutive_failures=2)
        assert r_slow.tier_used == "slow"
        assert r_slow.model == "deepseek-reasoner"
        assert seen_requests[0]["auth"] == "Bearer test-token"
        assert seen_requests[1]["body"]["model"] == "deepseek-reasoner"
    finally:
        router.close()


def test_anthropic_sse_streaming_adapter() -> None:
    captured_headers: dict[str, str] = {}
    batch_json = json.dumps(
        {
            "epoch": 7,
            "mode": "done",
            "speech": "All done.",
            "preconditions": {},
            "actions": [{"op": "done"}],
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers["x-api-key"] = request.headers.get("x-api-key", "")
        captured_headers["anthropic-version"] = request.headers.get("anthropic-version", "")
        sse = (
            "event: content_block_delta\n"
            f"data: {json.dumps({'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': batch_json}})}\n\n"
            "event: message_stop\n"
            'data: {"type":"message_stop"}\n\n'
        ).encode("utf-8")
        return httpx.Response(200, content=sse)

    prov = ResolvedProvider(
        name="anthropic",
        api_style="anthropic",
        base_url="https://api.anthropic.com/v1",
        fast_model="claude-haiku-4-5",
        slow_model="claude-sonnet-4-5",
        api_key_env="ANTHROPIC_API_KEY",
        api_key="ant-test-key",
    )
    router = BrainRouter(prov, epoch_clock=EpochClock(initial=7), transport=httpx.MockTransport(handler))
    try:
        resp = router.plan_batch(goal="Check", delta=_sample_delta(7))
        assert not resp.error
        assert resp.batch is not None
        assert resp.batch.mode == "done"
        assert captured_headers == {"x-api-key": "ant-test-key", "anthropic-version": "2023-06-01"}
    finally:
        router.close()


def test_mid_stream_epoch_bump_cancels_request_immediately() -> None:
    clock = EpochClock(initial=12)

    class _InterruptingStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"content":"{\\"epoch\\":12,"}}]}\n\n'
            clock.bump(AbortReason.DOUBLE_ESC, details="user interrupted mid-stream")
            yield b'data: {"choices":[{"delta":{"content":"\\"mode\\":\\"act\\"}"}}]}\n\n'
            yield b"data: [DONE]\n\n"

    prov = ResolvedProvider(
        name="groq",
        api_style="openai",
        base_url="https://api.groq.com/openai/v1",
        fast_model="llama-3.3-70b-versatile",
        slow_model="llama-3.3-70b-versatile",
        api_key_env="GROQ_API_KEY",
        api_key="gsk-test",
    )
    router = BrainRouter(
        prov,
        epoch_clock=clock,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, stream=_InterruptingStream())),
    )
    try:
        resp = router.plan_batch(goal="Click", delta=_sample_delta(12))
        assert resp.cancelled is True
        assert resp.batch is None
    finally:
        router.close()
