"""Model table, presets, model/effort validation and cost estimation."""

from __future__ import annotations

import pytest

from morning_star_review.core import models as m
from morning_star_review.core.contract import (
    DEFAULT_ALLOWED_MODELS,
    OperatorPolicy,
    PresetName,
    Usage,
)

ALL_EFFORTS = ["default", "low", "medium", "high", "max"]

EXPECTED_EFFORTS = {
    "zai-glm-5-4": {"low", "high", "max"},
    "zai-glm-5-3": {"low", "high", "max"},
    "mistral-large-4": {"low", "medium", "high"},
    "zai-glm-5-3-flash": {"low", "high", "max"},
    "deepseek-v4-1-flash-1017": {"low", "high", "max"},
}

EXPECTED_PRESETS = {
    "best": (
        [
            ("zai-glm-5-4", "high"),
            ("mistral-large-4", "high"),
            ("deepseek-v4-1-flash-1017", "high"),
        ],
        ("zai-glm-5-4", "high"),
        ("mistral-large-4", "low"),
    ),
    "balanced": (
        [("zai-glm-5-4", "high")],
        ("mistral-large-4", "high"),
        ("mistral-large-4", "low"),
    ),
    "single": ([("zai-glm-5-4", "high")], None, ("mistral-large-4", "low")),
    "fast": ([("zai-glm-5-3-flash", "high")], None, ("zai-glm-5-3-flash", "low")),
    "mistral": (
        [("mistral-large-4", "high")],
        ("mistral-large-4", "high"),
        ("mistral-large-4", "low"),
    ),
}


def policy(**kw: object) -> OperatorPolicy:
    return OperatorPolicy(trust_repo_config_models=True, **kw)  # type: ignore[arg-type]


def test_model_table_matches_design() -> None:
    assert set(m.MODEL_TABLE) == set(EXPECTED_EFFORTS) == set(DEFAULT_ALLOWED_MODELS)
    for model, efforts in EXPECTED_EFFORTS.items():
        assert m.MODEL_TABLE[model].efforts == frozenset(efforts)
    assert m.price("zai-glm-5-4") == (1.40, 4.40)
    assert m.cached_price("zai-glm-5-4") == 0.14
    assert m.price("zai-glm-5-3") == (1.40, 4.40)
    assert m.cached_price("zai-glm-5-3") == 0.14
    assert m.price("mistral-large-4") == (0.70, 2.10)
    assert m.cached_price("mistral-large-4") == 0.07
    assert m.price("zai-glm-5-3-flash") == (0.15, 0.50)
    assert m.cached_price("zai-glm-5-3-flash") == 0.03
    assert m.price("deepseek-v4-1-flash-1017") == (0.30, 1.20)
    assert m.cached_price("deepseek-v4-1-flash-1017") == 0.006
    assert m.price("something-else") == m.UNKNOWN_MODEL_PRICE == (2.00, 6.00)
    assert m.cached_price("something-else") == m.UNKNOWN_MODEL_PRICE[0] == 2.00
    assert all(info.lifecycle for info in m.MODEL_TABLE.values())


@pytest.mark.parametrize("name", list(EXPECTED_PRESETS))
def test_presets_match_addendum(name: str) -> None:
    explorers, verifier, formatter = EXPECTED_PRESETS[name]
    preset = m.PRESETS[name]  # type: ignore[index]
    assert preset.name == name
    assert [(r.model, r.effort) for r in preset.explorers] == explorers
    if verifier is None:
        assert preset.verifier is None
    else:
        assert preset.verifier is not None
        assert (preset.verifier.model, preset.verifier.effort) == verifier
    assert (preset.formatter.model, preset.formatter.effort) == formatter
    assert preset.description


def test_preset_set_and_default() -> None:
    assert set(m.PRESETS) == set(EXPECTED_PRESETS)
    assert m.DEFAULT_PRESET in m.PRESETS
    assert m.DEFAULT_PRESET == "best"  # quality first until the eval says otherwise


@pytest.mark.parametrize("name", list(EXPECTED_PRESETS))
def test_preset_roles_are_valid(name: str) -> None:
    preset = m.PRESETS[name]  # type: ignore[index]
    roles = [*preset.explorers, preset.formatter]
    if preset.verifier is not None:
        roles.append(preset.verifier)
    for role in roles:
        assert m.validate_model(role.model, policy()) == role.model
        assert m.validate_effort(role.model, role.effort) == role.effort
    models = [r.model for r in preset.explorers]
    assert len(models) == len(set(models))


@pytest.mark.parametrize("model", list(EXPECTED_EFFORTS))
@pytest.mark.parametrize("effort", ALL_EFFORTS)
def test_effort_table(model: str, effort: str) -> None:
    if effort == "default" or effort in EXPECTED_EFFORTS[model]:
        assert m.validate_effort(model, effort) == effort
    else:
        with pytest.raises(m.ModelError, match="does not accept"):
            m.validate_effort(model, effort)


def test_effort_for_unknown_model_is_forced_to_default() -> None:
    for effort in ALL_EFFORTS:
        assert m.validate_effort("my-own-model", effort) == "default"


@pytest.mark.parametrize("bad", ["none", "xhigh", "HIGH", "", "off"])
def test_unknown_effort_values_rejected(bad: str) -> None:
    with pytest.raises(m.ModelError, match="unknown reasoning effort"):
        m.validate_effort("zai-glm-5-3", bad)


def test_validate_model_accepts_known_ids() -> None:
    for model in m.MODEL_TABLE:
        assert m.validate_model(model, policy()) == model
    assert m.validate_model("  mistral-large-4 \n", policy()) == "mistral-large-4"


def test_mistral_large_latest_is_refused_with_reason() -> None:
    permissive = policy(
        allow_unknown_models=True, allowed_models=["mistral-large-latest", "mistral-large-4"]
    )
    for pol in (policy(), permissive):
        with pytest.raises(m.ModelError) as info:
            m.validate_model("mistral-large-latest", pol)
        message = str(info.value)
        assert "Mistral Large 3" in message
        assert "use mistral-large-4" in message


def test_unknown_model_needs_opt_in_and_allow_list() -> None:
    with pytest.raises(m.ModelError, match="not a known model"):
        m.validate_model("acme-7b", policy())
    with pytest.raises(m.ModelError, match="allowed models"):
        m.validate_model("acme-7b", policy(allow_unknown_models=True))
    pol = policy(allow_unknown_models=True, allowed_models=["acme-7b"])
    assert m.validate_model("acme-7b", pol) == "acme-7b"
    assert not m.is_known("acme-7b")


def test_known_model_outside_allow_list_is_refused() -> None:
    with pytest.raises(m.ModelError, match="allowed models"):
        m.validate_model("zai-glm-5-3", policy(allowed_models=["mistral-large-4"]))


@pytest.mark.parametrize("bad", ["", "   "])
def test_empty_model_id_refused(bad: str) -> None:
    with pytest.raises(m.ModelError, match="empty"):
        m.validate_model(bad, policy())


def test_model_error_is_a_value_error() -> None:
    assert issubclass(m.ModelError, ValueError)


def test_estimate_cost_at_list_price() -> None:
    u = Usage(model="zai-glm-5-4", input_tokens=1_000_000, output_tokens=500_000)
    assert m.estimate_cost("zai-glm-5-4", u) == pytest.approx(1.40 + 2.20)
    cached = Usage(model="x", input_tokens=1_000_000, cached_input_tokens=900_000)
    assert m.estimate_cost("mistral-large-4", cached) == pytest.approx(0.07 + 0.063)
    glm_cached = Usage(model="zai-glm-5-4", input_tokens=1_000_000, cached_input_tokens=900_000)
    assert m.estimate_cost("zai-glm-5-4", glm_cached) == pytest.approx(0.14 + 0.126)
    assert m.estimate_cost("unknown", Usage(model="u", output_tokens=1_000_000)) == pytest.approx(
        6.0
    )
    assert m.estimate_cost("mistral-large-4", Usage(model="z")) == 0.0


def test_estimate_cost_never_undercounts_separately_reported_tokens() -> None:
    odd = Usage(
        model="m", input_tokens=10, cached_input_tokens=1_000_000, reasoning_tokens=1_000_000
    )
    assert m.estimate_cost("mistral-large-4", odd) == pytest.approx(0.07 + 2.10)


def test_tool_call_limit_defaults_fast_models_lower() -> None:
    assert m.tool_call_limit("zai-glm-5-3", 60) == 60
    assert m.tool_call_limit("mistral-large-4", 60) == 60
    assert m.tool_call_limit("zai-glm-5-3-flash", 60) == 25
    assert m.tool_call_limit("deepseek-v4-1-flash-1017", 60) == 25
    assert m.tool_call_limit("zai-glm-5-3-flash", 10) == 10
    assert m.tool_call_limit("unknown", 60) == 60


def test_fast_models_have_a_default_not_a_ceiling() -> None:
    assert m.MODEL_TABLE["zai-glm-5-3-flash"].default_tool_calls == 25
    assert m.MODEL_TABLE["deepseek-v4-1-flash-1017"].default_tool_calls == 25
    # An explicit budget (config, CLI flag, Action input) may raise the per-model default.
    assert m.tool_call_limit("zai-glm-5-3-flash", 60, explicit=True) == 60
    assert m.tool_call_limit("deepseek-v4-1-flash-1017", 40, explicit=True) == 40
    assert m.tool_call_limit("deepseek-v4-1-flash-1017", 120, explicit=True) == 120
    # ...and lower it.
    assert m.tool_call_limit("zai-glm-5-3", 12, explicit=True) == 12
    assert m.tool_call_limit("zai-glm-5-3-flash", 10, explicit=True) == 10


@pytest.mark.parametrize("model", ["zai-glm-5-4", "mistral-large-4", "deepseek-v4-1-flash-1017"])
def test_best_preset_gives_every_explorer_60_tool_calls(model: str) -> None:
    assert m.PRESETS["best"].explorer_tool_calls == 60
    assert m.tool_call_limit(model, 60, preset="best") == 60
    # Never above the run budget (already clipped to the operator cap)...
    assert m.tool_call_limit(model, 40, preset="best") == 40
    # ...and an explicit budget still wins.
    assert m.tool_call_limit(model, 100, explicit=True, preset="best") == 100
    assert model in {r.model for r in m.PRESETS["best"].explorers}


@pytest.mark.parametrize("name", ["balanced", "single", "fast", "mistral"])
def test_other_presets_keep_the_per_model_defaults(name: PresetName) -> None:
    assert m.PRESETS[name].explorer_tool_calls is None
    assert m.tool_call_limit("zai-glm-5-3-flash", 60, preset=name) == 25
    assert m.tool_call_limit("zai-glm-5-3", 60, preset=name) == 60


def test_fast_preset_explorer_defaults_to_25_but_can_be_raised() -> None:
    (explorer,) = m.PRESETS["fast"].explorers
    assert m.tool_call_limit(explorer.model, 60, preset="fast") == 25
    assert m.tool_call_limit(explorer.model, 50, explicit=True, preset="fast") == 50


def test_verifier_limit_uses_the_model_default_only() -> None:
    # The verifier is called without a preset: the explorer budget of `best` does not apply.
    assert m.tool_call_limit("zai-glm-5-3", 30) == 30
    assert m.tool_call_limit("deepseek-v4-1-flash-1017", 30) == 25
    assert m.tool_call_limit("deepseek-v4-1-flash-1017", 30, explicit=True) == 30
