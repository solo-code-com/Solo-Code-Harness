#!/usr/bin/env python3
"""Tests for tools/decision_check.py."""

from __future__ import annotations

import datetime
import io
import pathlib
from contextlib import redirect_stdout

import pytest

from tools import decision_check

ASOF = ("--as-of", "2026-12-15")
NOTE = "# Research: x\n\n- **Verdict:** {v}\n\n{body}\n"


def run_cli(*argv: str) -> tuple[int, str]:
    """Run decision_check.main with captured stdout."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = decision_check.main(list(argv))
    return rc, buf.getvalue()


def goal(**over: str) -> str:
    """Build a valid GOALS.md string with optional field overrides."""
    fields = {
        "Metric": "restore seconds",
        "Baseline": "8s (measured 2026-12-01)",
        "Target": "2s by v1",
        "Guardrail": "success rate stays at 99%",
        "Method": "`make bench`",
    }
    fields.update(over)
    return "# Project Goals\n\n## Project goals\n\n### G1 — Fast restore\n\n" + "".join(
        f"- **{k}:** {v}\n" for k, v in fields.items()
    )


def project(
    tmp: pathlib.Path,
    principles: str | None = None,
    goals: str | None = None,
    notes: tuple[str, ...] = (),
) -> pathlib.Path:
    """Write a small valid project into tmp and return its path."""
    (tmp / "PRINCIPLES.md").write_text(
        principles
        or (
            "# Design Principles\n\n## P1 — Never lose data\n\n"
            "**Rule:** When speed conflicts with durability, choose durability.\n"
            "**Because:** trust.\n**Example:** rejected single-copy delete.\n"
        ),
        encoding="utf-8",
    )
    (tmp / "GOALS.md").write_text(goals or goal(), encoding="utf-8")
    (tmp / "docs" / "research").mkdir(parents=True, exist_ok=True)
    for i, body in enumerate(notes):
        (tmp / "docs" / "research" / f"2026-12-0{i + 1}-n.md").write_text(
            body, encoding="utf-8"
        )
    return tmp


def test_init_and_never_overwrites(tmp_path: pathlib.Path) -> None:
    rc, out = run_cli("init", str(tmp_path))
    assert rc == 0
    assert (tmp_path / "PRINCIPLES.md").exists()
    assert (tmp_path / "GOALS.md").exists()
    assert (tmp_path / "docs" / "research").is_dir()

    rc2, out2 = run_cli("init", str(tmp_path))
    assert rc2 == 0
    assert "already exists" in out2

    rc3, out3 = run_cli("check", str(tmp_path))
    assert rc3 != 0 or "warning" in out3


def test_init_does_not_shadow_existing_docs(tmp_path: pathlib.Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    principles = docs / "PRINCIPLES.md"
    goals = docs / "GOALS.md"
    principles.write_text("# P\n", encoding="utf-8")
    goals.write_text("# G\n", encoding="utf-8")

    rc, _ = run_cli("init", str(tmp_path))
    assert rc == 0
    assert not (tmp_path / "PRINCIPLES.md").exists()
    assert not (tmp_path / "GOALS.md").exists()
    assert principles.read_text(encoding="utf-8") == "# P\n"
    assert goals.read_text(encoding="utf-8") == "# G\n"


def test_missing_guardrail_and_stale_baseline(tmp_path: pathlib.Path) -> None:
    (tmp_path / "PRINCIPLES.md").write_text(
        "# Design Principles\n\n## 1. Never lose data\n\n"
        "**Rule:** When speed conflicts with durability, choose durability.\n"
        "**Because:** trust.\n**Example:** rejected single-copy delete.\n",
        encoding="utf-8",
    )
    (tmp_path / "GOALS.md").write_text(
        "# Project Goals\n\n## Project goals\n\n### 1. Fast restore\n\n"
        "- **Metric:** restore seconds\n"
        "- **Baseline:** 8s (measured 2020-01-01)\n"
        "- **Target:** <2s by v1\n"
        "- **Method:** make bench\n",
        encoding="utf-8",
    )
    rc, out = run_cli("check", str(tmp_path))
    assert rc == 1
    assert "Guardrail" in out
    assert "days old" in out


def test_research_new_prefills_and_refuses_duplicates(tmp_path: pathlib.Path) -> None:
    project(tmp_path)
    rc, out = run_cli("research", "new", "Add server-side thumbnails", str(tmp_path))
    assert rc == 0
    notes = list((tmp_path / "docs" / "research").glob("*.md"))
    assert len(notes) == 1
    text = notes[0].read_text(encoding="utf-8")
    assert "Never lose data" in text
    assert "Fast restore" in text

    rc_dup, _ = run_cli("research", "new", "Add server-side thumbnails", str(tmp_path))
    assert rc_dup == 1

    rc_chk, out_chk = run_cli("check", str(tmp_path))
    assert rc_chk == 1
    assert "verdict" in out_chk.lower()

    updated = text.replace(
        "**Verdict:** TODO adopt | adapt | reject | ask",
        "**Verdict:** reject\n- Cited: P7",
    )
    notes[0].write_text(updated, encoding="utf-8")
    rc_bad_cite, out_bad_cite = run_cli("check", str(tmp_path))
    assert rc_bad_cite == 1
    assert "P7" in out_bad_cite


def test_code_spans_links_and_generics_not_placeholders(tmp_path: pathlib.Path) -> None:
    project(
        tmp_path,
        principles=(
            "# Design Principles\n\n## How to read this file\n\nOrder is priority.\n\n"
            "## P1 — Output is for pipes\n\n"
            "**Rule:** When pretty output conflicts with plain text, keep plain text. "
            "Each line is `<status> <url>`; see <https://example.com/spec>.\n"
            "**Because:** reports get grepped.\n"
            "**Example:** we return List<String>, not a table.\n\n"
            "```\n## not a heading\n```\n\n"
            "## Open questions for sign-off\n\n1. Should it crawl?\n"
        ),
    )
    rc, out = run_cli("check", str(tmp_path), *ASOF)
    assert rc == 0
    assert "placeholder" not in out
    assert "Open questions" not in out
    assert "How to read" not in out
    assert "not a heading" not in out


def test_real_template_placeholders_and_empty_fields(tmp_path: pathlib.Path) -> None:
    project(
        tmp_path,
        principles=(
            "# Design Principles\n\n## P1 — <Principle name>\n\n"
            "**Rule:** When <X> conflicts with <Y>, we choose <X>.\n"
            "**Because:** ...\n**Example:** fine.\n"
        ),
    )
    rc, out = run_cli("check", str(tmp_path), *ASOF)
    assert rc == 1
    assert "unfilled placeholder" in out
    assert "**Because:** is empty" in out


@pytest.mark.parametrize("value", ["none", "N/A", "...", "TBD.", "无"])
def test_empty_guardrail_values_rejected(tmp_path: pathlib.Path, value: str) -> None:
    project(tmp_path, goals=goal(Guardrail=value))
    rc, out = run_cli("check", str(tmp_path), *ASOF)
    assert rc == 1
    assert "**Guardrail:** is empty" in out


def test_invalid_and_future_baseline_dates(tmp_path: pathlib.Path) -> None:
    project(tmp_path, goals=goal(Baseline="$3 (measured 2026-13-45)"))
    rc, out = run_cli("check", str(tmp_path), *ASOF)
    assert rc == 1
    assert "invalid baseline date" in out

    project(tmp_path, goals=goal(Baseline="8s (measured 2027-06-01)"))
    rc_fut, out_fut = run_cli("check", str(tmp_path), *ASOF)
    assert rc_fut == 0
    assert "in the future" in out_fut
    rc_strict, _ = run_cli("check", str(tmp_path), "--strict", *ASOF)
    assert rc_strict == 1


def test_percentiles_and_longform_citations(tmp_path: pathlib.Path) -> None:
    project(
        tmp_path,
        notes=(
            NOTE.format(
                v="reject", body="P1 decides it. P95 went 210ms to 160ms for G1."
            ),
            NOTE.format(v="adopt", body="Principle 1 allows it and goal #1 improves."),
        ),
    )
    rc, out = run_cli("check", str(tmp_path), *ASOF)
    assert rc == 0
    assert "unknown" not in out
    assert "cites no" not in out
    assert "adopt: 1, reject: 1" in out


def test_multiple_verdicts_and_unknown_longform_citation(
    tmp_path: pathlib.Path,
) -> None:
    project(
        tmp_path,
        notes=(
            NOTE.format(v="reject (adapt the ask to on-device)", body="P1."),
            NOTE.format(v="adopt", body="Principle 4 demands it."),
        ),
    )
    rc, out = run_cli("check", str(tmp_path), *ASOF)
    assert rc == 1
    assert "pick exactly one" in out
    assert "unknown ID(s) P4" in out


def test_unicode_principles_and_research_titles(tmp_path: pathlib.Path) -> None:
    project(
        tmp_path,
        principles=(
            "# 设计原则\n\n## P1 — 本地优先\n\n"
            "**Rule:** 当云端便利与本地可用冲突时，选本地可用。\n"
            "**Because:** 用户经常离线。\n**Example:** 搜索索引放在设备上。\n"
        ),
    )
    rc, out = run_cli("check", str(tmp_path), *ASOF)
    assert rc == 0
    assert "no 'when'" not in out

    assert run_cli("research", "new", "加一个中文标题", str(tmp_path))[0] == 0
    assert run_cli("research", "new", "另一个中文标题", str(tmp_path))[0] == 0
    names = sorted(n.name for n in (tmp_path / "docs" / "research").glob("*.md"))
    assert len(names) == 2


def test_swapped_research_args_and_agents_md_principles(tmp_path: pathlib.Path) -> None:
    rc, _ = run_cli("research", "new", str(tmp_path), "Title here")
    assert rc == 1
    assert not (tmp_path / "Title here").exists()

    (tmp_path / "research").mkdir()
    (tmp_path / "AGENTS.md").write_text(
        "# Agents\n\n## Principles\n\n### P1 — Never lose data\n\n"
        "**Rule:** When speed conflicts with durability, choose durability.\n"
        "**Because:** trust.\n**Example:** rejected single-copy delete.\n\n"
        "## Workflow\n\nRun the tests.\n",
        encoding="utf-8",
    )
    (tmp_path / "GOALS.md").write_text(goal(), encoding="utf-8")
    rc_new, _ = run_cli("research", "new", "Add X", str(tmp_path))
    assert rc_new == 0
    assert len(list((tmp_path / "research").glob("*.md"))) == 1
    assert not (tmp_path / "docs").exists()

    rc_chk, out_chk = run_cli("check", str(tmp_path), *ASOF)
    assert rc_chk == 1
    assert "1 principles" in out_chk
    assert "not found" not in out_chk
    assert "research/20" in out_chk


def test_strict_pass_and_list_markers(tmp_path: pathlib.Path) -> None:
    docs = tmp_path / "docs"
    research = docs / "research"
    research.mkdir(parents=True)
    today = datetime.date.today()
    rules = "# Design Principles\n" + "".join(
        f"\n## P{i} — Protect {quality}\n\n"
        f"**Rule:** When speed conflicts with {quality}, choose {quality}.\n"
        f"**Because:** Restores depend on {quality}.\n"
        f"**Example:** Test {quality} before release.\n"
        for i, quality in enumerate(
            ("accuracy", "privacy", "safety", "access", "integrity"), 1
        )
    )
    g_text = (
        "# Project Goals\n\n## Project goals\n\n### G1 — Fast restore\n\n"
        "- **Metric:** restore seconds\n"
        f"- **Baseline:** 8s (measured {today})\n"
        "- **Target:** 2s by v1\n"
        "- **Guardrail:** zero lost files\n"
        "- **Method:** make bench\n"
    )
    (docs / "PRINCIPLES.md").write_text(rules, encoding="utf-8")
    (docs / "GOALS.md").write_text(g_text, encoding="utf-8")
    note = research / "restore.md"
    body = "\nParallel reads cut restore time from 8s to 2s without losing any files (G1).\n"
    note.write_text("- **Verdict:** adopt\n" + body, encoding="utf-8")

    rc, out = run_cli("check", str(tmp_path), "--strict")
    assert rc == 0, out

    (docs / "GOALS.md").write_text(g_text.replace("- **", "+ **"), encoding="utf-8")
    note.write_text("1. **Verdict:** adopt\n" + body, encoding="utf-8")
    rc2, out2 = run_cli("check", str(tmp_path), "--strict")
    assert rc2 == 0, out2


def test_audit_and_missing_dir(tmp_path: pathlib.Path) -> None:
    rc_missing, out_missing = run_cli("check", str(tmp_path / "nope"))
    assert rc_missing == 1
    assert "not a directory" in out_missing

    with pytest.raises(SystemExit):
        run_cli("check", str(tmp_path), "--as-of", "bad-date")

    project(tmp_path)
    (tmp_path / ".kilo" / "skill" / "s1").mkdir(parents=True)
    (tmp_path / ".kilo" / "skill" / "s1" / "SKILL.md").write_text(
        "# s1\n", encoding="utf-8"
    )
    rc_audit, out_audit = run_cli("audit", str(tmp_path), *ASOF)
    assert rc_audit == 0
    assert "skills: 1 (s1)" in out_audit


def test_checklist_decision_check_opt_in(tmp_path: pathlib.Path) -> None:
    import importlib.util

    checklist_path = (
        pathlib.Path(__file__).resolve().parent.parent
        / ".github"
        / "scripts"
        / "checklist.py"
    )
    spec = importlib.util.spec_from_file_location("checklist_mod", checklist_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Without PRINCIPLES.md or GOALS.md, opt-in returns None (no failure on legacy repos)
    assert mod.decision_check(tmp_path) is None

    # With PRINCIPLES.md + GOALS.md present, but no tools/decision_check.py or .pyz in tmp_path
    (tmp_path / "GOALS.md").write_text(goal(), encoding="utf-8")
    (tmp_path / "PRINCIPLES.md").write_text(
        "# Design Principles\n\n## P1 — Never lose data\n\n"
        "**Rule:** When speed conflicts with durability, choose durability.\n"
        "**Because:** trust.\n**Example:** rejected single-copy delete.\n",
        encoding="utf-8",
    )
    # In-process fallback works when tools.decision_check is importable
    res_inproc = mod.decision_check(tmp_path)
    assert res_inproc is not None
    assert res_inproc["passed"] is True
    assert "1 principles, 1 goals" in res_inproc["output"]

    # Fallback 1: .solocode/dist/solocode.pyz when tools/decision_check.py is absent
    pyz_src = (
        pathlib.Path(__file__).resolve().parent.parent
        / ".solocode"
        / "dist"
        / "solocode.pyz"
    )
    if pyz_src.is_file():
        import shutil

        pyz_dst = tmp_path / ".solocode" / "dist" / "solocode.pyz"
        pyz_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(pyz_src, pyz_dst)
        res_pyz = mod.decision_check(tmp_path)
        assert res_pyz is not None
        assert res_pyz["passed"] is True
        assert "1 principles, 1 goals" in res_pyz["output"]

        # Fallback 0: tools/solocode.pyz takes precedence over .solocode/dist/solocode.pyz
        tools_pyz = tmp_path / "tools" / "solocode.pyz"
        tools_pyz.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(pyz_src, tools_pyz)
        pyz_dst.unlink()
        res_tools_pyz = mod.decision_check(tmp_path)
        assert res_tools_pyz is not None
        assert res_tools_pyz["passed"] is True
        assert "1 principles, 1 goals" in res_tools_pyz["output"]
