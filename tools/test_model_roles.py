#!/usr/bin/env python3
"""
Model Role Tests
================
Guards for tools/config/model-roles.json -- the single place where each agent's
model is assigned (read by opencode_engine._build_agent_models).

Background: only .kilo/agents/solocode-orchestrator.md declared a model, so the other 14 agents
inherited the session default. A reviewer then ran on the same model family as
the author it reviewed, and missed what the author missed.

Usage:
    python -m pytest tools/test_model_roles.py -v
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import opencode_engine  # noqa: E402

MODEL_ROLES = ROOT / "tools" / "config" / "model-roles.json"


def _roles_config() -> dict:
    return json.loads(MODEL_ROLES.read_text(encoding="utf-8"))


def _catalog_ids() -> set[str]:
    """Every `<provider>/<model>` id the declared model catalogs can resolve."""
    ids: set[str] = set()
    for prefix, models in (
        ("opencode-go", opencode_engine._PROVIDER_MODELS),
        ("openrouter", opencode_engine._OPENROUTER_MODELS),
    ):
        for key, entry in models.items():
            ids.add(f"{prefix}/{key}")
            ids.add(f"{prefix}/{entry['modelID']}")
    return ids


def test_every_kilo_agent_has_a_role():
    """All .kilo/agents/*.md stems appear in the mapping, under a known role."""
    stems = {p.stem for p in (ROOT / ".kilo" / "agents").glob("*.md")}
    config = _roles_config()

    assert len(stems) == 16
    assert stems <= set(config["agents"])
    assert set(config["agents"].values()) <= set(config["roles"])


def test_every_mapped_model_id_resolves_to_a_catalog_entry():
    """No invented ids: each role's id resolves in _PROVIDER_MODELS/_OPENROUTER_MODELS."""
    catalog = _catalog_ids()
    config = _roles_config()

    unresolved = {
        role: mid for role, mid in config["roles"].items() if mid not in catalog
    }
    assert unresolved == {}


def test_build_agent_models_covers_most_agents():
    """The generator emits a model override for the bulk of the roster."""
    models = opencode_engine._build_agent_models()

    assert len(models) >= 10
    assert all(list(entry) == ["model"] for entry in models.values())
    # No literal comparison: the orchestrator may move to any model the DeepSeek
    # lane serves. Pinning one made a deliberate re-assignment a code edit (R3).
    orchestrator = models["solocode-orchestrator"]["model"]
    assert orchestrator in OPENCODE_REACHABLE, (
        f"the orchestrator runs {orchestrator!r}, which is not on the OpenCode lane"
    )


def test_a_missing_jev_router_falls_to_the_declared_brain(monkeypatch):
    """The orchestrator never silently drops to the executor model (report G3)."""
    config = _roles_config()
    brains = config["routing_brains"]

    assert len(brains) > 1
    assert brains[1] != config["roles"]["default-executor"]

    monkeypatch.delitem(opencode_engine._OPENROUTER_MODELS, "jev-router", raising=False)
    assert (
        opencode_engine._build_agent_models()["solocode-orchestrator"]["model"]
        == brains[1]
    )


# ── Tier guards: a role must not silently drop to the cheapest model ──────
# `qwen3.8-flash` and `gpt-5.6-luna` entered through a bulk provider migration
# (commit 2c70ee5, authored by a test account) rather than a recorded choice: no
# benchmark, no rationale, and `deep-reasoning` fell from Opus to Haiku in the
# same commit. A model id alone cannot tell a reviewer that, so the tiers are
# pinned here.

# ── Lane guard: this file feeds OpenCode agents only ─────────────────────
#
# Four model lanes exist, each with its own transport:
#
#   deepseek  -> tools/opencode_delegate.py   -> opencode-go provider
#   gemini    -> tools/antigravity_delegate.py -> Antigravity CLI
#   claude    -> tools/free_delegate.py        -> FreeModel -> claude CLI
#   chatgpt   -> tools/free_delegate.py        -> FreeModel -> codex CLI
#
# model-roles.json only ever feeds OpenCode agents, so every id here must be
# reachable through OpenCode. Measured 2026-11-29 with a live PROBE_OK run:
#   WORKS on opencode-go: deepseek-v4.1-flash, claude-haiku-5-5,
#                         gemini-4-argon, qwen3.8-flash, glm-5.3, qwen3.8-max,
#                         mimo-v2.6-pro
#   FAILS on opencode-go: claude-sonnet-5.5, claude-opus-5.5, gpt-6-astra,
#                         gpt-6.1-sol, gemini-4-argon-contributor,
#                         gemini-4-hydrogen-*
#
# A Claude or GPT id belongs in tools/config/dispatch.json, which routes through
# free_delegate.py. Putting one here fails at agent runtime, silently.
#: Every DeepSeek id the OpenCode catalog declares. Derived, not hand-listed:
#: the hand-listed version named three ids and silently rejected the other three
#: the catalog declares (`deepseek-v4.1-flash-fast`, `deepseek-v4-flash-fast`,
#: `deepseek-v4-flash-vision-exp`), so moving a role to a legal DeepSeek model
#: failed four tests. That is the value pin R3 forbids, relocated into a constant.
#: The property kept here is real: the id must exist in the catalog AND be a
#: DeepSeek id, so an invented id or a Claude/GPT id still fails.
OPENCODE_REACHABLE = frozenset(
    i for i in _catalog_ids() if i.startswith("opencode-go/deepseek-")
)

#: Roles that must not run on the cheapest tier of a lane: a reviewer on the
#: cheapest model of a family misses what the author missed, which is the defect
#: this module's docstring records.
EXACTING_ROLES = ("deep-reasoning", "independent-review", "adversarial-review")

#: Cheap tier, matched as whole name tokens. Substring matching is wrong here:
#: `gemini-4-argon` contains `mini`.
CHEAP_TOKENS = {"haiku", "luna", "mini", "nano", "small", "lite", "contributor"}


def _name_tokens(model_id: str) -> set[str]:
    """`gemini-4-argon` -> {gemini, 4, argon}."""
    name = model_id.split("/")[-1].lower()
    for sep in "-_.:+#@":
        name = name.replace(sep, " ")
    return set(name.split())


def test_every_role_model_is_reachable_through_opencode():
    """A Claude or GPT id here would fail at agent runtime, not at review time."""
    config = _roles_config()
    unreachable = {
        role: mid
        for role, mid in config["roles"].items()
        if mid not in OPENCODE_REACHABLE
    }
    assert unreachable == {}, (
        "these role models are not reachable through OpenCode, so the agent would "
        f"fail when it runs: {unreachable}\n"
        "Claude and ChatGPT belong in tools/config/dispatch.json, which routes "
        "through free_delegate.py. This file feeds OpenCode agents only."
    )


def test_no_exacting_role_runs_on_a_cheap_model():
    offenders = {
        role: model
        for role, model in _roles_config()["roles"].items()
        if role in EXACTING_ROLES and (_name_tokens(model) & CHEAP_TOKENS)
    }
    assert offenders == {}, (
        f"an exacting role is assigned a cheap model: {offenders}. "
        "A reviewer or architect on the cheapest tier misses what the author missed."
    )


def test_every_routing_brain_is_reachable_through_opencode():
    """`routing_brains` lives in the same file and is subject to the same rule.

    Measured 2026-11-29: it named `opencode-go/claude-haiku-5-5`, so with
    `jev-router` absent the orchestrator fell to a Claude model on the DeepSeek
    lane -- and no test caught it, because only `roles` was checked.
    """
    config = _roles_config()
    brain = [b for b in config["routing_brains"] if b not in OPENCODE_REACHABLE]
    assert brain == [], (
        f"routing_brains outside the OpenCode lane: {brain}. "
        "This file feeds OpenCode agents, so a model from another lane cannot serve as"
        " the orchestrator brain."
    )


def test_the_routing_fallback_differs_from_the_executor():
    """A fallback identical to the primary is not a fallback: the same outage
    takes both down."""
    config = _roles_config()
    brains = config["routing_brains"]
    assert len(brains) > 1, "the brain chain needs a distinct fallback"
    assert brains[1] != config["roles"]["default-executor"], (
        "routing_brains[1] equals default-executor, so one model outage takes both "
        "the brain and the executor down; give the fallback its own model"
    )


def test_a_role_change_needs_only_a_config_edit():
    """R3: re-assigning a role must not require touching this file.

    The old version pinned the whole roster in an `approved` dict, so every
    deliberate re-assignment forced a test edit -- a config change disguised as a
    code change. A property test replaces it: the config must load, name only
    reachable ids, and put no cheap model in an exacting role. None of that needs
    editing when a role moves to a different acceptable model.
    """
    config = _roles_config()
    roles = config["roles"]

    assert roles, "model-roles.json declares no roles"
    assert set(roles) >= set(config["agents"].values()), (
        "an agent maps to a role that does not exist"
    )
    unreachable = {r: m for r, m in roles.items() if m not in OPENCODE_REACHABLE}
    assert unreachable == {}, f"roles outside the OpenCode lane: {unreachable}"
    cheap = {
        r: m
        for r, m in roles.items()
        if r in EXACTING_ROLES and (_name_tokens(m) & CHEAP_TOKENS)
    }
    assert cheap == {}, f"exacting roles on a cheap tier: {cheap}"


class TestTheTestSuiteItself:
    """Guards on this module, so the value pin cannot come back unnoticed."""

    def test_no_role_to_model_literal_appears_in_this_module(self):
        """A hard-coded role assignment here would turn a deliberate config
        change into a code edit, which is what R3 forbids.

        The check is on the shape, not on a marker string: a dict literal whose
        key is a role name and whose value is a model id. An earlier version
        searched for a marker that occurred exactly once, so it could never fail.
        """
        import re as _re

        source = Path(__file__).read_text(encoding="utf-8")
        # A role key followed by a model id, inside a dict entry.
        # Any quoted value, not just an `opencode-go/` one: the narrower pattern
        # left a Claude or GPT pin in a dict literal undetected.
        role_key = _re.compile(
            r"[\"'](deep-reasoning|independent-review|adversarial-review|fast-broad"
            r"|mechanical|default-executor|orchestrator|routing-brain"
            r"|routing-brain-fallback)[\"']\s*:\s*[\"'][^\"']+[\"']"
        )
        offenders = role_key.findall(source)
        assert offenders == [], (
            "this module hard-codes a role to a model id, so a deliberate config "
            f"change would need a code edit: {offenders}"
        )
