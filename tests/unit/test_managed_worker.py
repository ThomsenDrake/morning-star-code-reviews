"""Tests for persistent managed worker, rotating SA tokens, and deployment assets."""

from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
from typing import Any

import mistralai.workflows as workflows_sdk
import pytest

from morning_star_review.activities.agent_launcher import agent_env
from morning_star_review.agent.runtime import MistralChatBackend
from morning_star_review.core import runclock
from morning_star_review.core.contract import OperatorPolicy, ReviewRequest
from morning_star_review.core.errors import MsreviewBadRequest, MsreviewNoRunContext
from morning_star_review.core.guard import guard
from morning_star_review.core.runctx import (
    RunContext,
    clear_run_context,
    finish_managed_execution,
    read_sa_token,
    resolve_run_context,
    set_managed_resolver,
    set_run_context,
)
from morning_star_review.core.seal import request_digest
from morning_star_review.github.fetch import read_client
from morning_star_review.github.publish import write_client
from morning_star_review.managed_worker import (
    _RUN_OWNER_MARKER,
    ManagedContextManager,
    ManagedWorkerConfig,
    _build_worker_config,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _sample_req(pr_num: int = 42) -> ReviewRequest:
    return ReviewRequest(
        pr_url=f"https://github.com/acme/widget/pull/{pr_num}",
        repo="acme/widget",
        mode="ci",
        policy=OperatorPolicy(trust_repo_config_models=True),
        run_label=f"webhook:acme/widget#{pr_num}/abc",
    )


def test_read_sa_token_and_rotation_in_run_context(tmp_path: Path) -> None:
    sa_file = tmp_path / "sa-token"
    sa_file.write_text("sa-token-v1\n", encoding="utf-8")
    assert read_sa_token(sa_file) == "sa-token-v1"

    req = _sample_req()
    ctx = RunContext(
        execution_id="exec-1",
        request_sha256=request_digest(req),
        seal_key=b"k" * 32,
        run_root=str(tmp_path),
        mode="ci",
        on_worker=False,
        github_token=None,
        read_token=None,
        bot_login="msreview[bot]",
        mistral_api_key="",
        agent_python="/usr/bin/python3",
        mistral_sa_token_path=str(sa_file),
    )
    assert ctx.current_mistral_token() == "sa-token-v1"
    assert "sa-token-v1" in ctx.secrets()

    env = agent_env(ctx, str(tmp_path))
    assert env["MISTRAL_API_KEY"] == "sa-token-v1"
    assert env["MISTRAL_SA_TOKEN_PATH"] == str(sa_file)

    sa_file.write_text("sa-token-v2\n", encoding="utf-8")
    assert ctx.current_mistral_token() == "sa-token-v2"
    assert "sa-token-v2" in ctx.secrets()


@pytest.mark.asyncio
async def test_mistral_chat_backend_rotates_client_when_sa_token_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sa_file = tmp_path / "sa-token"
    sa_file.write_text("tok-alpha", encoding="utf-8")

    created_keys: list[str] = []

    class FakeMistral:
        def __init__(self, *, api_key: str) -> None:
            created_keys.append(api_key)
            self.api_key = api_key

        async def __aexit__(self, *args: Any) -> None:
            return None

    monkeypatch.setattr("morning_star_review.agent.runtime.Mistral", FakeMistral)
    backend = MistralChatBackend(sa_token_path=str(sa_file), sdk_retry=False)
    assert created_keys == ["tok-alpha"]

    c1: Any = await backend._ensure_client()
    assert c1.api_key == "tok-alpha"
    assert created_keys == ["tok-alpha"]

    sa_file.write_text("tok-beta\n", encoding="utf-8")
    c2: Any = await backend._ensure_client()
    assert c2.api_key == "tok-beta"
    assert created_keys == ["tok-alpha", "tok-beta"]


def test_managed_config_from_env_parses_pem_and_clamps_deadline(tmp_path: Path) -> None:
    sa_file = tmp_path / "token"
    sa_file.write_text("sa-tok", encoding="utf-8")
    escaped_pem = "-----BEGIN RSA PRIVATE KEY-----\\nLINE\\n-----END RSA PRIVATE KEY-----"
    cfg = ManagedWorkerConfig.from_env(
        {
            "DEPLOYMENT_NAME": "custom-worker",
            "MSREVIEW_RUN_ROOT": str(tmp_path),
            "MSREVIEW_APP_CLIENT_ID": "Iv23liABC",
            "MSREVIEW_APP_PRIVATE_KEY": escaped_pem,
            "MISTRAL_SA_TOKEN_PATH": str(sa_file),
            "MSREVIEW_DEADLINE_MINUTES": "999",
            "MSREVIEW_TELEMETRY": "true",
        }
    )
    assert cfg.deployment_name == "custom-worker"
    assert cfg.has_app_auth()
    assert cfg.has_mistral_auth()
    assert cfg.app_private_key_pem is not None
    assert b"\nLINE\n" in cfg.app_private_key_pem
    assert cfg.deadline_minutes == float(runclock.MAX_DEADLINE_MINUTES)
    assert cfg.telemetry is True

    too_short = ManagedWorkerConfig.from_env({"MSREVIEW_DEADLINE_MINUTES": "5"})
    assert too_short.deadline_minutes == float(runclock.MIN_DEADLINE_MINUTES)
    clock = runclock.plan_clock(1000.0, too_short.deadline_minutes * 60.0)
    assert clock.limits("explore", verify=True).stop_epoch > 1000.0

    for bad_root in ("   ", "/", ".", ".."):
        with pytest.raises(ValueError):
            ManagedWorkerConfig.from_env({"MSREVIEW_RUN_ROOT": bad_root})
        with pytest.raises(ValueError):
            ManagedWorkerConfig(run_root=bad_root)


def test_build_worker_config_resolves_with_pinned_workflows_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DEPLOYMENT_NAME", raising=False)
    sa_file = tmp_path / "sa-token"
    sa_file.write_text("sa-tok", encoding="utf-8")
    cfg = ManagedWorkerConfig(
        deployment_name="msreview-worker-prod",
        mistral_sa_token_path=str(sa_file),
    )
    app_cfg = _build_worker_config(cfg)
    mod = inspect.getmodule(workflows_sdk.run_worker)
    assert mod is not None
    resolved = mod.resolve_worker_config(app_cfg)
    assert resolved.worker.deployment_name == "msreview-worker-prod"
    assert resolved.common.mistral_sa_token_path == str(sa_file)


@pytest.mark.asyncio
async def test_managed_cleanup_and_stale_sweep_preserve_active_and_unrelated_dirs(
    tmp_path: Path,
) -> None:
    now = 10_000.0
    cfg = ManagedWorkerConfig(
        run_root=str(tmp_path),
        mistral_api_key="mk-test",
        static_github_token="ghp_test",
        seal_secret=b"c" * 32,
        deadline_minutes=25.0,
    )
    mgr = ManagedContextManager(cfg, on_worker=False, now_fn=lambda: now)

    unrelated_root_dir = tmp_path / "other-job-artifacts"
    unrelated_root_dir.mkdir(parents=True, exist_ok=True)
    os.utime(unrelated_root_dir, (now - 7200.0, now - 7200.0))

    unrelated_nested_dir = mgr.runs_dir / "foreign-unmarked"
    unrelated_nested_dir.mkdir(parents=True, exist_ok=True)
    os.utime(unrelated_nested_dir, (now - 7200.0, now - 7200.0))

    corrupt_marker_dir = mgr.runs_dir / "corrupt-marker"
    corrupt_marker_dir.mkdir(parents=True, exist_ok=True)
    (corrupt_marker_dir / _RUN_OWNER_MARKER).write_bytes(b"\xff\xfe\x00")
    os.utime(corrupt_marker_dir, (now - 7200.0, now - 7200.0))

    expired_review_dir = mgr.runs_dir / "exec-expired"
    expired_review_dir.mkdir(parents=True, exist_ok=True)
    (expired_review_dir / _RUN_OWNER_MARKER).write_text("exec-expired\n", encoding="utf-8")
    os.utime(expired_review_dir, (now - 7200.0, now - 7200.0))

    await mgr.initialize()
    assert not expired_review_dir.exists()
    assert unrelated_root_dir.exists()
    assert unrelated_nested_dir.exists()
    assert corrupt_marker_dir.exists()

    set_managed_resolver(mgr.resolve, on_finish=mgr.cleanup_execution)
    try:
        active_ctx = mgr.resolve("exec-active", _sample_req(1))
        done_ctx = mgr.resolve("exec-done", _sample_req(2))
        assert (active_ctx.run_dir / _RUN_OWNER_MARKER).is_file()
        assert (done_ctx.run_dir / _RUN_OWNER_MARKER).is_file()

        finish_managed_execution("exec-done")
        assert not done_ctx.run_dir.exists()
        assert active_ctx.run_dir.exists()

        removed = mgr.sweep_stale_runs()
        assert removed == 0
        assert active_ctx.run_dir.exists()
        assert unrelated_root_dir.exists()
        assert unrelated_nested_dir.exists()
    finally:
        clear_run_context()


def test_allocate_run_dir_rejects_unmarked_collision_and_preserves_files(tmp_path: Path) -> None:
    cfg = ManagedWorkerConfig(
        run_root=str(tmp_path),
        mistral_api_key="mk-test",
        static_github_token="ghp_test",
        seal_secret=b"c" * 32,
        deadline_minutes=25.0,
    )
    mgr = ManagedContextManager(cfg, on_worker=False, now_fn=lambda: 10_000.0)
    exec_id = "msreview-acme-widget-pr12-0123456789ab"
    colliding = mgr.runs_dir / exec_id
    colliding.mkdir(parents=True, exist_ok=True)
    preserved = colliding / "results.csv"
    preserved.write_text("col\nval\n", encoding="utf-8")

    with pytest.raises(MsreviewBadRequest, match="not owned by execution"):
        mgr.resolve(exec_id, _sample_req(12))

    assert not (colliding / _RUN_OWNER_MARKER).exists()
    assert preserved.read_text(encoding="utf-8") == "col\nval\n"

    mgr.cleanup_execution(exec_id)
    assert preserved.read_text(encoding="utf-8") == "col\nval\n"

    foreign_id = "msreview-acme-widget-pr13-abcdef012345"
    foreign_dir = mgr.runs_dir / foreign_id
    foreign_dir.mkdir(parents=True, exist_ok=True)
    (foreign_dir / _RUN_OWNER_MARKER).write_text("other-exec\n", encoding="utf-8")
    with pytest.raises(MsreviewBadRequest, match="not owned by execution"):
        mgr.resolve(foreign_id, _sample_req(13))
    mgr.cleanup_execution(foreign_id)
    assert foreign_dir.exists()

    owned_id = "msreview-acme-widget-pr14-fedcba987654"
    first_ctx = mgr.resolve(owned_id, _sample_req(14))
    restarted_mgr = ManagedContextManager(cfg, on_worker=False, now_fn=lambda: 10_050.0)
    reused_ctx = restarted_mgr.resolve(owned_id, _sample_req(14))
    assert reused_ctx.run_dir == first_ctx.run_dir
    restarted_mgr.cleanup_execution(owned_id)
    assert not first_ctx.run_dir.exists()


def test_managed_github_clients_inherit_run_clock_wait_cutoff(tmp_path: Path) -> None:
    clear_run_context()
    cfg = ManagedWorkerConfig(
        run_root=str(tmp_path),
        mistral_api_key="mk-test",
        static_github_token="ghp_test",
        seal_secret=b"w" * 32,
        deadline_minutes=25.0,
    )
    mgr = ManagedContextManager(cfg, on_worker=False, now_fn=lambda: 5000.0)
    ctx = mgr.resolve("exec-wait", _sample_req(9))
    expected_clock = runclock.from_context(ctx)
    assert expected_clock is not None

    rc = read_client(ctx)
    wc = write_client(ctx)
    assert wc is not None
    assert rc._wait_until == expected_clock.github_wait_until()
    assert wc._wait_until == expected_clock.github_wait_until()


@pytest.mark.asyncio
async def test_managed_context_manager_isolates_executions_and_mints_tokens(
    tmp_path: Path,
) -> None:
    minted_for: list[tuple[str, str]] = []

    async def fake_minter(owner: str, repo: str) -> str | None:
        minted_for.append((owner, repo))
        return f"ghs_{owner}_{repo}_tok"

    cfg = ManagedWorkerConfig(
        run_root=str(tmp_path),
        mistral_api_key="mk-test",
        bot_login="msreview[bot]",
        seal_secret=b"s" * 32,
        max_cached_contexts=2,
    )
    mgr = ManagedContextManager(cfg, token_minter=fake_minter, on_worker=False)

    req1 = _sample_req(1)
    req2 = _sample_req(2)

    ctx1_a = mgr.resolve("exec-1", req1)
    ctx1_b = mgr.resolve("exec-1", req1)
    ctx2 = mgr.resolve("exec-2", req2)

    assert ctx1_a is ctx1_b
    assert ctx1_a.seal_key != ctx2.seal_key
    assert ctx1_a.run_dir != ctx2.run_dir
    assert ctx1_a.cannot_post_reason is None
    assert ctx1_a.token_box is not None
    assert await ctx1_a.token_box.ensure_fresh() is True
    assert ctx1_a.current_github_token() == "ghs_acme_widget_tok"
    assert minted_for == [("acme", "widget")]


def test_managed_resolver_integrates_with_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_run_context()
    try:
        req = _sample_req(7)
        with pytest.raises(MsreviewNoRunContext):
            resolve_run_context("exec-7", req)

        cfg = ManagedWorkerConfig(
            run_root=str(tmp_path),
            mistral_api_key="mk-test",
            static_github_token="ghp_test",
            seal_secret=b"x" * 32,
        )
        mgr = ManagedContextManager(cfg, on_worker=True)
        set_managed_resolver(mgr.resolve)

        monkeypatch.setattr("morning_star_review.core.guard.in_activity", lambda: True)
        monkeypatch.setattr("morning_star_review.core.guard._current_workflow_id", lambda: "exec-7")

        resolved = guard(req)
        assert resolved.execution_id == "exec-7"
        assert resolved.current_github_token() == "ghp_test"

        pinned = RunContext(
            execution_id="exec-7",
            request_sha256=request_digest(req),
            seal_key=b"p" * 32,
            run_root=str(tmp_path),
            mode="ci",
            on_worker=True,
            github_token="ghp_pinned",
            read_token=None,
            bot_login=None,
            mistral_api_key="mk-pinned",
            agent_python="/usr/bin/python3",
        )
        set_run_context(pinned)
        assert guard(req).current_github_token() == "ghp_pinned"
    finally:
        clear_run_context()


def test_dockerfile_worker_and_mistral_json_are_valid() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile.worker").read_text(encoding="utf-8")
    assert "USER 1001:1001" in dockerfile
    assert "git" in dockerfile
    assert "morning_star_review.managed_worker" in dockerfile
    assert "uv sync --frozen --no-dev" in dockerfile

    manifest = json.loads((REPO_ROOT / "mistral.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "msreview-worker"
    assert manifest["dockerfile"] == "Dockerfile.worker"
    assert "morning-star-code-review" in manifest["workflows"]
    assert "msreview-github-webhook" in manifest["workflows"]
    assert manifest["env"]["MSREVIEW_APP_CLIENT_ID"].startswith("secret:workspace:")
    assert manifest["env"]["MSREVIEW_APP_PRIVATE_KEY"].startswith("secret:workspace:")
