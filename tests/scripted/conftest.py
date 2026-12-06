"""Fixtures for scripted-model tests: a tiny git repository and agent job directories."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from morning_star_review.core.contract import (
    AgentBudgets,
    AgentJob,
    Candidate,
    ChangedFileRef,
    RunLimits,
)

BASE_FILES = {
    "shop/money.py": (
        "def prorate(amount, days_used, days_total):\n"
        '    """Share of amount for days_used out of days_total."""\n'
        "    return amount * days_used / days_total\n"
    ),
    "shop/service.py": (
        "from shop.money import prorate\n\n\n"
        "def refund(amount, used, total):\n"
        "    return amount - prorate(amount, used, total)\n"
    ),
}
HEAD_SERVICE = (
    "from shop.money import prorate\n\n\n"
    "def refund(amount, used, total):\n"
    "    share = prorate(amount, total, used)\n"
    "    return amount - share\n"
)
DIFF_TEXT = (
    "=== shop/service.py (modified)\n"
    "@@ new line 4 @@ def refund\n"
    "    4   def refund(amount, used, total):\n"
    "        -     return amount - prorate(amount, used, total)\n"
    "    5 +     share = prorate(amount, total, used)\n"
    "    6 +     return amount - share\n"
)
PROMPT = (
    '<untrusted-ab12cd34 kind="diff">\n' + DIFF_TEXT + "</untrusted-ab12cd34>\n"
    "Budget: about 10 tool calls.\n"
)


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(repo),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "LANG": "C.UTF-8",
    }
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args]
    res = subprocess.run(cmd, cwd=repo, env=env, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def make_repo(root: Path) -> tuple[Path, str, str]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    for rel, text in BASE_FILES.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "shop/service.py").write_text(HEAD_SERVICE)
    _git(repo, "commit", "-q", "-am", "head")
    head = _git(repo, "rev-parse", "HEAD")
    return repo, base, head


def budgets(**overrides: Any) -> AgentBudgets:
    values: dict[str, Any] = {
        "max_tool_calls": 10,
        "max_llm_calls": 12,
        "grace_llm_calls": 2,
        "explore_seconds": 300,
        "grace_seconds": 60,
        "rescue_seconds": 60,
        "max_context_tokens": 140_000,
        "auto_compact_threshold": 200_000,
        "max_tool_output_chars": 24_000,
        "max_cost_usd": 5.0,
    }
    values.update(overrides)
    return AgentBudgets(**values)


def candidate(cid: str, line: int = 5, severity: str = "high") -> Candidate:
    return Candidate(
        candidate_id=cid,
        votes=["zai-glm-5-3", "mistral-large-4"],
        path="shop/service.py",
        line=line,
        severity=severity,  # type: ignore[arg-type]
        category="correctness",
        title=f"Arguments swapped ({cid})",
        evidence="    share = prorate(amount, total, used)",
        explanation="prorate takes days_used before days_total.",
    )


@dataclass
class JobKit:
    root: Path
    repo: Path
    base: str
    head: str

    def make(
        self,
        phase: str,
        *,
        name: str | None = None,
        text: str = PROMPT,
        model: str = "mistral-large-4",
        effort: str = "default",
        format_target: str = "review",
        candidates: list[Candidate] | None = None,
        meter: dict[str, Any] | None = None,
        run_limits: RunLimits | None = None,
        cooldown_path: Path | None = None,
        **budget_overrides: Any,
    ) -> Path:
        job_dir = self.root / (name or f"job-{phase}")
        job_dir.mkdir()
        (job_dir / "diffs").mkdir()
        (job_dir / "diffs" / "0.txt").write_text(DIFF_TEXT)
        input_name = "notes.txt" if phase == "format" else "prompt.txt"
        (job_dir / input_name).write_text(text)
        if candidates is not None:
            data = [c.model_dump(mode="json") for c in candidates]
            (job_dir / "candidates.json").write_text(json.dumps(data))
        job = AgentJob(
            phase=phase,  # type: ignore[arg-type]
            execution_id="msreview-test-1",
            repo_dir=str(self.repo),
            head_sha=self.head,
            merge_base_sha=self.base,
            input_path=input_name,
            input_sha256=hashlib.sha256(text.encode()).hexdigest(),
            variant="full",
            model=model,
            effort=effort,  # type: ignore[arg-type]
            budgets=budgets(**budget_overrides),
            price_in_per_m=0.70,
            price_out_per_m=2.10,
            changed_files=[
                ChangedFileRef(
                    path="shop/service.py",
                    previous_path=None,
                    status="modified",
                    diff_file="diffs/0.txt",
                )
            ],
            meter_path="meter.json",
            coverage_path="coverage.json",
            result_path="result.json",
            partial_notes_path="notes.partial.txt",
            format_target=format_target,  # type: ignore[arg-type]
            run_limits=run_limits,
            cooldown_path=str(cooldown_path) if cooldown_path is not None else None,
        )
        (job_dir / "job.json").write_text(job.model_dump_json())
        if meter is not None:
            (job_dir / "meter.json").write_text(json.dumps(meter))
        return job_dir


@pytest.fixture(scope="session")
def _repo(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str, str]:
    return make_repo(tmp_path_factory.mktemp("agentrepo"))


@pytest.fixture
def kit(tmp_path: Path, _repo: tuple[Path, str, str]) -> JobKit:
    repo, base, head = _repo
    return JobKit(root=tmp_path, repo=repo, base=base, head=head)


@pytest.fixture(autouse=True)
def _no_key(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("AGENTS_SDK_TELEMETRY_ENABLED", "0")
    monkeypatch.setenv("AGENTS_SDK_STUDIO_TRACING_ENABLED", "0")
    monkeypatch.setenv("OTEL_ENABLED", "false")
    yield
    from morning_star_review.agent import hooks

    hooks.install_meter(None)


ReadJson = Callable[[Path, str], Any]


@pytest.fixture
def read_json() -> ReadJson:
    def read(job_dir: Path, name: str) -> Any:
        return json.loads((job_dir / name).read_text())

    return read


class _CallStep:
    def __init__(self, name: str, **arguments: Any) -> None:
        self.name = name
        self.arguments = arguments


class _ReplyStep:
    def __init__(self, text: str) -> None:
        self.text = text


class _ScriptedModel:
    """Pure-Python scripted CompletionBackend matching the old testing.ScriptedModel API."""

    def __init__(self, steps: list[Any]) -> None:
        self.steps = list(steps)
        self.used = 0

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
    ) -> Any:
        del (
            model,
            messages,
            tool_schemas,
            tool_choice,
            reasoning_effort,
            response_format,
            prompt_cache_key,
            timeout_s,
        )
        from morning_star_review.agent import runtime

        if self.used >= len(self.steps):
            raise AssertionError(f"model call {self.used + 1} has no scripted step")
        step = self.steps[self.used]
        self.used += 1
        return _step_to_reply(step, self.used, runtime)

    def assert_consumed(self) -> None:
        assert self.used == len(self.steps), f"used {self.used} of {len(self.steps)} steps"


def _step_to_reply(
    step: Any,
    call_num: int,
    runtime: Any,
    *,
    usage: Any = None,
) -> Any:
    effective_usage = usage if usage is not None else runtime.TokenUsage()
    if isinstance(step, _CallStep | list):
        calls = step if isinstance(step, list) else [step]
        tc_list = tuple(
            runtime.ToolCallRequest(
                id=f"call_{call_num}_{i}",
                name=c.name,
                arguments=dict(c.arguments),
                raw_arguments=json.dumps(c.arguments),
            )
            for i, c in enumerate(calls)
        )
        return runtime.LlmReply(
            text="", tool_calls=tc_list, finish_reason="tool_call", usage=effective_usage
        )
    finish = "stop"
    text = step.text if isinstance(step, _ReplyStep) else step[1]
    if isinstance(step, tuple):
        finish = step[0]
    return runtime.LlmReply(text=text, tool_calls=(), finish_reason=finish, usage=effective_usage)


class _TestingNamespace:
    ScriptedModel = _ScriptedModel
    ToolCallStep = _CallStep
    ReplyStep = _ReplyStep

    @staticmethod
    def call(name: str, **arguments: Any) -> _CallStep:
        return _CallStep(name, **arguments)

    @staticmethod
    def reply(text: str) -> _ReplyStep:
        return _ReplyStep(text)


testing = _TestingNamespace()


def usage_model(steps: list[Any], *, tokens_in: int = 1000, tokens_out: int = 100) -> Any:
    """A ScriptedModel that reports token usage and can end a reply with ``length``.

    Steps are ``testing.call(...)``, a list of them (parallel calls in one reply),
    ``testing.reply(...)`` or ``("length", text)``.
    """

    class UsageModel(_ScriptedModel):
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
        ) -> Any:
            del (
                model,
                messages,
                tool_schemas,
                tool_choice,
                reasoning_effort,
                response_format,
                prompt_cache_key,
                timeout_s,
            )
            from morning_star_review.agent import runtime

            if self.used >= len(self.steps):
                raise AssertionError(f"model call {self.used + 1} has no scripted step")
            step = self.steps[self.used]
            self.used += 1
            usage = runtime.TokenUsage(input_tokens=tokens_in, output_tokens=tokens_out)
            return _step_to_reply(step, self.used, runtime, usage=usage)

    return UsageModel(steps)


NOTES_ONE = """FINDING
file: shop/service.py
line: 5
severity: high
category: correctness
title: prorate arguments are swapped
evidence:     share = prorate(amount, total, used)
why: prorate expects days_used before days_total, so refunds use the inverse share.
fix: call prorate(amount, used, total).
suggestion:
<<<
    share = prorate(amount, used, total)
>>>
END FINDING
SUMMARY: Checked the refund change against prorate in shop/money.py; the call swaps two arguments.
REVIEW COMPLETE
"""


# ------------------------------------------------------------------ failing models, fake time

FAILURES = {
    "429": ("completion_rate_limited", "Rate limit exceeded", True),
    "capacity": ("completion_unavailable", "Rate limit exceeded", True),
    "503": ("completion_unavailable", "failure 503", True),
    "400": ("completion_rejected", "Invalid model", False),
    "lost": ("completion_failed", "failure lost", True),
}


def failure(code: str, extra: dict[str, Any] | None = None) -> Any:
    """The runtime CompletionError for the failing step ``code``."""
    from morning_star_review.agent import ratelimit, runtime

    err_code, message, retryable = FAILURES[code]
    retry_after = ratelimit.retry_after_of(extra) if extra else None
    return runtime.CompletionError(err_code, message, retryable=retryable, retry_after=retry_after)


def flaky_model(steps: list[Any], clock: Callable[[], float] | None = None) -> Any:
    """A ScriptedModel whose steps may also fail.

    A failing step is a key of ``FAILURES`` or ``(key, extra_details)``, for example
    ``("429", {"retry_after_seconds": 200})``. ``requests`` keeps the last user message
    of every model call; ``times`` the ``clock`` value at every call (when given).
    """

    class FlakyModel(_ScriptedModel):
        def __init__(self) -> None:
            super().__init__(steps)
            self.requests: list[str] = []
            self.times: list[float] = []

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
        ) -> Any:
            del (
                model,
                tool_schemas,
                tool_choice,
                reasoning_effort,
                response_format,
                prompt_cache_key,
                timeout_s,
            )
            from morning_star_review.agent import runtime

            assert self.used < len(self.steps), f"model call {self.used + 1} has no step"
            step = self.steps[self.used]
            self.used += 1
            users = [m for m in messages if m.get("role") == "user"]
            self.requests.append(str(users[-1].get("content", "")) if users else "")
            if clock is not None:
                self.times.append(clock())
            if isinstance(step, str):
                raise failure(step)
            if isinstance(step, tuple):
                raise failure(step[0], step[1])
            return _step_to_reply(step, self.used, runtime)

    return FlakyModel()


class FakeTime:
    """A clock for the meter and a sleep that advances it.

    ``real`` makes every sleep also wait that many real seconds (an awaited hook that
    really sleeps); otherwise a sleep only yields to the event loop.
    """

    def __init__(self, real: float = 0.0) -> None:
        self.now = 1_000_000.0
        self.sleeps: list[float] = []
        self.real = real

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        import asyncio

        self.sleeps.append(seconds)
        await asyncio.sleep(self.real)
        self.now += seconds


@pytest.fixture
def fake_time(monkeypatch: pytest.MonkeyPatch) -> FakeTime:
    """Fake time for the runner's backoff and the hook's cooldown waits."""
    from morning_star_review.agent import hooks, runner

    ft = FakeTime()
    monkeypatch.setattr(runner, "_sleep", ft.sleep)
    monkeypatch.setattr(hooks, "_sleep", ft.sleep)
    return ft
