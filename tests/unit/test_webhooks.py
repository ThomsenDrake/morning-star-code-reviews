"""Tests for GitHub webhook signature verification, routing, and workflow dispatch."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import pytest

from morning_star_review.core.contract import ReviewOutcome
from morning_star_review.webhooks import (
    WebhookEvent,
    dispatch_webhook_event,
    handle_http_webhook,
    parse_github_webhook,
    verify_github_signature,
)

HEAD_SHA = "a" * 40


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _pr_payload(
    *, action: str = "opened", state: str = "open", draft: bool = False
) -> dict[str, Any]:
    return {
        "action": action,
        "number": 12,
        "repository": {"full_name": "acme/widget"},
        "pull_request": {
            "number": 12,
            "state": state,
            "draft": draft,
            "html_url": "https://github.com/acme/widget/pull/12",
            "head": {"sha": HEAD_SHA},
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
    assert d_draft.action == "ignored"
    assert d_draft.reason == "draft"

    d_draft_allowed = parse_github_webhook(
        "pull_request", _pr_payload(action="opened", draft=True), review_drafts=True
    )
    assert d_draft_allowed.action == "dispatch"

    d_ready = parse_github_webhook(
        "pull_request", _pr_payload(action="ready_for_review", draft=False)
    )
    assert d_ready.action == "dispatch"

    d_closed = parse_github_webhook("pull_request", _pr_payload(action="closed", state="closed"))
    assert d_closed.action == "ignored"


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
    assert d_full.request.force is True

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
