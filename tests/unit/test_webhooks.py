"""Tests for GitHub webhook signature verification, routing, and workflow dispatch."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import pytest
from mistralai.workflows import get_workflow_definition

from morning_star_review.core.config import resolve as resolve_config
from morning_star_review.core.contract import OperatorPolicy, ReviewOutcome, ReviewRequest
from morning_star_review.github.fetch import decide_skip
from morning_star_review.webhooks import (
    WEBHOOK_EXECUTION_TIMEOUT,
    GitHubWebhookWorkflow,
    WebhookDefaults,
    WebhookEvent,
    dispatch_webhook_event,
    handle_http_webhook,
    parse_github_webhook,
    set_webhook_defaults_provider,
    verify_github_signature,
)
from morning_star_review.workflow import CodeReviewWorkflow

HEAD_SHA = "a" * 40


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _pr_payload(
    *,
    action: str = "opened",
    state: str = "open",
    draft: bool = False,
    fork: bool = False,
    author_association: str = "OWNER",
    author_login: str = "alice",
    fork_owner_login: str | None = None,
) -> dict[str, Any]:
    head_owner = fork_owner_login or ("external" if fork else "acme")
    head_repo = (
        {"id": 202, "full_name": f"{head_owner}/widget", "owner": {"login": head_owner}}
        if fork
        else {"id": 101, "full_name": "acme/widget", "owner": {"login": "acme"}}
    )
    return {
        "action": action,
        "number": 12,
        "repository": {"id": 101, "full_name": "acme/widget"},
        "pull_request": {
            "number": 12,
            "state": state,
            "draft": draft,
            "author_association": author_association,
            "user": {"login": author_login},
            "html_url": "https://github.com/acme/widget/pull/12",
            "head": {"sha": HEAD_SHA, "repo": head_repo},
            "base": {"repo": {"id": 101, "full_name": "acme/widget", "owner": {"login": "acme"}}},
        },
    }


def _issue_comment_payload(
    body: str,
    *,
    action: str = "created",
    is_pr: bool = True,
    user_login: str = "alice",
    user_type: str = "User",
) -> dict[str, Any]:
    issue: dict[str, Any] = {
        "number": 12,
        "state": "open",
        "html_url": "https://github.com/acme/widget/pull/12",
    }
    if is_pr:
        issue["pull_request"] = {"html_url": "https://github.com/acme/widget/pull/12"}
    return {
        "action": action,
        "repository": {"full_name": "acme/widget"},
        "issue": issue,
        "comment": {
            "id": 9001,
            "body": body,
            "user": {"login": user_login, "type": user_type},
        },
    }


def _review_comment_payload(
    body: str, *, user_login: str = "alice", user_type: str = "User"
) -> dict[str, Any]:
    return {
        "action": "created",
        "repository": {"full_name": "acme/widget"},
        "pull_request": {
            "number": 12,
            "state": "open",
            "html_url": "https://github.com/acme/widget/pull/12",
        },
        "comment": {
            "id": 9002,
            "body": body,
            "user": {"login": user_login, "type": user_type},
        },
    }


def test_verify_github_signature() -> None:
    body = b'{"zen":"keep it logically awesome"}'
    secret = "whsec_test_123"
    sig = _sign(body, secret)

    assert verify_github_signature(body, sig, secret) is True
    assert verify_github_signature(body, sig, "wrong") is False
    assert verify_github_signature(body + b" ", sig, secret) is False
    assert verify_github_signature(body, "md5=abc", secret) is False
    assert verify_github_signature(body, None, secret) is False


def test_parse_pull_request_events() -> None:
    d_open = parse_github_webhook("pull_request", _pr_payload(action="opened"), delivery_id="del-1")
    assert d_open.action == "dispatch"
    assert d_open.reason == "pull_request:opened"
    assert d_open.request is not None
    assert d_open.request.pr_url == "https://github.com/acme/widget/pull/12"
    assert d_open.request.expected_head_sha == HEAD_SHA
    assert d_open.execution_id is not None

    d_draft = parse_github_webhook("pull_request", _pr_payload(action="opened", draft=True))
    assert d_draft.action == "dispatch"
    assert d_draft.request is not None
    assert d_draft.request.policy.review_drafts is False

    d_draft_allowed = parse_github_webhook(
        "pull_request", _pr_payload(action="opened", draft=True), review_drafts=True
    )
    assert d_draft_allowed.action == "dispatch"
    assert d_draft_allowed.request is not None
    assert d_draft_allowed.request.policy.review_drafts is True

    d_ready = parse_github_webhook(
        "pull_request", _pr_payload(action="ready_for_review", draft=False)
    )
    assert d_ready.action == "dispatch"

    d_closed = parse_github_webhook("pull_request", _pr_payload(action="closed", state="closed"))
    assert d_closed.action == "ignored"

    for assoc in ("FIRST_TIME_CONTRIBUTOR", "MEMBER", "COLLABORATOR"):
        d_untrusted_fork = parse_github_webhook(
            "pull_request",
            _pr_payload(
                action="opened",
                fork=True,
                author_association=assoc,
                author_login="alice",
                fork_owner_login="alice",
            ),
        )
        assert d_untrusted_fork.action == "ignored"
        assert d_untrusted_fork.reason == "fork_pr_requires_approval"

    d_owner_other_fork = parse_github_webhook(
        "pull_request",
        _pr_payload(
            action="opened",
            fork=True,
            author_association="OWNER",
            author_login="owner-user",
            fork_owner_login="someone-else",
        ),
    )
    assert d_owner_other_fork.action == "ignored"
    assert d_owner_other_fork.reason == "fork_pr_requires_approval"

    d_owner_own_fork = parse_github_webhook(
        "pull_request",
        _pr_payload(
            action="opened",
            fork=True,
            author_association="OWNER",
            author_login="owner-user",
            fork_owner_login="owner-user",
        ),
    )
    assert d_owner_own_fork.action == "dispatch"

    d_opt_in_fork = parse_github_webhook(
        "pull_request",
        _pr_payload(action="opened", fork=True, author_association="NONE"),
        allow_fork_prs=True,
    )
    assert d_opt_in_fork.action == "dispatch"


def test_webhook_workflow_execution_timeout_exceeds_child_timeout() -> None:
    webhook_def = get_workflow_definition(GitHubWebhookWorkflow)
    review_def = get_workflow_definition(CodeReviewWorkflow)
    assert webhook_def.execution_timeout == WEBHOOK_EXECUTION_TIMEOUT
    assert webhook_def.execution_timeout > review_def.execution_timeout


def test_parse_issue_comment_commands() -> None:
    d_rev = parse_github_webhook(
        "issue_comment", _issue_comment_payload("/msreview review"), bot_login="msreview[bot]"
    )
    assert d_rev.action == "dispatch"
    assert d_rev.reason == "issue_comment:review"
    assert d_rev.request is not None
    assert d_rev.request.trigger_command == "review"
    assert d_rev.request.force is False
    assert d_rev.request.trigger_author == "alice"

    d_full = parse_github_webhook(
        "issue_comment", _issue_comment_payload("/msreview full"), bot_login="msreview[bot]"
    )
    assert d_full.action == "dispatch"
    assert d_full.request is not None
    assert d_full.request.trigger_command == "full"
    assert d_full.request.force is False

    cfg, _ = resolve_config(None, d_full.request.overrides, d_full.request.policy)
    assert (
        decide_skip(
            d_full.request,
            state="open",
            merged=False,
            draft=False,
            head_sha=HEAD_SHA,
            prior=None,
            cfg=cfg,
            trigger_allowed=False,
        )
        == "unauthorized"
    )
    forced_unauth = ReviewRequest(
        pr_url="https://github.com/acme/widget/pull/12",
        repo="acme/widget",
        mode="ci",
        force=True,
        trigger_command="full",
        trigger_author="outsider",
        policy=OperatorPolicy(trust_repo_config_models=True),
        run_label="test",
    )
    assert (
        decide_skip(
            forced_unauth,
            state="open",
            merged=False,
            draft=False,
            head_sha=HEAD_SHA,
            prior=None,
            cfg=cfg,
            trigger_allowed=False,
        )
        == "unauthorized"
    )

    d_dismiss = parse_github_webhook(
        "issue_comment",
        _issue_comment_payload("/msreview dismiss f123456 intentional"),
        bot_login="msreview[bot]",
    )
    assert d_dismiss.action == "dispatch"
    assert d_dismiss.reason == "issue_comment:dismiss"
    assert d_dismiss.request is not None
    assert d_dismiss.request.refresh is True

    d_bot = parse_github_webhook(
        "issue_comment",
        _issue_comment_payload("/msreview review", user_login="msreview[bot]", user_type="Bot"),
        bot_login="msreview[bot]",
    )
    assert d_bot.action == "ignored"
    assert d_bot.reason == "bot_comment"

    d_issue = parse_github_webhook(
        "issue_comment", _issue_comment_payload("/msreview review", is_pr=False)
    )
    assert d_issue.action == "ignored"
    assert d_issue.reason == "not_a_pull_request"

    d_chatter = parse_github_webhook("issue_comment", _issue_comment_payload("LGTM!"))
    assert d_chatter.action == "ignored"
    assert d_chatter.reason == "no_command"


def test_parse_review_comment_commands() -> None:
    d_ask = parse_github_webhook(
        "pull_request_review_comment",
        _review_comment_payload("/msreview ask why is this unsafe?"),
        bot_login="msreview[bot]",
    )
    assert d_ask.action == "dispatch"
    assert d_ask.reason == "pull_request_review_comment:ask"
    assert d_ask.request is not None
    assert d_ask.request.refresh is True

    d_mention = parse_github_webhook(
        "pull_request_review_comment",
        _review_comment_payload("@msreview can you double-check this guard?"),
        bot_login="msreview[bot]",
    )
    assert d_mention.action == "dispatch"
    assert d_mention.reason == "pull_request_review_comment:ask"

    d_plain = parse_github_webhook(
        "pull_request_review_comment",
        _review_comment_payload("Good catch, fixing now."),
        bot_login="msreview[bot]",
    )
    assert d_plain.action == "ignored"
    assert d_plain.reason == "no_thread_command"


def test_handle_http_webhook() -> None:
    secret = "whsec_abc"
    body = json.dumps(_pr_payload(action="synchronize")).encode("utf-8")

    status_401, resp_401, dec_401 = handle_http_webhook(
        {"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": "sha256=" + "0" * 64},
        body,
        secret=secret,
    )
    assert status_401 == 401
    assert resp_401["error"] == "invalid_signature"
    assert dec_401 is None

    status_400, _, _ = handle_http_webhook(
        {"X-Hub-Signature-256": _sign(body, secret)},
        body,
        secret=secret,
    )
    assert status_400 == 400

    status_202, resp_202, dec_202 = handle_http_webhook(
        {
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "del-99",
            "X-Hub-Signature-256": _sign(body, secret),
        },
        body,
        secret=secret,
    )
    assert status_202 == 202
    assert resp_202["status"] == "dispatched"
    assert dec_202 is not None and dec_202.request is not None

    ping_body = b'{"zen":"ok"}'
    status_200, resp_200, _ = handle_http_webhook(
        {"X-GitHub-Event": "ping", "X-Hub-Signature-256": _sign(ping_body, secret)},
        ping_body,
        secret=secret,
    )
    assert status_200 == 200
    assert resp_200["status"] == "ignored"


@pytest.mark.asyncio
async def test_github_webhook_workflow_local_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    ignored = await dispatch_webhook_event(WebhookEvent(event_name="ping", payload={"zen": "hi"}))
    assert ignored.status == "ignored"
    assert ignored.reason == "ping"

    expected_outcome = ReviewOutcome(
        status="posted",
        pr_url="https://github.com/acme/widget/pull/12",
        execution_id="exec-test-1",
        head_sha=HEAD_SHA,
        verdict="clean",
    )

    async def fake_run(req: Any) -> ReviewOutcome:
        assert req.pr_url == "https://github.com/acme/widget/pull/12"
        return expected_outcome

    monkeypatch.setattr("morning_star_review.webhooks.run_review_workflow", fake_run)
    dispatched = await dispatch_webhook_event(
        WebhookEvent(event_name="pull_request", delivery_id="d1", payload=_pr_payload())
    )
    assert dispatched.status == "dispatched"
    assert dispatched.outcome == expected_outcome
    assert dispatched.execution_id is not None

    set_webhook_defaults_provider(
        lambda: WebhookDefaults(bot_login="discovered-bot[bot]", deadline_minutes=30.0)
    )
    try:
        mention_res = await dispatch_webhook_event(
            WebhookEvent(
                event_name="pull_request_review_comment",
                delivery_id="d2",
                payload=_review_comment_payload("@discovered-bot why is this needed?"),
            )
        )
        assert mention_res.status == "dispatched"
        assert mention_res.reason == "pull_request_review_comment:ask"
    finally:
        set_webhook_defaults_provider(None)
