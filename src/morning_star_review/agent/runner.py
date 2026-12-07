"""Builds and runs the explorer, verifier and formatter agents (DESIGN 6.2, 6.7, ADDENDUM D).

One process runs one phase of one job directory:

- ``explore``: the explorer reads the PR with the five read-only tools and writes notes
  in the FINDING grammar. A rescue turn (tools closed) recovers notes when the budget
  ends the first turn early.
- ``verify``: the verifier checks merged candidates with the same tools and its own
  budget and writes VERDICT blocks. Candidates left without a verdict get one
  follow-up turn; any still missing count as ``uncertain`` downstream.
- ``format``: a tool-less formatter turns lossy notes into ``FormatterDraft`` or, for
  verifier notes, ``VerifyDraft`` (strict ``output_type``).

Both agents use ``Builtins.none()``, an explicit ``auto_compact_threshold`` and no
``reasoning_effort`` when the effort is ``default``.

Rate limits slow a phase down; only the run's limits, the cost cap or a fixed wait cap
end it:

- A turn that fails with a temporary model error runs again in the same session after a
  backoff (``ratelimit.backoff``: 15, 30, 60, 120, 180, 180, ... s, at least the
  provider's Retry-After). Rate limits and unavailable models (``ratelimit.RL_CODES``)
  are retried without a count limit, until the job's run limits (``RunLimits``), the
  cost cap or, without run limits, ``RL_FALLBACK_MAX_WAIT_S`` of waiting stop them.
  Lost streams and the like give up after ``TRANSIENT_MAX_STREAK`` failures in a row.
- When a full backoff would end too close to the run's stop, the runner makes one last,
  shorter wait that ends ``RETRY_MIN_TURN_SECONDS + FINAL_WAIT_MARGIN_S`` before the
  stop, so the retried turn still gets its time. One clock reading decides each wait,
  and the last wait is not checked against the stop a second time. A turn that the
  run's stop ends (no room for another wait, or interrupted at the stop) gets the stop
  reason ``RUN_DEADLINE_STOP``, so the review says the run's time limit ended the
  agent.
- Waiting pauses the phase clocks (``Meter.pause``), so a rate-limited explorer keeps
  its whole exploration time; refused calls do not use up model calls.
- A rate-limited agent that makes a wait extends the run's shared cooldown file of its
  model to the wait's end (a wait it does not make leaves the file alone); every agent
  process of the run waits it out before its next call of that model (``BudgetHook``).
- The SDK itself tries every call ``ratelimit.SDK_MAX_ATTEMPTS`` times and waits at most
  ``ratelimit.SDK_RETRY_AFTER_CAP_S`` per Retry-After, so long waits happen here, where
  the meter sees them.
- A running turn is polled (``_settled``) against an end that is re-read on every poll,
  so a pause moves it.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from morning_star_review.agent import hooks, jobio, prompts, ratelimit, runtime, tools
from morning_star_review.core.contract import (
    AgentJob,
    AgentRunResult,
    FormatterDraft,
    Usage,
    VerifyDraft,
)
from morning_star_review.core.notes import (
    is_placeholder_summary,
    parse_notes,
    parse_verdicts,
)
from morning_star_review.core.redact import redact
from morning_star_review.core.runclock import (
    RL_FALLBACK_MAX_WAIT_S,
    RUN_DEADLINE_STOP,
    format_wait,
)

__all__ = [
    "EXPLORER_NAME",
    "FORMATTER_NAME",
    "SMALL_DIFF_LINES",
    "VERIFIER_NAME",
    "build_explorer",
    "build_formatter",
    "build_verifier",
    "explore_complete",
    "normalize_finish_reason",
    "run_job",
    "verify_complete",
]

EXPLORER_NAME = "msreview-explorer"
VERIFIER_NAME = "msreview-verifier"
FORMATTER_NAME = "msreview-formatter"
QA_NAME = "msreview-qa"

FIRST_OUTPUT_TIMEOUT = 180.0
FORMATTER_FIRST_OUTPUT_TIMEOUT = 120.0
FORMATTER_TIMEOUT = 240.0
FORMATTER_MAX_ITERATIONS = 4
SETTLE_SECONDS = 30.0  # wait for an interrupted turn to end
SMALL_DIFF_LINES = 60  # a fully inlined diff this small may be reviewed without tools
MAX_ERROR_CHARS = 2000

# A turn that fails with a temporary model error (HTTP 429, an overloaded or unavailable
# provider, a lost stream) is run again in the same session, which keeps its context and
# the meter, after a backoff (``ratelimit.backoff``). The SDK has already retried the
# model call a few times. A retried turn needs RETRY_MIN_TURN_SECONDS before its end.
RETRY_MIN_TURN_SECONDS = 30.0
RETRY_CODES = ratelimit.TEMPORARY_CODES
POLL_SECONDS = 60.0  # a running turn is checked against its (moving) end this often
RESCUE_MARGIN_S = 30.0  # a rescue turn may finish its last call after the rescue window
RETRY_MESSAGE = (
    "The last model call failed with a temporary error. Continue the same task from "
    "where you stopped, and write your answer in the required format."
)

# Turn endings after which the model should get a rescue turn.
_EARLY_STOPS = frozenset({"skipped", "iteration_limit", "rejected", "output_limit"})

Phase = Literal["explore", "verify", "format", "qa"]


def _effort(job: AgentJob) -> str | None:
    return None if job.effort == "default" else job.effort


def _make_session(spec: runtime.AgentSpec, model: Any | None) -> runtime.ChatSession:
    if model is not None:
        return runtime.ChatSession(spec=spec, backend=model, _owns_backend=False)
    backend = runtime.MistralChatBackend(sdk_retry=spec.sdk_retry)
    return runtime.ChatSession(spec=spec, backend=backend, _owns_backend=True)


def build_explorer(
    job: AgentJob, *, sdk_retry: bool = True, prompt_cache_key: str | None = None
) -> runtime.AgentSpec:
    return runtime.AgentSpec(
        name=EXPLORER_NAME,
        model=job.model,
        instructions=prompts.explorer_instructions(
            job.variant, job.budgets.max_tool_calls, lens=job.lens
        ),
        tool_schemas=tools.TOOL_SCHEMAS,
        reasoning_effort=_effort(job),
        max_iterations=job.budgets.max_llm_calls + 4,
        first_output_timeout_seconds=FIRST_OUTPUT_TIMEOUT,
        auto_compact_threshold=job.budgets.auto_compact_threshold,
        prompt_cache_key=prompt_cache_key,
        sdk_retry=sdk_retry,
    )


def build_verifier(
    job: AgentJob, *, sdk_retry: bool = True, prompt_cache_key: str | None = None
) -> runtime.AgentSpec:
    return runtime.AgentSpec(
        name=VERIFIER_NAME,
        model=job.model,
        instructions=prompts.verifier_instructions(job.budgets.max_tool_calls),
        tool_schemas=tools.TOOL_SCHEMAS,
        reasoning_effort=_effort(job),
        max_iterations=job.budgets.max_llm_calls + 4,
        first_output_timeout_seconds=FIRST_OUTPUT_TIMEOUT,
        auto_compact_threshold=job.budgets.auto_compact_threshold,
        prompt_cache_key=prompt_cache_key,
        sdk_retry=sdk_retry,
    )


def build_qa(
    job: AgentJob, *, sdk_retry: bool = True, prompt_cache_key: str | None = None
) -> runtime.AgentSpec:
    return runtime.AgentSpec(
        name=QA_NAME,
        model=job.model,
        instructions=prompts.thread_qa_instructions(job.budgets.max_tool_calls),
        tool_schemas=tools.TOOL_SCHEMAS,
        reasoning_effort=_effort(job),
        max_iterations=job.budgets.max_llm_calls + 4,
        first_output_timeout_seconds=FIRST_OUTPUT_TIMEOUT,
        auto_compact_threshold=job.budgets.auto_compact_threshold,
        prompt_cache_key=prompt_cache_key,
        sdk_retry=sdk_retry,
    )


def build_formatter(
    job: AgentJob, *, sdk_retry: bool = True, prompt_cache_key: str | None = None
) -> runtime.AgentSpec:
    target: type[BaseModel] = FormatterDraft if job.format_target == "review" else VerifyDraft
    return runtime.AgentSpec(
        name=FORMATTER_NAME,
        model=job.model,
        instructions=(
            prompts.FORMATTER_REVIEW if job.format_target == "review" else prompts.FORMATTER_VERIFY
        ),
        tool_schemas=(),
        reasoning_effort=_effort(job),
        max_iterations=FORMATTER_MAX_ITERATIONS,
        first_output_timeout_seconds=FORMATTER_FIRST_OUTPUT_TIMEOUT,
        auto_compact_threshold=job.budgets.auto_compact_threshold,
        output_type=target,
        salvage_fn=salvage_json,
        prompt_cache_key=prompt_cache_key,
        sdk_retry=sdk_retry,
    )


# ------------------------------------------------------------------------ turn helpers


@dataclass
class _Turn:
    """What one ``session.run`` produced, reduced to what the runner needs."""

    kind: str  # Completed | Failed | Interrupted
    stop_reason: str | None
    text: str  # "" for early stops whose text is not model output
    error: str | None = None
    retryable: bool = False
    code: str | None = None  # the error code of a Failed turn
    retries: int = 0  # retries made after temporary model errors
    retry_after: float | None = None  # the provider's Retry-After of a Failed turn


def _reduce(state: runtime.TurnState) -> _Turn:
    if isinstance(state, runtime.TurnCompleted):
        stop = state.stop_reason
        text = "" if stop in ("skipped", "rejected") else state.text or ""
        return _Turn(kind="Completed", stop_reason=stop, text=text)
    if isinstance(state, runtime.TurnFailed):
        code = f"{state.code}: " if state.code else ""
        return _Turn(
            kind="Failed",
            stop_reason="failed",
            text="",
            error=f"{code}{state.message}",
            retryable=state.retryable,
            code=state.code,
            retry_after=state.retry_after,
        )
    return _Turn(kind="Interrupted", stop_reason=state.cause, text="")


End = Callable[[], float]  # an absolute epoch, read again on every poll


async def _settled(
    session: runtime.ChatSession,
    content: str,
    m: hooks.Meter,
    end: End,
    *,
    is_retry: bool = False,
) -> tuple[runtime.TurnState, bool]:
    """Run one turn until it finishes or ``end()`` elapses."""
    state = await session.run(content, m=m, end=end, is_retry=is_retry)
    timed_out = isinstance(state, runtime.TurnInterrupted)
    return state, timed_out


# ------------------------------------------------------------------------ retries

# Replaced in tests; the meter's clock decides the limits, this only waits.
_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


def _should_retry(turn: _Turn) -> bool:
    return turn.kind == "Failed" and turn.retryable and turn.code in RETRY_CODES


# The blocker of a retry that the run's stop leaves no room for (see ``_GaveUp``).
RUN_LIMIT_BLOCKER = "the run's time limit is reached"


@dataclass(frozen=True)
class _GaveUp:
    """Why a turn that failed with a temporary model error does not run again."""

    error: str  # the turn's error, with the reason
    run_limit: bool  # the run's stop ended the retries (stop reason RUN_DEADLINE_STOP)


def _retry_blocker(
    m: hooks.Meter,
    code: str | None,
    delay: float,
    end: End | None = None,
    *,
    now: float | None = None,
    final: bool = False,
) -> str | None:
    """Why the failed turn may not run again after ``delay`` seconds; ``None`` = it may.

    The wait pauses the phase clocks, so the turn's own end moves with it; the run's
    stop does not. ``end`` is an earlier end of the caller (the formatter's own window).
    ``now`` is the one clock reading the whole decision uses (default: read it here).
    ``final``: the wait was cut by ``_final_delay`` to end before the run's stop with a
    margin, so it is not checked against the stop again; only the phase's own end is.
    """
    with m.lock:
        s, b = m.state, m.budgets
        if now is None:
            now = m.clock()
        if (
            code in ratelimit.TRANSIENT_CODES
            and s.transient_streak >= ratelimit.TRANSIENT_MAX_STREAK
        ):
            return f"{s.transient_streak} failures in a row"
        own = m.call_end() if end is None else min(end(), m.call_end())
        stop = m.stop_epoch()
        if final:
            # The phase's own end moves with the wait; the stop was checked already.
            if now + RETRY_MIN_TURN_SECONDS > own:
                return "the phase deadline leaves no time for another attempt"
        else:
            limit = own + delay if stop is None else min(own + delay, stop)
            if now + delay + RETRY_MIN_TURN_SECONDS > limit:
                if stop is not None and limit >= stop:
                    return RUN_LIMIT_BLOCKER
                return "the phase deadline leaves no time for another attempt"
        if stop is None and s.rl_wait_seconds + delay > RL_FALLBACK_MAX_WAIT_S:
            minutes = RL_FALLBACK_MAX_WAIT_S / 60
            return f"the rate-limit waits reached their {minutes:.0f}-minute limit"
        if s.llm_calls >= s.llm_call_limit:
            return "the model-call limit is reached"
        pending = m.projected_next_call_cost() if s.pending_call else 0.0
        if s.cost_usd + pending + m.projected_next_call_cost() > b.max_cost_usd:
            return "the cost cap leaves no room for another attempt"
    return None


# The last shorter wait ends this long before it must (RETRY_MIN_TURN_SECONDS before the
# run's stop), so the retried turn's first call surely starts in time.
FINAL_WAIT_MARGIN_S = 5.0


def _final_delay(m: hooks.Meter, now: float, at_least: float = 0.0) -> float | None:
    """The one last, shorter wait before the run's stop, or ``None``.

    The wait ends ``RETRY_MIN_TURN_SECONDS + FINAL_WAIT_MARGIN_S`` before the stop, so
    the retried turn still gets its time. Only one such wait is made per job
    (``MeterState.rl_final_wait``). ``None`` when the job has no run limits, the last
    wait was made, no wait fits, or the wait would end before ``at_least`` seconds
    (the run's shared cooldown of the model, which the retry would wait out anyway).
    """
    stop = m.stop_epoch()
    if stop is None or m.state.rl_final_wait:
        return None
    room = stop - RETRY_MIN_TURN_SECONDS - FINAL_WAIT_MARGIN_S - now
    return room if room > 0.0 and room >= at_least else None


def _shared_wait(m: hooks.Meter, code: str | None, now: float) -> float:
    """Seconds until the run's shared cooldown of the model ends (rate limits only)."""
    if code not in ratelimit.RL_CODES or m.cooldown_path is None:
        return 0.0
    until = ratelimit.read_cooldown(m.cooldown_path, m.state.model, now=now)
    if until is None:
        return 0.0
    return max(0.0, min(until, m.wait_limit()) - now)


async def _wait_to_retry(
    m: hooks.Meter, turn: _Turn, retries: int, end: End | None = None
) -> _GaveUp | None:
    """Wait before retry ``retries + 1`` of a turn that failed with a temporary error.

    The provider's refusal is forgotten (not billed, not counted) and the time the SDK
    spent on it pauses the phase clocks, like the backoff itself. The wait is at least
    the backoff and lasts until the run's shared cooldown of the model ends. One clock
    reading decides it: a wait that would end too close to the run's stop becomes one
    last, shorter wait (``_final_delay``), which is not checked against the stop again.
    Only a wait that is made moves the shared cooldown (rate limits) to its end; a
    refused one leaves the file alone. Returns ``None`` after the wait, or why the turn
    must not run again.
    """
    refused = m.forget_refused_call() if turn.code in ratelimit.RL_CODES else 0.0
    m.pause(refused)
    streak = m.note_temporary_failure(turn.code)
    now = m.clock()  # the one reading this decision uses
    shared = _shared_wait(m, turn.code, now)
    delay = max(ratelimit.backoff(streak, turn.retry_after), shared)
    final = False
    blocker = _retry_blocker(m, turn.code, delay, end, now=now)
    if blocker == RUN_LIMIT_BLOCKER:
        last = _final_delay(m, now, at_least=shared)
        if last is not None:
            blocker = _retry_blocker(m, turn.code, last, end, now=now, final=True)
            delay, final = last, blocker is None
    if blocker is not None:
        plural = "retry" if retries == 1 else "retries"
        why = (
            f"gave up after {retries} {plural}: {blocker}" if retries else f"not retried: {blocker}"
        )
        hooks.log(f"temporary model error ({turn.code}); {why}")
        return _GaveUp(error=f"{turn.error} ({why})", run_limit=blocker == RUN_LIMIT_BLOCKER)
    if turn.code in ratelimit.RL_CODES and m.cooldown_path is not None:
        # The wait is made: other agents of the model wait until it ends, too.
        ratelimit.extend_cooldown(m.cooldown_path, m.state.model, now + delay, streak, now=now)
    last_note = ", the last wait before the run's time limit" if final else ""
    hooks.log(
        f"temporary model error ({turn.code}); waiting {delay:.0f}s{last_note} "
        f"(total waited {format_wait(m.state.rl_wait_seconds)})"
    )
    if final:
        m.note_final_wait()
    m.begin_wait(now + delay, turn.code)
    try:
        await _sleep(max(0.0, now + delay - m.clock()))
    finally:
        m.end_wait()
    return None


async def _settled_retrying(
    session: Any, content: str, m: hooks.Meter, end: End, own_end: End | None = None
) -> tuple[Any, bool, int, _GaveUp | None]:
    """``_settled``, run again in the same session after a temporary model error.

    The session keeps the context of the failed turn, so a retry only asks the model to
    continue. Returns the last turn's state, whether it timed out, the retries made and,
    when the retries gave up, why. ``own_end`` is the caller's own window for the retry
    check (the formatter's).
    """
    state, timed_out = await _settled(session, content, m, end)
    retries = 0
    while _should_retry(turn := _reduce(state)):
        gave_up = await _wait_to_retry(m, turn, retries, own_end)
        if gave_up is not None:
            return state, timed_out, retries, gave_up
        retries += 1
        state, timed_out = await _settled(session, RETRY_MESSAGE, m, end, is_retry=True)
    return state, timed_out, retries, None


def _at_run_stop(m: hooks.Meter) -> bool:
    stop = m.stop_epoch()
    return stop is not None and m.clock() >= stop


async def _run_turn_retrying(session: Any, content: str, m: hooks.Meter, end: End) -> _Turn:
    """One turn with retries (``_settled_retrying``), reduced; the error says why it gave up.

    A turn that the run's stop ended (the retries gave up for it, or the turn was
    interrupted at it) gets the stop reason ``RUN_DEADLINE_STOP``.
    """
    state, timed_out, retries, gave_up = await _settled_retrying(session, content, m, end)
    turn = _reduce(state)
    if timed_out and turn.kind in ("Interrupted", "Running", "Blocked"):
        turn.stop_reason = RUN_DEADLINE_STOP if _at_run_stop(m) else "timeout"
    if gave_up is not None:
        turn.error = gave_up.error
        if gave_up.run_limit:
            turn.stop_reason = RUN_DEADLINE_STOP
    turn.retries = retries
    return turn


# Usage.finish_reasons caps each entry at 20 characters and the list at 200 entries.
FINISH_REASON_MAX_CHARS = 20
MAX_FINISH_REASONS = 200
_ENUM_STYLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\.([A-Za-z_][A-Za-z0-9_]*)$")
_NOT_REASON_CHARS = re.compile(r"[^a-z0-9_]+")


def normalize_finish_reason(value: object) -> str:
    """A model call's finish reason as the contract stores it.

    The SDK reports ``stop``, ``tool_call``, ``length``, ``content_filter`` or
    ``other``. An enum member, or its ``FinishReason.STOP`` string form, becomes the
    lower-case value; other characters collapse to ``_``; an empty value becomes
    ``unknown``; anything longer than the contract's 20-character cap is cut, so an
    unexpected reason can never make a finished run fail validation.
    """
    raw = getattr(value, "value", value)
    text = "" if raw is None else str(raw).strip()
    enum_style = _ENUM_STYLE.match(text)
    if enum_style:
        text = enum_style.group(1)
    text = _NOT_REASON_CHARS.sub("_", text.lower()).strip("_")
    return text[:FINISH_REASON_MAX_CHARS].rstrip("_") or "unknown"


def _finish_reasons(m: hooks.Meter) -> list[str]:
    return [normalize_finish_reason(r) for r in m.state.finish_reasons][-MAX_FINISH_REASONS:]


def _usage(m: hooks.Meter) -> Usage:
    """The meter's usage with normalised finish reasons (see ``normalize_finish_reason``)."""
    data = m.usage().model_dump(mode="json")
    data["finish_reasons"] = _finish_reasons(m)
    return Usage.model_validate(data)


def _last_finish(m: hooks.Meter) -> str | None:
    reasons = _finish_reasons(m)
    return reasons[-1] if reasons else None


def _ended_normally(turn: _Turn, m: hooks.Meter) -> bool:
    return turn.kind == "Completed" and turn.stop_reason is None and _last_finish(m) == "stop"


def _changed_lines(job: AgentJob, job_dir: Path) -> int | None:
    """Added plus removed lines over all diff files, or ``None`` when one is unreadable."""
    total = 0
    for ref in job.changed_files:
        if not ref.diff_file:
            return None
        try:
            text = (job_dir / ref.diff_file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        total += sum(1 for line in text.splitlines() if _CHANGE_LINE.match(line))
    return total


# Rendered diff lines (DESIGN 7.3): "  121 + added" and "      - removed".
_CHANGE_LINE = re.compile(r"^\s*\d*\s[+-](?:\s|$)")


def explore_complete(
    *,
    ended_normally: bool,
    notes: str,
    tool_calls: int,
    small_diff: bool,
) -> bool:
    """DESIGN 6.6 plus hands-on lesson 1 (no placeholder or unsupported clean review)."""
    if not ended_normally or not notes.strip():
        return False
    parsed = parse_notes(notes)
    if not parsed.looks_complete:
        return False
    if tool_calls < 1 and not small_diff:
        return False
    return not (not parsed.findings and is_placeholder_summary(parsed.summary))


def _needs_explore_rescue(turn: _Turn) -> bool:
    if turn.kind == "Failed":
        return False  # a provider refusal repeats in the same session
    if turn.kind != "Completed" or turn.stop_reason in _EARLY_STOPS:
        return True
    if not turn.text.strip():
        return True
    parsed = parse_notes(turn.text)
    return not (parsed.marker_count or parsed.no_findings_declared or parsed.looks_complete)


def _partial_notes(files: jobio.JobFiles) -> str:
    """The last model text of an earlier call, used only when it holds FINDING blocks."""
    try:
        text = files.partial_notes.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text if parse_notes(text).marker_count else ""


@dataclass
class _Outcome:
    final: _Turn
    notes: str
    rescued: bool = False
    rescue_attempted: bool = False
    extra_exhausted: list[str] = field(default_factory=list)


def _exhausted(m: hooks.Meter, outcome: _Outcome) -> list[str]:
    reasons: list[str] = list(m.state.exhausted_by)
    for r in outcome.extra_exhausted:
        if r not in reasons:
            reasons.append(r)
    return reasons


def _state_of(turn: _Turn, ran: bool) -> Literal["Completed", "Failed", "Error", "NotRun"]:
    if not ran:
        return "NotRun"
    if turn.kind == "Completed":
        return "Completed"
    if turn.kind == "Failed":
        return "Failed"
    return "Error"


def _rescue_end(m: hooks.Meter) -> float:
    """End of a rescue turn: the rescue window (inside ``call_end``), plus a margin."""
    return m.call_end() + RESCUE_MARGIN_S


def _stop_reason_extras(turn: _Turn) -> list[str]:
    if turn.stop_reason == "iteration_limit":
        return ["iterations"]
    if turn.stop_reason == "output_limit":
        return ["length"]
    if turn.stop_reason in ("timeout", RUN_DEADLINE_STOP):
        return ["deadline"]
    return []


async def _explore_turns(
    spec: runtime.AgentSpec,
    job: AgentJob,
    prompt: str,
    m: hooks.Meter,
    model: Any | None,
) -> _Outcome:
    del job
    session = _make_session(spec, model)
    try:
        first = await _run_turn_retrying(session, prompt, m, m.call_end)
        out = _Outcome(final=first, notes=first.text, extra_exhausted=_stop_reason_extras(first))
        if _needs_explore_rescue(first) and m.can_afford_rescue():
            m.start_rescue()
            early = first.kind != "Completed" or first.stop_reason in _EARLY_STOPS
            if first.stop_reason == "output_limit":
                message = prompts.RESCUE_EXPLORE_SHORT
            elif early:
                message = prompts.RESCUE_EXPLORE
            else:
                message = prompts.RESCUE_EXPLORE_FORMAT
            out.rescue_attempted = early
            second = await _run_turn_retrying(session, message, m, lambda: _rescue_end(m))
            out.extra_exhausted += _stop_reason_extras(second)
            if second.text.strip():
                out.notes = second.text
            out.final = second
            out.rescued = True
        return out
    finally:
        await session.aclose()


async def _explore(
    job: AgentJob, files: jobio.JobFiles, prompt: str, model: Any | None
) -> AgentRunResult:
    ctx = tools.configure(job, files.job_dir, files.coverage)
    m = hooks.meter()
    cache_key = runtime.make_prompt_cache_key("explore", job.model, job.merge_base_sha)
    spec = build_explorer(job, sdk_retry=model is None, prompt_cache_key=cache_key)
    m.reset_context(len(prompt) + len(spec.instructions or ""))
    calls_before = m.calls_attempted()
    out = await _explore_turns(spec, job, prompt, m, model)
    ran = m.calls_attempted() > calls_before
    notes = out.notes
    if not notes.strip():
        notes = _partial_notes(files)
    exhausted = _exhausted(m, out)
    ended = _ended_normally(out.final, m)
    changed = _changed_lines(job, files.job_dir)
    small = changed is not None and changed <= SMALL_DIFF_LINES
    complete = explore_complete(
        ended_normally=ended, notes=notes, tool_calls=m.state.tool_calls, small_diff=small
    )
    budget_exhausted = bool(exhausted) or out.rescue_attempted
    return AgentRunResult(
        phase="explore",
        state=_state_of(out.final, ran),
        stop_reason=out.final.stop_reason,
        notes=notes or None,
        rescued=out.rescued,
        complete=complete,
        budget_exhausted=budget_exhausted,
        exhausted_by=exhausted,
        opened_paths=list(ctx.opened),
        usage=_usage(m),
        error=_clean_error(out.final.error),
    )


def _clean_error(error: str | None) -> str | None:
    if not error:
        return None
    key = os.environ.get("MISTRAL_API_KEY", "")
    return redact(error, [key] if key else None)[:MAX_ERROR_CHARS]


# ------------------------------------------------------------------------ verify


def _candidate_ids(files: jobio.JobFiles, prompt: str) -> tuple[list[str], bool]:
    """Ids to verify and whether they came from ``candidates.json``."""
    candidates = jobio.load_candidates(files.job_dir)
    if candidates is not None:
        return [c.candidate_id for c in candidates], True
    return jobio.candidate_ids_from_prompt(prompt), False


def verify_complete(
    *, ended_normally: bool, notes: str, ids: Sequence[str], tool_calls: int
) -> bool:
    """Every candidate has a verdict, blocks are closed, and the verifier read code."""
    if not ended_normally or not notes.strip():
        return False
    parsed = parse_verdicts(notes, ids or None)
    if parsed.unparsed:
        return False
    # Models often drop END VERDICT; the parser handles that, and the final
    # VERIFY COMPLETE line still shows the answer was not cut off.
    if not parsed.closed_blocks and not parsed.sentinel:
        return False
    if ids:
        return not parsed.missing(ids) and tool_calls >= 1
    return parsed.sentinel


def _join(*texts: str) -> str:
    return "\n\n".join(t.strip() for t in texts if t.strip())


async def _verify_turns(
    spec: runtime.AgentSpec,
    prompt: str,
    ids: list[str],
    m: hooks.Meter,
    model: Any | None,
) -> _Outcome:
    session = _make_session(spec, model)
    try:
        first = await _run_turn_retrying(session, prompt, m, m.call_end)
        out = _Outcome(final=first, notes=first.text, extra_exhausted=_stop_reason_extras(first))
        if first.kind == "Failed":
            return out
        missing = parse_verdicts(first.text, ids or None).missing(ids) if ids else []
        early = first.kind != "Completed" or first.stop_reason in _EARLY_STOPS
        if (early or missing or not first.text.strip()) and m.can_afford_rescue():
            m.start_rescue()
            if early or not first.text.strip():
                message = prompts.rescue_verify(missing or ids)
            else:
                message = prompts.verify_missing_message(missing)
            out.rescue_attempted = early
            second = await _run_turn_retrying(session, message, m, lambda: _rescue_end(m))
            out.extra_exhausted += _stop_reason_extras(second)
            out.notes = _join(out.notes, second.text)
            out.final = second
            out.rescued = True
        return out
    finally:
        await session.aclose()


async def _verify(
    job: AgentJob, files: jobio.JobFiles, prompt: str, model: Any | None
) -> AgentRunResult:
    ctx = tools.configure(job, files.job_dir, files.coverage)
    m = hooks.meter()
    ids, from_file = _candidate_ids(files, prompt)
    if from_file and not ids:  # nothing to check: no model call
        return AgentRunResult(
            phase="verify",
            state="Completed",
            stop_reason=None,
            notes="VERIFY COMPLETE",
            complete=True,
            usage=_usage(m),
        )
    cache_key = runtime.make_prompt_cache_key("verify", job.model, job.merge_base_sha)
    spec = build_verifier(job, sdk_retry=model is None, prompt_cache_key=cache_key)
    m.reset_context(len(prompt) + len(spec.instructions or ""))
    calls_before = m.calls_attempted()
    out = await _verify_turns(spec, prompt, ids, m, model)
    ran = m.calls_attempted() > calls_before
    exhausted = _exhausted(m, out)
    complete = verify_complete(
        ended_normally=_ended_normally(out.final, m),
        notes=out.notes,
        ids=ids,
        tool_calls=m.state.tool_calls,
    )
    return AgentRunResult(
        phase="verify",
        state=_state_of(out.final, ran),
        stop_reason=out.final.stop_reason,
        notes=out.notes or None,
        rescued=out.rescued,
        complete=complete,
        budget_exhausted=bool(exhausted) or out.rescue_attempted,
        exhausted_by=exhausted,
        opened_paths=list(ctx.opened),
        usage=_usage(m),
        error=_clean_error(out.final.error),
    )


# ------------------------------------------------------------------------ format

_FENCE = re.compile(r"^\s*```[A-Za-z0-9_-]*\s*\n(.*?)\n\s*```\s*$", re.S)
_MAX_JSON_STARTS = 50  # "{" positions tried when salvaging JSON from prose


def salvage_json(raw: Any, target: type[BaseModel]) -> BaseModel | None:
    """Recover a draft from an answer that failed validation only because of its wrapping.

    Handles a fenced ```json block and leading or trailing prose around the first
    complete JSON object (hands-on lesson 8).
    """
    if isinstance(raw, dict):
        candidates: list[Any] = [raw]
    elif isinstance(raw, str):
        text = raw.strip()
        fenced = _FENCE.match(text)
        if fenced:
            text = fenced.group(1)
        candidates = []
        decoder = json.JSONDecoder()
        start = text.find("{")
        # Prose before the JSON may hold braces of its own ("the {path} field ..."):
        # take the first position where a complete JSON object decodes.
        for _ in range(_MAX_JSON_STARTS):
            if start < 0:
                break
            try:
                obj, _end = decoder.raw_decode(text, start)
            except ValueError:
                start = text.find("{", start + 1)
                continue
            candidates.append(obj)
            break
    else:
        return None
    for obj in candidates:
        try:
            return target.model_validate(obj)
        except ValidationError:
            continue
    return None


def _draft_of(
    state: runtime.TurnState, target: type[BaseModel]
) -> tuple[BaseModel | None, str | None]:
    """The validated draft of a formatter turn (or ``None``) and why it is missing."""
    if not isinstance(state, runtime.TurnCompleted):
        return None, None
    output = state.output
    if isinstance(output, target):
        return output, None
    if isinstance(output, runtime.InvalidOutput):
        draft = salvage_json(output.raw, target)
        return draft, None if draft is not None else f"invalid output: {output.error}"
    if isinstance(output, str):
        return salvage_json(output, target), None
    return None, None


def _finding_count(draft: BaseModel | None) -> int:
    return len(draft.findings) if isinstance(draft, FormatterDraft) else 0


@dataclass
class _FormatOutcome:
    state: runtime.TurnState
    draft: BaseModel | None
    error: str | None
    retried: bool = False
    run_limit: bool = False  # the retries gave up at the run's stop


def _formatter_end(m: hooks.Meter, timeout: float) -> End:
    """The formatter's window: ``timeout`` from now plus the time paused for rate limits
    since, never after the run's stop."""
    start = m.clock()
    paused_before = m.state.rl_wait_seconds

    def end() -> float:
        own = start + timeout + max(0.0, m.state.rl_wait_seconds - paused_before)
        stop = m.stop_epoch()
        return own if stop is None else min(own, stop)

    return end


async def _format_turns(
    spec: runtime.AgentSpec,
    message: str,
    target: type[BaseModel],
    expected_findings: int,
    timeout: float,
    m: hooks.Meter,
    model: Any | None,
) -> _FormatOutcome:
    """One formatter turn, plus one retry when it dropped FINDING blocks (lesson 4).

    A turn that fails with a temporary model error is retried first, within the
    formatter's window (``_formatter_end``: rate-limit waits extend it).
    """
    end = _formatter_end(m, timeout)
    session = _make_session(spec, model)
    try:
        state, _, _, gave_up = await _settled_retrying(session, message, m, end, end)
        draft, error = _draft_of(state, target)
        out = _FormatOutcome(
            state=state,
            draft=draft,
            error=error or (gave_up.error if gave_up is not None else None),
            run_limit=gave_up is not None and gave_up.run_limit,
        )
        got = _finding_count(draft)
        remaining = end() - m.clock()
        if draft is not None and got < expected_findings and remaining >= 20.0:
            out.retried = True
            retry = prompts.formatter_dropped(expected_findings, got)
            state2, _ = await _settled(session, retry, m, end)
            draft2, _error2 = _draft_of(state2, target)
            if draft2 is not None and _finding_count(draft2) > got:
                out.state, out.draft = state2, draft2
        return out
    finally:
        await session.aclose()


async def _format(
    job: AgentJob, files: jobio.JobFiles, notes: str, model: Any | None
) -> AgentRunResult:
    m = hooks.meter()
    ids: list[str] | None = None
    expected = 0
    if job.format_target == "verify":
        candidates = jobio.load_candidates(files.job_dir)
        ids = [c.candidate_id for c in candidates] if candidates is not None else None
    else:
        expected = parse_notes(notes).marker_count
    target: type[BaseModel] = FormatterDraft if job.format_target == "review" else VerifyDraft
    spec = build_formatter(job, sdk_retry=model is None)
    message = prompts.formatter_message(notes, ids)
    m.reset_context(len(message) + len(spec.instructions or ""))
    calls_before = m.calls_attempted()
    timeout = min(FORMATTER_TIMEOUT, max(30.0, float(m.budgets.explore_seconds)))
    out = await _format_turns(spec, message, target, expected, timeout, m, model)
    state, draft, error = out.state, out.draft, out.error
    ran = m.calls_attempted() > calls_before
    result_state: Literal["Completed", "Failed", "InvalidOutput", "Error", "NotRun"]
    stop_reason: str | None = None
    if isinstance(state, runtime.TurnCompleted):
        stop_reason = state.stop_reason
        if draft is not None:
            result_state = "Completed"
        elif not ran:
            result_state = "NotRun"
        elif isinstance(state.output, runtime.InvalidOutput):
            result_state = "InvalidOutput"
        else:
            result_state = "Failed"
            error = error or f"no answer (stop reason: {stop_reason})"
    else:
        reduced = _reduce(state)
        stop_reason = RUN_DEADLINE_STOP if out.run_limit else reduced.stop_reason
        result_state = "NotRun" if not ran else ("Failed" if reduced.kind == "Failed" else "Error")
        error = error or reduced.error or f"turn ended as {reduced.kind}"
    return AgentRunResult(
        phase="format",
        state=result_state,
        stop_reason=stop_reason,
        draft=draft.model_dump(mode="json") if draft is not None else None,
        rescued=out.retried,
        complete=draft is not None,
        budget_exhausted=bool(m.state.exhausted_by),
        exhausted_by=list(m.state.exhausted_by),
        usage=_usage(m),
        error=_clean_error(error),
    )


async def _qa(
    job: AgentJob, files: jobio.JobFiles, prompt: str, model: Any | None
) -> AgentRunResult:
    ctx = tools.configure(job, files.job_dir, files.coverage)
    m = hooks.meter()
    cache_key = runtime.make_prompt_cache_key("qa", job.model, job.merge_base_sha)
    spec = build_qa(job, sdk_retry=model is None, prompt_cache_key=cache_key)
    m.reset_context(len(prompt) + len(spec.instructions or ""))
    calls_before = m.calls_attempted()
    session = _make_session(spec, model)
    try:
        turn = await _run_turn_retrying(session, prompt, m, m.call_end)
    finally:
        await session.aclose()
    ran = m.calls_attempted() > calls_before
    notes = turn.text.strip()
    ended = _ended_normally(turn, m)
    exhausted: list[str] = list(m.state.exhausted_by)
    for r in _stop_reason_extras(turn):
        if r not in exhausted:
            exhausted.append(r)
    return AgentRunResult(
        phase="qa",
        state=_state_of(turn, ran),
        stop_reason=turn.stop_reason,
        notes=notes or None,
        rescued=False,
        complete=ended and bool(notes),
        budget_exhausted=bool(exhausted),
        exhausted_by=exhausted,
        opened_paths=list(ctx.opened),
        usage=_usage(m),
        error=_clean_error(turn.error),
    )


# ------------------------------------------------------------------------ entry


_FINAL_ERRORS: tuple[type[BaseException], ...] = (runtime.CompletionError,)


def _error_result(phase: Phase, m: hooks.Meter, exc: BaseException) -> AgentRunResult:
    return AgentRunResult(
        phase=phase,
        state="Error",
        stop_reason="error",
        usage=_usage(m),
        exhausted_by=list(m.state.exhausted_by),
        error=_clean_error(f"{type(exc).__name__}: {exc}"),
    )


async def run_job(
    phase: Phase,
    job_dir: str | Path,
    *,
    model: Any | None = None,
    clock: Any = time.time,
) -> AgentRunResult:
    """Run one phase of a job directory and write ``result.json``.

    ``model`` replaces the real model (an ``agents.testing.ScriptedModel`` in tests).
    Raises ``jobio.InvalidJob`` for jobs that cannot run; other exceptions are crashes
    that the launcher may retry (``meter.json`` keeps the counts).
    """
    job, files = jobio.load_job(job_dir, phase)
    text = jobio.read_input(job, files)
    m = hooks.Meter.start(
        phase=phase,
        model=job.model,
        budgets=job.budgets,
        price_in_per_m=job.price_in_per_m,
        price_out_per_m=job.price_out_per_m,
        price_cached_in_per_m=job.price_cached_in_per_m,
        path=files.meter,
        clock=clock,
        limits=job.run_limits,
        cooldown_path=Path(job.cooldown_path) if job.cooldown_path else None,
    )
    hooks.install_meter(m)
    if phase in ("explore", "verify", "qa"):
        m.on_text = lambda t: jobio.write_partial_notes(files, t)
    hooks.log(
        f"{phase} start: model={job.model} effort={job.effort} run={m.state.runs}{_limits_text(m)}"
    )
    try:
        if phase == "explore":
            result = await _explore(job, files, text, model)
        elif phase == "verify":
            result = await _verify(job, files, text, model)
        elif phase == "qa":
            result = await _qa(job, files, text, model)
        else:
            result = await _format(job, files, text, model)
    except _FINAL_ERRORS as exc:
        result = _error_result(phase, m, exc)
    finally:
        m.save()
    jobio.write_result(files, result)
    u = result.usage
    hooks.log(
        f"{phase} done: state={result.state} stop={result.stop_reason} "
        f"complete={result.complete} llm_calls={u.llm_calls} tool_calls={u.tool_calls} "
        f"in={u.input_tokens} out={u.output_tokens} cost=${u.cost_usd:.4f} seconds={u.seconds:.1f}"
        f" rl_waits={u.rate_limit_waits} rl_wait={u.rate_limit_wait_seconds:.0f}s"
    )
    return result


def _limits_text(m: hooks.Meter) -> str:
    """`` run limits: tools close in 12.5 min, stop in 17.5 min`` (empty without limits)."""
    if m.limits is None:
        return ""
    now = m.clock()
    tools_min = (m.limits.wind_down_epoch - now) / 60
    stop_min = (m.limits.stop_epoch - now) / 60
    return f" run limits: tools close in {tools_min:.1f} min, stop in {stop_min:.1f} min"
