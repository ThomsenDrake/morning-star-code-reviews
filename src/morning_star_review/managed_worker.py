"""Persistent managed worker entrypoint for Mistral Cloud Managed Workflows.

Authenticates with Mistral via rotating service-account tokens
(``MISTRAL_SA_TOKEN_PATH``) when deployed in Mistral Cloud, or ``MISTRAL_API_KEY``
in self-hosted container deployments. Mints short-lived repository-scoped GitHub App
installation tokens per workflow execution and serves both ``CodeReviewWorkflow``
and ``GitHubWebhookWorkflow``.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from morning_star_review.core.contract import ReviewRequest
from morning_star_review.core.errors import MsreviewBadRequest
from morning_star_review.core.naming import parse_pr_url
from morning_star_review.core.runclock import (
    MAX_DEADLINE_MINUTES,
    MIN_DEADLINE_MINUTES,
    plan_clock,
)
from morning_star_review.core.runctx import (
    MIN_SEAL_KEY_BYTES,
    RunContext,
    TokenBox,
    clear_managed_resolver,
    read_sa_token,
    set_managed_resolver,
)
from morning_star_review.core.seal import request_digest
from morning_star_review.github.app_auth import (
    find_installation,
    get_app,
    make_app_jwt,
    mint_installation_token,
    missing_permissions,
    requested_permissions,
)
from morning_star_review.github.http import GitHubHttp

__all__ = [
    "DEFAULT_DEPLOYMENT_NAME",
    "DEFAULT_RUN_ROOT",
    "ManagedContextManager",
    "ManagedWorkerConfig",
    "main",
    "mint_repo_token",
    "run_managed_worker",
]

DEFAULT_DEPLOYMENT_NAME = "msreview-worker"
DEFAULT_RUN_ROOT = str(Path(tempfile.gettempdir()) / "msreview-runs")
_MANAGED_RUNS_SUBDIR = "msreview-executions"
_RUN_OWNER_MARKER = ".msreview-managed-run"
_DEFAULT_DEADLINE_MINUTES = 25.0
_MAX_CACHED_CONTEXTS = 512

log = logging.getLogger(__name__)


def _parse_bool(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _load_pem(raw_key: str | None, key_path: str | None) -> bytes | None:
    if raw_key and raw_key.strip():
        text = raw_key.strip()
        if "\\n" in text and "\n" not in text:
            text = text.replace("\\n", "\n")
        return text.encode("utf-8")
    if key_path and key_path.strip():
        return Path(key_path.strip()).read_bytes()
    return None


@dataclass(frozen=True)
class ManagedWorkerConfig:
    """Runtime settings for a persistent managed worker process."""

    deployment_name: str = DEFAULT_DEPLOYMENT_NAME
    run_root: str = DEFAULT_RUN_ROOT
    agent_python: str = field(default_factory=lambda: sys.executable)
    app_client_id: str | None = None
    app_private_key_pem: bytes | None = field(default=None, repr=False)
    static_github_token: str | None = field(default=None, repr=False)
    bot_login: str | None = None
    mistral_sa_token_path: str | None = None
    mistral_api_key: str = field(default="", repr=False)
    seal_secret: bytes = field(default_factory=lambda: secrets.token_bytes(32), repr=False)
    deadline_minutes: float = _DEFAULT_DEADLINE_MINUTES
    allow_fork_prs: bool = False
    telemetry: bool = False
    max_cached_contexts: int = _MAX_CACHED_CONTEXTS

    def __post_init__(self) -> None:
        raw = self.run_root.strip()
        if not raw or raw != self.run_root:
            raise ValueError("run_root must be a non-empty path without surrounding whitespace")
        if raw in {".", ".."}:
            raise ValueError("run_root must not be '.' or '..'")
        resolved = Path(raw).resolve()
        if resolved == resolved.parent:
            raise ValueError(f"run_root must not be a filesystem root: {resolved}")

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> ManagedWorkerConfig:
        source = env if env is not None else dict(os.environ)
        client_id = (
            source.get("MSREVIEW_APP_CLIENT_ID")
            or source.get("MSREVIEW_GITHUB_APP_CLIENT_ID")
            or ""
        ).strip() or None
        pem = _load_pem(
            source.get("MSREVIEW_APP_PRIVATE_KEY") or source.get("MSREVIEW_GITHUB_APP_PRIVATE_KEY"),
            source.get("MSREVIEW_APP_PRIVATE_KEY_PATH")
            or source.get("MSREVIEW_GITHUB_APP_PRIVATE_KEY_PATH"),
        )
        static_gh = (
            source.get("MSREVIEW_GITHUB_TOKEN") or source.get("GITHUB_TOKEN") or ""
        ).strip() or None
        sa_path = (source.get("MISTRAL_SA_TOKEN_PATH") or "").strip() or None
        api_key = (source.get("MISTRAL_API_KEY") or "").strip()
        raw_seal = (source.get("MSREVIEW_SEAL_SECRET") or "").strip()
        seal_secret = (
            hashlib.sha256(raw_seal.encode("utf-8")).digest()
            if raw_seal
            else secrets.token_bytes(MIN_SEAL_KEY_BYTES)
        )
        try:
            deadline = float(source.get("MSREVIEW_DEADLINE_MINUTES") or _DEFAULT_DEADLINE_MINUTES)
        except ValueError:
            deadline = _DEFAULT_DEADLINE_MINUTES
        deadline = max(float(MIN_DEADLINE_MINUTES), min(float(MAX_DEADLINE_MINUTES), deadline))
        if "MSREVIEW_RUN_ROOT" in source and source["MSREVIEW_RUN_ROOT"] != "":
            run_root = source["MSREVIEW_RUN_ROOT"].strip()
            if not run_root:
                raise ValueError("MSREVIEW_RUN_ROOT must not be blank")
        else:
            run_root = DEFAULT_RUN_ROOT
        return cls(
            deployment_name=(source.get("DEPLOYMENT_NAME") or "").strip()
            or DEFAULT_DEPLOYMENT_NAME,
            run_root=run_root,
            agent_python=(source.get("MSREVIEW_AGENT_PYTHON") or "").strip() or sys.executable,
            app_client_id=client_id,
            app_private_key_pem=pem,
            static_github_token=static_gh,
            bot_login=(source.get("MSREVIEW_BOT_LOGIN") or "").strip() or None,
            mistral_sa_token_path=sa_path,
            mistral_api_key=api_key,
            seal_secret=seal_secret,
            deadline_minutes=deadline,
            allow_fork_prs=_parse_bool(source.get("MSREVIEW_ALLOW_FORK_PRS")),
            telemetry=_parse_bool(source.get("MSREVIEW_TELEMETRY")),
        )

    def has_app_auth(self) -> bool:
        return bool(self.app_client_id and self.app_private_key_pem)

    def has_mistral_auth(self) -> bool:
        if self.mistral_sa_token_path and read_sa_token(self.mistral_sa_token_path):
            return True
        return bool(self.mistral_api_key)


async def mint_repo_token(
    client_id: str,
    private_key_pem: bytes,
    owner: str,
    repo: str,
    *,
    now_fn: Callable[[], int] | None = None,
    wait_until_epoch: float | None = None,
) -> str | None:
    """Mint a short-lived GitHub App installation token scoped to ``owner/repo``."""
    now = int(now_fn() if now_fn is not None else time.time())
    app_jwt = make_app_jwt(client_id, private_key_pem, now)
    async with GitHubHttp(app_jwt, timeout_s=15.0, wait_until_epoch=wait_until_epoch) as gh:
        inst = await find_installation(gh, owner, repo)
        if inst is None:
            log.warning("GitHub App is not installed on %s/%s", owner, repo)
            return None
        missing = missing_permissions(inst.permissions)
        if missing:
            log.warning(
                "GitHub App installation on %s/%s lacks permissions: %s",
                owner,
                repo,
                ", ".join(missing),
            )
            return None
        perms = requested_permissions(inst.permissions)
        minted = await mint_installation_token(gh, inst.id, repo, perms)
        return minted.token


async def discover_bot_login(client_id: str, private_key_pem: bytes) -> str | None:
    """Resolve ``<slug>[bot]`` from ``GET /app`` using GitHub App credentials."""
    app_jwt = make_app_jwt(client_id, private_key_pem, int(time.time()))
    async with GitHubHttp(app_jwt, timeout_s=15.0) as gh:
        info = await get_app(gh)
        return info.bot_login


TokenMinter = Callable[[str, str], Awaitable[str | None]]


class ManagedContextManager:
    """Resolves and caches isolated ``RunContext`` instances per workflow execution id."""

    def __init__(
        self,
        cfg: ManagedWorkerConfig,
        *,
        token_minter: TokenMinter | None = None,
        on_worker: bool = True,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.cfg = cfg
        self._token_minter = token_minter
        self._on_worker = on_worker
        self._now = now_fn
        self._bot_login = cfg.bot_login
        self._runs_dir = Path(cfg.run_root).resolve() / _MANAGED_RUNS_SUBDIR
        self._lock = threading.Lock()
        self._contexts: OrderedDict[str, RunContext] = OrderedDict()
        self._last_sweep_epoch: float = 0.0

    @property
    def bot_login(self) -> str | None:
        return self._bot_login

    @property
    def runs_dir(self) -> Path:
        return self._runs_dir

    async def initialize(self) -> None:
        """Discover the GitHub App bot login once at worker startup and sweep stale runs."""
        self._runs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.sweep_stale_runs()
        client_id = self.cfg.app_client_id
        pem = self.cfg.app_private_key_pem
        if self._bot_login is None and client_id and pem:
            try:
                self._bot_login = await discover_bot_login(client_id, pem)
            except Exception as exc:
                log.warning("could not discover GitHub App bot_login: %s", type(exc).__name__)

    def _safe_run_dir(self, execution_id: str) -> Path | None:
        if (
            not execution_id
            or "/" in execution_id
            or "\\" in execution_id
            or "\x00" in execution_id
            or execution_id in (".", "..")
        ):
            return None
        candidate = self._runs_dir / execution_id
        if candidate.parent != self._runs_dir:
            return None
        return candidate

    def _is_owned_run_dir(self, path: Path, *, expected_execution_id: str | None = None) -> bool:
        try:
            if path.is_symlink() or not path.is_dir():
                return False
            marker = path / _RUN_OWNER_MARKER
            if marker.is_symlink() or not marker.is_file():
                return False
            with marker.open("rb") as fh:
                raw = fh.read(513)
            if len(raw) > 512:
                return False
            recorded = raw.decode("utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return False
        if not recorded:
            return False
        expected = expected_execution_id if expected_execution_id is not None else path.name
        return recorded == expected

    def _allocate_run_dir(self, execution_id: str) -> None:
        target = self._safe_run_dir(execution_id)
        if target is None:
            raise MsreviewBadRequest(f"invalid execution id: {execution_id!r}")
        self._runs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            target.mkdir(mode=0o700, exist_ok=False)
        except FileExistsError:
            if self._is_owned_run_dir(target, expected_execution_id=execution_id):
                return
            raise MsreviewBadRequest(
                f"run directory already exists and is not owned by execution {execution_id!r}"
            ) from None
        marker = target / _RUN_OWNER_MARKER
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(marker, flags, 0o600)
        try:
            os.write(fd, f"{execution_id}\n".encode())
        finally:
            os.close(fd)

    def cleanup_execution(self, execution_id: str) -> None:
        """Drop ``execution_id`` from the cache and delete its worker-owned scratch directory."""
        with self._lock:
            self._contexts.pop(execution_id, None)
        target = self._safe_run_dir(execution_id)
        if target is not None and self._is_owned_run_dir(
            target, expected_execution_id=execution_id
        ):
            shutil.rmtree(target, ignore_errors=True)

    def sweep_stale_runs(self, *, retention_s: float | None = None) -> int:
        """Remove expired worker-owned run directories, preserving active and foreign dirs."""
        root = self._runs_dir
        if not root.exists():
            return 0
        now = self._now()
        grace_s = 600.0
        cutoff_age = (
            retention_s
            if retention_s is not None
            else max(self.cfg.deadline_minutes * 60.0 + grace_s, 1800.0)
        )
        with self._lock:
            active_ids = {
                exec_id
                for exec_id, ctx in self._contexts.items()
                if ctx.hard_epoch is None or now < ctx.hard_epoch + grace_s
            }
            expired_ids = [exec_id for exec_id in list(self._contexts) if exec_id not in active_ids]
            for exec_id in expired_ids:
                self._contexts.pop(exec_id, None)
            self._last_sweep_epoch = now

        removed = 0
        try:
            entries = list(root.iterdir())
        except OSError:
            return 0
        for entry in entries:
            if entry.name in active_ids or not self._is_owned_run_dir(entry):
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if now - mtime >= cutoff_age or entry.name in expired_ids:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        return removed

    def _derive_seal_key(self, execution_id: str) -> bytes:
        return hmac.new(
            self.cfg.seal_secret,
            execution_id.encode("utf-8"),
            hashlib.sha256,
        ).digest()

    def _make_token_box(
        self, req: ReviewRequest, *, wait_until_epoch: float | None = None
    ) -> TokenBox | None:
        if self._token_minter is None and not self.cfg.has_app_auth():
            return None
        ref = parse_pr_url(req.pr_url)
        owner, repo = ref.owner, ref.repo

        async def _refresh() -> str | None:
            if self._token_minter is not None:
                return await self._token_minter(owner, repo)
            client_id = self.cfg.app_client_id
            pem = self.cfg.app_private_key_pem
            if not client_id or not pem:
                return None
            return await mint_repo_token(
                client_id,
                pem,
                owner,
                repo,
                wait_until_epoch=wait_until_epoch,
            )

        return TokenBox(token="", minted_epoch=0.0, refresh=_refresh)

    def resolve(self, execution_id: str, req: ReviewRequest) -> RunContext:
        """Return the cached ``RunContext`` for ``execution_id`` or create a new isolated one."""
        should_sweep = False
        with self._lock:
            existing = self._contexts.get(execution_id)
            if existing is not None:
                self._contexts.move_to_end(execution_id)
                return existing

            started = self._now()
            if started - self._last_sweep_epoch >= 60.0:
                should_sweep = True
            clock = plan_clock(started, self.cfg.deadline_minutes * 60.0)
            token_box = self._make_token_box(req, wait_until_epoch=clock.github_wait_until())
            cannot_post_reason: str | None = None
            if token_box is None and self.cfg.static_github_token is None:
                cannot_post_reason = (
                    "no GitHub credentials configured on the managed worker "
                    "(set MSREVIEW_APP_CLIENT_ID + MSREVIEW_APP_PRIVATE_KEY or GITHUB_TOKEN)"
                )

            self._allocate_run_dir(execution_id)
            ctx = RunContext(
                execution_id=execution_id,
                request_sha256=request_digest(req),
                seal_key=self._derive_seal_key(execution_id),
                run_root=str(self._runs_dir),
                mode=req.mode,
                on_worker=self._on_worker,
                github_token=self.cfg.static_github_token if token_box is None else None,
                read_token=self.cfg.static_github_token,
                bot_login=self._bot_login,
                mistral_api_key=self.cfg.mistral_api_key,
                agent_python=self.cfg.agent_python,
                cannot_post_reason=cannot_post_reason,
                telemetry=self.cfg.telemetry,
                run_started_epoch=clock.start_epoch,
                wind_down_epoch=clock.wind_down_epoch,
                hard_epoch=clock.hard_epoch,
                defer_publish=False,
                token_box=token_box,
                mistral_sa_token_path=self.cfg.mistral_sa_token_path,
            )
            self._contexts[execution_id] = ctx
            while len(self._contexts) > self.cfg.max_cached_contexts:
                self._contexts.popitem(last=False)
                should_sweep = True
        if should_sweep:
            self.sweep_stale_runs()
        return ctx


def _build_worker_config(cfg: ManagedWorkerConfig) -> Any:
    from mistralai import workflows
    from pydantic import SecretStr

    app_cfg = workflows.WorkflowsConfig()
    app_cfg.worker.deployment_name = cfg.deployment_name
    if cfg.mistral_sa_token_path:
        app_cfg.common.mistral_sa_token_path = cfg.mistral_sa_token_path
    elif cfg.mistral_api_key:
        app_cfg.common.mistral_api_key = SecretStr(cfg.mistral_api_key)
    return app_cfg


def run_managed_worker(cfg: ManagedWorkerConfig | None = None) -> None:
    """Boot the persistent Mistral Managed Workflows worker."""
    from mistralai import workflows

    from morning_star_review.webhooks import (
        GitHubWebhookWorkflow,
        WebhookDefaults,
        set_webhook_defaults_provider,
    )
    from morning_star_review.workflow import CodeReviewWorkflow

    resolved = cfg or ManagedWorkerConfig.from_env()
    if not resolved.has_mistral_auth():
        raise RuntimeError(
            "Mistral credentials missing: mount MISTRAL_SA_TOKEN_PATH or set MISTRAL_API_KEY"
        )

    async def _serve() -> None:
        manager = ManagedContextManager(resolved)
        await manager.initialize()
        set_managed_resolver(manager.resolve, on_finish=manager.cleanup_execution)
        set_webhook_defaults_provider(
            lambda: WebhookDefaults(
                bot_login=manager.bot_login,
                deadline_minutes=resolved.deadline_minutes,
                allow_fork_prs=resolved.allow_fork_prs,
            )
        )
        try:
            api_key = None
            if not resolved.mistral_sa_token_path and resolved.mistral_api_key:
                api_key = resolved.mistral_api_key
            await workflows.run_worker(
                [CodeReviewWorkflow, GitHubWebhookWorkflow],
                api_key=api_key,
                config=_build_worker_config(resolved),
            )
        finally:
            set_webhook_defaults_provider(None)
            clear_managed_resolver()

    asyncio.run(_serve())


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    run_managed_worker()


if __name__ == "__main__":
    main()
