"""Finding ids, de-duplication, caps, verification policy and prior reconciliation.

DESIGN 8.2 and 8.3, plus ADDENDUM D (publishing policy for verified candidates):

- ``confirmed`` candidates are published normally (inline when anchored and severe
  enough);
- ``uncertain`` candidates go to the summary only, unless at least two explorers
  reported them and they are ``high`` or worse: then they go inline, tagged
  "(unconfirmed)";
- ``refuted`` candidates are dropped and kept only for the report JSON.

Prior findings are reconciled deterministically: a model's claim that something was
fixed is advisory, and only a change to the flagged code resolves a thread. A finding
is dismissed by a ``/msreview dismiss`` command, or by resolving its thread without
changing the flagged code (someone who may dismiss findings). A new finding that
repeats a dismissed one (the same id, or the same file and evidence, or a similar
title close by) is dropped and recorded as dismissed too. Findings that are already
open are never matched that way: their author saw both and dismissed only one.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from morning_star_review.core.contract import (
    SEVERITY_ORDER,
    AnchorMap,
    DismissCommand,
    DraftFinding,
    DroppedCandidate,
    FinalFinding,
    MergeResult,
    PriorFinding,
    PriorState,
    PriorStatus,
    PriorStatusValue,
    ResolvedConfig,
    ResolvedPrior,
    ReviewDraft,
    VerifyEntry,
    VerifyResult,
    VerifyStatus,
    severity_at_least,
)
from morning_star_review.core.ids import finding_id, norm
from morning_star_review.review import suggest
from morning_star_review.review.anchoring import anchor_finding, line_text, resolve_path
from morning_star_review.review.verdict import RESOLVED_WITHOUT_FIX

__all__ = [
    "MAX_FINDINGS",
    "Built",
    "Source",
    "apply_verification",
    "build_findings",
    "carried_finding",
    "combine_prior_status",
    "context_fingerprint",
    "inline_allowed_by_verification",
    "reconcile_priors",
    "refound_priors",
    "repeat_of",
    "sources_from_draft",
    "truncate",
]

MAX_FINDINGS = 50
HeadText = Callable[[str], list[str] | None]

# Field limits of FinalFinding (DraftFinding allows longer explanations and fixes).
_TITLE_MAX, _EVIDENCE_MAX, _EXPLANATION_MAX, _FIX_MAX, _NOTE_MAX = 160, 500, 2000, 1000, 200
_DROPPED_REASON_MAX, _PRIOR_NOTE_MAX = 300, 300
_VERIFY_RANK: dict[VerifyStatus | None, int] = {"confirmed": 0, None: 0, "uncertain": 1}


def truncate(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters, with an ellipsis when cut."""
    return text if len(text) <= limit else text[: max(limit - 1, 0)].rstrip() + "…"


@dataclass(frozen=True, slots=True)
class Source:
    """A finding to finalize: a draft finding with its votes and verification status."""

    draft: DraftFinding
    votes: tuple[str, ...] = ()
    verify_status: VerifyStatus | None = None
    candidate_id: str | None = None
    # The line the suggestion was written for (the merged candidate's line). When the
    # verifier's corrections move the finding elsewhere, the suggestion no longer fits.
    suggestion_line: int | None = None


@dataclass(frozen=True, slots=True)
class Built:
    """Output of ``build_findings``: at most 50 findings, plus how many did not fit."""

    findings: list[FinalFinding] = field(default_factory=list)
    over_cap: int = 0
    dropped_dismissed: int = 0  # new findings matching a dismissed prior
    reported_ids: frozenset[str] = frozenset()  # ids reported in this review (not dismissed)
    # New findings dropped as repeats of a dismissed prior (other id), with that prior.
    repeats: list[tuple[FinalFinding, PriorFinding]] = field(default_factory=list)


def sources_from_draft(draft: ReviewDraft | None, model: str | None = None) -> list[Source]:
    """Sources for the single-explorer path (no merge, no verification)."""
    if draft is None:
        return []
    who = draft.explorer_model or model
    votes = (who,) if who else ()
    return [Source(draft=f, votes=votes) for f in draft.findings]


def _corrected(draft: DraftFinding, entry: VerifyEntry | None) -> DraftFinding:
    """Apply the verifier's optional corrections (line, evidence, severity)."""
    if entry is None:
        return draft
    update: dict[str, object] = {}
    if entry.line is not None and entry.line >= 1 and entry.line != draft.line:
        update["line"] = entry.line
        if draft.end_line is not None and draft.line is not None:
            update["end_line"] = draft.end_line + entry.line - draft.line
    if entry.evidence and entry.evidence.strip():
        update["evidence"] = entry.evidence
    if entry.severity is not None:
        update["severity"] = entry.severity
    if not update:
        return draft
    return DraftFinding.model_validate({**draft.model_dump(), **update})


def apply_verification(
    merge: MergeResult, verify: VerifyResult | None, *, verified: bool
) -> tuple[list[Source], list[DroppedCandidate]]:
    """Split merged candidates into sources to publish and refuted candidates.

    ``verified`` says whether verification was part of the run. When it was but no
    result exists (or a candidate was never addressed), the candidate is ``uncertain``.
    """
    entries = {e.candidate_id: e for e in verify.entries} if verify else {}
    sources: list[Source] = []
    dropped: list[DroppedCandidate] = []
    for c in merge.candidates:
        entry = entries.get(c.candidate_id)
        status: VerifyStatus | None = None
        if verified:
            status = entry.status if entry else "uncertain"
        if status == "refuted":
            dropped.append(
                DroppedCandidate(
                    candidate_id=c.candidate_id,
                    path=c.path,
                    line=c.line,
                    severity=c.severity,
                    title=c.title,
                    votes=list(c.votes),
                    reason=truncate(entry.reason if entry else "", _DROPPED_REASON_MAX),
                )
            )
            continue
        draft = _corrected(c.to_draft(), entry)
        sources.append(Source(draft, tuple(c.votes), status, c.candidate_id, c.line))
    return sources, dropped


def inline_allowed_by_verification(f: FinalFinding) -> bool:
    """ADDENDUM D: uncertain findings go inline only with 2+ votes and high severity."""
    if f.verify_status != "uncertain":
        return True
    return len(f.votes) >= 2 and severity_at_least(f.severity, "high")


def _to_final(
    src: Source,
    anchors: AnchorMap,
    head: HeadText,
    pr_paths: set[str],
    suggestions: bool,
) -> FinalFinding:
    d = src.draft
    path = resolve_path(d.path, pr_paths, anchors.renamed_from)
    head_lines = head(path) if path in pr_paths else None
    where = anchor_finding(d, anchors, head_lines, pr_paths)
    on_diff = where.kind in ("inline", "snapped")
    anchor_text = (line_text(head_lines, where.line) if on_diff else None) or (
        norm(d.evidence) or norm(d.title)
    )
    notes: list[str] = []
    suggestion = None
    moved = on_diff and src.suggestion_line is not None and where.line != src.suggestion_line
    if suggestions and d.suggestion is not None and moved:
        notes.append("suggestion dropped: the verifier moved the finding to other lines")
    elif suggestions and d.suggestion is not None:
        checked = suggest.check(
            d.suggestion,
            path=where.path,
            anchor=where.kind,
            line=where.github_line,
            start_line=where.start_line,
            evidence=d.evidence,
            head_lines=head_lines,
            anchor_file=anchors.files.get(where.path),
            range_rejected=where.range_rejected,
        )
        suggestion = checked.suggestion
        if checked.reason:
            notes.append(truncate(checked.reason, _NOTE_MAX))
    return FinalFinding(
        id=finding_id(where.path, anchor_text),
        path=truncate(where.path, 500),
        line=where.github_line,
        start_line=where.start_line,
        anchor=where.kind,
        severity=d.severity,
        category=d.category,
        title=truncate(d.title, _TITLE_MAX),
        evidence=truncate(d.evidence, _EVIDENCE_MAX),
        explanation=truncate(d.explanation, _EXPLANATION_MAX),
        fix=truncate(d.fix, _FIX_MAX) if d.fix else None,
        state="open",
        votes=list(dict.fromkeys(src.votes))[:5],
        verify_status=src.verify_status,
        suggestion=suggestion,
        notes=notes,
    )


def _better_status(a: VerifyStatus | None, b: VerifyStatus | None) -> VerifyStatus | None:
    if "confirmed" in (a, b):
        return "confirmed"
    return a if a is not None else b


def _absorb(kept: FinalFinding, other: FinalFinding) -> FinalFinding:
    """Same id twice: keep ``kept`` (the more severe) and mention the other's title."""
    explanation = kept.explanation
    if norm(other.title) != norm(kept.title) and f"Also: {other.title}" not in explanation:
        explanation = truncate(f"{explanation}\n\nAlso: {other.title}", _EXPLANATION_MAX)
    votes = list(dict.fromkeys([*kept.votes, *other.votes]))[:5]
    return kept.model_copy(
        update={
            "explanation": explanation,
            "votes": votes,
            "verify_status": _better_status(kept.verify_status, other.verify_status),
            "notes": [*kept.notes, *other.notes][:4],
        }
    )


def _dedupe(findings: Iterable[FinalFinding]) -> list[FinalFinding]:
    by_id: dict[str, FinalFinding] = {}
    for f in findings:
        current = by_id.get(f.id)
        if current is None:
            by_id[f.id] = f
        elif SEVERITY_ORDER[f.severity] < SEVERITY_ORDER[current.severity]:
            by_id[f.id] = _absorb(f, current)
        else:
            by_id[f.id] = _absorb(current, f)
    return list(by_id.values())


_CONTEXT_RADIUS = 5
_HUNK_PROXIMITY = 15


def context_fingerprint(
    lines: Sequence[str] | None,
    start_line: int | None,
    end_line: int | None = None,
    *,
    radius: int = _CONTEXT_RADIUS,
) -> str | None:
    """Short sha256 digest of the normalised lines around ``[start_line, end_line]``."""
    if not lines or start_line is None:
        return None
    hi = end_line if end_line is not None and end_line >= start_line else start_line
    lo = min(start_line, hi)
    if lo < 1 or lo > len(lines):
        return None
    window = lines[max(0, lo - 1 - radius) : min(len(lines), hi + radius)]
    text = "\n".join(norm(ln.rstrip("\r\n")) for ln in window)
    if not text:
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _evidence_match_lines(evidence: str, lines: list[str]) -> list[int]:
    """1-indexed start lines where ``evidence`` occurs in ``lines``."""
    e = norm(evidence)
    if not e:
        return []
    ev_lines = [norm(ln) for ln in evidence.splitlines() if ln.strip()]
    if len(ev_lines) > 1:
        norm_lines = [norm(ln) for ln in lines]
        span = len(ev_lines)
        hits: list[int] = []
        for idx in range(len(norm_lines) - span + 1):
            if all(ev_lines[k] in norm_lines[idx + k] for k in range(span)):
                hits.append(idx + 1)
        if hits:
            return hits
        return [1] if e in norm("\n".join(lines)) else []
    return [i + 1 for i, ln in enumerate(lines) if e in norm(ln)]


def _best_match_line(
    matches: Sequence[int],
    prior_line: int | None,
    span: int,
    lines: list[str],
    context_hash: str | None,
) -> int | None:
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    target = prior_line if prior_line is not None else matches[0]
    if context_hash:
        same_ctx = [
            ln for ln in matches if context_fingerprint(lines, ln, ln + span) == context_hash
        ]
        if same_ctx:
            return min(same_ctx, key=lambda ln: abs(ln - target))
    return min(matches, key=lambda ln: abs(ln - target))


def _reanchor_carried(
    prior: PriorFinding,
    head_text: HeadText | None,
    renamed_from: Mapping[str, str] | None,
) -> tuple[str, int | None, int | None]:
    path = renamed_from.get(prior.path, prior.path) if renamed_from else prior.path
    if head_text is None:
        return path, prior.line, prior.start_line
    raw = head_text(path)
    if raw is None:
        return path, prior.line, prior.start_line
    lines = [ln.rstrip("\r\n") for ln in raw]
    matches = _evidence_match_lines(prior.evidence, lines)
    if not matches:
        return path, prior.line, prior.start_line
    anchor_old = prior.start_line or prior.line
    span = (
        prior.line - prior.start_line
        if (
            prior.start_line is not None
            and prior.line is not None
            and prior.line >= prior.start_line
        )
        else 0
    )
    hit = _best_match_line(matches, anchor_old, span, lines, prior.context_hash)
    if hit is None:
        return path, prior.line, prior.start_line
    if prior.start_line is not None and prior.line is not None and prior.line >= prior.start_line:
        new_start = hit
        new_end = min(len(lines), hit + span)
        return path, new_end, new_start
    return path, hit, prior.start_line


def carried_finding(
    prior: PriorFinding,
    *,
    head_text: HeadText | None = None,
    renamed_from: Mapping[str, str] | None = None,
) -> FinalFinding:
    """A prior finding that stays open although no explorer reported it again."""
    has_thread = prior.comment_id is not None or prior.thread_id is not None
    path, line, start_line = _reanchor_carried(prior, head_text, renamed_from)
    return FinalFinding(
        id=prior.id,
        path=path,
        line=line,
        start_line=start_line,
        anchor="inline" if has_thread else "file",
        severity=prior.severity,
        category=prior.category or "other",
        title=prior.title,
        evidence=prior.evidence,
        explanation=prior.explanation,
        fix=prior.fix,
        state="open" if has_thread else "summary_only",
        carried=True,
        thread_id=prior.thread_id,
        comment_id=prior.comment_id,
    )


def _sort_key(f: FinalFinding) -> tuple[int, int, str, int, str]:
    line = f.line if f.line is not None else 1 << 30
    return (SEVERITY_ORDER[f.severity], _VERIFY_RANK[f.verify_status], f.path, line, f.id)


def _has_thread(p: PriorFinding) -> bool:
    return p.comment_id is not None or p.thread_id is not None


def _assign_states(findings: list[FinalFinding], cfg: ResolvedConfig) -> list[FinalFinding]:
    """Inline posting candidates (DESIGN 8.2) under the verification policy."""
    budget = cfg.max_inline_comments
    out: list[FinalFinding] = []
    for f in findings:
        if f.carried:
            state = (
                "open" if f.comment_id is not None or f.thread_id is not None else "summary_only"
            )
        elif (
            budget > 0
            and f.anchor in ("inline", "snapped")
            and severity_at_least(f.severity, cfg.inline_min_severity)
            and inline_allowed_by_verification(f)
        ):
            state, budget = "open", budget - 1
        else:
            state = "summary_only"
        out.append(f if f.state == state else f.model_copy(update={"state": state}))
    return out


_WORD = re.compile(r"[a-z0-9_]+")
_STOPWORD_TEXT = (
    "the and for with that this from when are not can its into than then has have "
    "but was were will would should could does did may might any all also only each "
    "per via one two there their which while where after before"
)
_STOPWORDS = frozenset(_STOPWORD_TEXT.split())
_REPEAT_MIN_SHARED = 4  # title words a repeat shares with the dismissed finding
_REPEAT_MIN_OVERLAP = 0.6  # of the shorter title's words
_REPEAT_MAX_LINES = 40  # lines between the two findings


def _title_words(title: str) -> set[str]:
    """Content words of a title: lower case, no stop words, plural ``s`` removed."""
    words: set[str] = set()
    for w in _WORD.findall(title.lower()):
        if len(w) < 3 or w in _STOPWORDS:
            continue
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        words.add(w)
    return words


def _near(a: int | None, b: int | None) -> bool:
    return a is None or b is None or abs(a - b) <= _REPEAT_MAX_LINES


def repeat_of(
    f: FinalFinding | PriorFinding,
    dismissed: Sequence[PriorFinding],
    renamed_from: Mapping[str, str],
) -> PriorFinding | None:
    """The dismissed finding that ``f`` repeats in other words, if any.

    A repeat is in the same file and flags the same code (evidence), or has a title
    that shares most of its words with the dismissed one, within a few lines of it.
    """
    words = _title_words(f.title)
    for p in dismissed:
        if p.id == f.id or renamed_from.get(p.path, p.path) != f.path:
            continue
        if norm(p.evidence) and norm(p.evidence) == norm(f.evidence):
            return p
        other = _title_words(p.title)
        shared = len(words & other)
        smaller = max(min(len(words), len(other)), 1)
        if (
            shared >= _REPEAT_MIN_SHARED
            and shared / smaller >= _REPEAT_MIN_OVERLAP
            and _near(p.line, f.line)
        ):
            return p
    return None


def build_findings(
    sources: Sequence[Source],
    *,
    anchors: AnchorMap,
    head_text: HeadText,
    pr_paths: set[str],
    cfg: ResolvedConfig,
    priors: Sequence[ResolvedPrior] = (),
    prior_state: PriorState | None = None,
) -> Built:
    """Anchor, id, de-duplicate, match against priors, sort, cap and assign states.

    New findings matching a dismissed prior are dropped (``repeat_of`` also catches a
    dismissed finding reported again in other words); those matching an open prior
    with a thread are ``carried`` (never posted again). Open priors that nobody
    reported again are carried as well, so their threads stay listed.
    """
    findings = _dedupe(_to_final(s, anchors, head_text, pr_paths, cfg.suggestions) for s in sources)
    action = {p.id: p.action for p in priors}
    recorded = {p.id: p for p in prior_state.findings} if prior_state else {}
    gone = [recorded[p.id] for p in priors if p.action == "dismissed" and p.id in recorded]
    kept: list[FinalFinding] = []
    repeats: list[tuple[FinalFinding, PriorFinding]] = []
    dismissed = 0
    for f in findings:
        prior = recorded.get(f.id)
        if prior is not None and action.get(f.id) == "dismissed":
            dismissed += 1
            continue
        same = repeat_of(f, gone, anchors.renamed_from) if prior is None else None
        if same is not None:
            repeats.append((f, same))
            continue
        if (
            prior is not None
            and _has_thread(prior)
            and action.get(f.id) in ("keep_open", "resolve")
        ):
            f = f.model_copy(
                update={
                    "carried": True,
                    "thread_id": prior.thread_id,
                    "comment_id": prior.comment_id,
                }
            )
        kept.append(f)
    seen = frozenset(f.id for f in kept)
    kept.extend(
        carried_finding(recorded[p.id], head_text=head_text, renamed_from=anchors.renamed_from)
        for p in priors
        if p.action == "keep_open" and p.id in recorded and p.id not in seen
    )
    kept.sort(key=_sort_key)
    capped = kept[:MAX_FINDINGS]
    return Built(
        findings=_assign_states(capped, cfg),
        over_cap=len(kept) - len(capped),
        dropped_dismissed=dismissed,
        reported_ids=seen,
        repeats=repeats,
    )


def refound_priors(
    priors: Sequence[ResolvedPrior], reported_ids: frozenset[str]
) -> list[ResolvedPrior]:
    """A prior about to be resolved stays open when the same id was reported again."""
    return [
        p.model_copy(update={"action": "keep_open", "note": "reported again in this review"})
        if p.action == "resolve" and p.id in reported_ids
        else p
        for p in priors
    ]


_STATUS_PRIORITY: dict[PriorStatusValue, int] = {"still_open": 0, "fixed": 1, "unsure": 2}


def combine_prior_status(drafts: Sequence[ReviewDraft | None]) -> list[PriorStatus]:
    """One status per prior id across explorers; ``still_open`` wins, then ``fixed``."""
    best: dict[str, PriorStatus] = {}
    for d in drafts:
        for st in d.prior_status if d else ():
            cur = best.get(st.id)
            if cur is None or _STATUS_PRIORITY[st.status] < _STATUS_PRIORITY[cur.status]:
                best[st.id] = st
    return list(best.values())


def _evidence_present(evidence: str, lines: list[str]) -> bool:
    """Does the flagged code still occur in the head file? Unknown evidence counts as yes.

    "Occurs" means the normalised evidence is a substring of a (normalised) head line,
    or of the whole file for multi-line evidence. The reverse direction does not
    count: a line that was shortened by the fix contains less than the evidence.
    """
    e = norm(evidence)
    if not e:
        return True
    if len([ln for ln in evidence.splitlines() if ln.strip()]) > 1:
        return e in norm("\n".join(lines))
    return any(e in norm(ln) for ln in lines)


def _prior(p: PriorFinding, action: str, note: str) -> ResolvedPrior:
    return ResolvedPrior.model_validate(
        {
            "id": p.id,
            "title": p.title,
            "path": p.path,
            "action": action,
            "note": truncate(note, _PRIOR_NOTE_MAX),
        }
    )


def _surrounding_changed(
    p: PriorFinding,
    lines: list[str],
    matches: Sequence[int],
    inc_hunks: Sequence[tuple[int, int]] | None,
) -> bool:
    if not matches:
        return False
    span = (
        p.line - p.start_line
        if p.start_line is not None and p.line is not None and p.line >= p.start_line
        else 0
    )
    if p.context_hash is not None and all(
        context_fingerprint(lines, ln, ln + span) != p.context_hash for ln in matches
    ):
        return True
    if inc_hunks:
        anchor_old = p.start_line or p.line
        hit = _best_match_line(matches, anchor_old, span, lines, p.context_hash)
        if hit is not None:
            lo = hit - _HUNK_PROXIMITY
            hi = hit + span + _HUNK_PROXIMITY
            if any(hs <= hi and he >= lo for hs, he in inc_hunks):
                return True
    return False


def _reconcile_one(
    p: PriorFinding,
    said: PriorStatusValue | None,
    head_text: HeadText,
    renamed_from: dict[str, str],
    bot_login: str | None,
    existing_paths: Collection[str],
    command: DismissCommand | None = None,
    inc_hunks: Sequence[tuple[int, int]] | None = None,
) -> ResolvedPrior | None:
    """What happens to one prior finding.

    A dismiss command wins over everything else. Otherwise a change to the flagged
    code means fixed, also when someone resolved the thread (a fix is not a
    dismissal); resolving the thread of unchanged code dismisses it. When the
    flagged line stays verbatim but its surrounding code changed and the model
    reports it fixed, it is also resolved.
    """
    if p.state == "fixed":
        return None
    if p.state == "dismissed":
        return _prior(p, "dismissed", "dismissed earlier")
    if command is not None:
        return _prior(p, "dismissed", f"dismissed by {command.by}")
    human = p.thread_resolved and p.resolved_by is not None and p.resolved_by != bot_login
    by_human = f"dismissed by {p.resolved_by}"
    path = renamed_from.get(p.path, p.path)
    lines = head_text(path)
    if lines is None:
        if path in existing_paths:
            if human and p.resolver_can_dismiss:
                return _prior(p, "dismissed", by_human)
            return _prior(p, "keep_open", "the file could not be read at head")
        return _prior(p, "file_deleted", "the file was deleted")
    stripped = [ln.rstrip("\r\n") for ln in lines]
    if not _evidence_present(p.evidence, stripped):
        if said != "still_open":
            return _prior(p, "resolve", "the flagged code changed")
        if human and p.resolver_can_dismiss:
            return _prior(p, "dismissed", by_human)
        return _prior(
            p, "keep_open", "the flagged code changed, but the model reports it is still open"
        )
    if said == "fixed" and _surrounding_changed(
        p, stripped, _evidence_match_lines(p.evidence, stripped), inc_hunks
    ):
        return _prior(p, "resolve", "the surrounding code changed and the model reports it fixed")
    if human and p.resolver_can_dismiss:
        return _prior(p, "dismissed", by_human)
    if human:
        return _prior(p, "keep_open", f"{RESOLVED_WITHOUT_FIX} {p.resolved_by}")
    if said == "fixed":
        return _prior(p, "keep_open", "model reports fixed but the flagged code is unchanged")
    return _prior(p, "keep_open", "the flagged code is unchanged")


def reconcile_priors(
    prior: PriorState | None,
    drafts_status: Sequence[PriorStatus],
    head_text: HeadText,
    cfg: ResolvedConfig | None = None,
    *,
    renamed_from: dict[str, str] | None = None,
    bot_login: str | None = None,
    existing_paths: Collection[str] = (),
    commands: Sequence[DismissCommand] = (),
    incremental_hunks: Mapping[str, Sequence[tuple[int, int]]] | None = None,
) -> list[ResolvedPrior]:
    """Decide what happens to each finding of the previous review (DESIGN 8.3).

    ``resolver_can_dismiss`` already folds in ``cfg.author_may_dismiss`` (``fetch_pr``
    computes it), so ``cfg`` is accepted for the contract but not needed here; so
    are the authorised ``/msreview dismiss`` ``commands``. ``existing_paths`` are files
    known to exist at head (PR files not removed): when ``head_text`` returns ``None``
    for one of them, the file is unreadable, not deleted.
    """
    del cfg
    if prior is None:
        return []
    said = {s.id: s.status for s in drafts_status}
    renames = renamed_from or {}
    existing = frozenset(existing_paths)
    by_id = {c.id: c for c in commands}
    hunks = incremental_hunks or {}
    out: list[ResolvedPrior] = []
    for p in prior.findings:
        path = renames.get(p.path, p.path)
        r = _reconcile_one(
            p,
            said.get(p.id),
            head_text,
            renames,
            bot_login,
            existing,
            by_id.get(p.id),
            hunks.get(path),
        )
        if r is not None:
            out.append(r)
    return out
