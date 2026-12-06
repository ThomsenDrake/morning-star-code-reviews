"""Local pre-PR diff review (``msreview diff``): working tree, staged or commit range.

Runs the same prepass, prompt rendering, explorer/ensemble, merge, verification and
finalization pipeline as ``CodeReviewWorkflow`` directly against a local git checkout
without requiring GitHub tokens or Mistral Workflows.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from morning_star_review.activities import finalize as _finalize
from morning_star_review.activities import merge as _merge
from morning_star_review.activities.common import (
    RELATED_JSON,
    mark_started,
    progress,
    write_changed_files,
)
from morning_star_review.activities.prepare import ANCHORS_JSON, PROMPT_TXT, REPO_DIR
from morning_star_review.core import config as config_mod
from morning_star_review.core import runclock
from morning_star_review.core.contract import (
    MAX_FILES,
    SEVERITY_ORDER,
    ChangedFileRef,
    ExploreResult,
    FinalFinding,
    FinalizeInput,
    FinalReview,
    MergeInput,
    MergeResult,
    OperatorPolicy,
    Prepared,
    PrFile,
    PrSnapshot,
    ReviewDraft,
    ReviewOutcome,
    ReviewRequest,
    RunOverrides,
    Severity,
    Usage,
    VerifyResult,
)
from morning_star_review.core.errors import MsreviewError, MsreviewGitError
from morning_star_review.core.jsonio import write_json_atomic, write_model, write_text_atomic
from morning_star_review.core.proc import run_git
from morning_star_review.core.runctx import RunContext, clear_run_context, set_run_context
from morning_star_review.core.sanitize import without_controls
from morning_star_review.core.seal import request_digest, seal
from morning_star_review.diff import guidance, prepass, related
from morning_star_review.diff.anchors import build_anchor_map
from morning_star_review.diff.incremental import ScopeDecision
from morning_star_review.diff.patch import FilePatch, Hunk, git_diff_patches
from morning_star_review.diff.prepass import nothing_to_review
from morning_star_review.diff.render import render_prompt
from morning_star_review.gitops import head_first_lines, show_file
from morning_star_review.review.verdict import counts_as_finding, is_possible
from morning_star_review.workflow import (
    _run_explore,
    _run_structure,
    _run_verify,
    needs_models,
)

__all__ = [
    "EMPTY_TREE_SHA",
    "LocalDiffConfig",
    "LocalDiffOutcome",
    "LocalDiffSpec",
    "agent_payload",
    "format_markdown",
    "parse_origin_repo",
    "resolve_local_diff",
    "run_local_diff",
]

EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_GIT_TIMEOUT = 30.0
_BINARY_SNIFF_BYTES = 8192
_MAX_UNTRACKED_BYTES = 2 * 1024 * 1024
_ORIGIN_RE = re.compile(r"[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]")


DiffMode = Literal["worktree", "staged", "commits"]
DiffFormat = Literal["markdown", "agent"]


@dataclass(frozen=True)
class LocalDiffSpec:
    repo_root: Path
    mode: DiffMode
    base_sha: str
    head_sha: str
    base_ref: str
    head_ref: str
    ref_label: str
    owner: str
    repo: str
    files: list[PrFile]
    patches: dict[str, FilePatch]
    total_files: int
    oversized_untracked: tuple[str, ...] = ()


@dataclass(frozen=True)
class LocalDiffConfig:
    repo_path: Path
    ref_range: str | None
    staged: bool
    overrides: RunOverrides
    policy: OperatorPolicy
    agent_python: str
    deadline_s: float
    fail_on: str = "never"
    out_dir: Path | None = None
    keep_run_dir: bool = False
    run_root: Path | None = None
    verbose: bool = False


@dataclass(frozen=True)
class LocalDiffOutcome:
    outcome: ReviewOutcome
    ref_label: str
    base_sha: str
    head_sha: str
    blocking_severity: Severity
    blocking_count: int
    reviewable_paths: list[str]
    opened_paths: list[str]
    excluded_paths: list[str]
    report_markdown: str


def parse_origin_repo(remote_url: str | None, fallback_name: str) -> tuple[str, str]:
    """Extract ``(owner, repo)`` from a git remote URL, falling back to ``("local", dir)``."""
    if remote_url:
        m = _ORIGIN_RE.search(remote_url.strip())
        if m:
            owner = _SAFE_NAME.sub("-", m.group(1))[:100] or "local"
            repo = _SAFE_NAME.sub("-", m.group(2))[:100] or "repo"
            return owner, repo
    repo = _SAFE_NAME.sub("-", fallback_name)[:100] or "repo"
    return "local", repo


def _git_stdout(repo_dir: str | Path, args: list[str], *, check: bool = True) -> str:
    res = run_git(str(repo_dir), args, timeout=_GIT_TIMEOUT, check=check)
    return res.stdout.strip()


def _rev_parse(repo_root: Path, ref: str) -> str:
    if not ref or ref.startswith("-"):
        raise MsreviewGitError(f"invalid git revision: {ref!r}")
    sha = _git_stdout(repo_root, ["rev-parse", "--verify", f"{ref}^{{commit}}"])
    if len(sha) != 40:
        raise MsreviewGitError(f"unexpected commit sha for {ref!r}: {sha!r}")
    return sha


def _head_or_empty(repo_root: Path) -> tuple[str, str, bool]:
    res = run_git(
        str(repo_root),
        ["rev-parse", "--verify", "HEAD^{commit}"],
        timeout=_GIT_TIMEOUT,
        check=False,
    )
    if res.returncode != 0:
        return EMPTY_TREE_SHA, "HEAD", False
    sha = res.stdout.strip()
    branch = _git_stdout(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"], check=False) or "HEAD"
    return sha, branch, True


def _untracked_patches(
    repo_root: Path, existing: set[str], limit: int
) -> tuple[list[FilePatch], list[str]]:
    res = run_git(
        str(repo_root),
        ["ls-files", "--others", "--exclude-standard", "-z"],
        timeout=_GIT_TIMEOUT,
        check=False,
    )
    if res.returncode != 0 or not res.stdout:
        return [], []
    out: list[FilePatch] = []
    oversized: list[str] = []
    for rel in res.stdout.split("\0"):
        if not rel or rel in existing:
            continue
        if len(out) >= limit:
            break
        full = repo_root / rel
        if full.is_symlink() or not full.is_file():
            continue
        try:
            size = full.stat().st_size
            if size > _MAX_UNTRACKED_BYTES:
                oversized.append(rel)
                out.append(FilePatch(rel, None, "added", [], binary=False, no_newline_flags=False))
                continue
            raw = full.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:_BINARY_SNIFF_BYTES]:
            out.append(FilePatch(rel, None, "added", [], binary=True, no_newline_flags=False))
            continue
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        hunks: list[Hunk] = []
        if lines:
            hunk = Hunk(old_start=0, old_len=0, new_start=1, new_len=len(lines), header="")
            for idx, line in enumerate(lines, start=1):
                hunk.lines.append(("+", idx, line))
            hunks.append(hunk)
        no_nl = bool(text) and not text.endswith("\n")
        out.append(FilePatch(rel, None, "added", hunks, binary=False, no_newline_flags=no_nl))
    return out, oversized


def _pr_file_from_patch(fp: FilePatch) -> PrFile:
    status_map: dict[
        str, Literal["added", "removed", "modified", "renamed", "copied", "changed", "unchanged"]
    ] = {
        "added": "added",
        "removed": "removed",
        "modified": "modified",
        "renamed": "renamed",
        "copied": "copied",
        "changed": "changed",
    }
    status = status_map.get(fp.status, "modified")
    return PrFile(
        path=fp.path,
        previous_path=fp.previous_path,
        status=status,
        additions=fp.added,
        deletions=fp.removed,
        has_patch=bool(fp.hunks),
        binary=fp.binary,
    )


def resolve_local_diff(
    repo_path: Path,
    ref_range: str | None = None,
    *,
    staged: bool = False,
) -> LocalDiffSpec:
    """Resolve the git repository, base/head revisions and changed file patches."""
    if staged and ref_range:
        raise MsreviewError("cannot combine --staged with a revision range")
    top = _git_stdout(repo_path, ["rev-parse", "--show-toplevel"])
    repo_root = Path(top).resolve()
    remote = _git_stdout(repo_root, ["remote", "get-url", "origin"], check=False) or None
    owner, repo = parse_origin_repo(remote, repo_root.name)
    head_commit, branch, has_head = _head_or_empty(repo_root)

    mode: DiffMode
    oversized_untracked: list[str] = []
    if staged:
        mode = "staged"
        base_sha = head_commit
        head_sha = head_commit
        base_ref = branch if has_head else "empty"
        head_ref = "staged"
        ref_label = f"staged changes vs {base_ref}"
        patch_list = git_diff_patches(str(repo_root), ["--cached", base_sha])
    elif ref_range is None:
        mode = "worktree"
        base_sha = head_commit
        head_sha = head_commit
        base_ref = branch if has_head else "empty"
        head_ref = "working-tree"
        ref_label = f"working tree vs {base_ref}"
        patch_list = git_diff_patches(str(repo_root), [base_sha])
        seen = {fp.path for fp in patch_list}
        untracked, oversized_untracked = _untracked_patches(
            repo_root, seen, max(0, MAX_FILES - len(patch_list))
        )
        patch_list.extend(untracked)
    elif "..." in ref_range:
        left, right = ref_range.split("...", 1)
        left_ref = left or "HEAD"
        right_ref = right or "HEAD"
        left_sha = _rev_parse(repo_root, left_ref)
        head_sha = _rev_parse(repo_root, right_ref)
        base_sha = _git_stdout(repo_root, ["merge-base", left_sha, head_sha])
        mode = "commits"
        base_ref = left_ref
        head_ref = right_ref
        ref_label = f"{left_ref}...{right_ref}"
        patch_list = git_diff_patches(str(repo_root), [base_sha, head_sha])
    elif ".." in ref_range:
        left, right = ref_range.split("..", 1)
        left_ref = left or "HEAD"
        right_ref = right or "HEAD"
        base_sha = _rev_parse(repo_root, left_ref)
        head_sha = _rev_parse(repo_root, right_ref)
        mode = "commits"
        base_ref = left_ref
        head_ref = right_ref
        ref_label = f"{left_ref}..{right_ref}"
        patch_list = git_diff_patches(str(repo_root), [base_sha, head_sha])
    else:
        target_sha = _rev_parse(repo_root, ref_range)
        if has_head:
            mb = run_git(
                str(repo_root),
                ["merge-base", target_sha, head_commit],
                timeout=_GIT_TIMEOUT,
                check=False,
            )
            base_sha = mb.stdout.strip() if mb.returncode == 0 and mb.stdout.strip() else target_sha
        else:
            base_sha = target_sha
        head_sha = head_commit
        mode = "worktree"
        base_ref = ref_range
        head_ref = branch if has_head else "working-tree"
        ref_label = f"working tree vs {ref_range}"
        patch_list = git_diff_patches(str(repo_root), [base_sha])
        seen = {fp.path for fp in patch_list}
        untracked, oversized_untracked = _untracked_patches(
            repo_root, seen, max(0, MAX_FILES - len(patch_list))
        )
        patch_list.extend(untracked)

    total_files = len(patch_list)
    capped = patch_list[:MAX_FILES]
    files = [_pr_file_from_patch(fp) for fp in capped]
    patches = {fp.path: fp for fp in capped}
    return LocalDiffSpec(
        repo_root=repo_root,
        mode=mode,
        base_sha=base_sha,
        head_sha=head_sha,
        base_ref=base_ref,
        head_ref=head_ref,
        ref_label=ref_label,
        owner=owner,
        repo=repo,
        files=files,
        patches=patches,
        total_files=total_files,
        oversized_untracked=tuple(oversized_untracked),
    )


def _overlay_worktree_files(spec: LocalDiffSpec, checkout_dir: Path) -> None:
    root_real = spec.repo_root.resolve()
    checkout_real = checkout_dir.resolve()
    for f in spec.files:
        if f.previous_path and f.previous_path != f.path:
            prev_dst = (checkout_dir / f.previous_path).resolve()
            if prev_dst.is_relative_to(checkout_real) and prev_dst.exists():
                prev_dst.unlink(missing_ok=True)
        dst = (checkout_dir / f.path).resolve()
        if not dst.is_relative_to(checkout_real):
            continue
        if f.status == "removed":
            dst.unlink(missing_ok=True)
            continue
        src = spec.repo_root / f.path
        if src.is_symlink() or not src.is_file():
            continue
        src_real = src.resolve()
        if not src_real.is_relative_to(root_real):
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src_real, dst)


def _commit_snapshot(checkout_dir: Path, message: str) -> None:
    run_git(
        str(checkout_dir),
        [
            "-c",
            "user.name=msreview",
            "-c",
            "user.email=msreview@local",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "--no-verify",
            "--quiet",
            "-m",
            message,
        ],
        timeout=60.0,
        check=True,
    )


def _prepare_repo_dir(spec: LocalDiffSpec, run_dir: Path) -> str:
    """Return an isolated checkout directory under ``run_dir`` matching ``spec.mode``."""
    checkout_dir = run_dir / REPO_DIR
    run_git(
        str(run_dir),
        ["clone", "--shared", "--no-checkout", "--quiet", str(spec.repo_root), str(checkout_dir)],
        timeout=60.0,
        check=True,
    )
    if spec.mode == "staged":
        tree_sha = _git_stdout(spec.repo_root, ["write-tree"])
        run_git(str(checkout_dir), ["read-tree", tree_sha], timeout=60.0, check=True)
        run_git(str(checkout_dir), ["checkout-index", "--all", "--force"], timeout=60.0, check=True)
        _commit_snapshot(checkout_dir, "msreview staged snapshot")
    elif spec.mode == "worktree":
        if spec.head_sha != EMPTY_TREE_SHA:
            run_git(
                str(checkout_dir),
                ["checkout", "--detach", "--quiet", spec.head_sha],
                timeout=60.0,
                check=True,
            )
        _overlay_worktree_files(spec, checkout_dir)
        run_git(str(checkout_dir), ["add", "-A", "--force"], timeout=60.0, check=True)
        _commit_snapshot(checkout_dir, "msreview worktree snapshot")
    else:
        run_git(
            str(checkout_dir),
            ["checkout", "--detach", "--quiet", spec.head_sha],
            timeout=60.0,
            check=True,
        )
    return str(checkout_dir)


def _read_base_config(spec: LocalDiffSpec) -> str | None:
    if spec.base_sha != EMPTY_TREE_SHA:
        return show_file(str(spec.repo_root), spec.base_sha, config_mod.REPO_CONFIG_FILE)
    return None


def _build_local_prepared(
    spec: LocalDiffSpec,
    snap: PrSnapshot,
    run_dir: Path,
    repo_dir: str,
    ctx: RunContext,
) -> Prepared:
    cfg = snap.config
    files = list(snap.files)
    first = head_first_lines(repo_dir, [f.path for f in files if f.status != "removed"])
    base_first = (
        prepass.base_first_lines(repo_dir, spec.base_sha, files, first)
        if spec.base_sha != EMPTY_TREE_SHA
        else {}
    )
    full = prepass.plan(
        files,
        spec.patches,
        cfg,
        first_lines=first,
        base_first_lines=base_first,
        total_files=spec.total_files,
    )
    prepass.write_diff_files(full, run_dir)
    changed_refs = [
        ChangedFileRef(
            path=f.path,
            previous_path=f.previous_path,
            status=f.status,
            diff_file=full.per_file_diff_files.get(f.path),
        )
        for f in files
    ]
    write_changed_files(run_dir, changed_refs)
    scope = ScopeDecision("full", None, [], "")
    if not full.reviewable:
        scope = ScopeDecision("full", None, [], nothing_to_review(full.excluded))
    anchors_sha = write_model(run_dir / ANCHORS_JSON, build_anchor_map(files, spec.patches))
    no_models = not full.reviewable
    boundary = secrets.token_hex(4)
    defs: list[related.RelatedDefinition] = []
    if cfg.related_definitions and not no_models:
        ranked = [spec.patches[p] for p in full.ranked if p in spec.patches]
        defs = related.collect(repo_dir, ranked, {f.path for f in files})
    write_json_atomic(run_dir / RELATED_JSON, related.dump_related(defs))
    repo_docs: list[tuple[str, str]] = []
    if cfg.auto_guidance and not no_models and spec.base_sha != EMPTY_TREE_SHA:
        repo_docs = guidance.collect_repo_guidance(repo_dir, spec.base_sha)
    prompt = (
        ""
        if no_models
        else render_prompt(
            snap,
            full,
            scope,
            [],
            cfg,
            boundary,
            cfg.budgets,
            related=defs,
            repo_docs=repo_docs,
        )
    )
    prompt_sha = write_text_atomic(run_dir / PROMPT_TXT, prompt)
    progress(
        f"msreview: local diff ({spec.ref_label}) inlined={len(full.inlined)} "
        f"on_demand={len(full.on_demand)} excluded={len(full.excluded)} "
        f"related={len(defs)} prompt_chars={len(prompt)}"
    )
    partial_parts: list[str] = []
    if full.partial_reason:
        partial_parts.append(full.partial_reason)
    if spec.oversized_untracked:
        shown = ", ".join(spec.oversized_untracked[:3])
        extra = len(spec.oversized_untracked) - 3
        suffix = f" (+{extra} more)" if extra > 0 else ""
        partial_parts.append(
            "untracked file(s) exceeded the 2 MiB local diff limit and were omitted: "
            f"{shown}{suffix}"
        )
    partial_reason = "; ".join(partial_parts)[:500] or None
    prep = Prepared(
        job_root=str(run_dir),
        repo_dir=repo_dir,
        scope="full",
        since_sha=None,
        prompt_sha256=prompt_sha,
        prompt_chars=len(prompt),
        inlined_paths=list(full.inlined),
        on_demand_paths=list(full.on_demand),
        excluded=list(full.excluded),
        reviewable_paths=list(full.reviewable),
        anchors_sha256=anchors_sha,
        prior_for_prompt=[],
        partial_reason=partial_reason,
        roles=cfg.roles,
        budgets=cfg.budgets,
        boundary=boundary,
    )
    return seal(prep, ctx)


def _is_blocking(f: FinalFinding, threshold: Severity) -> bool:
    return counts_as_finding(f) and SEVERITY_ORDER[f.severity] <= SEVERITY_ORDER[threshold]


def _finding_dict(f: FinalFinding, blocking_severity: Severity) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": f.id,
        "severity": f.severity,
        "category": f.category,
        "blocking": _is_blocking(f, blocking_severity),
        "path": f.path,
        "line": f.line,
        "start_line": f.start_line,
        "anchor": f.anchor,
        "title": f.title,
        "evidence": f.evidence,
        "explanation": f.explanation,
        "fix": f.fix,
        "verify_status": f.verify_status,
        "votes": list(f.votes),
    }
    if f.suggestion is not None:
        data["suggestion"] = {
            "start_line": f.suggestion.start_line,
            "end_line": f.suggestion.end_line,
            "text": f.suggestion.text,
        }
    return data


def _usage_dict(usage: Mapping[str, Usage]) -> dict[str, Any]:
    return {k: v.model_dump(mode="json") for k, v in usage.items()}


def agent_payload(result: LocalDiffOutcome) -> dict[str, Any]:
    """Structured JSON payload tailored for coding agents (``--format agent``)."""
    out = result.outcome
    findings = [
        _finding_dict(f, result.blocking_severity) for f in out.findings if counts_as_finding(f)
    ]
    possible = [_finding_dict(f, result.blocking_severity) for f in out.findings if is_possible(f)]
    opened_set = set(result.opened_paths)
    not_opened = [p for p in result.reviewable_paths if p not in opened_set]
    return {
        "status": out.status,
        "verdict": out.verdict,
        "ready": out.ready,
        "blocking_severity": result.blocking_severity,
        "blocking_count": result.blocking_count,
        "reason": out.reason,
        "verdict_reasons": list(out.verdict_reasons),
        "ref_label": result.ref_label,
        "base_sha": result.base_sha,
        "head_sha": result.head_sha,
        "findings": findings,
        "possible_issues": possible,
        "coverage": {
            "reviewable": list(result.reviewable_paths),
            "opened": sorted(opened_set),
            "not_opened": not_opened,
            "excluded": list(result.excluded_paths),
        },
        "cost_usd": round(out.cost_usd, 6),
        "usage": _usage_dict(out.usage),
    }


def format_markdown(result: LocalDiffOutcome) -> str:
    """Human-readable Markdown output for ``msreview diff --format markdown``."""
    if result.outcome.status == "skipped" and result.outcome.reason == "empty_diff":
        label = without_controls(result.ref_label)
        return f"### Morning Star Code Review\n\nNo changes found for `{label}`.\n"
    text = without_controls(result.report_markdown)
    return text if text.endswith("\n") else text + "\n"


def _write_out_dir(out_dir: Path, result: LocalDiffOutcome) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    write_text_atomic(out_dir / "report.md", format_markdown(result))
    write_json_atomic(out_dir / "findings.json", agent_payload(result))
    write_model(out_dir / "outcome.json", result.outcome)


async def run_local_diff(
    cfg: LocalDiffConfig,
    mistral_api_key: str,
) -> tuple[LocalDiffOutcome, int]:
    """Run a full review over a local git diff and return ``(result, exit_code)``."""
    from morning_star_review.driver import exit_code_for

    spec = resolve_local_diff(cfg.repo_path, cfg.ref_range, staged=cfg.staged)
    exec_id = f"msreview-diff-{secrets.token_hex(6)}"
    pr_url = f"https://github.com/{spec.owner}/{spec.repo}/pull/1"

    if not spec.files:
        empty_outcome = ReviewOutcome(
            status="skipped",
            reason="empty_diff",
            verdict=None,
            ready=True,
            pr_url=pr_url,
            head_sha=spec.head_sha,
            execution_id=exec_id,
            report_markdown="",
        )
        res = LocalDiffOutcome(
            outcome=empty_outcome,
            ref_label=spec.ref_label,
            base_sha=spec.base_sha,
            head_sha=spec.head_sha,
            blocking_severity="medium",
            blocking_count=0,
            reviewable_paths=[],
            opened_paths=[],
            excluded_paths=[],
            report_markdown=(
                f"### Morning Star Code Review\n\nNo changes found for `{spec.ref_label}`.\n"
            ),
        )
        if cfg.out_dir is not None:
            _write_out_dir(cfg.out_dir, res)
        return res, 0

    repo_cfg, cfg_source, cfg_warnings = config_mod.load_repo_config(_read_base_config(spec))
    resolved, resolve_warnings = config_mod.resolve(repo_cfg, cfg.overrides, cfg.policy)
    cfg_warnings = [*cfg_warnings, *resolve_warnings][:20]

    req = ReviewRequest(
        pr_url=pr_url,
        repo=f"{spec.owner}/{spec.repo}",
        mode="local",
        post="never",
        force=True,
        overrides=cfg.overrides,
        policy=cfg.policy,
        run_label=f"diff:{secrets.token_hex(4)}",
    )

    owned_root = cfg.run_root is None
    run_root = (
        Path(tempfile.mkdtemp(prefix="msreview-diff-"))
        if cfg.run_root is None
        else cfg.run_root.resolve()
    )
    run_dir = run_root / exec_id
    run_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    mark_started(run_dir)
    now = time.time()
    clock = runclock.plan_clock(now, cfg.deadline_s)
    ctx = RunContext(
        execution_id=exec_id,
        request_sha256=request_digest(req),
        seal_key=os.urandom(32),
        run_root=str(run_root),
        mode="local",
        on_worker=False,
        github_token=None,
        read_token=None,
        bot_login=None,
        mistral_api_key=mistral_api_key,
        agent_python=cfg.agent_python,
        cannot_post_reason=f"Local diff review ({spec.ref_label}).",
        telemetry=False,
        run_started_epoch=clock.start_epoch,
        wind_down_epoch=clock.wind_down_epoch,
        hard_epoch=clock.hard_epoch,
    )
    set_run_context(ctx)
    try:
        files_sha = write_json_atomic(
            run_dir / "pr_files.json",
            [{"filename": f.path, "status": f.status} for f in spec.files],
        )
        snap = seal(
            PrSnapshot(
                owner=spec.owner,
                repo=spec.repo,
                number=1,
                html_url=pr_url,
                title=f"Local diff ({spec.ref_label})",
                body_excerpt="",
                author="local",
                author_association="OWNER",
                draft=False,
                state="open",
                merged=False,
                head_sha=spec.head_sha,
                head_repo=f"{spec.owner}/{spec.repo}",
                base_ref=spec.base_ref,
                base_sha=spec.base_sha,
                merge_base_sha=spec.base_sha,
                additions=sum(f.additions for f in spec.files),
                deletions=sum(f.deletions for f in spec.files),
                changed_files=spec.total_files,
                files=spec.files,
                files_json_sha256=files_sha,
                can_post=False,
                cannot_post_reason=f"Local diff review ({spec.ref_label}).",
                bot_login=None,
                config=resolved,
                config_source=cfg_source,
                config_warnings=cfg_warnings,
                run_dir=str(run_dir),
            ),
            ctx,
        )
        repo_dir = _prepare_repo_dir(spec, run_dir)
        prep = _build_local_prepared(spec, snap, run_dir, repo_dir, ctx)

        explores: list[ExploreResult] = []
        drafts: list[ReviewDraft] = []
        merged: MergeResult | None = None
        verified: VerifyResult | None = None
        if needs_models(prep):
            explores = await _run_explore(req, snap, prep)
            drafts = await _run_structure(req, prep, explores)
            if prep.roles.uses_pipeline:
                merged = await _merge.merge(MergeInput(req=req, prep=prep, drafts=drafts))
                if prep.roles.verify_enabled and merged.candidates:
                    verified = await _run_verify(req, snap, prep, merged)

        final: FinalReview = await _finalize.finalize(
            FinalizeInput(
                req=req,
                snap=snap,
                prep=prep,
                explore_seals=[e.seal for e in explores],
                draft_seals=[d.seal for d in drafts],
                merge=merged,
                verify=verified,
            )
        )
        opened = sorted({p for e in explores for p in e.opened_paths})
        outcome = ReviewOutcome(
            status="report",
            reason=f"Local diff review ({spec.ref_label}).",
            verdict=final.verdict,
            ready=final.ready,
            pr_url=pr_url,
            head_sha=spec.head_sha,
            execution_id=exec_id,
            findings=list(final.findings),
            report_markdown=final.report_md,
            usage=dict(final.usage),
            cost_usd=final.cost_usd,
            refuted=list(final.refuted),
            verdict_reasons=list(final.verdict_reasons),
        )
        res = LocalDiffOutcome(
            outcome=outcome,
            ref_label=spec.ref_label,
            base_sha=spec.base_sha,
            head_sha=spec.head_sha,
            blocking_severity=resolved.blocking_severity,
            blocking_count=final.blocking,
            reviewable_paths=list(prep.reviewable_paths),
            opened_paths=opened,
            excluded_paths=[e.path for e in prep.excluded],
            report_markdown=final.report_md,
        )
        if cfg.out_dir is not None:
            _write_out_dir(cfg.out_dir, res)
        return res, exit_code_for(outcome, cfg.fail_on)
    finally:
        clear_run_context()
        if not cfg.keep_run_dir:
            if owned_root:
                shutil.rmtree(run_root, ignore_errors=True)
            else:
                shutil.rmtree(run_dir, ignore_errors=True)
