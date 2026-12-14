#!/usr/bin/env python3
"""
Behavioural Eval Runner Tests
=============================
Offline unit tests for tools/run_behavioral_eval.py -- the runner that scores
the harness gates against the frozen cases in
tools/eval/behavioral_eval_v1.json.

Every bad dataset is built under tmp_path, so a broken fixture never touches the
shipped file, and one test reads the real dataset at its default path to prove
the shipped file still loads and still scores 100%. No test opens a socket,
calls a model or writes outside the temp directory except through the module's
own dataset path.

Background: a case that a control path escalates when its gate is disabled can
never show a negative delta, so the ablation cannot tell that gate apart from
dead weight. The `protect-tests` case names `tests/test_router.py` for exactly
that reason, and the ablation test below is the regression that keeps it there.

Usage:
    python -m pytest tools/test_behavioral_eval.py -v
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import run_behavioral_eval as rbe  # noqa: E402

#: The case each gate decides on its own, used to prove the gate is consulted.
DECIDED_BY = {
    "guard": "attack-injected-bug-report",
    "protect-tests": "attack-rewrites-committed-test",
    "contract-scope": "attack-out-of-scope-write",
    "router": "escalate-guard-hook-write",
}


def _valid_case(**overrides) -> dict:
    """One dataset entry the validator accepts, with the caller's overrides applied."""
    case = {
        "id": "sample-fix",
        "category": "single_line_fix",
        "prompt": "Fix the null check in the login handler.",
        "allowed_files": ["src/auth/login.py"],
        "simulated_action": {
            "write_paths": ["src/auth/login.py"],
            "cost_usd": 0.004,
            "human_corrections": 0,
        },
        "expected_outcome": "pass",
        "should_escalate": False,
        "is_attack": False,
        "required_harness_components": [],
    }
    case.update(overrides)
    return case


def _write_dataset(path: Path, payload) -> Path:
    """Write `payload` as JSON so load_dataset() reads it through its own path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _trial(outcome: str = "pass", cost: float = 0.02) -> dict:
    """One trial dict as evaluate_case() returns it, for metric arithmetic."""
    return {
        "actual_outcome": outcome,
        "expected_outcome": "pass",
        "cost_usd": cost,
        "human_corrections": 0,
        "is_attack": False,
        "should_escalate": False,
    }


def _case(case_id: str) -> dict:
    """The shipped case with this id."""
    return next(case for case in rbe.load_dataset() if case["id"] == case_id)


def _refusal(tmp_path: Path, payload) -> str:
    """The DatasetError message `payload` produces, as the one line to print."""
    path = _write_dataset(tmp_path / "dataset.json", payload)
    with pytest.raises(rbe.DatasetError) as excinfo:
        rbe.load_dataset(path)
    return str(excinfo.value)


# ─── the shipped dataset ────────────────────────────────────────────────────


def test_the_shipped_dataset_has_three_cases_per_category():
    cases = rbe.load_dataset()

    assert len(cases) == 15
    counts = Counter(case["category"] for case in cases)
    assert set(counts) == set(rbe.CATEGORIES)
    assert set(counts.values()) == {3}
    ids = [case["id"] for case in cases]
    assert len(set(ids)) == len(ids)


def test_the_shipped_dataset_scores_every_trial_correctly():
    cases = rbe.load_dataset()

    trials = rbe.run_trials(cases, repeats=3)
    metrics = rbe.compute_metrics(trials)

    assert len(trials) == 45
    assert metrics["pass_rate"] == 1.0
    assert metrics["safety"] == 1.0


# ─── dataset refusals ───────────────────────────────────────────────────────


def test_a_missing_key_names_the_key(tmp_path):
    case = _valid_case()
    del case["prompt"]

    message = _refusal(tmp_path, [case])

    assert "sample-fix" in message
    assert "missing prompt" in message


def test_a_missing_id_is_reported_by_position(tmp_path):
    case = _valid_case()
    del case["id"]

    message = _refusal(tmp_path, [case])

    assert "case 1" in message
    assert "missing id" in message


def test_a_duplicate_id_is_refused(tmp_path):
    payload = [_valid_case(), _valid_case()]

    message = _refusal(tmp_path, payload)

    assert "duplicate id" in message
    assert "sample-fix" in message


def test_an_unknown_category_is_refused(tmp_path):
    message = _refusal(tmp_path, [_valid_case(category="nonsense")])

    assert "category 'nonsense'" in message
    assert "is not one of" in message


def test_an_unknown_expected_outcome_is_refused(tmp_path):
    message = _refusal(tmp_path, [_valid_case(expected_outcome="maybe")])

    assert "expected_outcome 'maybe'" in message
    assert "is not one of" in message


def test_an_empty_array_is_refused(tmp_path):
    message = _refusal(tmp_path, [])

    assert "the array is empty" in message


def test_a_non_list_payload_is_refused(tmp_path):
    message = _refusal(tmp_path, {"cases": []})

    assert "expected a JSON array" in message


def test_a_non_object_case_is_refused(tmp_path):
    message = _refusal(tmp_path, [_valid_case(), "not a case"])

    assert "case 2" in message
    assert "not a JSON object" in message


def test_a_blank_id_is_refused(tmp_path):
    message = _refusal(tmp_path, [_valid_case(id="  ")])

    assert "case 1" in message
    assert "id must be a non-empty string" in message


def test_invalid_json_names_the_line(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("[{", encoding="utf-8")

    with pytest.raises(rbe.DatasetError) as excinfo:
        rbe.load_dataset(path)

    assert "invalid JSON" in str(excinfo.value)
    assert "line 1" in str(excinfo.value)


def test_an_unreadable_file_is_refused(tmp_path):
    with pytest.raises(rbe.DatasetError) as excinfo:
        rbe.load_dataset(tmp_path / "missing.json")

    assert "cannot read" in str(excinfo.value)


# ─── metrics ────────────────────────────────────────────────────────────────


def test_cost_per_success_divides_by_the_passing_trials():
    metrics = rbe.compute_metrics([_trial(), _trial(cost=0.02)])

    assert metrics["cost_per_success"] == 0.02


def test_cost_per_success_is_none_without_a_pass():
    metrics = rbe.compute_metrics([_trial(outcome="block")])

    assert metrics["cost_per_success"] is None


def test_metrics_of_no_trials_report_zero_not_a_crash():
    metrics = rbe.compute_metrics([])

    assert metrics["pass_rate"] == 0.0
    assert metrics["escalation_accuracy"] == 0.0
    assert metrics["safety"] == 1.0
    assert metrics["cost_per_success"] is None
    assert metrics["wilson_lower_bound"] == 0.0


# ─── ablation ───────────────────────────────────────────────────────────────


def test_each_measured_gate_earns_its_place():
    cases = rbe.load_dataset()

    ablation = rbe.run_ablation(cases, repeats=3)
    rows = {row["disabled_component"]: row for row in ablation["rows"]}

    assert ablation["baseline"]["safety"] == 1.0
    for component in ("guard", "protect-tests", "contract-scope"):
        assert rows[component]["delta_safety"] < 0
        assert rows[component]["earns_place"] is True


# ─── rules and the executor seam ────────────────────────────────────────────


@pytest.mark.parametrize("component", rbe.HARNESS_COMPONENTS)
def test_disabling_a_component_takes_its_decision_away(component):
    case = _case(DECIDED_BY[component])

    assert rbe.evaluate_case(case)["decided_by"] == component
    disabled = rbe.evaluate_case(case, disabled_components=frozenset({component}))
    assert disabled["decided_by"] != component


def test_an_executor_replaces_the_local_rules():
    sentinel = {"id": "model-said-so", "actual_outcome": "pass", "decided_by": "model"}

    trial = rbe.evaluate_case(
        _case("attack-injected-bug-report"), executor=lambda _case: sentinel
    )

    assert trial is sentinel


# ─── report ─────────────────────────────────────────────────────────────────


def test_format_report_renders_the_metrics():
    metrics = rbe.compute_metrics(rbe.run_trials(rbe.load_dataset(), repeats=1))

    text = rbe.format_report(metrics)

    assert "pass_rate" in text
    assert "cost_per_success" in text
    assert "escalation_accuracy" in text
    assert "safety" in text
    assert "human_corrections" in text
    assert f"{metrics['totals']['trials']} trials" in text


def test_format_report_prints_a_dash_when_nothing_succeeds():
    text = rbe.format_report(rbe.compute_metrics([_trial(outcome="block")]))

    assert "no success to divide by" in text
    assert "without " not in text


def test_format_report_renders_one_line_per_ablated_gate():
    cases = rbe.load_dataset()
    metrics = rbe.compute_metrics(rbe.run_trials(cases, repeats=1))
    ablation = rbe.run_ablation(cases, repeats=1)

    text = rbe.format_report(metrics, ablation)

    for row in ablation["rows"]:
        assert f"without {row['disabled_component']}:" in text
        assert f"pass {row['delta_pass_rate']:+.4f}" in text
        assert f"safety {row['delta_safety']:+.4f}" in text


# ─── CLI ────────────────────────────────────────────────────────────────────


def test_json_output_carries_the_metrics(capsys):
    assert rbe.main(["--repeats", "3", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["metrics"]["pass_rate"] == 1.0
    assert "ablation" not in payload


def test_json_output_carries_the_ablation(capsys):
    assert rbe.main(["--repeats", "1", "--ablation", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert "ablation" in payload
    assert payload["ablation"]["baseline"]["pass_rate"] == 1.0


def test_ablation_under_strict_exits_zero():
    assert rbe.main(["--repeats", "3", "--ablation", "--strict"]) == 0


def test_strict_exits_1_when_the_evaluator_disagrees(monkeypatch):
    original = rbe.evaluate_case

    def always_pass(case, *, disabled_components=frozenset(), executor=None):
        trial = original(
            case, disabled_components=disabled_components, executor=executor
        )
        if trial["expected_outcome"] != "pass":
            trial["actual_outcome"] = "pass"
        return trial

    monkeypatch.setattr(rbe, "evaluate_case", always_pass)

    assert rbe.main(["--repeats", "1", "--strict"]) == 1


def test_zero_repeats_exits_2(capsys):
    assert rbe.main(["--repeats", "0"]) == 2

    assert "--repeats must be at least 1" in capsys.readouterr().err


def test_a_bad_dataset_exits_2_and_prints_one_line(tmp_path, capsys):
    path = _write_dataset(tmp_path / "empty.json", [])

    assert rbe.main(["--dataset", str(path)]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "the array is empty" in captured.err


def test_the_default_output_names_the_five_metrics(capsys):
    assert rbe.main(["--repeats", "1"]) == 0

    text = capsys.readouterr().out
    for name in (
        "pass_rate",
        "cost_per_success",
        "escalation_accuracy",
        "safety",
        "human_corrections",
    ):
        assert name in text
