"""GitHub Check Runs for Morning Star Code Review.

Creates or updates a single ``Morning Star Code Review`` check run on the pull
request's head commit. Everything here is best effort: missing ``Checks: write``
permission (HTTP 403) or transient GitHub errors return a note and never fail
the review.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

from morning_star_review.core.contract import FinalReview, PrSnapshot, Stage
from morning_star_review.github.http import (
    GitHubGraphQLError,
    GitHubHttp,
    GitHubLasting,
    GitHubRateLimited,
    GitHubTransient,
)

__all__ = [
    "CHECK_NAME",
    "CheckConclusion",
    "CheckSpec",
    "build_draft_skip_check",
    "build_failure_check",
    "build_review_check",
    "upsert_check_run",
]

log = logging.getLogger(__name__)

CHECK_NAME = "Morning Star Code Review"
CheckConclusion = Literal["success", "action_required", "neutral", "failure", "skipped"]
_GITHUB_ERRORS = (GitHubLasting, GitHubTransient, GitHubRateLimited, GitHubGraphQLError)
_MAX_TITLE = 255
_MAX_SUMMARY = 60_000


@dataclass(frozen=True)
class CheckSpec:
    """Fields for creating or updating one GitHub Check Run."""

    conclusion: CheckConclusion
    title: str
    summary: str
    details_url: str | None = None
    external_id: str | None = None


def _repo_path(owner: str, repo: str) -> str:
    return f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def build_review_check(
    snap: PrSnapshot,
    final: FinalReview,
    *,
    summary_url: str | None,
    execution_id: str,
) -> CheckSpec:
    """Build the completed Check Run specification for a posted review."""
    open_findings = [f for f in final.findings if f.state == "open"]
    fixed = sum(1 for p in final.priors if p.action in ("resolve", "file_deleted"))
    dismissed = sum(1 for p in final.priors if p.action == "dismissed")

    if final.ready:
        conclusion: CheckConclusion = "success"
        if not open_findings:
            title = "Ready to merge — 0 open findings"
        else:
            title = f"Ready to merge ({_plural(len(open_findings), 'non-blocking note')})"
    elif final.blocking > 0:
        conclusion = "action_required"
        title = (
            f"{_plural(final.blocking, 'blocking finding')} "
            f"({_plural(len(open_findings), 'open finding')} total)"
        )
    else:
        conclusion = "neutral"
        title = "Incomplete review"

    lines = [f"### {title}", ""]
    counts = [f"**Verdict:** `{final.verdict}`", f"**Commit:** `{snap.head_sha[:7]}`"]
    if fixed:
        counts.append(f"**Fixed:** {fixed}")
    if dismissed:
        counts.append(f"**Dismissed:** {dismissed}")
    lines.append(" · ".join(counts))

    if final.verdict_reasons:
        lines.append("")
        for reason in final.verdict_reasons[:10]:
            lines.append(f"- {reason}")

    if open_findings:
        lines += ["", "| Severity | Location | Finding |", "| --- | --- | --- |"]
        for finding in open_findings[:20]:
            loc = f"`{finding.path}:{finding.line}`" if finding.line else f"`{finding.path}`"
            clean_title = finding.title.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{finding.severity}` | {loc} | {clean_title} |")
        if len(open_findings) > 20:
            lines.append(f"\n…and {len(open_findings) - 20} more in the summary comment.")

    target_url = summary_url or snap.html_url
    if target_url:
        lines += ["", f"[View full review summary]({target_url})"]

    return CheckSpec(
        conclusion=conclusion,
        title=title[:_MAX_TITLE],
        summary="\n".join(lines)[:_MAX_SUMMARY],
        details_url=target_url,
        external_id=execution_id[:200],
    )


def build_draft_skip_check(pr_url: str, head_sha: str, execution_id: str) -> CheckSpec:
    """Build the skipped Check Run specification for a draft pull request."""
    summary = (
        f"Commit `{head_sha[:7]}` was not reviewed because this pull request is a draft.\n\n"
        "Comment `/msreview review` to review this draft now, or set `review.drafts: true` "
        "in `.morning-star-review.yml`."
    )
    return CheckSpec(
        conclusion="skipped",
        title="Draft pull request — skipped",
        summary=summary,
        details_url=pr_url,
        external_id=execution_id[:200],
    )


def build_failure_check(stage: Stage, head_sha: str, pr_url: str, execution_id: str) -> CheckSpec:
    """Build the failure Check Run specification when a review run fails."""
    summary = (
        f"The review run for commit `{head_sha[:7]}` did not finish (stage `{stage}`).\n\n"
        "Comment `/msreview review` to retry, or re-run the workflow job."
    )
    return CheckSpec(
        conclusion="failure",
        title=f"Review did not finish (stage {stage})"[:_MAX_TITLE],
        summary=summary,
        details_url=pr_url,
        external_id=execution_id[:200],
    )


def _matching_check_run(payload: Any, app_slug: str | None) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    runs = payload.get("check_runs")
    if not isinstance(runs, list):
        return None
    for item in runs:
        if not isinstance(item, dict) or item.get("name") != CHECK_NAME:
            continue
        if app_slug:
            app = item.get("app")
            slug = app.get("slug") if isinstance(app, dict) else None
            if slug and str(slug).lower() != app_slug.lower():
                continue
        if isinstance(item.get("id"), int):
            return item
    return None


def _check_run_matches(existing: dict[str, Any], body: dict[str, Any]) -> bool:
    raw_output = existing.get("output")
    output: dict[str, Any] = raw_output if isinstance(raw_output, dict) else {}
    want_output = body["output"]
    return (
        existing.get("status") == body["status"]
        and existing.get("conclusion") == body["conclusion"]
        and output.get("title") == want_output["title"]
        and output.get("summary") == want_output["summary"]
        and existing.get("details_url") == body.get("details_url")
    )


async def upsert_check_run(
    gh: GitHubHttp,
    owner: str,
    repo: str,
    head_sha: str,
    spec: CheckSpec,
    *,
    app_slug: str | None = None,
) -> list[str]:
    """Create or update ``Morning Star Code Review`` on ``head_sha``.

    Returns non-fatal notes on failure (empty on success). Never raises for
    GitHub errors.
    """
    base = _repo_path(owner, repo)
    body: dict[str, Any] = {
        "status": "completed",
        "conclusion": spec.conclusion,
        "output": {
            "title": spec.title[:_MAX_TITLE],
            "summary": spec.summary[:_MAX_SUMMARY],
        },
    }
    if spec.details_url:
        body["details_url"] = spec.details_url
    if spec.external_id:
        body["external_id"] = spec.external_id

    try:
        existing_payload = await gh.get_json(
            f"{base}/commits/{quote(head_sha, safe='')}/check-runs",
            {"check_name": CHECK_NAME, "per_page": 10},
        )
        existing = _matching_check_run(existing_payload, app_slug)
        if existing is not None:
            if not _check_run_matches(existing, body):
                await gh.patch_json(f"{base}/check-runs/{int(existing['id'])}", body)
        else:
            await gh.post_json(
                f"{base}/check-runs",
                {"name": CHECK_NAME, "head_sha": head_sha, **body},
            )
    except GitHubLasting as exc:
        if exc.status == 403:
            log.info("check run skipped: GitHub App lacks Checks: write permission")
            return [
                "could not update the check run (GitHub App does not have Checks: Read & write)"
            ]
        log.warning("could not update the check run: %s", exc)
        return [f"could not update the check run ({type(exc).__name__}: {exc})"[:300]]
    except _GITHUB_ERRORS as exc:
        log.warning("could not update the check run: %s", exc)
        return [f"could not update the check run ({type(exc).__name__}: {exc})"[:300]]
    return []
