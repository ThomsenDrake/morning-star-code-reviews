from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from mistralai.client.errors import SDKError

from morning_star_review.agent import runtime


def test_extract_reply_separates_thinking_and_text_chunks() -> None:
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(
                    content=[
                        {
                            "type": "thinking",
                            "thinking": [{"type": "text", "text": "chain of thought"}],
                        },
                        {"type": "text", "text": "NO FINDINGS\nSUMMARY: ok\nREVIEW COMPLETE"},
                    ],
                    tool_calls=None,
                ),
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=1200,
            completion_tokens=300,
            model_extra={
                "prompt_tokens_details": {"cached_tokens": 800},
                "completion_tokens_details": {"reasoning_tokens": 200},
            },
        ),
    )
    reply = runtime.extract_reply(response)
    assert reply.text == "NO FINDINGS\nSUMMARY: ok\nREVIEW COMPLETE"
    assert reply.reasoning == "chain of thought"
    assert reply.finish_reason == "stop"
    assert reply.usage == runtime.TokenUsage(
        input_tokens=1200,
        cached_input_tokens=800,
        output_tokens=300,
        reasoning_tokens=200,
    )


def test_extract_reply_maps_tool_calls_finish_reason() -> None:
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="tool_calls",
                message=SimpleNamespace(
                    content="",
                    tool_calls=[
                        SimpleNamespace(
                            id="tc_1",
                            function=SimpleNamespace(
                                name="read_repo_file", arguments='{"path": "a.py", "start_line": 5}'
                            ),
                        )
                    ],
                ),
            )
        ],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20),
    )
    reply = runtime.extract_reply(response)
    assert reply.finish_reason == "tool_call"
    assert len(reply.tool_calls) == 1
    assert reply.tool_calls[0].name == "read_repo_file"
    assert reply.tool_calls[0].arguments == {"path": "a.py", "start_line": 5}


@pytest.mark.parametrize(
    ("status", "body", "headers", "want_code", "want_retryable", "want_after"),
    [
        (429, "rate limit exceeded", {"retry-after": "45"}, "completion_rate_limited", True, 45.0),
        (429, "service_tier_capacity_exceeded", {}, "completion_unavailable", True, None),
        (503, "upstream unavailable", {"retry-after": "10"}, "completion_unavailable", True, 10.0),
        (408, "request timeout", {}, "completion_timed_out", True, None),
        (400, "invalid model", {}, "completion_rejected", False, None),
        (401, "unauthorized", {}, "completion_rejected", False, None),
    ],
)
def test_classify_sdk_error(
    status: int,
    body: str,
    headers: dict[str, str],
    want_code: str,
    want_retryable: bool,
    want_after: float | None,
) -> None:
    raw = httpx.Response(status, headers=headers, text=body)
    err = SDKError(body, raw, body)
    classified = runtime.classify_exception(err)
    assert classified.code == want_code
    assert classified.retryable is want_retryable
    assert classified.retry_after == want_after


def test_classify_transport_errors() -> None:
    from mistralai.client import sdk as mistral_sdk

    to = runtime.classify_exception(httpx.ReadTimeout("timed out"))
    assert to.code == "completion_timed_out" and to.retryable is True
    net = runtime.classify_exception(httpx.ConnectError("reset"))
    assert net.code == "completion_failed" and net.retryable is True

    sdk_httpx = getattr(mistral_sdk, "httpx", None)
    assert sdk_httpx is not None
    to2 = runtime.classify_exception(sdk_httpx.ReadTimeout("timed out"))
    assert to2.code == "completion_timed_out" and to2.retryable is True
    net2 = runtime.classify_exception(sdk_httpx.ConnectError("reset"))
    assert net2.code == "completion_failed" and net2.retryable is True


async def test_session_passes_remaining_turn_budget_as_timeout(tmp_path: Path) -> None:
    from morning_star_review.agent import hooks
    from morning_star_review.core.contract import AgentBudgets

    seen_timeouts: list[float] = []

    class CaptureBackend:
        async def complete(self, **kwargs: Any) -> runtime.LlmReply:
            seen_timeouts.append(kwargs["timeout_s"])
            return runtime.LlmReply(text="done", finish_reason="stop")

    clock_t = [1000.0]
    budgets = AgentBudgets(
        max_tool_calls=10,
        max_llm_calls=10,
        grace_llm_calls=1,
        explore_seconds=600,
        grace_seconds=60,
        rescue_seconds=60,
        max_context_tokens=100_000,
        auto_compact_threshold=150_000,
        max_tool_output_chars=10_000,
        max_cost_usd=1.0,
    )
    m = hooks.Meter(
        hooks.MeterState(
            phase="explore",
            model="zai-glm-5-4",
            started_epoch=1000.0,
            deadline_epoch=1600.0,
            llm_call_limit=10,
        ),
        budgets,
        price_in_per_m=1.0,
        price_out_per_m=1.0,
        path=tmp_path / "meter.json",
        clock=lambda: clock_t[0],
    )
    spec = runtime.AgentSpec(
        name="explorer",
        model="zai-glm-5-4",
        instructions="sys",
        first_output_timeout_seconds=120.0,
    )
    session = runtime.ChatSession(spec=spec, backend=CaptureBackend(), hook=hooks.BudgetHook())
    hooks.install_meter(m)
    try:
        state = await session.run("review", m=m, end=lambda: 1300.0)
    finally:
        hooks.install_meter(None)
    assert isinstance(state, runtime.TurnCompleted)
    assert seen_timeouts == [300.0]


async def test_backend_returns_503_retry_after_without_sleeping() -> None:
    import time

    from mistralai.client import sdk as mistral_sdk

    sdk_httpx = getattr(mistral_sdk, "httpx", None)
    assert sdk_httpx is not None

    calls = 0

    def handler(_request: Any) -> Any:
        nonlocal calls
        calls += 1
        return sdk_httpx.Response(
            503,
            headers={"Retry-After": "180"},
            json={"message": "service unavailable"},
        )

    backend = runtime.MistralChatBackend(api_key="test-key", sdk_retry=True)
    backend._client = runtime.Mistral(
        api_key="test-key",
        async_client=sdk_httpx.AsyncClient(transport=sdk_httpx.MockTransport(handler)),
    )
    t0 = time.monotonic()
    with pytest.raises(runtime.CompletionError) as exc_info:
        await backend.complete(
            model="zai-glm-5-4",
            messages=[{"role": "user", "content": "hi"}],
            tool_schemas=None,
            tool_choice=None,
            reasoning_effort=None,
            response_format=None,
            prompt_cache_key=None,
            timeout_s=30.0,
        )
    elapsed = time.monotonic() - t0
    assert calls == 1
    assert elapsed < 2.0
    assert exc_info.value.code == "completion_unavailable"
    assert exc_info.value.retryable is True
    assert exc_info.value.retry_after == 180.0


def test_parse_retry_after_numeric_and_http_date() -> None:
    assert runtime.parse_retry_after("30") == 30.0
    assert runtime.parse_retry_after("not-a-date") is None
    assert runtime.parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", now=1445412420.0) == 60.0


def test_compact_messages_trims_oldest_middle_tool_outputs() -> None:
    big = "x" * 2000
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "initial diff"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
        {"role": "tool", "tool_call_id": "1", "name": "read_repo_file", "content": big},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "2"}]},
        {"role": "tool", "tool_call_id": "2", "name": "read_repo_file", "content": big},
        {"role": "assistant", "content": "tail1"},
        {"role": "user", "content": "tail2"},
        {"role": "assistant", "content": "tail3"},
        {"role": "user", "content": "tail4"},
        {"role": "assistant", "content": "tail5"},
        {"role": "user", "content": "tail6"},
    ]
    runtime._compact_messages(messages, threshold_tokens=1000)
    assert "compacted" in messages[3]["content"]
    assert messages[0]["content"] == "sys"
    assert messages[1]["content"] == "initial diff"
