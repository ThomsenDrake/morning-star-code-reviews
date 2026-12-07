"""Unsaturated 30-case open PR benchmark suite (bug-introducing + clean/FP-trap cases).

Each benchmark case defines a base tree, a PR head tree (introducing either one or
more realistic defects or a subtle safe change / false-positive trap), and for every
bug-introducing case a verified fix tree that resolves the planted defect. Cases run
offline through ``msreview diff <base>..<head> --format agent`` and score through the
exact same ``msreview_eval.scoring`` / ``msreview_eval.report`` pipeline.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from msreview_eval.cases import (
    BugKey,
    CaseKey,
    CommitSpec,
    EvalSettings,
    Expectations,
    Location,
    PullRequestSpec,
    Verdict,
)

__all__ = [
    "BENCHMARK_SUITE_FILE",
    "DEFAULT_PRESETS",
    "BenchmarkCase",
    "build_benchmark_repo",
    "load_benchmark_suite",
    "validate_benchmark_case",
]

BENCHMARK_SUITE_FILE = Path(__file__).resolve().parents[2] / "eval" / "benchmark" / "suite.yaml"
DEFAULT_PRESETS: tuple[str, ...] = ("best", "balanced", "mistral", "single", "fast")

CaseKind = Literal["bug", "clean_trap"]


@dataclass(frozen=True)
class BenchmarkCase:
    id: str
    name: str
    kind: CaseKind
    language: str
    category: str
    difficulty: Literal["medium", "hard"]
    summary: str
    base_files: Mapping[str, str]
    head_files: Mapping[str, str]
    fix_files: Mapping[str, str] = field(default_factory=dict)
    tolerance: int = 3
    bugs: tuple[BugKey, ...] = ()
    max_fp_medium: int | None = None

    def to_case_key(self) -> CaseKey:
        verdicts: list[Verdict] = ["clean"] if self.kind == "clean_trap" else ["findings"]
        max_fp = 0 if self.kind == "clean_trap" else self.max_fp_medium
        return CaseKey(
            case=self.id,
            name=f"[{self.language}/{self.category}] {self.name}",
            pr=None,
            eval=EvalSettings(default=True, runs=1),
            pull_request=PullRequestSpec(
                branch=f"msreview-eval/bench-{self.id}",
                title=self.name,
                body=self.summary,
            ),
            build=[CommitSpec(message=self.name)],
            tolerance=self.tolerance,
            bugs=list(self.bugs),
            fixed=[],
            cosmetic=[],
            cosmetic_paths=[],
            expect=Expectations(
                verdicts=verdicts,
                min_detected_per_run=len(self.bugs) if self.bugs else None,
                max_fp_medium=max_fp,
                valid_anchors=True,
            ),
        )


def _parse_bug(raw: Mapping[str, Any]) -> BugKey:
    lo, hi = raw["lines"]
    alts = [
        Location(path=str(a["path"]), lines=(int(a["lines"][0]), int(a["lines"][1])))
        for a in raw.get("alt_locations") or ()
    ]
    return BugKey(
        id=str(raw["id"]),
        description=str(raw.get("description") or ""),
        path=str(raw["path"]),
        lines=(int(lo), int(hi)),
        expect_text=str(raw["expect_text"]) if raw.get("expect_text") is not None else None,
        keywords=[str(k) for k in raw.get("keywords") or ()],
        alt_locations=alts,
        tolerance=int(raw["tolerance"]) if raw.get("tolerance") is not None else None,
    )


def load_benchmark_suite(path: Path = BENCHMARK_SUITE_FILE) -> list[BenchmarkCase]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
        raise ValueError(f"{path}: expected top-level mapping with 'cases' list")
    out: list[BenchmarkCase] = []
    for item in raw["cases"]:
        kind: CaseKind = "clean_trap" if item.get("kind") == "clean_trap" else "bug"
        diff = str(item.get("difficulty") or "hard")
        difficulty: Literal["medium", "hard"] = "medium" if diff == "medium" else "hard"
        base_files = {str(k): str(v) for k, v in (item.get("base_files") or {}).items()}
        head_files = {
            **base_files,
            **{str(k): str(v) for k, v in (item.get("head_files") or {}).items()},
        }
        fix_overrides = {str(k): str(v) for k, v in (item.get("fix_files") or {}).items()}
        fix_files = {**head_files, **fix_overrides} if fix_overrides else {}
        out.append(
            BenchmarkCase(
                id=str(item["id"]),
                name=str(item["name"]),
                kind=kind,
                language=str(item["language"]),
                category=str(item["category"]),
                difficulty=difficulty,
                summary=str(item.get("summary") or ""),
                base_files=base_files,
                head_files=head_files,
                fix_files=fix_files,
                tolerance=int(item.get("tolerance", 3)),
                bugs=tuple(_parse_bug(b) for b in item.get("bugs") or ()),
                max_fp_medium=(
                    int(item["max_fp_medium"]) if item.get("max_fp_medium") is not None else None
                ),
            )
        )
    return out


def validate_benchmark_case(case: BenchmarkCase) -> list[str]:
    """Validate structural invariants: head contains bug text; fix resolves it."""
    errors: list[str] = []
    if case.base_files == case.head_files:
        errors.append(f"{case.id}: head_files does not differ from base_files")
    if case.kind == "bug":
        if not case.bugs:
            errors.append(f"{case.id}: bug case has no bugs")
        if not case.fix_files or case.fix_files == case.head_files:
            errors.append(f"{case.id}: bug case fix_files must differ from head_files")
    elif case.bugs:
        errors.append(f"{case.id}: clean_trap case must have no bugs")
    for bug in case.bugs:
        if bug.path not in case.head_files:
            errors.append(f"{case.id}/{bug.id}: path {bug.path!r} missing from head_files")
            continue
        lines = case.head_files[bug.path].splitlines()
        lo, hi = bug.lines
        if not (1 <= lo <= hi <= len(lines)):
            errors.append(
                f"{case.id}/{bug.id}: lines {bug.lines} outside {len(lines)}-line {bug.path}"
            )
            continue
        window = "\n".join(lines[lo - 1 : hi])
        if bug.expect_text and bug.expect_text not in window:
            errors.append(f"{case.id}/{bug.id}: expect_text {bug.expect_text!r} not in {window!r}")
    return errors


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "GIT_AUTHOR_NAME": "bench",
        "GIT_AUTHOR_EMAIL": "bench@example.invalid",
        "GIT_COMMITTER_NAME": "bench",
        "GIT_COMMITTER_EMAIL": "bench@example.invalid",
    }
    res = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return res.stdout.strip()


def _write_tree(repo: Path, files: Mapping[str, str]) -> None:
    for p in list(repo.rglob("*")):
        if ".git" in p.parts:
            continue
        if p.is_file():
            p.unlink()
    for rel, content in files.items():
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")


def build_benchmark_repo(repo_dir: Path, case: BenchmarkCase) -> tuple[str, str, str | None]:
    """Create a local git repo with ``base``, ``head`` (PR), and optional ``fix`` commits."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-q", "-b", "main")
    _write_tree(repo_dir, case.base_files)
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-q", "-m", f"base: {case.id}")
    base_sha = _git(repo_dir, "rev-parse", "HEAD")

    _write_tree(repo_dir, case.head_files)
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-q", "-m", f"pr: {case.name}")
    head_sha = _git(repo_dir, "rev-parse", "HEAD")

    fix_sha: str | None = None
    if case.fix_files:
        _write_tree(repo_dir, case.fix_files)
        _git(repo_dir, "add", "-A")
        _git(repo_dir, "commit", "-q", "-m", f"fix: {case.id}")
        fix_sha = _git(repo_dir, "rev-parse", "HEAD")
        _git(repo_dir, "checkout", "-q", head_sha)

    return base_sha, head_sha, fix_sha


def diff_agent_outcome_to_eval(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Adapt ``msreview diff --format agent`` JSON to ``scoring.score_run`` outcome shape."""
    return {
        "status": "report",
        "verdict": payload.get("verdict"),
        "findings": list(payload.get("findings") or ()),
        "refuted": list(payload.get("refuted") or ()),
        "usage": dict(payload.get("usage") or {}),
        "cost_usd": float(payload.get("cost_usd") or 0.0),
        "report_markdown": json.dumps(payload.get("findings") or []),
    }


def select_benchmark_cases(
    suite: Sequence[BenchmarkCase],
    ids: Sequence[str] | None = None,
) -> list[BenchmarkCase]:
    if not ids:
        return list(suite)
    by_id = {c.id: c for c in suite}
    missing = [cid for cid in ids if cid not in by_id]
    if missing:
        raise SystemExit(f"unknown benchmark case(s): {', '.join(missing)}")
    return [by_id[cid] for cid in ids]
