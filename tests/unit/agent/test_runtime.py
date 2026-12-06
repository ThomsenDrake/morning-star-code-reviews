from __future__ import annotations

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
    to = runtime.classify_exception(httpx.ReadTimeout("timed out"))
    assert to.code == "completion_timed_out" and to.retryable is True
    net = runtime.classify_exception(httpx.ConnectError("reset"))
    assert net.code == "completion_failed" and net.retryable is True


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
