"""Helpers shared by the activities: error conversion, run-directory files, agent jobs.

Nothing here is an activity. Activities call ``guard`` first, then do their work inside
``activity_errors()`` so that a non-retryable error reaches Temporal as a
non-retryable ``ApplicationError`` (local in-process runs see the raw exception).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel, TypeAdapter

from morning_star_review.core.contract import (
    AgentBudgets,
    AgentJob,
    AgentPhase,
    AgentRunResult,
    AgentState,
    ChangedFileRef,
    ExhaustReason,
    ModelRole,
    ResolvedBudgets,
    ResolvedRoles,
    Role,
    RunLimits,
    Usage,
)
from morning_star_review.core.errors import (
    MsreviewError,
    MsreviewRunDirMissing,
    MsreviewTooLarge,
    for_activity,
)
from morning_star_review.core.guard import heartbeat
from morning_star_review.core.jsonio import read_bytes, write_json_atomic
from morning_star_review.core.models import cached_price, price
from morning_star_review.core.naming import slug
from morning_star_review.core.runclock import RUN_DEADLINE_STOP

__all__ = [
    "CHANGED_FILES_JSON",
    "HEARTBEAT_EVERY",
    "JOB_JSON",
    "RELATED_JSON",
    "STARTED_FILE",
    "activity_errors",
    "agent_budgets",
    "agent_job",
    "agent_line",
    "agent_state",
    "blocking",
    "cap_bytes",
    "cap_paths",
    "cost_share",
    "deadline_run_result",
    "exhaust_reasons",
    "head_text_reader",
    "job_dir_name",
    "launch_timeout",
    "link_diffs",
    "load_changed_files",
    "mark_started",
    "meter_epoch",
    "meter_float",
    "meter_usage",
    "progress",
    "read_coverage",
    "read_meter",
    "read_partial_notes",
    "require_dir",
    "started_epoch",
    "usage_for",
    "write_changed_files",
]

HEARTBEAT_EVERY = 15.0  # seconds; every heartbeat timeout is 60 s
CHANGED_FILES_JSON = "changed_files.json"  # ChangedFileRef list, diff_file relative to run_dir
RELATED_JSON = "related.json"  # related definitions (ADDENDUM H), reused by the verifier
STARTED_FILE = "started_at"  # epoch seconds of the first fetch_pr attempt

# Share of the run's max_cost_usd kept for formatter calls (cheap, at most a few per run)
# and for the verifier; the explorers split the rest equally.
FORMATTER_COST_SHARE = 0.05
VERIFIER_COST_SHARE = 0.20

HEAD_FILE_MAX_BYTES = 2 * 1024 * 1024  # finalize/merge read head files up to this size

_CHANGED = TypeAdapter(list[ChangedFileRef])
_SAFE_JOB_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")


@contextmanager
def activity_errors() -> Iterator[None]:
    """Re-raise a non-retryable ``MsreviewError`` as Temporal expects (see ``for_activity``)."""
    try:
        yield
    except Exception as exc:
        converted = for_activity(exc)
        if converted is exc:
            raise
        raise converted from exc


# What the snapshot and the prepared plan may take together. Both travel in the inputs
# of explore, verify and finalize, and Temporal refuses a payload over ~2 MB: then the
# *workflow task* fails in a loop until the deadline and report_failure never runs.
# Over this budget, a non-retryable error reaches report_failure instead (PL-2).
PAYLOAD_BUDGET_BYTES = 1_400_000


def check_payload_budget(*models: BaseModel) -> None:
    """Raise ``MsreviewTooLarge`` when ``models`` serialise to more than the budget."""
    size = sum(len(m.model_dump_json().encode("utf-8")) for m in models)
    if size > PAYLOAD_BUDGET_BYTES:
        raise MsreviewTooLarge(
            f"the pull request is too large to review here: its file list takes "
            f"{size / 1e6:.1f} MB, more than the {PAYLOAD_BUDGET_BYTES / 1e6:.1f} MB a "
            "workflow step can carry (too many changed files or very long paths)"
        )


def progress(line: str) -> None:
    """One progress line on stderr (``msreview: ...`` / ``msreview agent: ...``).

    The worker runs inside the driver process, so these reach the user's terminal and
    the eval script. They never carry prompts, notes or secrets.
    """
    print(line, file=sys.stderr, flush=True)


def require_dir(path: str | Path) -> Path:
    """``path`` as a directory; ``MsreviewRunDirMissing`` (non-retryable) if it is gone."""
    p = Path(path)
    if not p.is_dir():
        raise MsreviewRunDirMissing(f"run directory is missing: {p.name}")
    return p


async def blocking[T](
    fn: Callable[[], T], details: dict[str, Any], every: float = HEARTBEAT_EVERY
) -> T:
    """Run blocking ``fn`` in a thread and heartbeat from the event loop meanwhile.

    Temporal's heartbeat must be called on the event loop thread, so a blocking call
    (git, file scans) cannot heartbeat by itself.
    """
    task = asyncio.ensure_future(asyncio.to_thread(fn))
    while True:
        done, _ = await asyncio.wait({task}, timeout=every)
        if done:
            return task.result()
        heartbeat(details)


def job_dir_name(prefix: str, model: str) -> str:
    """``<prefix>-<model>`` for a job directory; odd model ids get a slug plus a hash."""
    name = f"{prefix}-{model}"
    if _SAFE_JOB_NAME.match(name):
        return name
    digest = hashlib.sha256(model.encode("utf-8")).hexdigest()[:8]
    return f"{prefix}-{slug(model)[:48] or 'model'}-{digest}"


def cost_share(roles: ResolvedRoles, total: float, role: Role) -> float:
    """Part of the run's ``max_cost_usd`` one agent job of ``role`` may spend."""
    formatter = total * FORMATTER_COST_SHARE
    verifier = total * VERIFIER_COST_SHARE if roles.verify_enabled else 0.0
    explorers = len(roles.explorers)
    if role == "verifier":
        return max(verifier, 0.01)
    if role == "formatter":
        # One formatter job per explorer at most, plus one for the verifier.
        return max(formatter / (explorers + (1 if roles.verify_enabled else 0)), 0.01)
    return max((total - formatter - verifier) / explorers, 0.01)


def agent_budgets(
    b: ResolvedBudgets,
    *,
    max_tool_calls: int,
    seconds: int,
    max_cost_usd: float,
) -> AgentBudgets:
    """Agent budgets for one explore or verify job."""
    return AgentBudgets(
        max_tool_calls=max_tool_calls,
        max_llm_calls=b.max_llm_calls,
        grace_llm_calls=b.grace_llm_calls,
        explore_seconds=seconds,
        grace_seconds=b.grace_seconds,
        rescue_seconds=b.rescue_seconds,
        max_context_tokens=b.max_context_tokens,
        auto_compact_threshold=b.auto_compact_threshold,
        max_tool_output_chars=b.max_tool_output_chars,
        max_cost_usd=max_cost_usd,
    )


def write_changed_files(run_dir: Path, refs: Sequence[ChangedFileRef]) -> None:
    write_json_atomic(run_dir / CHANGED_FILES_JSON, [r.model_dump(mode="json") for r in refs])


def load_changed_files(run_dir: Path) -> list[ChangedFileRef]:
    return _CHANGED.validate_json(read_bytes(run_dir / CHANGED_FILES_JSON))


def link_diffs(run_dir: Path, job_dir: Path, refs: Sequence[ChangedFileRef]) -> None:
    """Make every rendered diff available inside ``job_dir`` at the same relative path.

    The agent's ``show_file_diff`` only reads files inside its job directory (symlinks
    are resolved and refused), so each job gets hard links, or copies where the file
    system has no hard links.
    """
    for ref in refs:
        if not ref.diff_file:
            continue
        src = run_dir / ref.diff_file
        dst = job_dir / ref.diff_file
        if dst.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(src, dst)
        except OSError:
            shutil.copyfile(src, dst)


def _inside(root: Path, rel: str) -> Path | None:
    if not rel or "\x00" in rel or rel.startswith("/"):
        return None
    parts = Path(rel).parts
    if ".." in parts or (parts and parts[0] == ".git"):
        return None
    full = Path(os.path.realpath(root / rel))
    if root not in full.parents:
        return None
    return full


def head_text_reader(repo_dir: str | Path) -> Callable[[str], list[str] | None]:
    """``head_text(path)`` for ``review``: head lines of a file in the checkout.

    Confined to ``repo_dir`` (no ``..``, no ``.git``, symlinks resolved and checked);
    missing, binary or oversized files give ``None``.
    """
    root = Path(os.path.realpath(repo_dir))
    cache: dict[str, list[str] | None] = {}

    def head_text(path: str) -> list[str] | None:
        if path in cache:
            return cache[path]
        lines: list[str] | None = None
        full = _inside(root, path)
        if full is not None and full.is_file():
            try:
                if full.stat().st_size <= HEAD_FILE_MAX_BYTES:
                    data = full.read_bytes()
                    if b"\x00" not in data[:8192]:
                        lines = data.decode("utf-8", "replace").splitlines()
            except OSError:
                lines = None
        cache[path] = lines
        return lines

    return head_text


def started_epoch(run_dir: Path) -> float | None:
    """Epoch of the first ``fetch_pr`` attempt (for the duration in the run details)."""
    try:
        return float((run_dir / STARTED_FILE).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def mark_started(run_dir: Path) -> None:
    """Record the start time once (a retried ``fetch_pr`` keeps the first value)."""
    path = run_dir / STARTED_FILE
    if not path.exists():
        path.write_text(f"{time.time():.3f}\n", encoding="utf-8")


JOB_JSON = "job.json"
_EXHAUST_REASONS: frozenset[str] = frozenset(
    {"tool_calls", "deadline", "context", "cost", "iterations", "length"}
)


def agent_job(
    *,
    phase: AgentPhase,
    execution_id: str,
    repo_dir: str,
    head_sha: str,
    merge_base_sha: str,
    input_path: Path,
    input_sha256: str,
    variant: Literal["full", "incremental"],
    role: ModelRole,
    budgets: AgentBudgets,
    changed_files: Sequence[ChangedFileRef],
    format_target: Literal["review", "verify"] = "review",
    run_limits: RunLimits | None = None,
    cooldown_path: Path | None = None,
) -> AgentJob:
    """An ``AgentJob`` whose runner files live in the job directory itself.

    ``run_limits`` are the run-level limits of the job's phase (``RunClock.limits``);
    ``cooldown_path`` is the run's shared cooldown file of the job's model.
    """
    price_in, price_out = price(role.model)
    price_cached = cached_price(role.model)
    return AgentJob(
        phase=phase,
        execution_id=execution_id,
        repo_dir=repo_dir,
        head_sha=head_sha,
        merge_base_sha=merge_base_sha,
        input_path=str(input_path),
        input_sha256=input_sha256,
        variant=variant,
        model=role.model,
        effort=role.effort,
        budgets=budgets,
        price_in_per_m=price_in,
        price_out_per_m=price_out,
        price_cached_in_per_m=price_cached,
        changed_files=list(changed_files),
        meter_path="meter.json",
        coverage_path="coverage.json",
        result_path="result.json",
        partial_notes_path="notes.partial.txt",
        format_target=format_target,
        run_limits=run_limits,
        cooldown_path=str(cooldown_path) if cooldown_path is not None else None,
        lens=role.lens if phase == "explore" else None,
    )


def launch_timeout(budgets: AgentBudgets) -> float:
    """Base wall-clock allowance for the agent process (seconds).

    The runner's own budget (explore + grace + rescue) plus room for process start and
    the SDK's interrupt settling. The launcher extends it by the time the agent spent
    waiting on rate limits (its clocks pause meanwhile), up to the job's run limits
    (``agent_launcher.run_agent``). The activity timeouts sit above every allowed
    deadline, so they no longer cap it.
    """
    wanted = budgets.explore_seconds + budgets.grace_seconds + budgets.rescue_seconds + 90
    return float(max(60, wanted))


def exhaust_reasons(values: Sequence[str]) -> list[ExhaustReason]:
    out: list[ExhaustReason] = []
    for v in values:
        if v in _EXHAUST_REASONS and v not in out:
            out.append(cast(ExhaustReason, v))
    return out


def agent_state(state: str) -> AgentState:
    """Explore/verify state for the payload (``InvalidOutput`` only exists for format)."""
    if state in ("Completed", "Failed", "Error", "NotRun"):
        return cast(AgentState, state)
    return "Failed"


def usage_for(usage: Usage, model: str) -> Usage:
    """``usage`` attributed to ``model`` (the job's model, whatever the runner wrote)."""
    return Usage.model_validate({**usage.model_dump(mode="json"), "model": model})


def cap_bytes(text: str, max_chars: int, max_bytes: int) -> tuple[str, bool]:
    """``text`` cut to ``max_chars`` characters and ``max_bytes`` UTF-8 bytes (head kept)."""
    out = text[:max_chars]
    data = out.encode("utf-8", "surrogatepass")
    if len(data) > max_bytes:
        out = data[:max_bytes].decode("utf-8", "ignore")
    return out, out != text


def cap_paths(paths: Sequence[str], known: set[str], max_items: int, max_bytes: int) -> list[str]:
    """Known paths only, deduplicated, at most ``max_items`` and ``max_bytes`` in total."""
    out: list[str] = []
    seen: set[str] = set()
    total = 0
    for p in paths:
        if p in seen or p not in known:
            continue
        total += len(p.encode("utf-8", "surrogatepass")) + 4
        if len(out) >= max_items or total > max_bytes:
            break
        seen.add(p)
        out.append(p)
    return out


def read_partial_notes(job_dir: Path, max_bytes: int = 1024 * 1024) -> str:
    """``notes.partial.txt`` of an agent job (empty when absent)."""
    try:
        return read_bytes(job_dir / "notes.partial.txt", max_bytes=max_bytes).decode(
            "utf-8", "replace"
        )
    except (MsreviewError, ValueError):
        return ""


def agent_line(
    phase: str,
    model: str,
    *,
    complete: bool,
    rescued: bool,
    budget_exhausted: bool,
    exhausted_by: Sequence[str],
    stop_reason: str | None,
    state: str,
    rl_wait: float = 0.0,
) -> str:
    """The ``msreview agent:`` progress line (space-separated ``key=value`` pairs).

    ``rl_wait`` is the time the agent waited on rate limits (whole seconds).
    """
    reasons = ",".join(exhausted_by) or "-"
    stop = re.sub(r"\s+", "_", stop_reason or "-")[:60]
    waited = round(rl_wait) if math.isfinite(rl_wait) and rl_wait > 0 else 0
    return (
        f"msreview agent: phase={phase} model={model} state={state} complete={complete} "
        f"rescued={rescued} budget_exhausted={budget_exhausted} exhausted_by={reasons} "
        f"stop_reason={stop} rl_wait={waited}"
    )


# ------------------------------------------------------------------------ meter.json

METER_JSON = "meter.json"  # the agent's meter, in the job directory
METER_MAX_BYTES = 256 * 1024
_METER_INTS = (
    "llm_calls",
    "tool_calls",
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_tokens",
)


def read_meter(job_dir: Path) -> dict[str, Any] | None:
    """The raw ``meter.json`` of an agent job; None when missing, too large or unusable.

    Bounded read (``METER_MAX_BYTES``, no symlinks). The file is written by our own
    runner, but every value is still checked by the reader that uses it.
    """
    path = job_dir / METER_JSON
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > METER_MAX_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def meter_float(data: dict[str, Any], key: str) -> float:
    """``data[key]`` as a finite non-negative number, else 0.0 (booleans do not count)."""
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    number = float(value)
    return number if math.isfinite(number) and number >= 0 else 0.0


def meter_epoch(data: dict[str, Any], key: str) -> float | None:
    """``data[key]`` as a finite positive epoch, else None."""
    number = meter_float(data, key)
    return number if number > 0 else None


def meter_usage(job_dir: Path, model: str) -> Usage | None:
    """Usage of an agent job from its ``meter.json``, attributed to ``model``.

    For a job whose process was stopped before it wrote ``result.json``: the meter
    still counts every model call made and every rate-limit wait sat out. Same rules
    as the driver's meter parser; None when the meter is missing or unusable.
    """
    data = read_meter(job_dir)
    if data is None:
        return None
    counts = {k: data[k] for k in _METER_INTS if type(data.get(k)) is int and data[k] >= 0}
    waits = data.get("rl_waits")
    reasons = data.get("finish_reasons")
    try:
        return Usage(
            model=model,
            **counts,
            cost_usd=round(meter_float(data, "cost_usd"), 6),
            seconds=round(meter_float(data, "seconds"), 3),
            finish_reasons=[str(r)[:20] for r in reasons][-200:]
            if isinstance(reasons, list)
            else [],
            rate_limit_waits=waits if type(waits) is int and waits >= 0 else 0,
            rate_limit_wait_seconds=round(meter_float(data, "rl_wait_seconds"), 3),
        )
    except ValueError:
        return None


COVERAGE_JSON = "coverage.json"  # paths the agent opened (AgentJob.coverage_path)
_AGENT_NAMES = {"explore": "explorer", "verify": "verifier", "format": "formatter"}


def read_coverage(job_dir: Path, max_bytes: int = 1024 * 1024) -> list[str]:
    """Paths an agent job recorded in ``coverage.json`` (empty when unreadable)."""
    try:
        data = json.loads(read_bytes(job_dir / COVERAGE_JSON, max_bytes=max_bytes))
    except (MsreviewError, OSError, ValueError):
        return []
    return [p for p in data if isinstance(p, str)] if isinstance(data, list) else []


def deadline_run_result(phase: AgentPhase, job_dir: Path, model: str) -> AgentRunResult:
    """What an agent stopped at the run's time limit leaves behind.

    The process was stopped before it wrote ``result.json``: its notes so far
    (``notes.partial.txt``, read by the caller), the files it opened and the metered
    usage, including its rate-limit waits. State ``Error`` and stop reason
    ``run_deadline``, so the verdict says why the agent did not finish.
    """
    return AgentRunResult(
        phase=phase,
        state="Error",
        stop_reason=RUN_DEADLINE_STOP,
        notes=None,
        rescued=False,
        complete=False,
        budget_exhausted=True,
        exhausted_by=["deadline"],
        opened_paths=read_coverage(job_dir),
        usage=meter_usage(job_dir, model) or Usage(model=model),
        error=f"the {_AGENT_NAMES[phase]} was stopped at the run's time limit",
    )
