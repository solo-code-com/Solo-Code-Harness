#!/usr/bin/env python3
"""
Skill Router Tests
==================
Offline unit tests for tools/skill_index.py -- the keyword index that
tools/skill_router.py scores a prompt against.

Background: the index counted every token in a skill's description and its
"When to Use" section equally and kept the twelve most frequent, so a bullet
repeating "behavior and bug" outranked the word in the skill's own name:
`testing-patterns` never indexed `test`, and the router never offered it for a
prompt about tests. These tests pin the weighted index, plus the contract the
router relies on: a block-scalar description read whole, a deterministic build,
byte-stable output, and a `read()` that reports an unusable file as None instead
of raising.

Usage:
    python -m pytest tools/test_skill_router.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import pytest  # noqa: E402
import skill_index  # noqa: E402
import skill_router  # noqa: E402


def test_the_index_carries_the_word_from_the_skill_id(tmp_path):
    """A skill's own name must survive the keyword cap; measured failure: testing-patterns."""
    tree = tmp_path / ".kilo" / "skill" / "testing-patterns"
    tree.mkdir(parents=True)
    (tree / "SKILL.md").write_text(
        "---\nname: testing-patterns\n"
        "description: Drives development with tests. Use when implementing any logic.\n"
        "---\n\n## When to Use\n\n"
        + "".join(f"- behavior and bug and change case {i}\n" for i in range(10)),
        encoding="utf-8",
    )

    skill = skill_index.build(tmp_path)["skills"][0]

    assert (
        "test" in skill["keywords"]
        or "tests" in skill["keywords"]
        or "testing" in skill["keywords"]
    )


def test_generic_prose_does_not_crowd_out_the_id(tmp_path):
    tree = tmp_path / ".kilo" / "skill" / "api-patterns"
    tree.mkdir(parents=True)
    (tree / "SKILL.md").write_text(
        "---\nname: api-patterns\n"
        "description: Guides stable API design.\n"
        "---\n\n## When to Use\n\n"
        + "".join(f"- use this when the thing changes {i}\n" for i in range(20)),
        encoding="utf-8",
    )

    skill = skill_index.build(tmp_path)["skills"][0]

    assert "api" in skill["keywords"]
    assert "patterns" in skill["keywords"]


def test_a_block_scalar_description_is_read_whole(tmp_path):
    tree = tmp_path / ".kilo" / "skill" / "block-scalar"
    tree.mkdir(parents=True)
    (tree / "SKILL.md").write_text(
        "---\nname: block-scalar\n"
        "description: |-\n"
        "  First line of the claim.\n"
        "  Second line names pyproject and pytest.\n"
        "---\n\n## When to Use\n\n- when a block scalar is read\n",
        encoding="utf-8",
    )

    skill = skill_index.build(tmp_path)["skills"][0]

    assert "Second line" in skill["description"]
    assert "pyproject" in skill["keywords"]


def test_build_is_repeatable_and_write_is_byte_stable(tmp_path):
    for skill_id, description in (
        ("alpha-skill", "Guides alpha work."),
        ("beta-skill", "Handles beta cases."),
    ):
        tree = tmp_path / ".kilo" / "skill" / skill_id
        tree.mkdir(parents=True)
        (tree / "SKILL.md").write_text(
            f"---\nname: {skill_id}\ndescription: {description}\n---\n\n"
            "## When to Use\n\n- when a case appears\n",
            encoding="utf-8",
        )

    assert skill_index.build(tmp_path) == skill_index.build(tmp_path)

    index_path = tmp_path / ".kilo" / "skill-index.json"
    skill_index.write(tmp_path)
    first = index_path.read_bytes()
    skill_index.write(tmp_path)

    assert index_path.read_bytes() == first


def test_read_returns_none_for_a_missing_or_corrupt_index(tmp_path):
    assert skill_index.read(tmp_path) is None

    index_path = tmp_path / ".kilo" / "skill-index.json"
    index_path.parent.mkdir(parents=True)
    index_path.write_text("{ not json", encoding="utf-8")

    assert skill_index.read(tmp_path) is None


def test_variants_derives_the_regular_ing_stem():
    """`testing` must reach `test`: measured, the skill that owns tests did not match."""
    assert "test" in skill_index._variants("testing")
    assert "log" in skill_index._variants("logging")
    assert "review" in skill_index._variants("reviewing")


def test_variants_stays_conservative():
    """The rules this must NOT break, all of them named in the docstring."""
    assert skill_index._variants("being") == ["being"]  # stem too short
    assert skill_index._variants("thing") == ["thing"]  # stem too short
    assert skill_index._variants("automated") == ["automated"]
    assert skill_index._variants("queries") == ["queries"]


def test_the_real_index_routes_a_test_prompt_to_testing_patterns():
    """The regression this rule exists for, checked against .kilo/, not a fixture."""
    index = skill_index.read()
    if index is None:
        pytest.skip(
            "index not built; run python tools/generate_harness.py --harness all"
        )

    result = skill_router.route("write a test for the login validator", index)
    ranked = [entry["id"] for entry in result["skills"]]

    assert "testing-patterns" in ranked


def test_the_none_hint_does_not_dump_the_roster():
    """Measured before this fix: 298.3 tokens, identical for every unmatched prompt."""
    index = skill_index.read()
    if index is None:
        pytest.skip("index not built")

    result = skill_router.route("train", index)

    assert result["mode"] == "none"
    assert len(result["hint"]) / 3.6 < 120
    assert result["hint"].count(",") < 20  # a roster dump has 50+


def test_the_none_hint_names_only_close_matches():
    index = skill_index.read()
    if index is None:
        pytest.skip("index not built")

    hint = skill_router.route("zzz qqq nonsense", index)["hint"]

    assert "Closest:" not in hint  # nothing scored above zero
    assert "Skill hint:" in hint


def test_mixed_case_skill_id_matches_case_insensitively():
    index = {"skills": [{"id": "My-Skill", "description": "desc", "keywords": []}]}
    result = skill_router.route("use My-Skill", index)
    assert result["mode"] == "top1"
    assert result["skills"][0]["id"] == "My-Skill"


def test_top3_reason_does_not_claim_false_margin_below_top1_score():
    # Single skill with 1.0 <= s1 < 2.0 and margin == 1.00 (no runner-up)
    index = {
        "skills": [
            {
                "id": "alpha",
                "description": "alpha beta gamma delta",
                "keywords": ["alpha", "beta"],
            },
            {
                "id": "unrelated1",
                "description": "zzz yyy xxx",
                "keywords": ["zzz"],
            },
            {
                "id": "unrelated2",
                "description": "www vvv uuu",
                "keywords": ["www"],
            },
            {
                "id": "unrelated3",
                "description": "ttt sss rrr",
                "keywords": ["ttt"],
            },
            {
                "id": "unrelated4",
                "description": "qqq ppp ooo",
                "keywords": ["qqq"],
            },
        ]
    }
    result = skill_router.route("beta", index)
    assert result["mode"] == "top3"
    assert 1.0 <= result["skills"][0]["score"] < 2.0
    assert "< 0.25" not in result["reason"]
    assert str(skill_router.TOP1_MIN_SCORE) in result["reason"]


@pytest.mark.parametrize(
    ("prompt", "expected_top1", "not_top1"),
    [
        (
            "establish design principles for architecture tradeoffs",
            "design-principles",
            "project-goals",
        ),
        (
            "define project goals with baseline metric and guardrail",
            "project-goals",
            "design-principles",
        ),
        (
            "evaluate whether we should adopt or reject building feature X with empirical research",
            "empirical-research",
            "research",
        ),
        (
            "investigate official docs and library API specs from primary sources",
            "research",
            "empirical-research",
        ),
    ],
)
def test_real_index_routes_elemental_skills_without_confusion(
    prompt: str, expected_top1: str, not_top1: str
) -> None:
    """Elemental skills route to their intended skill and don't confuse research vs empirical-research."""
    index = skill_index.read()
    if index is None:
        pytest.skip("index not built; run python tools/generate_harness.py")

    result = skill_router.route(prompt, index)
    ranked = [entry["id"] for entry in result["skills"]]
    assert ranked, f"expected skills for prompt: {prompt}"
    assert ranked[0] == expected_top1
    assert ranked[0] != not_top1
