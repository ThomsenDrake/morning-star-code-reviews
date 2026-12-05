from __future__ import annotations

from pathlib import Path

from fakegh import BOT, HEAD, OWNER, REPO, FakeGitHub

from morning_star_review.core.config import resolve as resolve_config
from morning_star_review.core.contract import (
    FinalFinding,
    FinalReview,
    OperatorPolicy,
    PriorState,
    PrSnapshot,
    ReviewOutcome,
    RunOverrides,
)
from morning_star_review.deferred import DeferredPlan, SkipCheckInput, publish_plan
from morning_star_review.github.checks import (
    CHECK_NAME,
    CheckSpec,
    build_draft_skip_check,
    build_failure_check,
    build_review_check,
    upsert_check_run,
)
from morning_star_review.github.http import GitHubHttp


def _client(fake: FakeGitHub) -> GitHubHttp:
    return GitHubHttp("tok", transport=fake.transport)


def _final(
    *,
    verdict: str = "clean",
    ready: bool = True,
    blocking: int = 0,
    findings: list[FinalFinding] | None = None,
) -> FinalReview:
    return FinalReview.model_validate(
        {
            "verdict": verdict,
            "verdict_reasons": [],
            "findings": [f.model_dump(mode="json") for f in (findings or [])],
            "priors": [],
            "summary_md": "summary",
            "report_md": "report",
            "state": PriorState(
                version=1,
                tool_version="0.3.0",
                head_sha=HEAD,
                merge_base_sha="c" * 40,
                complete=verdict != "incomplete",
                verdict=verdict,  # type: ignore[arg-type]
                config_hash="0" * 64,
                reviewed_at="2026-11-24T00:00:00Z",
            ).model_dump(mode="json"),
            "usage": {},
            "cost_usd": 0.0,
            "coverage": {"reviewable": 1, "covered": 1, "excluded": 0},
            "ready": ready,
            "blocking": blocking,
        }
    )


async def test_upsert_check_run_creates_updates_and_is_idempotent() -> None:
    fake = FakeGitHub()
    spec1 = CheckSpec(
        conclusion="action_required",
        title="1 blocking finding (1 open finding total)",
        summary="details v1",
        details_url="https://github.com/octo-org/widgets/pull/7#issuecomment-1",
        external_id="exec-1",
    )
    async with _client(fake) as gh:
        assert await upsert_check_run(gh, OWNER, REPO, HEAD, spec1, app_slug="msr-test-app") == []
        assert len(fake.check_runs) == 1
        assert fake.check_runs[0]["name"] == CHECK_NAME
        assert fake.check_runs[0]["conclusion"] == "action_required"

        writes_before = len(fake.writes)
        assert await upsert_check_run(gh, OWNER, REPO, HEAD, spec1, app_slug="msr-test-app") == []
        assert len(fake.writes) == writes_before

        spec2 = CheckSpec(
            conclusion="success",
            title="Ready to merge — 0 open findings",
            summary="details v2",
            details_url="https://github.com/octo-org/widgets/pull/7#issuecomment-1",
            external_id="exec-2",
        )
        assert await upsert_check_run(gh, OWNER, REPO, HEAD, spec2, app_slug="msr-test-app") == []
        assert len(fake.check_runs) == 1
        assert fake.check_runs[0]["conclusion"] == "success"
        assert fake.check_runs[0]["output"]["title"] == "Ready to merge — 0 open findings"


async def test_upsert_check_run_degrades_gracefully_on_403() -> None:
    fake = FakeGitHub(checks_forbidden=True)
    spec = build_draft_skip_check("https://github.com/octo-org/widgets/pull/7", HEAD, "exec-1")
    async with _client(fake) as gh:
        notes = await upsert_check_run(gh, OWNER, REPO, HEAD, spec, app_slug="msr-test-app")
    assert len(notes) == 1
    assert "Checks: Read & write" in notes[0]
    assert fake.check_runs == []


def test_build_review_check_maps_verdicts(tmp_path: Path) -> None:
    cfg, _ = resolve_config(None, RunOverrides(), OperatorPolicy(trust_repo_config_models=False))
    snap = PrSnapshot(
        owner=OWNER,
        repo=REPO,
        number=7,
        html_url=f"https://github.com/{OWNER}/{REPO}/pull/7",
        title="Test PR",
        body_excerpt="",
        author="dev",
        author_association="MEMBER",
        draft=False,
        state="open",
        merged=False,
        head_sha=HEAD,
        head_repo=f"{OWNER}/{REPO}",
        base_ref="main",
        base_sha="b" * 40,
        merge_base_sha="c" * 40,
        additions=10,
        deletions=2,
        changed_files=1,
        files=[],
        files_json_sha256="0" * 64,
        can_post=True,
        bot_login=BOT,
        config=cfg,
        config_source="default",
        run_dir=str(tmp_path),
    )
    clean = build_review_check(snap, _final(), summary_url="https://example/s", execution_id="e1")
    assert clean.conclusion == "success"
    assert "0 open findings" in clean.title

    finding = FinalFinding(
        id="f0123456789ab",
        path="src/app.py",
        line=42,
        severity="high",
        category="correctness",
        title="Null dereference",
        evidence="x.foo()",
        explanation="x can be None",
        state="open",
        anchor="inline",
    )
    blocking = build_review_check(
        snap,
        _final(verdict="findings", ready=False, blocking=1, findings=[finding]),
        summary_url="https://example/s",
        execution_id="e2",
    )
    assert blocking.conclusion == "action_required"
    assert "1 blocking finding" in blocking.title
    assert "`src/app.py:42`" in blocking.summary

    incomplete = build_review_check(
        snap,
        _final(verdict="incomplete", ready=False, blocking=0),
        summary_url=None,
        execution_id="e3",
    )
    assert incomplete.conclusion == "neutral"
    assert incomplete.title == "Incomplete review"

    failure = build_failure_check("explore", HEAD, snap.html_url, "e4")
    assert failure.conclusion == "failure"
    assert "explore" in failure.title

    draft = build_draft_skip_check(snap.html_url, HEAD, "e5")
    assert draft.conclusion == "skipped"
    assert "/msreview review" in draft.summary


async def test_deferred_skip_plan_publishes_draft_check(monkeypatch, tmp_path: Path) -> None:
    fake = FakeGitHub()
    monkeypatch.setattr(
        "morning_star_review.deferred.GitHubHttp",
        lambda token, **kw: GitHubHttp(token, transport=fake.transport, **kw),
    )
    outcome = ReviewOutcome(
        status="skipped",
        reason="Skipped: the pull request is a draft.",
        pr_url="https://github.com/octo-org/widgets/pull/7",
        head_sha=HEAD,
        execution_id="exec-draft-1",
    )
    plan = DeferredPlan(
        kind="skip",
        execution_id="exec-draft-1",
        skip=SkipCheckInput(
            owner=OWNER,
            repo=REPO,
            head_sha=HEAD,
            pr_url=outcome.pr_url,
            skip="draft",
            bot_login=BOT,
            checks=True,
        ),
        outcome=outcome,
    )
    got = await publish_plan(plan, "tok", "msr-test-app", "success", plan_dir=tmp_path)
    assert got.status == "skipped"
    assert len(fake.check_runs) == 1
    assert fake.check_runs[0]["conclusion"] == "skipped"
    assert "/msreview review" in fake.check_runs[0]["output"]["summary"]
