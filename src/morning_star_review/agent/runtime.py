"""Pure Apache-2.0 async agent runtime directly over the ``mistralai`` SDK.

Runs multi-turn tool-calling sessions against ``Mistral.chat.complete_async``
with explicit budget gates (``hooks.BudgetHook``), Mistral prefix-cache keys,
structured JSON output with one repair turn, reasoning/thinking chunk separation,
and deterministic error classification for retry/cooldown handling.
"""

from __future__ import annotations

import asyncio
import contextlib
import email.utils
import hashlib
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC
from typing import Any, Protocol

import httpx
from mistralai.client import Mistral
from mistralai.client.errors import SDKError
from pydantic import BaseModel, ValidationError

from morning_star_review.agent import hooks, ratelimit, tools

__all__ = [
    "AgentSpec",
    "ChatSession",
    "CompletionBackend",
    "CompletionError",
    "InvalidOutput",
    "LlmReply",
    "MistralChatBackend",
    "TokenUsage",
    "ToolCallRequest",
    "TurnCompleted",
    "TurnFailed",
    "TurnInterrupted",
    "TurnState",
    "classify_exception",
    "extract_reply",
    "parse_retry_after",
]

_COMPACT_PLACEHOLDER = "[earlier tool output compacted to stay within context budget]"


@dataclass(frozen=True)
class TokenUsage:
    """Normalized token counts from one model call."""

    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0


@dataclass(frozen=True)
class ToolCallRequest:
    """One function tool call requested by the model."""

    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = ""


@dataclass(frozen=True)
class LlmReply:
    """Normalized output of one ``chat.complete_async`` call."""

    text: str = ""
    reasoning: str = ""
    tool_calls: tuple[ToolCallRequest, ...] = ()
    finish_reason: str = "stop"
    usage: TokenUsage | None = None


class CompletionError(Exception):
    """Classified model call error used by the runner's retry and cooldown logic."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.retry_after = retry_after


@dataclass(frozen=True)
class InvalidOutput:
    """Returned when structured output fails validation after repair."""

    raw: str
    error: str


@dataclass(frozen=True)
class TurnCompleted:
    """Turn ended cleanly or by a budget/iteration/output stop."""

    text: str
    output: Any = None
    stop_reason: str | None = None


@dataclass(frozen=True)
class TurnFailed:
    """Turn ended with a model or transport error."""

    code: str | None
    message: str
    retryable: bool = False
    retry_after: float | None = None


@dataclass(frozen=True)
class TurnInterrupted:
    """Turn was stopped because its deadline elapsed."""

    cause: str = "timeout"


TurnState = TurnCompleted | TurnFailed | TurnInterrupted


class CompletionBackend(Protocol):
    """Minimal async chat completion interface (real SDK or scripted test double)."""

    async def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]] | None,
        tool_choice: str | None,
        reasoning_effort: str | None,
        response_format: dict[str, Any] | None,
        prompt_cache_key: str | None,
        timeout_s: float,
    ) -> LlmReply: ...


@dataclass(frozen=True)
class AgentSpec:
    """Configuration for one phase's agent session."""

    name: str
    model: str
    instructions: str
    tool_schemas: tuple[dict[str, Any], ...] = ()
    reasoning_effort: str | None = None
    max_iterations: int = 20
    first_output_timeout_seconds: float = 180.0
    auto_compact_threshold: int = 100_000
    output_type: type[BaseModel] | None = None
    salvage_fn: Callable[[Any, type[BaseModel]], BaseModel | None] | None = None
    prompt_cache_key: str | None = None
    sdk_retry: bool = True
    backend: CompletionBackend | None = None


def parse_retry_after(value: str | None, *, now: float | None = None) -> float | None:
    """Parse an HTTP ``Retry-After`` header value (seconds or HTTP-date)."""
    if not value or not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        seconds = float(stripped)
        return max(0.0, seconds) if seconds == seconds and seconds != float("inf") else None
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(stripped)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    stamp = time.time() if now is None else now
    return max(0.0, dt.timestamp() - stamp)


def _extract_content(content: Any) -> tuple[str, str]:
    """Split assistant message content into ``(text, reasoning)``."""
    if content is None:
        return "", ""
    if isinstance(content, str):
        return content, ""
    if not isinstance(content, list):
        return str(content), ""
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    for chunk in content:
        if isinstance(chunk, str):
            text_parts.append(chunk)
            continue
        ctype = chunk.get("type") if isinstance(chunk, dict) else getattr(chunk, "type", None)
        if ctype == "thinking":
            thinking = (
                chunk.get("thinking")
                if isinstance(chunk, dict)
                else getattr(chunk, "thinking", None)
            )
            if isinstance(thinking, str):
                reasoning_parts.append(thinking)
            elif isinstance(thinking, list):
                for sub in thinking:
                    t = sub.get("text") if isinstance(sub, dict) else getattr(sub, "text", None)
                    if isinstance(t, str):
                        reasoning_parts.append(t)
        else:
            t = chunk.get("text") if isinstance(chunk, dict) else getattr(chunk, "text", None)
            if isinstance(t, str):
                text_parts.append(t)
    return "".join(text_parts), "".join(reasoning_parts)


def _int_attr(obj: Any, *names: str) -> int:
    if obj is None:
        return 0
    extra = getattr(obj, "model_extra", None)
    for name in names:
        val = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
        if val is None and isinstance(extra, dict):
            val = extra.get(name)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    return 0


def _nested_int(obj: Any, container: str, *names: str) -> int:
    if obj is None:
        return 0
    extra = getattr(obj, "model_extra", None)
    sub = obj.get(container) if isinstance(obj, dict) else getattr(obj, container, None)
    if sub is None and isinstance(extra, dict):
        sub = extra.get(container)
    return _int_attr(sub, *names)


def _extract_usage(usage: Any) -> TokenUsage | None:
    if usage is None:
        return None
    tokens_in = _int_attr(usage, "prompt_tokens", "input_tokens")
    tokens_out = _int_attr(usage, "completion_tokens", "output_tokens")
    cached = _nested_int(usage, "prompt_tokens_details", "cached_tokens") or _int_attr(
        usage, "cached_input_tokens", "cached_tokens"
    )
    reasoning = _nested_int(usage, "completion_tokens_details", "reasoning_tokens") or _int_attr(
        usage, "reasoning_tokens"
    )
    return TokenUsage(
        input_tokens=tokens_in,
        cached_input_tokens=cached,
        output_tokens=tokens_out,
        reasoning_tokens=reasoning,
    )


def _parse_arguments(raw: Any) -> tuple[dict[str, Any], str]:
    if isinstance(raw, dict):
        return raw, json.dumps(raw)
    text = "" if raw is None else str(raw)
    if not text.strip():
        return {}, ""
    try:
        parsed = json.loads(text)
    except ValueError:
        return {}, text
    return (parsed if isinstance(parsed, dict) else {}), text


def extract_reply(response: Any) -> LlmReply:
    """Convert a ``mistralai`` ``ChatCompletionResponse`` into ``LlmReply``."""
    choices = getattr(response, "choices", None) or []
    if not choices:
        raise CompletionError(
            "completion_failed", "empty choices in model response", retryable=True
        )
    choice = choices[0]
    message = getattr(choice, "message", None)
    text, reasoning = _extract_content(getattr(message, "content", None))
    raw_calls = getattr(message, "tool_calls", None) or []
    calls: list[ToolCallRequest] = []
    for idx, tc in enumerate(raw_calls):
        fn = getattr(tc, "function", None)
        if fn is None and isinstance(tc, dict):
            fn = tc.get("function")
        name = (fn.get("name") if isinstance(fn, dict) else getattr(fn, "name", "")) or ""
        raw_args = fn.get("arguments") if isinstance(fn, dict) else getattr(fn, "arguments", "")
        args_dict, raw_str = _parse_arguments(raw_args)
        call_id = (
            tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)
        ) or f"call_{idx}"
        calls.append(
            ToolCallRequest(
                id=str(call_id),
                name=str(name),
                arguments=args_dict,
                raw_arguments=raw_str,
            )
        )
    raw_finish = getattr(choice, "finish_reason", None)
    finish = str(getattr(raw_finish, "value", raw_finish) or "stop")
    if finish == "tool_calls":
        finish = "tool_call"
    return LlmReply(
        text=text,
        reasoning=reasoning,
        tool_calls=tuple(calls),
        finish_reason=finish,
        usage=_extract_usage(getattr(response, "usage", None)),
    )


def _transport_exception_types() -> tuple[
    tuple[type[BaseException], ...], tuple[type[BaseException], ...]
]:
    timeouts: list[type[BaseException]] = [httpx.TimeoutException, TimeoutError]
    http_errors: list[type[BaseException]] = [httpx.HTTPError, OSError]
    try:
        from mistralai.client import sdk as _mistral_sdk

        sdk_httpx = getattr(_mistral_sdk, "httpx", None)
    except Exception:
        sdk_httpx = None
    if sdk_httpx is not None:
        t_cls = getattr(sdk_httpx, "TimeoutException", None)
        if isinstance(t_cls, type) and issubclass(t_cls, BaseException) and t_cls not in timeouts:
            timeouts.append(t_cls)
        e_cls = getattr(sdk_httpx, "HTTPError", None)
        if (
            isinstance(e_cls, type)
            and issubclass(e_cls, BaseException)
            and e_cls not in http_errors
        ):
            http_errors.append(e_cls)
    return tuple(timeouts), tuple(http_errors)


_TIMEOUT_ERRORS, _HTTP_ERRORS = _transport_exception_types()


def classify_exception(exc: BaseException) -> CompletionError:
    """Classify an exception from ``mistralai`` or ``httpx``/``httpx2`` for retry handling."""
    if isinstance(exc, CompletionError):
        return exc
    if isinstance(exc, SDKError):
        resp = getattr(exc, "raw_response", None)
        status = getattr(resp, "status_code", None)
        headers = getattr(resp, "headers", None)
        retry_after = parse_retry_after(headers.get("retry-after") if headers else None)
        body = str(getattr(exc, "body", "") or "")
        msg = str(exc) or f"HTTP {status}"
        if status == 429:
            code = (
                "completion_unavailable"
                if "capacity" in body.lower() or "capacity" in msg.lower()
                else "completion_rate_limited"
            )
            return CompletionError(code, msg, retryable=True, retry_after=retry_after)
        if status in (409, 500, 502, 503, 504, 529):
            return CompletionError(
                "completion_unavailable", msg, retryable=True, retry_after=retry_after
            )
        if status == 408:
            return CompletionError("completion_timed_out", msg, retryable=True)
        if isinstance(status, int) and 400 <= status < 500:
            return CompletionError("completion_rejected", msg, retryable=False)
        return CompletionError("completion_failed", msg, retryable=True)
    if isinstance(exc, _TIMEOUT_ERRORS):
        return CompletionError(
            "completion_timed_out", f"{type(exc).__name__}: {exc}", retryable=True
        )
    if isinstance(exc, _HTTP_ERRORS):
        return CompletionError("completion_failed", f"{type(exc).__name__}: {exc}", retryable=True)
    return CompletionError("completion_failed", f"{type(exc).__name__}: {exc}", retryable=False)


def _read_sa_token(path: str | None) -> str | None:
    if not path:
        return None
    try:
        from pathlib import Path

        token = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


class MistralChatBackend:
    """Production completion backend backed by ``mistralai.client.Mistral``."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        sdk_retry: bool = True,
        sa_token_path: str | None = None,
    ) -> None:
        self._explicit_api_key = api_key
        self._sa_token_path = (
            sa_token_path if sa_token_path is not None else os.environ.get("MISTRAL_SA_TOKEN_PATH")
        )
        self._active_key = self._resolve_key()
        self._client = Mistral(api_key=self._active_key)
        self._retry = ratelimit.sdk_retry_config() if sdk_retry else None

    def _resolve_key(self) -> str:
        if self._sa_token_path:
            rotated = _read_sa_token(self._sa_token_path)
            if rotated:
                return rotated
        if self._explicit_api_key is not None:
            return self._explicit_api_key
        return os.environ.get("MISTRAL_API_KEY", "")

    async def _ensure_client(self) -> Mistral:
        key = self._resolve_key()
        if key != self._active_key:
            old = self._client
            self._active_key = key
            self._client = Mistral(api_key=key)
            close = getattr(old, "__aexit__", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    await close(None, None, None)
        return self._client

    async def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]] | None,
        tool_choice: str | None,
        reasoning_effort: str | None,
        response_format: dict[str, Any] | None,
        prompt_cache_key: str | None,
        timeout_s: float,
    ) -> LlmReply:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "timeout_ms": int(max(1.0, timeout_s) * 1000),
        }
        if tool_schemas:
            kwargs["tools"] = tool_schemas
            if tool_choice is not None:
                kwargs["tool_choice"] = tool_choice
        if reasoning_effort is not None:
            kwargs["reasoning_effort"] = reasoning_effort
        if response_format is not None:
            kwargs["response_format"] = response_format
        if prompt_cache_key is not None:
            kwargs["prompt_cache_key"] = prompt_cache_key
        if self._retry is not None:
            kwargs["retries"] = self._retry
        client = await self._ensure_client()
        try:
            response = await client.chat.complete_async(**kwargs)
        except Exception as exc:
            raise classify_exception(exc) from None
        return extract_reply(response)

    async def aclose(self) -> None:
        close = getattr(self._client, "__aexit__", None)
        if callable(close):
            await close(None, None, None)


def make_prompt_cache_key(phase: str, model: str, seed: str) -> str:
    """Stable short prefix-cache key scoped to one job's model and system/prompt prefix."""
    digest = hashlib.sha256(f"{phase}:{model}:{seed}".encode()).hexdigest()[:16]
    return f"msreview-{phase}-{digest}"


def _estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    total_chars = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total_chars += len(content)
        elif content is not None:
            total_chars += len(str(content))
        if msg.get("tool_calls"):
            total_chars += len(str(msg["tool_calls"]))
    return total_chars // hooks.CHARS_PER_TOKEN


def _compact_messages(messages: list[dict[str, Any]], threshold_tokens: int) -> None:
    """Compact oldest middle tool outputs when history approaches the token threshold."""
    if threshold_tokens <= 0 or _estimate_messages_tokens(messages) < threshold_tokens:
        return
    keep_tail = 6
    limit = max(2, len(messages) - keep_tail)
    for idx in range(2, limit):
        msg = messages[idx]
        if msg.get("role") == "tool":
            content = msg.get("content")
            if isinstance(content, str) and len(content) > len(_COMPACT_PLACEHOLDER) + 40:
                msg["content"] = _COMPACT_PLACEHOLDER
                if _estimate_messages_tokens(messages) < threshold_tokens:
                    return


def _assistant_message_dict(reply: LlmReply) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": reply.text or ""}
    if reply.tool_calls:
        msg["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.name,
                    "arguments": tc.raw_arguments or json.dumps(tc.arguments),
                },
            }
            for tc in reply.tool_calls
        ]
    return msg


def _validate_structured(
    text: str,
    target: type[BaseModel],
    salvage_fn: Callable[[Any, type[BaseModel]], BaseModel | None] | None,
) -> tuple[BaseModel | None, str | None]:
    try:
        return target.model_validate_json(text), None
    except ValidationError as exc:
        if salvage_fn is not None:
            salvaged = salvage_fn(text, target)
            if salvaged is not None:
                return salvaged, None
        return None, str(exc)


@dataclass
class ChatSession:
    """Stateful multi-turn session for one agent job."""

    spec: AgentSpec
    backend: CompletionBackend
    hook: hooks.BudgetHook = field(default_factory=hooks.BudgetHook)
    messages: list[dict[str, Any]] = field(default_factory=list)
    _owns_backend: bool = False
    _has_tool_history: bool = False

    def __post_init__(self) -> None:
        if self.spec.instructions:
            self.messages.append({"role": "system", "content": self.spec.instructions})

    def _append_user(self, content: str, *, is_retry: bool = False) -> None:
        if self.messages and self.messages[-1].get("role") == "user":
            if is_retry:
                return
            self.messages[-1]["content"] = f"{self.messages[-1]['content']}\n\n{content}"
            return
        self.messages.append({"role": "user", "content": content})

    async def run(
        self,
        content: str,
        *,
        m: hooks.Meter,
        end: Callable[[], float],
        is_retry: bool = False,
    ) -> TurnState:
        """Run one conversational turn (including tool loops) until completion or timeout."""
        self._append_user(content, is_retry=is_retry)
        response_format = {"type": "json_object"} if self.spec.output_type is not None else None
        structured_retries = 0

        for _iteration in range(self.spec.max_iterations):
            if m.clock() >= end():
                return TurnInterrupted("timeout")

            skip_reason = await self.hook.pre_llm_call()
            if skip_reason is not None:
                return TurnCompleted(text="", stop_reason="skipped")

            if m.clock() >= end():
                return TurnInterrupted("timeout")

            _compact_messages(self.messages, self.spec.auto_compact_threshold)

            has_tools = bool(self.spec.tool_schemas)
            tools_closed = m.state.tools_closed
            if has_tools and not tools_closed:
                req_tools: list[dict[str, Any]] | None = list(self.spec.tool_schemas)
                tool_choice: str | None = "auto"
            elif has_tools and self._has_tool_history:
                req_tools = list(self.spec.tool_schemas)
                tool_choice = "none"
            else:
                req_tools = None
                tool_choice = None

            remaining = max(1.0, end() - m.clock())
            call_timeout = remaining

            try:
                reply = await self._call_with_deadline(
                    m=m,
                    end=end,
                    req_tools=req_tools,
                    tool_choice=tool_choice,
                    response_format=response_format,
                    call_timeout=call_timeout,
                )
            except TimeoutError:
                return TurnInterrupted("timeout")
            except CompletionError as err:
                return TurnFailed(
                    code=err.code,
                    message=err.message,
                    retryable=err.retryable,
                    retry_after=err.retry_after,
                )

            await self.hook.post_llm_call(reply)

            if reply.tool_calls:
                self.messages.append(_assistant_message_dict(reply))
                self._has_tool_history = True
                for tc in reply.tool_calls:
                    result_text = await self._execute_tool(tc)
                    self.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": tc.name,
                            "content": result_text,
                        }
                    )
                continue

            self.messages.append({"role": "assistant", "content": reply.text})

            if self.spec.output_type is not None:
                parsed, err_text = _validate_structured(
                    reply.text, self.spec.output_type, self.spec.salvage_fn
                )
                if parsed is not None:
                    return TurnCompleted(text=reply.text, output=parsed, stop_reason=None)
                if structured_retries < 1:
                    structured_retries += 1
                    self._append_user(
                        "Your previous response did not match the required JSON schema "
                        f"({(err_text or 'invalid JSON')[:300]}). Reply with a single valid JSON "
                        "object only, with no markdown fences or extra prose."
                    )
                    continue
                return TurnCompleted(
                    text=reply.text,
                    output=InvalidOutput(raw=reply.text, error=err_text or "invalid JSON"),
                    stop_reason="rejected",
                )

            if reply.finish_reason == "length":
                return TurnCompleted(text=reply.text, stop_reason="output_limit")

            return TurnCompleted(text=reply.text, stop_reason=None)

        return TurnCompleted(text="", stop_reason="iteration_limit")

    async def _call_with_deadline(
        self,
        *,
        m: hooks.Meter,
        end: Callable[[], float],
        req_tools: list[dict[str, Any]] | None,
        tool_choice: str | None,
        response_format: dict[str, Any] | None,
        call_timeout: float,
    ) -> LlmReply:
        task = asyncio.create_task(
            self.backend.complete(
                model=self.spec.model,
                messages=list(self.messages),
                tool_schemas=req_tools,
                tool_choice=tool_choice,
                reasoning_effort=self.spec.reasoning_effort,
                response_format=response_format,
                prompt_cache_key=self.spec.prompt_cache_key,
                timeout_s=call_timeout,
            )
        )
        try:
            while not task.done():
                rem = end() - m.clock()
                if rem <= 0:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    raise TimeoutError("turn deadline elapsed")
                wait = min(60.0, max(0.05, rem))
                done, _ = await asyncio.wait({task}, timeout=wait)
                if done:
                    break
            return task.result()
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            raise

    async def _execute_tool(self, tc: ToolCallRequest) -> str:
        skip_msg = await self.hook.pre_tool_call(tc.name, tc.arguments)
        if skip_msg is not None:
            return skip_msg
        try:
            return await asyncio.to_thread(tools.call_tool, tc.name, tc.arguments)
        except tools.ToolError as exc:
            return f"Error: {exc}"
        except Exception as exc:
            hooks.log(f"tool {tc.name} failed unexpectedly ({type(exc).__name__})")
            return f"Error: tool {tc.name} failed"

    async def aclose(self) -> None:
        if self._owns_backend and isinstance(self.backend, MistralChatBackend):
            await self.backend.aclose()
