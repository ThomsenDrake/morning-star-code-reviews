"""GitHub webhook parsing, signature verification, and Mistral Managed Workflow routing.

Supports zero-YAML repository reviews when connected to Mistral Webhooks
(``https://webhooks.mistral.ai/providers/github/sources/{webhook_id}``) or a direct
GitHub App webhook endpoint.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import Any, Literal

from mistralai import workflows
from pydantic import Field

with workflows.workflow.unsafe.imports_passed_through():
    from morning_star_review.core.contract import (
        Contract,
        OperatorPolicy,
        PresetName,
        ReviewOutcome,
        ReviewRequest,
        RunOverrides,
    )
    from morning_star_review.core.naming import parse_pr_url
    from morning_star_review.github.commands import (
        parse_ask_question,
        parse_dismiss_lines,
        parse_review_command,
    )
    from morning_star_review.github.state import is_bot_comment
    from morning_star_review.workflow import (
        EXECUTION_TIMEOUT,
        CodeReviewWorkflow,
        run_review_workflow,
    )

__all__ = [
    "WEBHOOK_EXECUTION_TIMEOUT",
    "WEBHOOK_WF_NAME",
    "GitHubWebhookWorkflow",
    "WebhookDecision",
    "WebhookDefaults",
    "WebhookEvent",
    "WebhookResult",
    "dispatch_webhook_event",
    "handle_http_webhook",
    "load_webhook_defaults",
    "make_webhook_execution_id",
    "parse_github_webhook",
    "set_webhook_defaults_provider",
    "verify_github_signature",
]

WEBHOOK_WF_NAME = "msreview-github-webhook"
WEBHOOK_EXECUTION_TIMEOUT: timedelta = EXECUTION_TIMEOUT + timedelta(minutes=10)

_PR_TRIGGER_ACTIONS = frozenset({"opened", "synchronize", "reopened", "ready_for_review"})
_TRUSTED_FORK_ASSOCIATIONS = frozenset({"OWNER"})
_SAFE_SLUG = re.compile(r"[^a-z0-9-]+")
_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_CHILD_TIMEOUT_MARGIN_MIN = 5.0


class WebhookDefaults(Contract):
    """Managed worker defaults fetched via an activity for deterministic webhook routing."""

    bot_login: str | None = Field(default=None, max_length=100)
    deadline_minutes: float | None = Field(default=None, ge=1.0, le=300.0)
    allow_fork_prs: bool = False


_defaults_lock = threading.Lock()
_defaults_provider: Callable[[], WebhookDefaults] | None = None


def set_webhook_defaults_provider(provider: Callable[[], WebhookDefaults] | None) -> None:
    """Install or clear the managed worker webhook defaults provider."""
    global _defaults_provider
    with _defaults_lock:
        _defaults_provider = provider


@workflows.activity(
    name="msreview_webhook_defaults",
    start_to_close_timeout=timedelta(seconds=30),
    retry_policy_max_attempts=2,
)
async def load_webhook_defaults() -> WebhookDefaults:
    """Read managed worker webhook defaults inside an activity for workflow determinism."""
    with _defaults_lock:
        provider = _defaults_provider
    if provider is None:
        return WebhookDefaults()
    return provider()


class WebhookEvent(Contract):
    """Input to ``GitHubWebhookWorkflow``."""

    event_name: str = Field(min_length=1, max_length=100)
    delivery_id: str = Field(default="", max_length=100)
    payload: dict[str, Any]
    bot_login: str | None = Field(default=None, max_length=100)
    default_preset: PresetName | None = None
    review_drafts: bool = False
    allow_unknown_models: bool = False
    allow_fork_prs: bool = False
    deadline_minutes: float | None = Field(default=None, ge=1.0, le=300.0)


class WebhookDecision(Contract):
    """Routing decision for one GitHub webhook delivery."""

    action: Literal["dispatch", "ignored"]
    reason: str = Field(min_length=1, max_length=200)
    request: ReviewRequest | None = None
    execution_id: str | None = Field(default=None, max_length=200)


class WebhookResult(Contract):
    """Output from ``GitHubWebhookWorkflow``."""

    status: Literal["dispatched", "ignored"]
    reason: str = Field(min_length=1, max_length=200)
    execution_id: str | None = Field(default=None, max_length=200)
    outcome: ReviewOutcome | None = None


def _header(headers: Mapping[str, str], name: str) -> str:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return ""


def verify_github_signature(body: bytes, signature_header: str | None, secret: str) -> bool:
    """Verify GitHub's ``X-Hub-Signature-256`` HMAC-SHA256 signature in constant time."""
    if not secret or not signature_header:
        return False
    prefix = "sha256="
    if not signature_header.startswith(prefix):
        return False
    provided = signature_header[len(prefix) :].strip().lower()
    if len(provided) != 64:
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, provided)


def make_webhook_execution_id(
    repo: str,
    pr_number: int,
    *,
    delivery_id: str = "",
    head_sha: str | None = None,
    suffix_hint: str = "",
) -> str:
    """Deterministic, Temporal-safe workflow execution id for a webhook delivery."""
    slug = _SAFE_SLUG.sub("-", repo.lower()).strip("-")[:48] or "repo"
    seed = "|".join([repo, str(pr_number), delivery_id, head_sha or "", suffix_hint])
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
    return f"msreview-{slug}-pr{pr_number}-{digest}"


def _canonical_pr_info(pr_url: str, repo_full_name: str, number: int) -> tuple[str, str] | None:
    if pr_url:
        try:
            ref = parse_pr_url(pr_url)
            return ref.canonical_url, ref.full_name
        except ValueError:
            pass
    if repo_full_name and number >= 1:
        from morning_star_review.core.naming import github_server_url

        candidate = f"{github_server_url()}/{repo_full_name}/pull/{number}"
        try:
            ref = parse_pr_url(candidate)
            return ref.canonical_url, ref.full_name
        except ValueError:
            return None
    return None


def _is_bot_actor(actor: Any, bot_login: str | None) -> bool:
    if not isinstance(actor, dict):
        return False
    if str(actor.get("type") or "").lower() == "bot":
        return True
    login = str(actor.get("login") or "").strip().lower()
    return bool(bot_login and login == bot_login.strip().lower())


def _policy(
    *,
    review_drafts: bool,
    default_preset: PresetName | None,
    allow_unknown_models: bool,
) -> OperatorPolicy:
    return OperatorPolicy(
        trust_repo_config_models=True,
        review_drafts=review_drafts,
        default_preset=default_preset,
        allow_unknown_models=allow_unknown_models,
    )


def _delivery_tag(delivery_id: str, fallback: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "", delivery_id)[:32]
    return clean or fallback


def _is_fork_pr(pr: Mapping[str, Any]) -> bool:
    raw_head = pr.get("head")
    raw_base = pr.get("base")
    if not isinstance(raw_head, dict) or not isinstance(raw_base, dict):
        return False
    if "repo" not in raw_head or "repo" not in raw_base:
        return False
    head_repo = raw_head.get("repo")
    base_repo = raw_base.get("repo")
    if head_repo is None:
        return True
    if not isinstance(head_repo, dict) or not isinstance(base_repo, dict):
        return False
    head_id = head_repo.get("id")
    base_id = base_repo.get("id")
    if head_id is not None and base_id is not None:
        return head_id != base_id
    head_full = str(head_repo.get("full_name") or "").strip().lower()
    base_full = str(base_repo.get("full_name") or "").strip().lower()
    return bool(head_full and base_full and head_full != base_full)


def _is_author_owned_fork(pr: Mapping[str, Any]) -> bool:
    raw_user = pr.get("user")
    raw_head = pr.get("head")
    if not isinstance(raw_user, dict) or not isinstance(raw_head, dict):
        return False
    raw_head_repo = raw_head.get("repo")
    if not isinstance(raw_head_repo, dict):
        return False
    raw_owner = raw_head_repo.get("owner")
    if not isinstance(raw_owner, dict):
        return False
    author = str(raw_user.get("login") or "").strip().lower()
    repo_owner = str(raw_owner.get("login") or "").strip().lower()
    return bool(author and repo_owner and author == repo_owner)


def parse_github_webhook(
    event_name: str,
    payload: Mapping[str, Any],
    *,
    delivery_id: str = "",
    bot_login: str | None = None,
    default_preset: PresetName | None = None,
    review_drafts: bool = False,
    allow_unknown_models: bool = False,
    allow_fork_prs: bool = False,
) -> WebhookDecision:
    """Translate a GitHub webhook event into either a ``ReviewRequest`` or an ignore reason."""
    event = event_name.strip().lower()
    if event == "ping":
        return WebhookDecision(action="ignored", reason="ping")

    repo_obj = payload.get("repository")
    repo_full = str(repo_obj.get("full_name") or "") if isinstance(repo_obj, dict) else ""
    action = str(payload.get("action") or "").strip().lower()
    policy = _policy(
        review_drafts=review_drafts,
        default_preset=default_preset,
        allow_unknown_models=allow_unknown_models,
    )

    if event == "pull_request":
        if action not in _PR_TRIGGER_ACTIONS:
            return WebhookDecision(action="ignored", reason=f"pull_request_action:{action}")
        pr = payload.get("pull_request")
        if not isinstance(pr, dict):
            return WebhookDecision(action="ignored", reason="missing_pull_request")
        if str(pr.get("state") or "").lower() != "open":
            return WebhookDecision(action="ignored", reason="pr_not_open")
        author_assoc = str(pr.get("author_association") or "").strip().upper()
        if _is_fork_pr(pr) and not allow_fork_prs:
            trusted_own_fork = author_assoc in _TRUSTED_FORK_ASSOCIATIONS and _is_author_owned_fork(
                pr
            )
            if not trusted_own_fork:
                return WebhookDecision(action="ignored", reason="fork_pr_requires_approval")
        number = int(pr.get("number") or payload.get("number") or 0)
        resolved = _canonical_pr_info(str(pr.get("html_url") or ""), repo_full, number)
        if resolved is None:
            return WebhookDecision(action="ignored", reason="invalid_pr_url")
        canonical_url, repo_name = resolved
        raw_head = pr.get("head")
        head = raw_head if isinstance(raw_head, dict) else {}
        raw_sha = str(head.get("sha") or "").strip().lower()
        head_sha = raw_sha if _SHA_RE.fullmatch(raw_sha) else None
        tag = _delivery_tag(delivery_id, (head_sha or action)[:12])
        req = ReviewRequest(
            pr_url=canonical_url,
            repo=repo_name,
            mode="ci",
            expected_head_sha=head_sha,
            post="auto",
            overrides=RunOverrides(),
            policy=policy,
            run_label=f"webhook:{repo_name}#{number}/{tag}"[:200],
        )
        exec_id = make_webhook_execution_id(
            repo_name, number, delivery_id=delivery_id, head_sha=head_sha, suffix_hint=action
        )
        return WebhookDecision(
            action="dispatch",
            reason=f"pull_request:{action}",
            request=req,
            execution_id=exec_id,
        )

    if event == "issue_comment":
        if action != "created":
            return WebhookDecision(action="ignored", reason=f"issue_comment_action:{action}")
        issue = payload.get("issue")
        comment = payload.get("comment")
        if not isinstance(issue, dict) or not isinstance(comment, dict):
            return WebhookDecision(action="ignored", reason="missing_comment")
        if "pull_request" not in issue:
            return WebhookDecision(action="ignored", reason="not_a_pull_request")
        if str(issue.get("state") or "").lower() != "open":
            return WebhookDecision(action="ignored", reason="pr_not_open")
        if is_bot_comment(comment, bot_login) or _is_bot_actor(comment.get("user"), bot_login):
            return WebhookDecision(action="ignored", reason="bot_comment")
        body = str(comment.get("body") or "")
        review_cmd = parse_review_command(body)
        dismiss_lines = parse_dismiss_lines(body)
        if review_cmd is None and not dismiss_lines:
            return WebhookDecision(action="ignored", reason="no_command")
        number = int(issue.get("number") or 0)
        raw_pr_info = issue.get("pull_request")
        pr_info = raw_pr_info if isinstance(raw_pr_info, dict) else {}
        resolved = _canonical_pr_info(
            str(pr_info.get("html_url") or issue.get("html_url") or ""), repo_full, number
        )
        if resolved is None:
            return WebhookDecision(action="ignored", reason="invalid_pr_url")
        canonical_url, repo_name = resolved
        raw_user = comment.get("user")
        user = raw_user if isinstance(raw_user, dict) else {}
        author = str(user.get("login") or "").strip()[:100] or None
        comment_id = str(comment.get("id") or "")
        tag = _delivery_tag(delivery_id, f"c{comment_id}" if comment_id else "comment")
        if review_cmd is not None:
            req = ReviewRequest(
                pr_url=canonical_url,
                repo=repo_name,
                mode="ci",
                post="auto",
                force=False,
                trigger_command=review_cmd,
                trigger_author=author,
                overrides=RunOverrides(),
                policy=policy,
                run_label=f"webhook:{repo_name}#{number}/{tag}"[:200],
            )
            reason = f"issue_comment:{review_cmd}"
        else:
            req = ReviewRequest(
                pr_url=canonical_url,
                repo=repo_name,
                mode="ci",
                post="auto",
                refresh=True,
                trigger_author=author,
                overrides=RunOverrides(),
                policy=policy,
                run_label=f"webhook:{repo_name}#{number}/{tag}"[:200],
            )
            reason = "issue_comment:dismiss"
        exec_id = make_webhook_execution_id(
            repo_name, number, delivery_id=delivery_id, suffix_hint=f"ic-{comment_id}"
        )
        return WebhookDecision(
            action="dispatch",
            reason=reason,
            request=req,
            execution_id=exec_id,
        )

    if event == "pull_request_review_comment":
        if action != "created":
            return WebhookDecision(
                action="ignored", reason=f"pull_request_review_comment_action:{action}"
            )
        pr = payload.get("pull_request")
        comment = payload.get("comment")
        if not isinstance(pr, dict) or not isinstance(comment, dict):
            return WebhookDecision(action="ignored", reason="missing_review_comment")
        if str(pr.get("state") or "").lower() != "open":
            return WebhookDecision(action="ignored", reason="pr_not_open")
        if is_bot_comment(comment, bot_login) or _is_bot_actor(comment.get("user"), bot_login):
            return WebhookDecision(action="ignored", reason="bot_comment")
        body = str(comment.get("body") or "")
        question = parse_ask_question(body, bot_login=bot_login)
        dismiss_lines = parse_dismiss_lines(body)
        if question is None and not dismiss_lines:
            return WebhookDecision(action="ignored", reason="no_thread_command")
        number = int(pr.get("number") or 0)
        resolved = _canonical_pr_info(str(pr.get("html_url") or ""), repo_full, number)
        if resolved is None:
            return WebhookDecision(action="ignored", reason="invalid_pr_url")
        canonical_url, repo_name = resolved
        raw_user = comment.get("user")
        user = raw_user if isinstance(raw_user, dict) else {}
        author = str(user.get("login") or "").strip()[:100] or None
        comment_id = str(comment.get("id") or "")
        tag = _delivery_tag(delivery_id, f"rc{comment_id}" if comment_id else "review-comment")
        req = ReviewRequest(
            pr_url=canonical_url,
            repo=repo_name,
            mode="ci",
            post="auto",
            refresh=True,
            trigger_author=author,
            overrides=RunOverrides(),
            policy=policy,
            run_label=f"webhook:{repo_name}#{number}/{tag}"[:200],
        )
        exec_id = make_webhook_execution_id(
            repo_name, number, delivery_id=delivery_id, suffix_hint=f"rc-{comment_id}"
        )
        return WebhookDecision(
            action="dispatch",
            reason="pull_request_review_comment:ask"
            if question is not None
            else "pull_request_review_comment:dismiss",
            request=req,
            execution_id=exec_id,
        )

    return WebhookDecision(action="ignored", reason=f"unsupported_event:{event}")


def handle_http_webhook(
    headers: Mapping[str, str],
    body: bytes,
    *,
    secret: str | None = None,
    bot_login: str | None = None,
    default_preset: PresetName | None = None,
    review_drafts: bool = False,
    allow_unknown_models: bool = False,
    allow_fork_prs: bool = False,
) -> tuple[int, dict[str, Any], WebhookDecision | None]:
    """Validate and parse a raw HTTP GitHub webhook request.

    Returns ``(http_status, response_body, decision)``.
    """
    if secret:
        sig = _header(headers, "X-Hub-Signature-256")
        if not verify_github_signature(body, sig, secret):
            return 401, {"error": "invalid_signature"}, None

    event_name = _header(headers, "X-GitHub-Event").strip()
    if not event_name:
        return 400, {"error": "missing_github_event_header"}, None

    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 400, {"error": "invalid_json"}, None
    if not isinstance(parsed, dict):
        return 400, {"error": "payload_must_be_object"}, None

    delivery_id = _header(headers, "X-GitHub-Delivery").strip()
    decision = parse_github_webhook(
        event_name,
        parsed,
        delivery_id=delivery_id,
        bot_login=bot_login,
        default_preset=default_preset,
        review_drafts=review_drafts,
        allow_unknown_models=allow_unknown_models,
        allow_fork_prs=allow_fork_prs,
    )
    if decision.action == "ignored":
        return 200, {"status": "ignored", "reason": decision.reason}, decision
    return (
        202,
        {
            "status": "dispatched",
            "reason": decision.reason,
            "execution_id": decision.execution_id,
            "pr_url": decision.request.pr_url if decision.request is not None else None,
        },
        decision,
    )


async def dispatch_webhook_event(event: WebhookEvent) -> WebhookResult:
    """Parse ``event`` and run ``CodeReviewWorkflow`` as a child workflow or locally."""
    bot_login = event.bot_login
    deadline_minutes = event.deadline_minutes
    allow_fork_prs = event.allow_fork_prs

    if bot_login is None or deadline_minutes is None or not allow_fork_prs:
        defaults = await load_webhook_defaults()
        if bot_login is None:
            bot_login = defaults.bot_login
        if deadline_minutes is None:
            deadline_minutes = defaults.deadline_minutes
        if not allow_fork_prs:
            allow_fork_prs = defaults.allow_fork_prs

    decision = parse_github_webhook(
        event.event_name,
        event.payload,
        delivery_id=event.delivery_id,
        bot_login=bot_login,
        default_preset=event.default_preset,
        review_drafts=event.review_drafts,
        allow_unknown_models=event.allow_unknown_models,
        allow_fork_prs=allow_fork_prs,
    )
    if decision.action != "dispatch" or decision.request is None:
        return WebhookResult(status="ignored", reason=decision.reason)

    in_wf = False
    try:
        from temporalio import workflow as temporal_wf

        in_wf = temporal_wf.in_workflow()
    except ImportError:
        in_wf = False

    if in_wf:
        child_timeout = (
            min(EXECUTION_TIMEOUT, timedelta(minutes=deadline_minutes + _CHILD_TIMEOUT_MARGIN_MIN))
            if deadline_minutes is not None
            else EXECUTION_TIMEOUT
        )
        outcome = await workflows.execute_workflow(
            CodeReviewWorkflow,
            params=decision.request,
            execution_timeout=child_timeout,
            execution_id=decision.execution_id,
        )
    else:
        outcome = await run_review_workflow(decision.request)

    return WebhookResult(
        status="dispatched",
        reason=decision.reason,
        execution_id=decision.execution_id,
        outcome=outcome,
    )


@workflows.workflow.define(
    name=WEBHOOK_WF_NAME,
    execution_timeout=WEBHOOK_EXECUTION_TIMEOUT,
)
class GitHubWebhookWorkflow:
    """Mistral Workflow entrypoint for GitHub webhook deliveries."""

    @workflows.workflow.entrypoint
    async def run(self, event: WebhookEvent) -> WebhookResult:
        return await dispatch_webhook_event(event)
