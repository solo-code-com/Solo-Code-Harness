#!/usr/bin/env python3
"""
Dispatch plan - fallback tests
==============================
An arm can be unavailable for four different reasons: the name is unknown, the
project turned it off, its delegate file is missing, or its model failed the
probe. Each one must end in "no usable arm", never in a command for the arm that
was just rejected.

Usage:
    python -m pytest tools/test_dispatch_plan.py -v
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import dispatch  # noqa: E402


@pytest.fixture(scope="module")
def fleet() -> dict:
    return dispatch.load_json(dispatch.FLEET)


def test_an_unknown_arms_token_survives_parsing(fleet):
    """A typo must reach plan() as a name, or it cannot be reported at all."""
    assert dispatch.enabled_arms("typo", {}, {}, fleet) == ["typo"]


def test_unknown_arm_is_reported_not_raised(fleet):
    """--arms typo used to raise StopIteration out of plan()."""
    decision = dispatch.plan(
        "implement a retry", ["nosucharm"], fleet, {}, {}, "auto", None
    )
    assert decision["family"] is None
    assert "nosucharm:unknown" in decision["skipped"]
    assert decision["command"] is None


def test_off_arm_is_not_reselected(fleet):
    """The old fallback picked the first enabled arm even when it was marked off."""
    decision = dispatch.plan(
        "implement a retry", ["claude"], fleet, {"off": ["claude"]}, {}, "auto", None
    )
    assert decision["family"] is None
    assert "claude:off" in decision["skipped"]


def test_missing_tool_is_not_reselected(fleet, monkeypatch):
    monkeypatch.setitem(dispatch.TOOL_FOR, "deepseek", "tools/does_not_exist.py")
    decision = dispatch.plan(
        "implement a retry", ["deepseek"], fleet, {}, {}, "auto", None
    )
    assert decision["family"] is None
    assert "deepseek:tool-missing" in decision["skipped"]


def test_failed_probe_is_not_reselected(fleet):
    model = fleet["families"]["claude"]["models"]["code"]
    decision = dispatch.plan(
        "implement a retry", ["claude"], fleet, {}, {model: "overloaded"}, "auto", None
    )
    assert decision["family"] is None
    assert any(
        s.startswith("claude:") and "overloaded" in s for s in decision["skipped"]
    )


def test_disabled_arm_is_not_reselected(fleet):
    fleet = {
        **fleet,
        "families": {
            **fleet["families"],
            "claude": {**fleet["families"]["claude"], "enabled": False},
        },
    }
    decision = dispatch.plan(
        "implement a retry", ["claude"], fleet, {}, {}, "auto", None
    )
    assert decision["family"] is None
    assert "claude:off" in decision["skipped"]


def test_only_an_enabled_arm_is_a_candidate(fleet):
    """The enabled set is honoured: with only claude enabled, deepseek is not a fallback."""
    decision = dispatch.plan(
        "implement a retry", ["claude"], fleet, {}, {}, "auto", None
    )
    assert decision["family"] == "claude"


def test_a_family_missing_from_preference_is_still_a_candidate():
    """Preference orders the fleet; it does not define membership."""
    # A real family declares a model for the role; a family with none is a broken
    # config, which plan() now skips (see test_an_arm_with_no_model_is_skipped).
    fleet = {
        "preference": {"code": ["deepseek"]},
        "families": {
            "deepseek": {"command": "x"},
            "custom": {"command": "y", "models": {"code": "custom-model"}},
        },
    }
    decision = dispatch.plan(
        "implement a retry", ["custom"], fleet, {}, {}, "auto", None
    )
    assert decision["family"] == "custom"


def test_an_arm_with_no_model_is_skipped():
    """A family that resolves no model must not be planned with `--model None`.

    Measured 2026-11-29: an off-lane family default made `pick_model` return None,
    and `plan` still chose the arm, emitting
    `free_delegate.py ... --platform claude --model None`.
    """
    fleet = {
        "families": {
            "claude": {"command": "x", "models": {"review": "gpt-6.2-sol"}},
            "deepseek": {
                "command": "y",
                "models": {"review": "opencode-go/deepseek-v4.1-flash"},
            },
        }
    }
    decision = dispatch.plan(
        "review the auth change", ["claude", "deepseek"], fleet, {}, {}, "auto", None
    )
    assert decision["family"] == "deepseek"
    assert "None" not in (decision["command"] or "")
    assert "claude:no-model-for-review" in decision["skipped"]


def test_an_invented_model_on_the_right_lane_is_skipped(capsys):
    """A lane prefix is not an existence proof.

    Measured 2026-11-30: `claude-opus-5-unknown` starts with `claude-`, so the
    lane check passed and the plan emitted `--model claude-opus-5-unknown`.
    """
    fleet = {
        "families": {
            "claude": {
                "command": "x",
                "models": {"review": "claude-opus-5-unknown"},
            }
        }
    }
    decision = dispatch.plan(
        "review the auth change", ["claude"], fleet, {}, {}, "auto", None
    )
    assert decision["family"] is None
    assert decision["command"] is None
    assert "claude:no-model-for-review" in decision["skipped"]
    assert "is not a known model" in capsys.readouterr().err


def test_an_empty_family_default_is_not_planned():
    """`--model ` with nothing after it is not a working command.

    `plan` skips an arm only when the model is None, so an empty string reached the
    wrapper as an empty argument.
    """
    fleet = {
        "families": {
            "claude": {"command": "x --model {model}", "models": {"review": ""}}
        }
    }
    decision = dispatch.plan(
        "review the auth change", ["claude"], fleet, {}, {}, "auto", None
    )
    assert decision["family"] is None
    assert decision["command"] is None
    assert "claude:no-model-for-review" in decision["skipped"]


def test_an_invented_model_in_a_project_override_is_refused(capsys):
    """The override path needs the catalogue check too, not only the lane check.

    A lane prefix passes `claude-opus-5-unknown`, so without the membership
    check the override would be honoured and the wrapper would receive a model
    that does not exist.
    """
    fleet = json.loads(FLEET.read_text(encoding="utf-8"))
    project = {"models": {"claude": {"review": "claude-opus-5-unknown"}}}
    decision = dispatch.plan(
        "review the auth change", ["claude"], fleet, project, {}, "auto", None
    )
    assert decision["model"] == fleet["families"]["claude"]["models"]["review"]
    assert "ignored models.claude.review='claude-opus-5-unknown'" in (
        capsys.readouterr().err
    )


def test_an_off_lane_cost_tier_warns_instead_of_being_ignored(capsys):
    """`--cost cheap` must say when it could not be honoured.

    Measured 2026-11-30: a `claude` family with `cost.cheap = gpt-6-luna` planned
    `claude-opus-5-5` and printed nothing, so the caller believed the cost was cut.
    """
    fleet = {
        "families": {
            "claude": {
                "command": "x",
                "cost": {"cheap": "gpt-6-luna"},
                "models": {"review": "claude-opus-5-5"},
            }
        }
    }
    decision = dispatch.plan(
        "review the auth change", ["claude"], fleet, {}, {}, "cheap", None
    )
    assert decision["model"] == "claude-opus-5-5"
    assert "ignored cost.cheap='gpt-6-luna'" in capsys.readouterr().err


def test_a_skip_reason_is_reported_once():
    decision = dispatch.plan(
        "implement a retry", ["typo"], {"families": {}}, {}, {}, "auto", None
    )
    assert decision["skipped"] == ["typo:unknown"]


def test_main_exits_2_when_no_arm_is_usable(monkeypatch, capsys):
    monkeypatch.setattr(dispatch, "enabled_arms", lambda *a, **k: ["nosucharm"])
    rc = dispatch.main(["implement a retry"])
    assert rc == 2
    assert "no usable arm" in capsys.readouterr().err


def test_record_does_not_write_a_family_when_the_plan_failed(monkeypatch, tmp_path):
    target = tmp_path / "last-write.json"
    monkeypatch.setattr(dispatch, "LAST_WRITE", target)
    monkeypatch.setattr(dispatch, "enabled_arms", lambda *a, **k: ["nosucharm"])
    rc = dispatch.main(["implement a retry", "--record"])
    assert rc == 2
    assert not target.exists()


def test_record_writes_the_chosen_family(monkeypatch, tmp_path):
    target = tmp_path / "last-write.json"
    monkeypatch.setattr(dispatch, "LAST_WRITE", target)
    monkeypatch.setattr(dispatch, "enabled_arms", lambda *a, **k: ["deepseek"])
    assert dispatch.main(["implement a retry", "--record"]) == 0
    assert target.read_text(encoding="utf-8").find("deepseek") != -1


# ── Every dispatch id must exist for the CLI it is handed to ──────────────
# `GET https://api.freemodel.dev/v1/models` returns five gpt ids and omits
# several that still answer, so `.solocode/free_arm/models.json` (a probe cache)
# cannot validate this file. The static catalogue in
# tools/config/model-pricing.json is the source of truth instead -- and it also
# records whether the gateway serves an id as itself. Measured 2026-11-30,
# `gpt-6.2-sol` and `gpt-6.2-astra` answer as `gpt-6-sol`, so an id that answers
# is not necessarily the model that ran.

PRICING = Path(__file__).resolve().parent / "config" / "model-pricing.json"
FLEET = Path(__file__).resolve().parent / "config" / "dispatch.json"


def _pricing_models() -> set[str]:
    return set(json.loads(PRICING.read_text(encoding="utf-8"))["models"])


def _opencode_catalog() -> set[str]:
    from tools import opencode_engine

    out: set[str] = set()
    for key, entry in opencode_engine._PROVIDER_MODELS.items():
        out.add(f"opencode-go/{key}")
        out.add(f"opencode-go/{entry['modelID']}")
    return out


def _fleet_entries(fleet: dict):
    """Yield (label, family, model) for every id a family config declares."""
    for family, spec in fleet.items():
        for role, model in spec.get("models", {}).items():
            yield f"{family}.{role}", family, model
        for tier, model in (spec.get("cost") or {}).items():
            yield f"{family}.cost.{tier}", family, model


def _catalogue_for(family: str) -> set[str]:
    """The catalogue that decides whether an id resolves for this family."""
    return _opencode_catalog() if family == "deepseek" else _pricing_models()


def test_every_fleet_model_id_exists_for_its_cli():
    """An id that resolves nowhere is a plan the wrapper cannot run.

    Covers `models` and `cost`: measured 2026-11-29, a `cost` entry of
    `claude-opus-5-unknown` passed every test because the cost map was only
    lane-checked, never compared with a catalogue.
    """
    fleet = json.loads(FLEET.read_text(encoding="utf-8"))["families"]
    broken = [
        f"{label}={model} (absent from its catalogue)"
        for label, family, model in _fleet_entries(fleet)
        if model not in _catalogue_for(family)
    ]
    assert broken == [], "unresolvable dispatch ids: " + "; ".join(broken)


def test_every_fleet_model_id_is_on_its_own_lane():
    """Membership is not enough: an id on another vendor's lane fails at runtime.

    Measured 2026-11-29, both passed the membership test and planned a command
    that cannot run: `claude.models.code = gpt-6.2-sol` (in the pricing
    catalogue) and `deepseek.models.code = opencode-go/claude-haiku-5-5` (in the
    opencode catalogue).
    """
    fleet = json.loads(FLEET.read_text(encoding="utf-8"))["families"]
    broken = [
        f"{label}={model}"
        for label, family, model in _fleet_entries(fleet)
        if not dispatch.model_matches_lane(family, model)
    ]
    assert broken == [], "fleet ids off their own lane: " + "; ".join(broken)


def test_the_pricing_file_covers_every_freemodel_id_the_fleet_uses():
    """The 8-model picker list must be complete, or a new pick silently 404s."""
    fleet = json.loads(FLEET.read_text(encoding="utf-8"))["families"]
    pricing = json.loads(PRICING.read_text(encoding="utf-8"))
    used = {
        model
        for family in ("chatgpt", "claude")
        for model in fleet[family]["models"].values()
    }
    missing = used - set(pricing["models"])
    assert missing == set(), f"fleet uses ids the catalogue does not declare: {missing}"


def test_every_catalogued_model_declares_a_tier_and_a_price():
    """A tier is what lets a cheap model be rejected for an exacting role."""
    pricing = json.loads(PRICING.read_text(encoding="utf-8"))
    known_tiers = set(pricing["tiers"])
    problems = []
    for name, entry in pricing["models"].items():
        if entry.get("tier") not in known_tiers:
            problems.append(f"{name}: tier={entry.get('tier')!r}")
        if "promo" not in entry and "input" not in entry:
            problems.append(f"{name}: no price")
    assert problems == [], "catalogue entries incomplete: " + "; ".join(problems)


# ── A plan must not ask one CLI to run another lane's model ───────────────
# Measured 2026-11-29 before the fix: a project override set
# models.claude.review to a DeepSeek id, and plan() printed
# `free_delegate.py --platform claude ... --model opencode-go/deepseek-v4.1-flash`.
# FreeModel's claude platform serves Claude ids only, so that command cannot work.


def test_a_cross_lane_override_is_refused_and_the_default_is_used(capsys):
    fleet = json.loads(FLEET.read_text(encoding="utf-8"))
    project = {"models": {"claude": {"review": "opencode-go/deepseek-v4.1-flash"}}}
    decision = dispatch.plan(
        "review the auth change", ["claude"], fleet, project, {}, "auto", None, "tools"
    )
    assert decision["model"] == fleet["families"]["claude"]["models"]["review"]
    assert "not a known model on the claude lane" in capsys.readouterr().err


def test_a_same_lane_override_is_honoured():
    fleet = json.loads(FLEET.read_text(encoding="utf-8"))
    project = {"models": {"claude": {"review": "claude-sonnet-5-5"}}}
    decision = dispatch.plan(
        "review the auth change", ["claude"], fleet, project, {}, "auto", None, "tools"
    )
    assert decision["model"] == "claude-sonnet-5-5"


def test_model_matches_lane_accepts_every_family_namespace():
    """`gpt-6-astra` stands in for the 6.2 ids, which the gateway answers as gpt-6-sol."""
    assert dispatch.model_matches_lane("deepseek", "opencode-go/deepseek-v4.1-flash")
    assert dispatch.model_matches_lane("claude", "claude-opus-5-5")
    assert dispatch.model_matches_lane("chatgpt", "gpt-6-astra")
    assert not dispatch.model_matches_lane("claude", "opencode-go/deepseek-v4.1-flash")
    assert not dispatch.model_matches_lane("claude", "gpt-6-astra")
    assert not dispatch.model_matches_lane("chatgpt", "claude-opus-5-5")


# ── A family catalogue must not leak another family's ids ─────────────────
# Measured 2026-11-30: known_model_ids("chatgpt") and known_model_ids("claude")
# both returned all 14 pricing ids, because the set was never filtered by each
# entry's own "family" field. Only the lane prefix check held the boundary.


def test_known_model_ids_are_filtered_by_family():
    """The real pricing file must partition cleanly by its family field."""
    chatgpt = dispatch.known_model_ids("chatgpt")
    claude = dispatch.known_model_ids("claude")
    assert "gpt-6-astra" in chatgpt
    assert "gpt-6-astra" not in claude
    assert "claude-opus-5-5" in claude
    assert "claude-opus-5-5" not in chatgpt


def test_known_model_ids_excludes_an_entry_without_a_family(tmp_path, monkeypatch):
    """An entry with no family key belongs to no family, not every family."""
    pricing = tmp_path / "model-pricing.json"
    pricing.write_text(
        json.dumps(
            {"models": {"gpt-6-astra": {"family": "chatgpt"}, "mystery-model": {}}}
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(dispatch, "PRICING", pricing)
    assert "mystery-model" not in dispatch.known_model_ids("chatgpt")
    assert "mystery-model" not in dispatch.known_model_ids("claude")
    assert dispatch.known_model_ids("chatgpt") == {"gpt-6-astra"}


def test_known_model_ids_deepseek_lane_is_unchanged():
    """The DeepSeek catalogue is the OpenCode catalog, not the pricing file."""
    assert dispatch.known_model_ids("deepseek") == dispatch._deepseek_ids()


def test_plan_demotes_unhealthy_arm_and_records_health_warning(monkeypatch):
    fleet = {
        "families": {
            "opencode": {
                "enabled": True,
                "kind": "cli",
                "command": "opencode {model} {task}",
                "models": {"code": "opencode-go/deepseek-v4.1-flash"},
            },
            "kilo": {
                "enabled": True,
                "kind": "cli",
                "command": "kilo {model} {task}",
                "models": {"code": "opencode-go/deepseek-v4.1-flash"},
            },
        },
        "preference": {"code": ["opencode", "kilo"]},
    }
    monkeypatch.setattr(
        dispatch,
        "_read_worker_health",
        lambda: {
            "cli:opencode": {
                "runs": 4,
                "errors": 3,
                "error_rate": 0.75,
                "tripped": False,
            },
            "cli:kilo": {"runs": 4, "errors": 0, "error_rate": 0.0, "tripped": False},
        },
    )
    monkeypatch.setattr(dispatch, "ROOT", Path(__file__).resolve().parent.parent)
    result = dispatch.plan(
        "implement feature x",
        ["opencode", "kilo"],
        fleet,
        {"off": []},
        {},
        "low",
        None,
    )
    assert result["family"] == "kilo"
    assert len(result["health_warnings"]) == 1
    assert "opencode:unhealthy" in result["health_warnings"][0]
