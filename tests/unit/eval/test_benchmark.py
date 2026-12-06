"""Offline validation of the 30-case open PR benchmark suite and scorecard metrics."""

from __future__ import annotations

from pathlib import Path

from msreview_eval.benchmark import (
    build_benchmark_repo,
    diff_agent_outcome_to_eval,
    load_benchmark_suite,
    validate_benchmark_case,
)
from msreview_eval.report import aggregate, benchmark_table, percentile, render_markdown
from msreview_eval.scoring import cached_cost_usd, score_run


def test_benchmark_suite_has_30_valid_multilanguage_cases() -> None:
    suite = load_benchmark_suite()
    assert len(suite) == 30
    ids = [c.id for c in suite]
    assert len(ids) == len(set(ids))
    bugs = [c for c in suite if c.kind == "bug"]
    traps = [c for c in suite if c.kind == "clean_trap"]
    assert len(bugs) == 20
    assert len(traps) == 10
    languages = {c.language for c in suite}
    assert {"python", "typescript", "go", "rust", "java", "c", "cpp"} <= languages

    all_errors = [err for c in suite for err in validate_benchmark_case(c)]
    assert all_errors == []


def test_build_benchmark_repo_creates_base_head_and_fix_commits(tmp_path: Path) -> None:
    suite = load_benchmark_suite()
    b01 = next(c for c in suite if c.id == "b01")
    t01 = next(c for c in suite if c.id == "t01")

    base_sha, head_sha, fix_sha = build_benchmark_repo(tmp_path / "b01", b01)
    assert (
        len(base_sha) == 40 and len(head_sha) == 40 and fix_sha is not None and len(fix_sha) == 40
    )
    assert base_sha != head_sha != fix_sha

    base2, head2, fix2 = build_benchmark_repo(tmp_path / "t01", t01)
    assert base2 != head2 and fix2 is None


def test_benchmark_scorecard_metrics_and_table() -> None:
    suite = {c.id: c for c in load_benchmark_suite()}
    b01_key = suite["b01"].to_case_key()
    t01_key = suite["t01"].to_case_key()
    b01_head = {p: txt.splitlines() for p, txt in suite["b01"].head_files.items()}
    t01_head = {p: txt.splitlines() for p, txt in suite["t01"].head_files.items()}

    hit_payload = diff_agent_outcome_to_eval(
        {
            "verdict": "findings",
            "findings": [
                {
                    "path": "app/client.py",
                    "line": 6,
                    "anchor": "inline",
                    "severity": "high",
                    "title": "Millisecond timeout passed to seconds parameter",
                    "evidence": "return send_with_timeout(url, timeout_ms)",
                    "explanation": (
                        "timeout_ms is in milliseconds while send_with_timeout expects seconds."
                    ),
                    "state": "open",
                }
            ],
            "refuted": [
                {
                    "path": "app/client.py",
                    "line": 3,
                    "severity": "medium",
                    "title": "Unused constant",
                    "reason": "Used as default argument",
                }
            ],
            "usage": {
                "explorer:mistral-large-4": {
                    "model": "mistral-large-4",
                    "input_tokens": 100_000,
                    "cached_input_tokens": 80_000,
                    "output_tokens": 2_000,
                    "cost_usd": 0.25,
                }
            },
            "cost_usd": 0.25,
        }
    )
    clean_payload = diff_agent_outcome_to_eval(
        {
            "verdict": "clean",
            "findings": [],
            "refuted": [],
            "usage": {
                "explorer:mistral-large-4": {
                    "model": "mistral-large-4",
                    "input_tokens": 50_000,
                    "cached_input_tokens": 40_000,
                    "output_tokens": 1_000,
                    "cost_usd": 0.12,
                }
            },
            "cost_usd": 0.12,
        }
    )

    s1 = score_run(
        b01_key, hit_payload, config="preset:mistral", run=1, head=b01_head, meta={"seconds": 20.0}
    )
    s2 = score_run(
        t01_key,
        clean_payload,
        config="preset:mistral",
        run=1,
        head=t01_head,
        meta={"seconds": 40.0},
    )
    assert s1.passed and s1.n_detected == 1 and s1.refuted_total == 1
    assert s2.passed and not s2.false_positives
    assert s1.cached_cost_usd <= s1.cost_usd
    assert cached_cost_usd({}, 0.5) == 0.5

    agg = aggregate([s1, s2])
    assert agg.precision == 1.0
    assert agg.recall == 1.0
    assert agg.false_positive_rate == 0.0
    assert agg.verifier_refutation_rate == 0.5
    assert agg.p50_seconds == 30.0
    assert agg.p95_seconds == 39.0
    assert percentile([10.0, 20.0, 30.0, 40.0], 0.50) == 25.0

    table = "\n".join(benchmark_table([s1, s2]))
    assert "| preset:mistral | 100.0% | 100.0% | 0.0% | 50.0% |" in table
    md = render_markdown([s1, s2], {"b01": b01_key, "t01": t01_key})
    assert "## Benchmark metrics" in md
