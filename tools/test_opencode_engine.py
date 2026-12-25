#!/usr/bin/env python3
"""Tests for tools/opencode_engine.py — pure helpers and generators over tmp trees."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import opencode_engine as oe  # noqa: E402


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_routing_brains_falls_back_when_file_missing_or_unusable(tmp_path, monkeypatch):
    monkeypatch.setattr(oe, "_MODEL_ROLES_PATH", tmp_path / "missing.json")
    assert oe._routing_brains() == [oe._ORCHESTRATOR_AGENT_MODEL]

    broken = _write(tmp_path / "broken.json", "{ not json")
    monkeypatch.setattr(oe, "_MODEL_ROLES_PATH", broken)
    assert oe._routing_brains() == [oe._ORCHESTRATOR_AGENT_MODEL]

    empty = _write(tmp_path / "empty.json", json.dumps({"routing_brains": []}))
    monkeypatch.setattr(oe, "_MODEL_ROLES_PATH", empty)
    assert oe._routing_brains() == [oe._ORCHESTRATOR_AGENT_MODEL]

    valid = _write(
        tmp_path / "valid.json",
        json.dumps({"routing_brains": ["first", " ", 3, "second"]}),
    )
    monkeypatch.setattr(oe, "_MODEL_ROLES_PATH", valid)
    assert oe._routing_brains() == ["first", "second"]


def test_build_agent_models_maps_roles_and_fills_orchestrator(tmp_path, monkeypatch):
    config = _write(
        tmp_path / "roles.json",
        json.dumps(
            {
                "roles": {"review": "model-review"},
                "agents": {"reviewer": "review", "unknown": "missing-role"},
            }
        ),
    )
    monkeypatch.setattr(oe, "_MODEL_ROLES_PATH", config)

    models = oe._build_agent_models()

    assert models["reviewer"] == {"model": "model-review"}
    assert "unknown" not in models
    assert models["solocode-orchestrator"] == {"model": oe._ORCHESTRATOR_AGENT_MODEL}


def test_build_agent_models_uses_routing_brains_without_jev_router(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(oe, "_MODEL_ROLES_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(oe, "_OPENROUTER_MODELS", {})
    two = _write(tmp_path / "two.json", json.dumps({"routing_brains": ["one", "two"]}))
    monkeypatch.setattr(oe, "_MODEL_ROLES_PATH", two)
    assert oe._build_agent_models()["solocode-orchestrator"] == {"model": "two"}

    one = _write(tmp_path / "one.json", json.dumps({"routing_brains": ["only"]}))
    monkeypatch.setattr(oe, "_MODEL_ROLES_PATH", one)
    assert oe._build_agent_models()["solocode-orchestrator"] == {
        "model": oe._ORCHESTRATOR_AGENT_MODEL
    }


def test_write_if_changed_skips_reparse_points(tmp_path, monkeypatch, capsys):
    target = tmp_path / "out.md"
    owned: set[Path] = set()
    monkeypatch.setattr(oe.workspace_snapshot, "is_reparse_point", lambda path: True)

    oe._write_if_changed(target, "new content", owned)

    assert not target.exists()
    assert target in owned
    assert "[SKIP] out.md (parent is a reparse point)" in capsys.readouterr().out


def test_write_if_changed_only_writes_when_content_differs(tmp_path):
    target = _write(tmp_path / "out.md", "same\n")

    oe._write_if_changed(target, "same\n")
    assert target.read_text(encoding="utf-8") == "same\n"

    owned: set[Path] = set()
    oe._write_if_changed(target, "different\n", owned)
    assert target.read_text(encoding="utf-8") == "different\n"
    assert target in owned


def test_frontmatter_block_handles_missing_fences():
    assert oe._frontmatter_block("no fence here") is None
    assert oe._frontmatter_block("---\nname: demo\n") is None
    assert oe._frontmatter_block("---\nname: demo\n---\nbody") == "\nname: demo"


def test_collect_disabled_skills_skips_empty_and_invalid_skills(tmp_path):
    kilo = tmp_path / "kilo"
    assert oe.collect_disabled_skills(kilo) == {}

    skill_root = kilo / "skill"
    (skill_root / "no-frontmatter").mkdir(parents=True)
    _write(skill_root / "no-frontmatter" / "SKILL.md", "no fences\n")
    (skill_root / "missing-file").mkdir()
    (skill_root / "disabled").mkdir()
    _write(
        skill_root / "disabled" / "SKILL.md",
        "---\nname: disabled\ndisable-model-invocation: true\n---\nbody\n",
    )

    assert oe.collect_disabled_skills(kilo) == {"disabled": "ask"}


def test_parse_and_render_permissions_cover_nested_rules_and_drops():
    frontmatter = (
        "name: demo\n"
        "permission:\n"
        "  # comment inside block\n"
        "  bash:\n"
        "    git push*: ask\n"
        '    "*": allow\n'
        "\n"
        "  edit: ask\n"
        "  codesearch: allow\n"
        "  mcp: allow\n"
        "next: value\n"
        ""
    )

    kept, entries = oe._parse_permission_block(frontmatter)

    assert kept == ["name: demo", "next: value"]
    assert entries == [
        ("bash", [("git push*", "ask"), ("*", "allow")]),
        ("edit", [("*", "ask")]),
        ("codesearch", [("*", "allow")]),
        ("mcp", [("*", "allow")]),
    ]

    rendered = oe._render_permissions(
        [
            ("codesearch", [("*", "allow")]),
            ("mcp", [("*", "allow")]),
            ("bash", [("git push*", "ask"), ("*", "allow"), ("empty", "")]),
            ("task", [("worker", "allow")]),
        ]
    )
    assert rendered == [
        "permissions:",
        "  - action: shell",
        '    resource: "*"',
        "    effect: allow",
        "  - action: shell",
        '    resource: "git push*"',
        "    effect: ask",
        "  - action: subagent",
        '    resource: "worker"',
        "    effect: allow",
    ]
    assert oe._render_permissions([]) == []
    assert oe._render_permissions([("mcp", [("*", "allow")])]) == []

    converted = oe._convert_agent_frontmatter("name: demo\npermission:\n  bash: ask\n")
    assert converted == (
        "name: demo\npermissions:\n  - action: shell\n"
        '    resource: "*"\n    effect: ask'
    )


def test_generate_agents_writes_converts_and_prunes(tmp_path, capsys):
    kilo = tmp_path / "kilo"
    opencode = tmp_path / "opencode"
    _write(
        kilo / "agents" / "reviewer.md",
        "---\nname: reviewer\npermission:\n  bash: ask\n---\nbody\n",
    )
    _write(kilo / "agents" / "no-front.md", "no frontmatter here\n")
    stale = _write(opencode / "agents" / "stale.md", "old\n")
    owned: set[Path] = set()

    assert oe.generate_agents(kilo, opencode, owned) == 0

    generated = opencode / "agents" / "reviewer.md"
    assert generated in owned
    content = generated.read_text(encoding="utf-8")
    assert "permissions:" in content
    assert 'resource: "*"' in content
    assert not stale.exists()
    out = capsys.readouterr().out
    assert "[GEN] agents/reviewer.md" in out
    assert "[SKIP] agents/no-front.md (no frontmatter)" in out
    assert "[PRUNE] agents/stale.md (no source agent)" in out


def test_generate_agents_and_commands_report_missing_sources(tmp_path, capsys):
    kilo = tmp_path / "kilo"
    opencode = tmp_path / "opencode"

    assert oe.generate_agents(kilo, opencode) == 1
    assert "Source agent directory not found" in capsys.readouterr().out

    assert oe.generate_commands(kilo, opencode) == 1
    assert "Source command directory not found" in capsys.readouterr().out


def test_generate_commands_copies_and_prunes(tmp_path, capsys):
    kilo = tmp_path / "kilo"
    opencode = tmp_path / "opencode"
    _write(kilo / "command" / "ship.md", "ship it\n")
    stale = _write(opencode / "commands" / "stale.md", "old\n")

    assert oe.generate_commands(kilo, opencode) == 0

    assert (opencode / "commands" / "ship.md").read_text(encoding="utf-8") == (
        "ship it\n"
    )
    assert not stale.exists()
    out = capsys.readouterr().out
    assert "[GEN] commands/ship.md" in out
    assert "[PRUNE] commands/stale.md (no source command)" in out


def test_prune_duplicate_skills_removes_only_source_ids(tmp_path, capsys):
    kilo = tmp_path / "kilo"
    opencode = tmp_path / "opencode"
    assert oe.prune_duplicate_skills(kilo, opencode) == 0

    (kilo / "skill" / "shared").mkdir(parents=True)
    _write(kilo / "skill" / "shared" / "SKILL.md", "shared\n")
    mirror = opencode / "skills" / "shared"
    _write(mirror / "SKILL.md", "mirror\n")
    instruction_skill = opencode / "skills" / "instruction-rules"
    _write(instruction_skill / "SKILL.md", "generated\n")

    assert oe.prune_duplicate_skills(kilo, opencode) == 1
    assert not mirror.exists()
    assert instruction_skill.is_dir()
    out = capsys.readouterr().out
    assert "[PRUNE] skills/shared/" in out

    # Nothing left to remove is an OK, not a remaining mirror.
    assert oe.prune_duplicate_skills(kilo, opencode) == 0
    assert "[OK] no skill mirror to prune" in capsys.readouterr().out


def test_prune_instructions_removes_legacy_mirror(tmp_path, capsys):
    opencode = tmp_path / "opencode"
    assert oe.prune_instructions(opencode) == 0
    assert "[OK] instruction/ absent" in capsys.readouterr().out

    legacy = opencode / "instruction"
    _write(legacy / "rules.md", "legacy\n")
    assert oe.prune_instructions(opencode) == 1
    assert not legacy.exists()
    assert "[PRUNE] instruction/" in capsys.readouterr().out


def test_instruction_skill_doc_derives_name_and_description(tmp_path):
    with_note = _write(
        tmp_path / "api-rules.md",
        "# API Rules\n\n> Auto-loaded when editing API.\nbody\n",
    )
    assert oe._instruction_skill_doc(with_note) == (
        "api-rules",
        "Auto-loaded when editing API.",
    )

    plain = _write(tmp_path / "plain.md", "# Heading\n\nPlain first line.\n")
    assert oe._instruction_skill_doc(plain) == ("plain", "Plain first line.")

    empty = _write(tmp_path / "empty.md", "# Only a heading\n\n")
    assert oe._instruction_skill_doc(empty) == (
        "empty",
        "Project instruction rules from empty.md",
    )


def test_generate_instruction_skills_emits_and_prunes(tmp_path, monkeypatch, capsys):
    kilo = tmp_path / "kilo"
    opencode = tmp_path / "opencode"
    _write(kilo / "instruction" / "api-rules.md", "# API\n\n> Use when editing.\n")
    stale = opencode / "skills" / "stale"
    _write(stale / "SKILL.md", "old\n")
    reparse = opencode / "skills" / "reparse"
    _write(reparse / "SKILL.md", "reparse\n")
    monkeypatch.setattr(
        oe.workspace_snapshot,
        "is_reparse_point",
        lambda path: path == reparse,
    )
    owned: set[Path] = set()

    assert oe.generate_instruction_skills(kilo, opencode, owned) == 0

    skill_file = opencode / "skills" / "api-rules" / "SKILL.md"
    assert skill_file in owned
    assert 'name: "api-rules"' in skill_file.read_text(encoding="utf-8")
    assert not stale.exists()
    assert reparse.is_dir()
    out = capsys.readouterr().out
    assert "[GEN] skills/api-rules/SKILL.md" in out
    assert "[PRUNE] skills/stale/" in out
    assert "[SKIP] skills/reparse/ (reparse point, not removing)" in out

    missing = tmp_path / "missing-kilo"
    assert oe.generate_instruction_skills(missing, opencode) == 1
    assert "Source instruction directory not found" in capsys.readouterr().out


def test_generate_opencode_json_writes_both_configs_with_disabled_skills(tmp_path):
    root_dir = tmp_path / "root"
    opencode = root_dir / ".opencode"
    owned: set[Path] = set()

    assert (
        oe.generate_opencode_json(opencode, root_dir, {"disabled": "ask"}, owned) == 0
    )

    root_config = json.loads((root_dir / "opencode.json").read_text(encoding="utf-8"))
    local_config = json.loads((opencode / "opencode.json").read_text(encoding="utf-8"))
    assert root_config["model"] == oe._DEFAULT_MODEL
    assert root_config["permission"]["skill"] == {
        "*": "allow",
        "disabled": "ask",
    }
    assert (
        "disabled" in root_config["agents"]
        or "solocode-orchestrator" in (root_config["agents"])
    )
    assert set(local_config["providers"]) == {
        "deepseek",
        "openrouter",
        "commandcode",
        "silkcompute",
    }
    assert root_dir / "opencode.json" in owned
    assert opencode / "opencode.json" in owned

    assert oe.generate_opencode_json(opencode, root_dir) == 0
    plain_config = json.loads((root_dir / "opencode.json").read_text(encoding="utf-8"))
    assert "skill" not in plain_config["permission"]


def _make_kilo_tree(root: Path) -> tuple[Path, Path]:
    kilo = root / "kilo"
    _write(
        kilo / "agents" / "reviewer.md",
        "---\nname: reviewer\npermission:\n  bash: ask\n---\nbody\n",
    )
    _write(kilo / "command" / "ship.md", "ship it\n")
    _write(kilo / "instruction" / "api-rules.md", "# API\n\n> Use when editing.\n")
    return kilo, root / "opencode"


def test_generate_all_success(tmp_path):
    kilo, opencode = _make_kilo_tree(tmp_path)

    assert oe.generate_all(kilo, opencode, tmp_path) == 0

    assert (opencode / "agents" / "reviewer.md").is_file()
    assert (opencode / "commands" / "ship.md").is_file()
    assert (opencode / "skills" / "api-rules" / "SKILL.md").is_file()
    assert (tmp_path / "opencode.json").is_file()


def test_generate_all_propagates_each_failure(tmp_path, monkeypatch):
    # Missing command dir fails after agents succeed.
    kilo, opencode = _make_kilo_tree(tmp_path / "case1")
    import shutil

    shutil.rmtree(kilo / "command")
    assert oe.generate_all(kilo, opencode, tmp_path / "case1") == 1

    # A duplicate skill mirror fails at the skills step.
    kilo, opencode = _make_kilo_tree(tmp_path / "case2")
    (kilo / "skill" / "mirror").mkdir(parents=True)
    (opencode / "skills" / "mirror").mkdir(parents=True)
    assert oe.generate_all(kilo, opencode, tmp_path / "case2") == 1

    # A legacy instruction mirror fails at the instructions prune step.
    kilo, opencode = _make_kilo_tree(tmp_path / "case3")
    (opencode / "instruction").mkdir(parents=True)
    assert oe.generate_all(kilo, opencode, tmp_path / "case3") == 1

    # A missing instruction source fails at the instruction skill step.
    kilo, opencode = _make_kilo_tree(tmp_path / "case4")
    shutil.rmtree(kilo / "instruction")
    assert oe.generate_all(kilo, opencode, tmp_path / "case4") == 1

    # The config step failure is propagated as well.
    kilo, opencode = _make_kilo_tree(tmp_path / "case5")
    monkeypatch.setattr(oe, "generate_opencode_json", lambda *a, **k: 1)
    assert oe.generate_all(kilo, opencode, tmp_path / "case5") == 1
