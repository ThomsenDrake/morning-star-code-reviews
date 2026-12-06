"""Unit and end-to-end tests for local pre-PR reviews (``msreview diff``)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from morning_star_review import cli, local_diff
from morning_star_review.core.contract import OperatorPolicy, RunOverrides

KEY = "mk-test-not-a-real-key-0123456789"
STUB = Path(__file__).resolve().parent.parent / "stubs" / "stub_agent.py"


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")
    (path / ".gitignore").write_text("*.ignored\n")
    (path / "app.py").write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n")
    _git(path, "add", ".gitignore", "app.py")
    _git(path, "commit", "-m", "initial")
    return path


def _make_agent_wrapper(root: Path, scenario: dict[str, Any]) -> Path:
    scenario_path = root / "scenario.json"
    scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
    wrapper = root / "agent-python"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{STUB}" --scenario "{scenario_path}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


def test_parse_origin_repo() -> None:
    assert local_diff.parse_origin_repo("https://github.com/acme/widgets.git", "x") == (
        "acme",
        "widgets",
    )
    assert local_diff.parse_origin_repo("git@github.com:acme/widgets.git", "x") == (
        "acme",
        "widgets",
    )
    assert local_diff.parse_origin_repo("https://ghe.corp.example/team/svc", "x") == (
        "team",
        "svc",
    )
    assert local_diff.parse_origin_repo(None, "my_repo") == ("local", "my_repo")


def test_resolve_local_diff_clean_worktree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    spec = local_diff.resolve_local_diff(repo)
    assert spec.mode == "worktree"
    assert spec.files == []
    assert spec.patches == {}


def test_resolve_local_diff_worktree_includes_untracked_skips_ignored(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "app.py").write_text("def greet(name: str) -> str:\n    return f'hello {name}'\n")
    (repo / "new_mod.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n")
    (repo / "skip.ignored").write_text("secret\n")
    (repo / "bin.dat").write_bytes(b"\x00\x01\x02\x03")

    spec = local_diff.resolve_local_diff(repo)
    by_path = {f.path: f for f in spec.files}
    assert set(by_path) == {"app.py", "new_mod.py", "bin.dat"}
    assert by_path["app.py"].status == "modified"
    assert by_path["new_mod.py"].status == "added"
    assert by_path["new_mod.py"].additions == 2
    assert by_path["bin.dat"].binary is True
    assert "skip.ignored" not in by_path


def test_resolve_local_diff_staged_only(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "app.py").write_text("def greet(name: str) -> str:\n    return f'staged {name}'\n")
    _git(repo, "add", "app.py")
    (repo / "app.py").write_text("def greet(name: str) -> str:\n    return f'unstaged {name}'\n")
    (repo / "untracked.py").write_text("x = 1\n")

    spec = local_diff.resolve_local_diff(repo, staged=True)
    assert spec.mode == "staged"
    assert [f.path for f in spec.files] == ["app.py"]
    added_lines = [
        text for h in spec.patches["app.py"].hunks for kind, _, text in h.lines if kind == "+"
    ]
    assert any("staged" in line for line in added_lines)
    assert not any("unstaged" in line for line in added_lines)


def test_resolve_local_diff_commit_ranges_and_single_ref(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "checkout", "-b", "feat")
    (repo / "feat.py").write_text("VALUE = 1\n")
    _git(repo, "add", "feat.py")
    _git(repo, "commit", "-m", "add feat")

    dot2 = local_diff.resolve_local_diff(repo, "main..HEAD")
    assert dot2.mode == "commits"
    assert [f.path for f in dot2.files] == ["feat.py"]

    dot3 = local_diff.resolve_local_diff(repo, "main...HEAD")
    assert dot3.mode == "commits"
    assert [f.path for f in dot3.files] == ["feat.py"]

    (repo / "wip.py").write_text("WIP = True\n")
    single = local_diff.resolve_local_diff(repo, "main")
    assert single.mode == "worktree"
    assert {f.path for f in single.files} == {"feat.py", "wip.py"}


async def test_run_local_diff_empty_skips_without_model_call(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = local_diff.LocalDiffConfig(
        repo_path=repo,
        ref_range=None,
        staged=False,
        overrides=RunOverrides(preset="single"),
        policy=OperatorPolicy(trust_repo_config_models=False),
        agent_python="/nonexistent/python",
        deadline_s=60.0,
        out_dir=tmp_path / "out",
    )
    res, code = await local_diff.run_local_diff(cfg, KEY)
    assert code == 0
    assert res.outcome.status == "skipped"
    assert res.outcome.reason == "empty_diff"
    assert res.outcome.verdict is None
    assert res.outcome.ready is True
    assert "No changes found" in local_diff.format_markdown(res)
    assert (tmp_path / "out" / "findings.json").is_file()


async def test_run_local_diff_end_to_end_findings_and_agent_json(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "app.py").write_text("def greet(name: str) -> str:\n    return eval(name)\n")
    notes = (
        "FINDING 1\n"
        "path: app.py\n"
        "line: 2\n"
        "severity: high\n"
        "category: security\n"
        "title: Arbitrary code execution via eval\n"
        "evidence: return eval(name)\n"
        "explanation: Calling eval() on untrusted input allows arbitrary code execution.\n"
        "fix: Return a formatted string instead of calling eval().\n"
        "END FINDING\n"
        "SUMMARY\n"
        "Found one high-severity security issue.\n"
        "END SUMMARY\n"
    )
    log_path = tmp_path / "calls.jsonl"
    wrapper = _make_agent_wrapper(
        tmp_path,
        {
            "log": str(log_path),
            "specs": {"explore": {"notes": notes, "opened_paths": ["app.py"]}},
        },
    )
    out_dir = tmp_path / "out"
    cfg = local_diff.LocalDiffConfig(
        repo_path=repo,
        ref_range=None,
        staged=False,
        overrides=RunOverrides(preset="single"),
        policy=OperatorPolicy(trust_repo_config_models=False),
        agent_python=str(wrapper),
        deadline_s=1800.0,
        fail_on="high",
        out_dir=out_dir,
    )
    res, code = await local_diff.run_local_diff(cfg, KEY)
    assert code == 3
    assert res.outcome.status == "report"
    assert res.outcome.verdict == "findings"
    assert res.outcome.ready is False
    assert res.blocking_count == 1
    payload = local_diff.agent_payload(res)
    assert payload["verdict"] == "findings"
    assert payload["ready"] is False
    assert payload["blocking_count"] == 1
    assert len(payload["findings"]) == 1
    f0 = payload["findings"][0]
    assert f0["path"] == "app.py"
    assert f0["line"] == 2
    assert f0["severity"] == "high"
    assert f0["blocking"] is True
    assert payload["coverage"]["opened"] == ["app.py"]
    assert payload["coverage"]["not_opened"] == []
    assert (out_dir / "report.md").is_file()
    assert json.loads((out_dir / "findings.json").read_text())["blocking_count"] == 1


async def test_run_local_diff_staged_reads_index_not_unstaged_worktree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "app.py").write_text("def greet(name: str) -> str:\n    return eval(name)\n")
    _git(repo, "add", "app.py")
    (repo / "app.py").write_text("def greet(name: str) -> str:\n    return f'safe {name}'\n")
    notes = (
        "FINDING 1\n"
        "path: app.py\n"
        "line: 2\n"
        "severity: high\n"
        "category: security\n"
        "title: Eval in staged version\n"
        "evidence: return eval(name)\n"
        "explanation: Staged code calls eval().\n"
        "END FINDING\n"
        "SUMMARY\n"
        "Staged issue.\n"
        "END SUMMARY\n"
    )
    wrapper = _make_agent_wrapper(
        tmp_path,
        {
            "log": str(tmp_path / "calls.jsonl"),
            "specs": {"explore": {"notes": notes, "opened_paths": ["app.py"]}},
        },
    )
    cfg = local_diff.LocalDiffConfig(
        repo_path=repo,
        ref_range=None,
        staged=True,
        overrides=RunOverrides(preset="single"),
        policy=OperatorPolicy(trust_repo_config_models=False),
        agent_python=str(wrapper),
        deadline_s=1800.0,
    )
    res, code = await local_diff.run_local_diff(cfg, KEY)
    assert code == 0
    assert res.outcome.verdict == "findings"
    assert len(res.outcome.findings) == 1
    assert res.outcome.findings[0].anchor == "inline"
    assert "safe" in (repo / "app.py").read_text()


def test_prepare_repo_dir_isolates_worktree_from_live_repo(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "app.py").write_text("def greet(name: str) -> str:\n    return f'edited {name}'\n")
    (repo / "added.py").write_text("X = 1\n")
    spec = local_diff.resolve_local_diff(repo)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    isolated = Path(local_diff._prepare_repo_dir(spec, run_dir))
    assert isolated.resolve() != repo.resolve()
    assert isolated.is_relative_to(run_dir)
    assert "edited" in (isolated / "app.py").read_text()
    assert (isolated / "added.py").read_text() == "X = 1\n"
    (repo / "app.py").write_text("MUTATED AFTER SNAPSHOT\n")
    assert "edited" in (isolated / "app.py").read_text()


def test_prepare_repo_dir_updates_index_and_head_for_search_and_related(tmp_path: Path) -> None:
    from morning_star_review.diff import related

    repo = _init_repo(tmp_path / "repo")
    (repo / "lib.py").write_text("def compute_magic(x: int) -> int:\n    return x + 1\n")
    (repo / "obsolete.py").write_text("OLD_MARKER = 1\n")
    _git(repo, "add", "lib.py", "obsolete.py")
    _git(repo, "commit", "-m", "add lib and obsolete")

    (repo / "lib.py").write_text(
        "def compute_magic(x: int, factor: int) -> int:\n    return x * factor\n"
    )
    (repo / "caller.py").write_text("from lib import compute_magic\n\nRES = compute_magic(2, 3)\n")
    (repo / "obsolete.py").unlink()

    spec = local_diff.resolve_local_diff(repo)
    run_dir = tmp_path / "run_wt"
    run_dir.mkdir()
    isolated = Path(local_diff._prepare_repo_dir(spec, run_dir))

    tracked = set(_git(isolated, "ls-files").splitlines())
    assert "caller.py" in tracked
    assert "obsolete.py" not in tracked
    grep_out = _git(isolated, "grep", "-n", "compute_magic")
    assert "caller.py" in grep_out
    defs = related.collect(str(isolated), [spec.patches["caller.py"]], {"caller.py"})
    assert any(d.name == "compute_magic" and "factor: int" in d.render() for d in defs)

    _git(repo, "add", "lib.py")
    spec_staged = local_diff.resolve_local_diff(repo, staged=True)
    run_dir_staged = tmp_path / "run_staged"
    run_dir_staged.mkdir()
    isolated_staged = Path(local_diff._prepare_repo_dir(spec_staged, run_dir_staged))
    head_lib = _git(isolated_staged, "show", "HEAD:lib.py")
    assert "factor: int" in head_lib


async def test_oversized_untracked_file_makes_review_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setattr(local_diff, "_MAX_UNTRACKED_BYTES", 100)
    (repo / "migration.sql").write_text("SELECT 1;\n" * 30)

    cfg = local_diff.LocalDiffConfig(
        repo_path=repo,
        ref_range=None,
        staged=False,
        overrides=RunOverrides(preset="single"),
        policy=OperatorPolicy(trust_repo_config_models=False),
        agent_python="/nonexistent/python",
        deadline_s=1800.0,
    )
    res, code = await local_diff.run_local_diff(cfg, KEY)
    assert code == 0
    assert res.outcome.verdict == "incomplete"
    assert res.outcome.ready is False
    assert any("migration.sql" in r for r in res.outcome.verdict_reasons)


def test_cli_diff_agent_format_and_usage_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MISTRAL_API_KEY", KEY)
    monkeypatch.delenv("MSREVIEW_MISTRAL_API_KEY_COMMAND", raising=False)
    monkeypatch.setenv("MSREVIEW_AGENT_PYTHON", sys.executable)

    code = cli.main(["diff", "--repo", str(repo), "--format", "agent"])
    assert code == 0
    out = capfd.readouterr().out
    data = json.loads(out)
    assert data["status"] == "skipped"
    assert data["reason"] == "empty_diff"
    assert data["findings"] == []

    code_bad = cli.main(["diff", "--repo", str(repo), "--staged", "main..HEAD"])
    assert code_bad == 2
    assert "cannot combine --staged" in capfd.readouterr().err
