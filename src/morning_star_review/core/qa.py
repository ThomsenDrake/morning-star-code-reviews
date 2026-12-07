"""Prompt rendering, response parsing, and reply formatting for inline thread Q&A."""

from __future__ import annotations

import re

from morning_star_review.core.contract import ThreadAnswer, ThreadQuestion, ThreadVerdict
from morning_star_review.core.sanitize import sanitize_inline, sanitize_md

__all__ = [
    "format_thread_reply",
    "parse_qa_response",
    "render_thread_qa_prompt",
]

_DECISION_RE = re.compile(
    r"^\s*DECISION\s*:\s*(upheld|dismissed|uncertain)(?:\s*[|:-]\s*(.*))?\s*$",
    re.IGNORECASE,
)


def _neutral(text: str) -> str:
    return text.replace("untrusted-", "untrusted_")


def render_thread_qa_prompt(question: ThreadQuestion, *, boundary: str) -> str:
    """User prompt for one inline-thread follow-up question."""
    tag = f"untrusted-{boundary}"
    where = f"{question.path}:{question.line}" if question.line is not None else question.path
    original = (
        f"finding_id: {question.finding_id}\n"
        f"location: {where}\n"
        f"title: {question.finding_title}\n"
        f"original_comment:\n{question.finding_body}"
    )
    user_q = f"from: {question.by}\nquestion:\n{question.question}"
    return (
        f'<{tag} kind="original_finding">\n{_neutral(original)}\n</{tag}>\n\n'
        f'<{tag} kind="thread_question">\n{_neutral(user_q)}\n</{tag}>\n\n'
        "Inspect the code, answer the question with concrete path:line citations, and end "
        "with your DECISION line.\n"
    )


def parse_qa_response(text: str) -> tuple[ThreadVerdict, str, str | None]:
    """Parse ``(verdict, answer_markdown, dismiss_reason)`` from a ``qa`` agent's response."""
    lines = (text or "").strip().splitlines()
    verdict: ThreadVerdict = "uncertain"
    dismiss_reason: str | None = None
    decision_idx: int | None = None
    for idx in range(len(lines) - 1, -1, -1):
        m = _DECISION_RE.match(lines[idx])
        if m is not None:
            raw_v = m.group(1).lower()
            if raw_v in ("upheld", "dismissed", "uncertain"):
                verdict = raw_v  # type: ignore[assignment]
            reason = (m.group(2) or "").strip()
            if verdict == "dismissed" and reason:
                dismiss_reason = reason[:200]
            decision_idx = idx
            break
    body_lines = lines[:decision_idx] if decision_idx is not None else lines
    answer = "\n".join(body_lines).strip()
    if not answer:
        if verdict == "dismissed":
            answer = dismiss_reason or "Re-checked the code; this finding appears to be false."
        elif verdict == "upheld":
            answer = "Re-checked the code; the original finding still applies."
        else:
            answer = "Could not conclusively verify this question from the available code."
    return verdict, answer[:4000], dismiss_reason


def format_thread_reply(answer: ThreadAnswer, marker: str) -> str:
    """Format a ``ThreadAnswer`` as an idempotent GitHub review thread reply."""
    body = sanitize_md(answer.answer, 3500)
    if answer.auto_dismissed:
        reason = (
            f" ({sanitize_inline(answer.dismiss_reason, 200)})"
            if answer.dismiss_reason and answer.dismiss_reason.strip()
            else ""
        )
        prefix = f"**Finding dismissed after follow-up check**{reason}\n\n"
    elif answer.verdict == "dismissed":
        prefix = (
            "**Re-evaluation:** this finding appears to be a false positive "
            "(a maintainer with dismiss rights can resolve or dismiss it).\n\n"
        )
    elif answer.verdict == "upheld":
        prefix = "**Re-evaluation:** finding upheld.\n\n"
    else:
        prefix = ""
    return f"{prefix}{body}\n\n{marker}"
