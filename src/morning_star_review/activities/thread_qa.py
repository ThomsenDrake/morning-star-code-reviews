"""Activity that answers inline review thread follow-up questions with the verifier model."""

from __future__ import annotations

from datetime import timedelta

from mistralai import workflows

from morning_star_review.activities.agent_launcher import AgentTimedOut, run_agent
from morning_star_review.activities.common import (
    JOB_JSON,
    activity_errors,
    agent_budgets,
    agent_job,
    launch_timeout,
    link_diffs,
    load_changed_files,
    progress,
    require_dir,
    usage_for,
)
from morning_star_review.core import runclock
from morning_star_review.core.contract import (
    ModelRole,
    ThreadAnswer,
    ThreadQaInput,
    ThreadQaResult,
    Usage,
)
from morning_star_review.core.guard import guard
from morning_star_review.core.jsonio import write_model, write_text_atomic
from morning_star_review.core.qa import parse_qa_response, render_thread_qa_prompt
from morning_star_review.core.seal import seal

__all__ = [
    "QA_MAX_TOOL_CALLS",
    "QA_MINUTES",
    "THREAD_QA_TIMEOUT",
    "thread_qa",
]

THREAD_QA_TIMEOUT: timedelta = runclock.ACTIVITY_CEILING
QA_MAX_TOOL_CALLS = 12
QA_MINUTES = 3
PROMPT_TXT = "prompt.txt"


def _qa_role(inp: ThreadQaInput) -> ModelRole:
    if inp.prep.roles.verifier is not None:
        return inp.prep.roles.verifier
    return inp.prep.roles.explorers[0]


@workflows.activity(
    name="msreview_thread_qa",
    start_to_close_timeout=THREAD_QA_TIMEOUT,
    heartbeat_timeout=timedelta(seconds=60),
    retry_policy_max_attempts=2,
    retry_policy_backoff_coefficient=2.0,
)
async def thread_qa(inp: ThreadQaInput) -> ThreadQaResult:
    """Answer pending ``/msreview ask`` or bot-mention replies in bot inline review threads."""
    ctx = guard(inp.req, inp.snap, inp.prep)
    with activity_errors():
        if not inp.snap.thread_questions:
            return seal(ThreadQaResult(answers=[], usage=None), ctx)
        run_dir = require_dir(inp.prep.job_root)
        role = _qa_role(inp)
        refs = load_changed_files(run_dir)
        clock = runclock.from_context(ctx)
        b = inp.prep.budgets
        answers: list[ThreadAnswer] = []
        total_usage: Usage | None = None

        for q in inp.snap.thread_questions:
            job_dir = run_dir / f"qa-{q.comment_id}"
            job_dir.mkdir(mode=0o700, exist_ok=True)
            link_diffs(run_dir, job_dir, refs)
            prompt_text = render_thread_qa_prompt(q, boundary=inp.prep.boundary)
            prompt_sha = write_text_atomic(job_dir / PROMPT_TXT, prompt_text)
            budgets = agent_budgets(
                b,
                max_tool_calls=min(QA_MAX_TOOL_CALLS, b.verifier_max_tool_calls),
                seconds=min(QA_MINUTES, b.verifier_minutes) * 60,
                max_cost_usd=max(min(b.max_cost_usd * 0.25, 1.0), 0.05),
            )
            job = agent_job(
                phase="qa",
                execution_id=ctx.execution_id,
                repo_dir=inp.prep.repo_dir,
                head_sha=inp.snap.head_sha,
                merge_base_sha=inp.snap.merge_base_sha,
                input_path=job_dir / PROMPT_TXT,
                input_sha256=prompt_sha,
                variant="full",
                role=role,
                budgets=budgets,
                changed_files=refs,
                run_limits=clock.limits("verify") if clock is not None else None,
                cooldown_path=(
                    runclock.cooldown_path(run_dir, role.model) if clock is not None else None
                ),
            )
            write_model(job_dir / JOB_JSON, job)
            try:
                res = await run_agent(
                    "qa",
                    job_dir,
                    ctx,
                    launch_timeout(job.budgets),
                    latest_epoch=job.run_limits.stop_epoch if job.run_limits is not None else None,
                    model=role.model,
                )
            except AgentTimedOut:
                progress(f"msreview: thread Q&A timed out for comment {q.comment_id}")
                continue
            u = usage_for(res.usage, role.model)
            total_usage = total_usage.plus(u) if total_usage is not None else u
            if not res.notes or not res.notes.strip():
                continue
            verdict, answer_md, dismiss_reason = parse_qa_response(res.notes)
            answers.append(
                ThreadAnswer(
                    finding_id=q.finding_id,
                    question_comment_id=q.comment_id,
                    reply_to_id=q.reply_to_id,
                    thread_id=q.thread_id,
                    verdict=verdict,
                    answer=answer_md,
                    dismiss_reason=dismiss_reason,
                    auto_dismissed=verdict == "dismissed" and q.can_dismiss,
                )
            )
            progress(
                f"msreview: thread Q&A finding={q.finding_id} comment={q.comment_id} "
                f"verdict={verdict} auto_dismissed={verdict == 'dismissed' and q.can_dismiss}"
            )
        return seal(ThreadQaResult(answers=answers, usage=total_usage), ctx)
