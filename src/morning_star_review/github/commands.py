"""``/msreview`` commands in pull request comments.

One command exists: ``/msreview dismiss <finding id> [<finding id> ...] [reason]``. It
dismisses findings as false positives (or as accepted), like resolving their threads,
and it works for every finding, also one without an inline comment. A command counts
only when its author may dismiss findings (``permissions.can_dismiss``: write access;
the PR author only while ``review.author_may_dismiss`` allows it). Our bot's own
comments never count, and neither do lines inside fenced code blocks or quotes.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from morning_star_review.core.contract import DismissCommand, PriorFinding, ThreadQuestion
from morning_star_review.github.permissions import DISMISS_LEVELS, can_dismiss
from morning_star_review.github.state import finding_ids_in, is_bot_comment, qa_ids_in

__all__ = [
    "DISMISS_HINT",
    "MAX_COMMANDS",
    "MAX_THREAD_QUESTIONS",
    "Commands",
    "DismissLine",
    "ReviewCommand",
    "collect_commands",
    "collect_thread_questions",
    "parse_ask_question",
    "parse_dismiss_lines",
    "parse_review_command",
]

DISMISS_HINT = "/msreview dismiss <id> <reason>"
MAX_COMMANDS = 100
MAX_THREAD_QUESTIONS = 5
_MAX_NOTES = 20
_REASON_MAX = 200
_REMEMBER_MAX = 300
_QUESTION_MAX = 1000
_FINDING_BODY_MAX = 1500

ReviewCommand = Literal["review", "full"]

_COMMAND = re.compile(r"^/msreview[ \t]+dismiss\b(?P<rest>.*)$", re.IGNORECASE)
_REVIEW_COMMAND = re.compile(r"^/msreview[ \t]+(?P<cmd>review|full)\b", re.IGNORECASE)
_ASK_COMMAND = re.compile(r"^/msreview[ \t]+ask\b(?P<rest>.*)$", re.IGNORECASE)
_REMEMBER_FLAG = re.compile(r"(?:^|[ \t]+)--remember(?:=|[ \t]+|$)(?P<rule>.*)$", re.IGNORECASE)
_ID = re.compile(r"`?(f[0-9a-f]{6,32})`?[,;:]?", re.IGNORECASE)
_FENCE = re.compile(r"^(`{3,}|~{3,})")
_LEADING = " \t:;,.-–—"  # noqa: RUF001 - separators people type between the ids and the reason


@dataclass(frozen=True)
class DismissLine:
    """One ``/msreview dismiss`` line: finding ids, reason, and optional ``--remember`` rule."""

    ids: tuple[str, ...]
    reason: str
    remember: str | None = None
    empty_remember: bool = False


def _command_lines(body: str) -> list[str]:
    """Lines outside fenced code blocks that start with ``/msreview``."""
    out: list[str] = []
    fence: str | None = None
    for raw in (body or "").splitlines():
        line = raw.strip()
        marker = _FENCE.match(line)
        if marker:
            if fence is None:
                fence = marker.group(1)[0] * 3
            elif line.startswith(fence):
                fence = None
            continue
        if fence is None and line.lower().startswith("/msreview"):
            out.append(line)
    return out


def parse_review_command(body: str) -> ReviewCommand | None:
    """Return ``"full"`` or ``"review"`` if ``body`` contains a review command line."""
    found: ReviewCommand | None = None
    for line in _command_lines(body):
        match = _REVIEW_COMMAND.match(line)
        if match is None:
            continue
        cmd = match.group("cmd").lower()
        if cmd == "full":
            return "full"
        if cmd == "review":
            found = "review"
    return found


def _strip_quotes(text: str) -> str:
    s = text.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'", "`"):
        return s[1:-1].strip()
    return s


def parse_dismiss_lines(body: str) -> list[DismissLine]:
    """The ``dismiss`` commands in a comment body: finding ids, reason, and ``--remember`` rule."""
    found: list[DismissLine] = []
    for line in _command_lines(body):
        match = _COMMAND.match(line)
        if match is None:
            continue
        words = match.group("rest").split()
        ids: list[str] = []
        while words and (m := _ID.fullmatch(words[0])):
            ids.append(m.group(1).lower())
            words.pop(0)
        tail = " ".join(words)
        remember: str | None = None
        empty_remember = False
        rem_match = _REMEMBER_FLAG.search(tail)
        if rem_match is not None:
            before = tail[: rem_match.start()]
            rule = _strip_quotes(rem_match.group("rule"))
            if rule:
                remember = rule[:_REMEMBER_MAX]
            else:
                empty_remember = True
            reason = before.lstrip(_LEADING).strip()
            if not reason and remember:
                reason = remember
        else:
            reason = tail.lstrip(_LEADING).strip()
        found.append(
            DismissLine(
                tuple(dict.fromkeys(ids)),
                reason[:_REASON_MAX],
                remember=remember,
                empty_remember=empty_remember,
            )
        )
    return found


@dataclass
class Commands:
    """The authorised dismissals (first command per id wins) and why others were ignored."""

    dismissals: list[DismissCommand] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)


def _sort_key(comment: dict[str, Any]) -> tuple[str, int]:
    return str(comment.get("created_at") or ""), int(comment.get("id") or 0)


async def collect_commands(
    comments: Sequence[Any],
    *,
    bot_login: str | None,
    pr_author: str,
    author_may_dismiss: bool,
    permission: Callable[[str], Awaitable[str]],
) -> Commands:
    """Dismiss commands from the PR's issue comments, checked against who wrote them.

    ``permission(login)`` returns the commenter's role on the repository.
    """
    out = Commands()
    seen: set[str] = set()
    who = "people with write access"
    if not author_may_dismiss:
        who += " other than the PR author"
    ordered = sorted((c for c in comments if isinstance(c, dict)), key=_sort_key)
    for comment in ordered:
        if is_bot_comment(comment, bot_login):
            continue
        lines = parse_dismiss_lines(str(comment.get("body") or ""))
        if not lines:
            continue
        user = comment.get("user")
        login = str(user.get("login") or "") if isinstance(user, dict) else ""
        comment_id = int(comment.get("id") or 0)
        if not login or comment_id < 1:
            continue
        if not can_dismiss(await permission(login), login, pr_author, author_may_dismiss):
            out.ignored.append(
                f"a dismiss command by {login} was ignored: only {who} can dismiss findings"
            )
            continue
        for line in lines:
            if not line.ids:
                out.ignored.append(f"a dismiss command by {login} names no finding id")
            if line.empty_remember:
                out.ignored.append(f"a --remember flag by {login} had no rule text")
            for fid in line.ids:
                if fid in seen or len(out.dismissals) >= MAX_COMMANDS:
                    continue
                seen.add(fid)
                out.dismissals.append(
                    DismissCommand(
                        id=fid,
                        by=login[:100],
                        reason=line.reason,
                        comment_id=comment_id,
                        remember=line.remember,
                    )
                )
    out.ignored = list(dict.fromkeys(out.ignored))[:_MAX_NOTES]
    return out


def _unfenced_lines(body: str) -> list[str]:
    """Non-quoted lines outside fenced code blocks."""
    out: list[str] = []
    fence: str | None = None
    for raw in (body or "").splitlines():
        line = raw.strip()
        marker = _FENCE.match(line)
        if marker:
            if fence is None:
                fence = marker.group(1)[0] * 3
            elif line.startswith(fence):
                fence = None
            continue
        if fence is None and not line.startswith(">"):
            out.append(line)
    return out


def parse_ask_question(body: str, *, bot_login: str | None = None) -> str | None:
    """Extract a thread follow-up question from ``/msreview ask ...`` or a bot mention."""
    lines = _unfenced_lines(body)
    for idx, line in enumerate(lines):
        m = _ASK_COMMAND.match(line)
        if m is not None:
            first = m.group("rest").lstrip(_LEADING).strip()
            rest = [ln for ln in lines[idx + 1 :] if ln and not ln.lower().startswith("/msreview")]
            text = "\n".join([p for p in (first, *rest) if p]).strip()
            return text[:_QUESTION_MAX] if text else None
    if not bot_login:
        return None
    bare = bot_login.strip().lower()
    if bare.endswith("[bot]"):
        bare = bare[: -len("[bot]")]
    if not bare:
        return None
    mention_re = re.compile(
        rf"(?<![\w-])@{re.escape(bare)}(?:\[bot\])?(?![\w-])",
        re.IGNORECASE,
    )
    joined = "\n".join(lines)
    if not mention_re.search(joined):
        return None
    cleaned = mention_re.sub("", joined).strip()
    cleaned = cleaned.lstrip(_LEADING).strip()
    return cleaned[:_QUESTION_MAX] if cleaned else None


async def collect_thread_questions(
    review_comments: Sequence[Any],
    *,
    bot_login: str | None,
    pr_author: str,
    author_may_dismiss: bool,
    prior_findings: Sequence[PriorFinding],
    permission: Callable[[str], Awaitable[str]],
    limit: int = MAX_THREAD_QUESTIONS,
) -> list[ThreadQuestion]:
    """Unanswered ``/msreview ask`` or ``@bot`` replies on our bot's inline finding threads."""
    if not bot_login:
        return []
    roots: dict[int, tuple[str, dict[str, Any]]] = {}
    answered: set[int] = set()
    for c in review_comments:
        if not isinstance(c, dict):
            continue
        cid = int(c.get("id") or 0)
        if cid < 1:
            continue
        body = str(c.get("body") or "")
        if is_bot_comment(c, bot_login):
            if c.get("in_reply_to_id") is None:
                fids = finding_ids_in(body)
                if fids:
                    roots[cid] = (fids[0], c)
            else:
                answered.update(qa_ids_in(body))
    if not roots:
        return []
    priors_by_id = {p.id: p for p in prior_findings}
    ordered = sorted((c for c in review_comments if isinstance(c, dict)), key=_sort_key)
    out: list[ThreadQuestion] = []
    for c in ordered:
        if len(out) >= limit:
            break
        if is_bot_comment(c, bot_login):
            continue
        reply_to = c.get("in_reply_to_id")
        if not isinstance(reply_to, int) or reply_to not in roots:
            continue
        cid = int(c.get("id") or 0)
        if cid < 1 or cid in answered:
            continue
        question = parse_ask_question(str(c.get("body") or ""), bot_login=bot_login)
        if not question:
            continue
        user = c.get("user")
        login = str(user.get("login") or "") if isinstance(user, dict) else ""
        if not login:
            continue
        perm = await permission(login)
        allowed_to_ask = perm in DISMISS_LEVELS or login.lower() == pr_author.lower()
        if not allowed_to_ask:
            continue
        fid, root = roots[reply_to]
        pf = priors_by_id.get(fid)
        may_dismiss = can_dismiss(perm, login, pr_author, author_may_dismiss)
        raw_line = root.get("line")
        line_val = raw_line if isinstance(raw_line, int) else (pf.line if pf else None)
        out.append(
            ThreadQuestion(
                finding_id=fid,
                comment_id=cid,
                reply_to_id=reply_to,
                thread_id=pf.thread_id if pf else None,
                by=login[:100],
                can_dismiss=may_dismiss,
                question=question,
                path=str(root.get("path") or (pf.path if pf else ""))[:500],
                line=line_val,
                finding_title=(pf.title if pf else "")[:160],
                finding_body=str(root.get("body") or "")[:_FINDING_BODY_MAX],
            )
        )
    return out
