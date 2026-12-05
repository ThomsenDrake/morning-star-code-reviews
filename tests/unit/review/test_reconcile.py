"""Ids, de-duplication, caps, verification policy and prior reconciliation (8.2, 8.3, D)."""

from __future__ import annotations

import itertools

import pytest

from morning_star_review.core.contract import (
    Candidate,
    MergeResult,
    PriorStatus,
    VerifyEntry,
)
from morning_star_review.core.ids import finding_id
from morning_star_review.review.reconcile import (
    Source,
    apply_verification,
    build_findings,
    carried_finding,
    combine_prior_status,
    context_fingerprint,
    reconcile_priors,
    refound_priors,
    repeat_of,
)

GLM, LARGE, DEEPSEEK = "zai-glm-5-3", "mistral-large-4", "deepseek-v4-1-flash-1017"
PY = "ledger/service.py"
BOT = "morning-star-code-reviews[bot]"


def build(make, sources, cfg=None, **kw):
    return build_findings(
        sources,
        anchors=kw.pop("anchors", make.anchors()),
        head_text=kw.pop("head_text", make.head_text()),
        pr_paths=kw.pop("pr_paths", {PY}),
        cfg=cfg or make.config(),
        **kw,
    )


# --- ids ------------------------------------------------------------------------------


def test_ids_are_stable_across_titles_categories_and_snapping(make) -> None:
    a = make.draft(line=14, title="Off by one", category="correctness")
    b = make.draft(line=12, title="Pages overlap", category="reliability", severity="low")
    fa = build(make, [Source(a)]).findings[0]
    fb = build(make, [Source(b)]).findings[0]
    assert fa.id == fb.id == finding_id(PY, "        end = start + size + 1")
    assert fa.id.startswith("f") and len(fa.id) == 13


def test_ids_off_the_diff_use_evidence_then_title(make) -> None:
    out = make.draft(path="other.py", line=3, evidence="  x = 1 ", title="T")
    no_ev = make.draft(path="other.py", line=3, evidence="", title="Missing check")
    got = build(make, [Source(out), Source(no_ev)]).findings
    assert {f.id for f in got} == {
        finding_id("other.py", "x = 1"),
        finding_id("other.py", "Missing check"),
    }
    assert all(f.anchor == "outside" and f.line is None for f in got)


# --- dedupe and caps ------------------------------------------------------------------


def test_same_id_keeps_higher_severity_and_mentions_the_other(make) -> None:
    low = make.draft(severity="low", title="Pages overlap")
    high = make.draft(line=13 + 1, severity="critical", title="Off-by-one in page end index")
    got = build(make, [Source(low, (LARGE,)), Source(high, (GLM,))]).findings
    assert len(got) == 1
    f = got[0]
    assert f.severity == "critical" and f.title == "Off-by-one in page end index"
    assert f.explanation.endswith("Also: Pages overlap")
    assert f.votes == [GLM, LARGE]


def test_cap_of_50_and_inline_cap(make) -> None:
    head = [f"v{i} = {i}" for i in range(1, 81)]
    anchors = make.anchors({"m.py": [(1, 80)]})
    drafts = [
        make.draft(path="m.py", line=i, evidence=f"v{i} = {i}", title=f"Issue {i}")
        for i in range(1, 61)
    ]
    built = build(
        make,
        [Source(d) for d in drafts],
        anchors=anchors,
        head_text={"m.py": head}.get,
        pr_paths={"m.py"},
    )
    assert len(built.findings) == 50 and built.over_cap == 10
    states = [f.state for f in built.findings]
    assert states.count("open") == 15 and states.count("summary_only") == 35
    assert [f.line for f in built.findings[:15]] == list(range(1, 16))  # sorted by location


def test_below_threshold_and_unanchored_are_summary_only(make) -> None:
    low = make.draft(severity="low")
    off = make.draft(path="other.py", evidence="zzz", title="Elsewhere")
    file_level = make.draft(line=38, evidence="nothing", title="File level")
    got = {f.title: f for f in build(make, [Source(low), Source(off), Source(file_level)]).findings}
    assert got["Off-by-one in page end index"].state == "summary_only"
    assert got["Elsewhere"].state == "summary_only" and got["Elsewhere"].anchor == "outside"
    assert got["File level"].state == "summary_only" and got["File level"].anchor == "file"
    strict = make.config(inline_min_severity="low")
    assert build(make, [Source(low)], cfg=strict).findings[0].state == "open"


def test_suggestions_are_validated_and_drop_reasons_kept(make) -> None:
    good = make.draft(suggestion="        end = start + size")
    empty_like = make.draft(
        line=18,
        evidence="if user.id != entry.owner_id:",
        title="Authz",
        suggestion="        if user.id != entry.owner_id:",
    )
    got = {f.line: f for f in build(make, [Source(good), Source(empty_like)]).findings}
    assert got[14].suggestion is not None and got[14].notes == []
    assert got[18].suggestion is None
    assert got[18].notes == ["suggestion dropped: the replacement does not change the code"]
    off = make.config(suggestions=False)
    assert build(make, [Source(good)], cfg=off).findings[0].suggestion is None


# --- verification policy (ADDENDUM D) -------------------------------------------------


def _merge(make, *specs):
    cands = []
    for i, (draft, votes) in enumerate(specs):
        cands.append(Candidate.from_draft(draft, f"c{i + 1}", list(votes)))
    return MergeResult(
        candidates=cands, explorer_models=[GLM, LARGE, DEEPSEEK], input_findings=len(cands)
    )


def test_publishing_policy(make) -> None:
    confirmed = make.draft(line=14, severity="medium")
    lone = make.draft(line=18, evidence="if user.id != entry.owner_id:", title="Authz inverted")
    pair_high = make.draft(line=23, evidence="query = ", title="SQL injection", severity="high")
    pair_medium = make.draft(
        line=27,
        evidence="return prorate(days, amount, total_days)",
        title="Arguments swapped",
        severity="medium",
    )
    refuted = make.draft(line=30, evidence="return sum(", title="Wrong start value")
    merge = _merge(
        make,
        (confirmed, [GLM]),
        (lone, [GLM]),
        (pair_high, [GLM, LARGE]),
        (pair_medium, [GLM, LARGE]),
        (refuted, [DEEPSEEK]),
    )
    verify = make.verify(
        [
            VerifyEntry(candidate_id="c1", status="confirmed", reason="checked"),
            VerifyEntry(candidate_id="c2", status="uncertain"),
            VerifyEntry(candidate_id="c3", status="uncertain"),
            VerifyEntry(
                candidate_id="c5", status="refuted", reason="sum starts at Decimal(0) on purpose"
            ),
        ]
    )  # c4 never addressed -> uncertain
    sources, dropped = apply_verification(merge, verify, verified=True)
    assert [s.verify_status for s in sources] == [
        "confirmed",
        "uncertain",
        "uncertain",
        "uncertain",
    ]
    assert [(d.candidate_id, d.reason) for d in dropped] == [
        ("c5", "sum starts at Decimal(0) on purpose")
    ]
    got = {f.line: f for f in build(make, sources).findings}
    assert got[14].state == "open" and got[14].verify_status == "confirmed"
    assert got[18].state == "summary_only"  # one vote
    assert got[23].state == "open" and got[23].verify_status == "uncertain"  # 2 votes, high
    assert got[27].state == "summary_only"  # 2 votes but medium
    assert 30 not in got


def test_verifier_corrections_are_applied(make) -> None:
    d = make.draft(line=20, end_line=21, evidence="vague", severity="low")
    merge = _merge(make, (d, [GLM]))
    entry = VerifyEntry(
        candidate_id="c1",
        status="confirmed",
        line=14,
        evidence="end = start + size + 1",
        severity="critical",
    )
    sources, _ = apply_verification(merge, make.verify([entry]), verified=True)
    s = sources[0].draft
    assert (s.line, s.end_line, s.evidence, s.severity) == (
        14,
        15,
        "end = start + size + 1",
        "critical",
    )


def test_suggestion_does_not_follow_a_finding_the_verifier_moved(make) -> None:
    d = make.draft(line=14, suggestion="        end = start + size")
    merge = _merge(make, (d, [GLM]))
    moved = VerifyEntry(
        candidate_id="c1", status="confirmed", line=15, evidence="return items[start:end]"
    )
    sources, _ = apply_verification(merge, make.verify([moved]), verified=True)
    f = build(make, sources).findings[0]
    assert f.line == 15 and f.suggestion is None
    assert f.notes == ["suggestion dropped: the verifier moved the finding to other lines"]
    # Evidence restated for the same line keeps the suggestion.
    same = VerifyEntry(candidate_id="c1", status="confirmed", evidence="end = start + size + 1")
    sources, _ = apply_verification(merge, make.verify([same]), verified=True)
    f = build(make, sources).findings[0]
    assert f.line == 14 and f.suggestion is not None and f.notes == []


def test_missing_verifier_result_makes_everything_uncertain(make) -> None:
    merge = _merge(make, (make.draft(), [GLM]))
    sources, dropped = apply_verification(merge, None, verified=True)
    assert [s.verify_status for s in sources] == ["uncertain"] and dropped == []
    unverified, _ = apply_verification(merge, None, verified=False)
    assert unverified[0].verify_status is None


# --- prior reconciliation (DESIGN 8.3) ------------------------------------------------

PRESENT = "        end = start + size + 1"
_RESOLVERS = {
    "open": {},
    "human_with_write": {
        "thread_resolved": True,
        "resolved_by": "maintainer",
        "resolver_can_dismiss": True,
    },
    "human_without_write": {
        "thread_resolved": True,
        "resolved_by": "drive-by",
        "resolver_can_dismiss": False,
    },
    "bot": {"thread_resolved": True, "resolved_by": BOT, "resolver_can_dismiss": True},
}


def _expected(resolver: str, said: str | None, evidence: str) -> tuple[str, str]:
    # A change to the flagged code is a fix, also when someone resolved the thread.
    if evidence == "deleted":
        return "file_deleted", "the file was deleted"
    if evidence == "absent" and said != "still_open":
        return "resolve", "the flagged code changed"
    if resolver == "human_with_write":
        return "dismissed", "dismissed by maintainer"
    if evidence == "absent":
        return "keep_open", "the flagged code changed, but the model reports it is still open"
    if resolver == "human_without_write":
        return "keep_open", "resolved without a fix by drive-by"
    if said == "fixed":
        return "keep_open", "model reports fixed but the flagged code is unchanged"
    return "keep_open", "the flagged code is unchanged"


@pytest.mark.parametrize(
    ("resolver", "said", "evidence"),
    list(
        itertools.product(
            _RESOLVERS, ["fixed", "still_open", "unsure", None], ["present", "absent", "deleted"]
        )
    ),
)
def test_prior_matrix(make, resolver, said, evidence) -> None:
    p = make.prior_finding(evidence=PRESENT.strip(), **_RESOLVERS[resolver])
    head = {"present": make.heads()[PY], "absent": ["        end = start + size"], "deleted": None}[
        evidence
    ]
    statuses = [PriorStatus(id=p.id, status=said)] if said else []
    got = reconcile_priors(
        make.prior_state([p]), statuses, lambda path: head, make.config(), bot_login=BOT
    )
    assert [(r.action, r.note) for r in got] == [_expected(resolver, said, evidence)]


def test_prior_bookkeeping(make) -> None:
    fixed = make.prior_finding(id="f000000000002", state="fixed")
    dismissed = make.prior_finding(id="f000000000003", state="dismissed")
    renamed = make.prior_finding(id="f000000000004", path="ledger/old.py")
    state = make.prior_state([fixed, dismissed, renamed])
    got = reconcile_priors(state, [], make.head_text(), renamed_from={"ledger/old.py": PY})
    assert [(r.id, r.action) for r in got] == [
        ("f000000000003", "dismissed"),
        ("f000000000004", "keep_open"),
    ]
    assert reconcile_priors(None, [], make.head_text()) == []


def test_unreadable_file_is_not_treated_as_deleted(make) -> None:
    # head_text returns None for binary or oversized files as well as deleted ones.
    p = make.prior_finding()
    state = make.prior_state([p])
    kept = reconcile_priors(state, [], lambda path: None, existing_paths={PY})
    assert [(r.action, r.note) for r in kept] == [
        ("keep_open", "the file could not be read at head")
    ]
    gone = reconcile_priors(state, [], lambda path: None, existing_paths={"other.py"})
    assert [r.action for r in gone] == ["file_deleted"]


def test_long_stored_evidence_still_counts_as_present(make) -> None:
    line = "x = compute(" + ", ".join(f"arg{i}" for i in range(120)) + ")"
    p = make.prior_finding(evidence=line[:300])
    got = reconcile_priors(make.prior_state([p]), [], lambda path: [line])
    assert got[0].action == "keep_open"


def test_combine_prior_status_prefers_still_open(make) -> None:
    d1 = make.review_draft(
        [],
        prior_status=[PriorStatus(id="f1", status="fixed"), PriorStatus(id="f2", status="unsure")],
    )
    d2 = make.review_draft(
        [],
        model=LARGE,
        prior_status=[
            PriorStatus(id="f1", status="still_open"),
            PriorStatus(id="f2", status="fixed"),
        ],
    )
    got = {s.id: s.status for s in combine_prior_status([d1, None, d2])}
    assert got == {"f1": "still_open", "f2": "fixed"}


def test_new_findings_meet_priors(make) -> None:
    fid = finding_id(PY, PRESENT)
    authz_id = finding_id(PY, "        if user.id != entry.owner_id:")
    open_prior = make.prior_finding(id=fid)
    dismissed = make.prior_finding(
        id=authz_id,
        line=18,
        title="Authz",
        evidence="if user.id != entry.owner_id:",
        comment_id=102,
        thread_id="PRRT_2",
        thread_resolved=True,
        resolved_by="maintainer",
        resolver_can_dismiss=True,
    )
    untouched = make.prior_finding(
        id="f00000000000a",
        line=23,
        title="SQL injection",
        comment_id=103,
        thread_id="PRRT_3",
        evidence='query = "SELECT * FROM entries WHERE name',
    )
    summary_only = make.prior_finding(
        id="f00000000000b",
        line=None,
        title="Docs",
        comment_id=None,
        thread_id=None,
        state="summary_only",
        evidence="def describe(self):",
    )
    state = make.prior_state([open_prior, dismissed, untouched, summary_only])
    priors = reconcile_priors(state, [], make.head_text(), bot_login=BOT)
    sources = [
        Source(make.draft()),
        Source(make.draft(line=18, evidence="if user.id != entry.owner_id:", title="Authz")),
    ]
    built = build(make, sources, priors=priors, prior_state=state)
    by_id = {f.id: f for f in built.findings}
    assert built.dropped_dismissed == 1 and authz_id not in by_id
    assert by_id[fid].carried and by_id[fid].thread_id == "PRRT_1" and by_id[fid].comment_id == 101
    assert by_id[fid].state == "open" and by_id[fid].explanation  # re-reported: new text kept
    carried = by_id["f00000000000a"]
    assert carried.carried and carried.state == "open" and carried.thread_id == "PRRT_3"
    assert (
        by_id["f00000000000b"].state == "summary_only" and by_id["f00000000000b"].anchor == "file"
    )
    assert built.reported_ids == frozenset({fid})


def test_a_prior_reported_again_is_not_resolved(make) -> None:
    p = make.prior_finding(id="f00000000000c", evidence="gone from the file")
    priors = reconcile_priors(make.prior_state([p]), [], make.head_text())
    assert priors[0].action == "resolve"
    again = refound_priors(priors, frozenset({"f00000000000c"}))
    assert (again[0].action, again[0].note) == ("keep_open", "reported again in this review")
    assert refound_priors(priors, frozenset()) == priors


# --- dismiss commands and repeats of dismissed findings --------------------------------


def test_dismiss_command_wins(make) -> None:
    from morning_star_review.core.contract import DismissCommand

    fixed = make.prior_finding(id="f00000000000c", evidence="gone from the file")
    unchanged = make.prior_finding(id="f00000000000d")
    other = make.prior_finding(id="f00000000000e")
    state = make.prior_state([fixed, unchanged, other])
    commands = [
        DismissCommand(id="f00000000000c", by="alice", reason="", comment_id=1),
        DismissCommand(id="f00000000000d", by="bob", reason="by design", comment_id=2),
    ]
    got = reconcile_priors(state, [], make.head_text(), commands=commands)
    assert [(r.id, r.action, r.note) for r in got] == [
        ("f00000000000c", "dismissed", "dismissed by alice"),
        ("f00000000000d", "dismissed", "dismissed by bob"),
        ("f00000000000e", "keep_open", "the flagged code is unchanged"),
    ]


# PR titles from a real review: the second repeats the first in other words.
DISMISSED_TITLE = (
    "Popularity-weighted label pool puts duplicate labels in the permutation pool, so null "
    "raters lose notes and p-values collapse to the minimum"
)
REPEAT_TITLE = (
    "Popularity-weighted label pool lets one permutation draw pick duplicate copies of a note, "
    "collapsing null set sizes below the rater's exact set size"
)
UNRELATED_TITLE = (
    "Weighted permutation draw is O(L log L) per rater per permutation, risking "
    "detect-activity timeout on large runs"
)


def test_repeat_of_a_dismissed_finding(make) -> None:
    gone = make.prior_finding(
        id="f00000000000d", title=DISMISSED_TITLE, line=798, state="dismissed", evidence="x"
    )
    repeat = make.prior_finding(id="f00000000000e", title=REPEAT_TITLE, line=819, evidence="y")
    assert repeat_of(repeat, [gone], {}) is gone
    # Too far away, in another file, or about something else: not a repeat.
    assert repeat_of(repeat.model_copy(update={"line": 900}), [gone], {}) is None
    assert repeat_of(repeat.model_copy(update={"path": "other.py"}), [gone], {}) is None
    assert repeat_of(repeat.model_copy(update={"title": UNRELATED_TITLE}), [gone], {}) is None
    # The same flagged code is a repeat whatever the title; a renamed file still matches.
    same_code = repeat.model_copy(update={"title": "Something else", "evidence": " x "})
    assert repeat_of(same_code, [gone], {}) is gone
    moved = gone.model_copy(update={"path": "ledger/old.py"})
    assert repeat_of(repeat, [moved], {"ledger/old.py": PY}) is moved


def test_open_findings_are_never_dismissed_as_repeats(make) -> None:
    # Both were open together and only one was dismissed: the other stays open.
    gone = make.prior_finding(
        id="f00000000000d", title=DISMISSED_TITLE, line=18, state="dismissed", evidence="x"
    )
    still_id = finding_id(PY, "        return prorate(days, amount, total_days)")
    still = make.prior_finding(id=still_id, title=REPEAT_TITLE, line=27)
    got = reconcile_priors(make.prior_state([gone, still]), [], make.head_text())
    assert [(r.id, r.action) for r in got] == [
        ("f00000000000d", "dismissed"),
        (still_id, "keep_open"),
    ]
    built = build(
        make,
        [Source(make.draft(line=27, title=REPEAT_TITLE, evidence="return prorate"))],
        priors=got,
        prior_state=make.prior_state([gone, still]),
    )
    assert built.repeats == [] and [f.id for f in built.findings] == [still_id]


def test_new_finding_repeating_a_dismissed_one_is_dropped(make) -> None:
    gone = make.prior_finding(
        id="f00000000000d", title=DISMISSED_TITLE, line=14, state="dismissed", evidence="nope"
    )
    state = make.prior_state([gone])
    priors = reconcile_priors(state, [], make.head_text())
    reworded = make.draft(title=REPEAT_TITLE)
    other = make.draft(line=18, evidence="if user.id != entry.owner_id:", title="Authz")
    built = build(make, [Source(reworded), Source(other)], priors=priors, prior_state=state)
    assert [f.title for f in built.findings] == ["Authz"]
    [(dropped, same)] = built.repeats
    assert dropped.title == REPEAT_TITLE and same.id == "f00000000000d"
    assert dropped.id not in built.reported_ids


def test_guard_added_above_verbatim_evidence_resolves_when_model_says_fixed(make) -> None:
    before = [
        "def record(self, nid, rater):",
        "    agg = self.note_agg.get(nid)",
        "    if agg is None:",
        '        agg = self.note_agg[nid] = {"raters": set()}',
        "    agg['raters'].add(rater)",
    ]
    after = [
        "def record(self, nid, rater):",
        "    agg = self.note_agg.get(nid)",
        "    if agg is None:",
        "        if len(self.note_agg) >= self.note_cap:",
        "            return",
        '        agg = self.note_agg[nid] = {"raters": set()}',
        "    agg['raters'].add(rater)",
    ]
    ev = '        agg = self.note_agg[nid] = {"raters": set()}'
    ctx_hash = context_fingerprint(before, 4, 4)
    prior = make.prior_finding(id="f9687597c518d", line=4, evidence=ev, context_hash=ctx_hash)
    state = make.prior_state([prior])
    status = [PriorStatus(id="f9687597c518d", status="fixed", reason="note_cap guard added")]

    resolved = reconcile_priors(state, status, lambda _p: after)
    assert [(r.id, r.action) for r in resolved] == [("f9687597c518d", "resolve")]

    still = reconcile_priors(state, [], lambda _p: after)
    assert [(r.id, r.action) for r in still] == [("f9687597c518d", "keep_open")]

    hallucinated = reconcile_priors(state, status, lambda _p: before)
    assert [(r.id, r.action) for r in hallucinated] == [("f9687597c518d", "keep_open")]


def test_legacy_prior_without_context_hash_resolves_with_nearby_incremental_hunk(make) -> None:
    lines = [f"line_{i} = {i}" for i in range(1, 60)]
    lines[19] = '    fd, ppath = tempfile.mkstemp(prefix="x_")'
    prior = make.prior_finding(
        id="f734c9465dcd5",
        line=20,
        evidence='fd, ppath = tempfile.mkstemp(prefix="x_")',
    )
    state = make.prior_state([prior])
    status = [PriorStatus(id="f734c9465dcd5", status="fixed", reason="wrapped in try/finally")]

    near = reconcile_priors(state, status, lambda _p: lines, incremental_hunks={PY: [(18, 25)]})
    assert [(r.id, r.action) for r in near] == [("f734c9465dcd5", "resolve")]

    far = reconcile_priors(state, status, lambda _p: lines, incremental_hunks={PY: [(50, 55)]})
    assert [(r.id, r.action) for r in far] == [("f734c9465dcd5", "keep_open")]


def test_carried_finding_reanchors_shifted_lines_and_renamed_path(make) -> None:
    lines = ["x = 0"] * 120 + ["    out = _augment(out, exp_vec)", "    return out"]
    prior = make.prior_finding(
        id="feb6363b90645",
        path="old/service.py",
        line=15,
        start_line=15,
        evidence="out = _augment(out, exp_vec)",
    )
    carried = carried_finding(
        prior,
        head_text=lambda p: lines if p == "new/service.py" else None,
        renamed_from={"old/service.py": "new/service.py"},
    )
    assert carried.path == "new/service.py"
    assert carried.line == 121
    assert carried.start_line == 121
