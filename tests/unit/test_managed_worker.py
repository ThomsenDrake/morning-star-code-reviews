"""Tests for persistent managed worker, rotating SA tokens, and deployment assets."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from morning_star_review.activities.agent_launcher import agent_env
from morning_star_review.agent.runtime import MistralChatBackend
from morning_star_review.core.contract import OperatorPolicy, ReviewRequest
from morning_star_review.core.errors import MsreviewNoRunContext
from morning_star_review.core.guard import guard
from morning_star_review.core.runctx import (
    RunContext,
    clear_run_context,
    read_sa_token,
    resolve_run_context,
    set_managed_resolver,
    set_run_context,
)
from morning_star_review.core.seal import request_digest
from morning_star_review.managed_worker import ManagedContextManager, ManagedWorkerConfig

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
    assert cfg.deadline_minutes == 60.0
    assert cfg.telemetry is True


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
