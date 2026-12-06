"""Persistent dismissal memory: ``/msreview dismiss <id> --remember <rule>``."""

from __future__ import annotations

from morning_star_review.core.contract import DismissCommand
from morning_star_review.review import finalize


def test_finalize_persists_and_renders_remembered_rules(make) -> None:
    prior_finding = make.prior_finding(id="f0123456789ab", line=14, state="open")
    fixed_finding = make.prior_finding(id="f00000000000b", line=18, state="fixed")
    prior_state = make.prior_state(
        [prior_finding, fixed_finding],
        remembered_rules=["Do not flag intentional CLI sys.exit calls"],
    )
    snap = make.snapshot(
        prior=prior_state,
        dismiss_commands=[
            DismissCommand(
                id="f0123456789ab",
                by="maintainer",
                reason="intentional pagination",
                comment_id=11,
                remember="Allow inclusive end slice in LedgerService.page",
            ),
            DismissCommand(
                id="f00000000000b",
                by="maintainer",
                reason="already fixed",
                comment_id=12,
                remember="Should be ignored because finding is already fixed",
            ),
            DismissCommand(
                id="f999999999999",
                by="maintainer",
                reason="unknown",
                comment_id=13,
                remember="Should be ignored because finding does not exist",
            ),
        ],
    )
    prep = make.prepared(scope="carry_over", since_sha=prior_state.head_sha)
    final = finalize(snap, prep, None, None, make.anchors(), make.heads(), make.info())

    assert final.state.remembered_rules == [
        "Do not flag intentional CLI sys.exit calls",
        "Allow inclusive end slice in LedgerService.page",
    ]
    assert "Remembered dismissal rules (2)" in final.summary_md
    assert ".morning-star-review.yml" in final.summary_md
    assert "Allow inclusive end slice in LedgerService.page" in final.summary_md
    assert "Should be ignored" not in final.summary_md
