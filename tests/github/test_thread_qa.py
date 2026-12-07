"""Interactive inline-thread Q&A: parsing, collection, auto-dismissal, and idempotent replies."""

from __future__ import annotations

from typing import Any

from builders import make_ctx, make_final, make_req, make_snap, make_state
from fakegh import BOT, FakeGitHub

from morning_star_review.core.contract import PriorFinding, ThreadAnswer, ThreadQuestion
from morning_star_review.github.commands import collect_thread_questions, parse_ask_question
from morning_star_review.github.http import GitHubHttp
from morning_star_review.github.publish import publish
from morning_star_review.github.state import finding_marker, qa_marker
from morning_star_review.review import finalize

FID = "f0123456789ab"


def test_parse_ask_question_supports_command_and_mention() -> None:
    assert (
        parse_ask_question("/msreview ask Why does this overflow?", bot_login=BOT)
        == "Why does this overflow?"
    )
    assert (
        parse_ask_question("@msr-test-app isn't this already checked in caller?", bot_login=BOT)
        == "isn't this already checked in caller?"
    )
    assert (
        parse_ask_question("@msr-test-app[bot]: please double check line 12", bot_login=BOT)
        == "please double check line 12"
    )
    assert parse_ask_question("```\n/msreview ask ignored in code\n```", bot_login=BOT) is None
    assert parse_ask_question("> @msr-test-app quoted", bot_login=BOT) is None
    assert parse_ask_question("just a normal reply", bot_login=BOT) is None


async def test_collect_thread_questions_filters_answered_and_permissions() -> None:
    root = {
        "id": 100,
        "path": "src/app.py",
        "line": 14,
        "body": f"**High · bug**\n\n{finding_marker(FID)}",
        "user": {"login": BOT},
        "in_reply_to_id": None,
        "created_at": "2026-11-24T10:00:00Z",
    }
    already_q = {
        "id": 101,
        "path": "src/app.py",
        "line": 14,
        "body": "/msreview ask first question",
        "user": {"login": "author"},
        "in_reply_to_id": 100,
        "created_at": "2026-11-24T10:01:00Z",
    }
    bot_reply = {
        "id": 102,
        "path": "src/app.py",
        "line": 14,
        "body": f"Answered.\n\n{qa_marker(101)}",
        "user": {"login": BOT},
        "in_reply_to_id": 100,
        "created_at": "2026-11-24T10:02:00Z",
    }
    outsider_q = {
        "id": 103,
        "path": "src/app.py",
        "line": 14,
        "body": "/msreview ask outsider question",
        "user": {"login": "outsider"},
        "in_reply_to_id": 100,
        "created_at": "2026-11-24T10:03:00Z",
    }
    new_q = {
        "id": 104,
        "path": "src/app.py",
        "line": 14,
        "body": "@msr-test-app is this really reachable?",
        "user": {"login": "maintainer"},
        "in_reply_to_id": 100,
        "created_at": "2026-11-24T10:04:00Z",
    }
    pf = PriorFinding(
        id=FID,
        path="src/app.py",
        line=14,
        severity="high",
        title="Off-by-one",
        evidence="end = start + size + 1",
        comment_id=100,
        thread_id="PRRT_100",
        state="open",
    )
    roles = {"maintainer": "write", "author": "read", "outsider": "none"}

    async def perm(login: str) -> str:
        return roles.get(login, "none")

    qs = await collect_thread_questions(
        [root, already_q, bot_reply, outsider_q, new_q],
        bot_login=BOT,
        pr_author="author",
        author_may_dismiss=True,
        prior_findings=[pf],
        permission=perm,
    )
    assert len(qs) == 1
    assert qs[0].comment_id == 104
    assert qs[0].reply_to_id == 100
    assert qs[0].can_dismiss is True
    assert qs[0].question == "is this really reachable?"


def test_finalize_auto_dismisses_only_when_questioner_can_dismiss(tmp_path: Any) -> None:
    from morning_star_review.core.contract import AnchorFile, AnchorMap, Prepared
    from morning_star_review.review import RunInfo

    pf = PriorFinding(
        id=FID,
        path="ledger/service.py",
        line=14,
        severity="high",
        title="Off-by-one",
        evidence="end = start + size + 1",
        comment_id=100,
        thread_id="PRRT_100",
        state="open",
    )
    q = ThreadQuestion(
        finding_id=FID,
        comment_id=104,
        reply_to_id=100,
        thread_id="PRRT_100",
        by="maintainer",
        can_dismiss=True,
        question="Caller clamps end.",
        path="ledger/service.py",
        line=14,
    )
    ans = ThreadAnswer(
        finding_id=FID,
        question_comment_id=104,
        reply_to_id=100,
        thread_id="PRRT_100",
        verdict="dismissed",
        answer="Confirmed in `ledger/caller.py:9`.",
        dismiss_reason="clamped by caller",
    )
    prior_state = make_state(findings=[pf])
    snap = make_snap(tmp_path, prior=prior_state, thread_questions=[q])
    prep = Prepared(
        job_root=snap.run_dir,
        repo_dir=snap.run_dir,
        scope="carry_over",
        since_sha=prior_state.head_sha,
        prompt_sha256="0" * 64,
        prompt_chars=0,
        inlined_paths=[],
        on_demand_paths=[],
        excluded=[],
        reviewable_paths=["ledger/service.py"],
        anchors_sha256="0" * 64,
        prior_for_prompt=[],
        roles=snap.config.roles,
        budgets=snap.config.budgets,
        boundary="0a1b2c3d",
    )
    anchors = AnchorMap(
        files={
            "ledger/service.py": AnchorFile(
                path="ledger/service.py", right_lines=[14], hunks=[(14, 14)]
            )
        },
        renamed_from={},
    )
    info = RunInfo(
        execution_id="exec-1",
        run_label="cli:test",
        tool_version="0.6.0",
        reviewed_at="2026-11-24T12:00:00Z",
    )
    final = finalize(
        snap,
        prep,
        None,
        None,
        anchors,
        lambda _p: ["end = start + size + 1"] * 20,
        info,
        thread_answers=[ans],
    )
    assert final.verdict == "clean"
    assert final.thread_answers[0].auto_dismissed is True
    assert any(p.id == FID and p.action == "dismissed" for p in final.priors)

    # Without dismiss rights, the answer stays posted but the finding stays open.
    snap_ro = make_snap(
        tmp_path,
        prior=prior_state,
        thread_questions=[q.model_copy(update={"can_dismiss": False})],
    )
    final_ro = finalize(
        snap_ro,
        prep,
        None,
        None,
        anchors,
        lambda _p: ["end = start + size + 1"] * 20,
        info,
        thread_answers=[ans],
    )
    assert final_ro.thread_answers[0].auto_dismissed is False
    assert any(p.id == FID and p.action == "keep_open" for p in final_ro.priors)


async def test_publish_posts_idempotent_thread_qa_replies(tmp_path: Any) -> None:
    fake = FakeGitHub()
    root = fake.add_review_comment("src/app.py", 14, f"**High · bug**\n\n{finding_marker(FID)}")
    ans = ThreadAnswer(
        finding_id=FID,
        question_comment_id=205,
        reply_to_id=root["id"],
        verdict="upheld",
        answer="Verified at `src/app.py:14`: `end` exceeds list bounds.",
    )
    snap = make_snap(tmp_path)
    final = make_final([]).model_copy(update={"thread_answers": [ans]})
    req = make_req()
    ctx = make_ctx(tmp_path)
    async with GitHubHttp("tok", transport=fake.transport) as gh:
        out1 = await publish(req, snap, final, ctx, gh)
        assert out1.status == "posted"
        qa_replies = [c for c in fake.review_comments if c.get("in_reply_to_id") == root["id"]]
        assert len(qa_replies) == 1
        assert qa_marker(205) in qa_replies[0]["body"]
        assert "src/app.py:14" in qa_replies[0]["body"]

        # Re-running publish must NOT duplicate the Q&A reply.
        out2 = await publish(req, snap, final, ctx, gh)
        assert out2.status == "posted"
        qa_replies_after = [
            c for c in fake.review_comments if c.get("in_reply_to_id") == root["id"]
        ]
        assert len(qa_replies_after) == 1


async def test_build_snapshot_collects_inline_dismiss_commands(tmp_path: Any) -> None:
    from morning_star_review.core.contract import PriorState
    from morning_star_review.github.fetch import build_snapshot
    from morning_star_review.github.state import SUMMARY_MARKER, encode_state

    fake = FakeGitHub()
    fake.collaborators["alice"] = "write"
    root = fake.add_review_comment("src/app.py", 14, f"**High · bug**\n\n{finding_marker(FID)}")
    prior = PriorState(
        version=1,
        tool_version="0.6.0",
        head_sha=fake.pr["head"]["sha"],
        merge_base_sha=fake.pr["base"]["sha"],
        verdict="findings",
        complete=True,
        config_hash="0" * 64,
        reviewed_at="2026-11-24T10:00:00Z",
        findings=[
            PriorFinding(
                id=FID,
                severity="high",
                category="correctness",
                path="src/app.py",
                line=14,
                title="Off-by-one",
                evidence="end = start + size + 1",
                explanation="Inclusive upper bound.",
                comment_id=root["id"],
                state="open",
            )
        ],
    )
    fake.add_issue_comment(
        f"{SUMMARY_MARKER}\n\nSummary\n\n{encode_state(prior)}",
    )
    fake.add_review_comment(
        "src/app.py",
        14,
        f"/msreview dismiss {FID} intentional inclusive bound",
        login="alice",
        in_reply_to=root["id"],
    )
    req = make_req(refresh=True)
    ctx = make_ctx(tmp_path)
    async with GitHubHttp("tok", transport=fake.transport) as gh:
        snap = await build_snapshot(req, ctx, gh, tmp_path)
    assert any(d.id == FID and d.by == "alice" for d in snap.dismiss_commands)
