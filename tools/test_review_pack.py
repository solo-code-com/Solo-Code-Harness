#!/usr/bin/env python3
"""Tests for tools/review_pack.py.

The module builds the one brief a review round receives, so its whole job is to
fit the transport limit without losing the evidence a reviewer needs. These tests
pin that budget, the production-first ordering, and the rule that the receipt
hash is NOT narrowed here -- a stale receipt over a gutted security test is the
failure this whole pipeline exists to prevent.

Usage:
    python -m pytest tools/test_review_pack.py -q
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import review_pack  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


_real_run = review_pack._run


@pytest.fixture(autouse=True)
def _no_git(monkeypatch):
    """Never touch the real repository or the real gates.

    Only `_run` is stubbed. `_git` stays real so a test can exercise it, and
    every git-reading helper therefore returns "" unless the test says
    otherwise.
    """
    monkeypatch.setattr(review_pack, "_run", lambda argv: (0, ""))


# --- classification ---------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "tools/garden.py",
        ".github/scripts/checklist.py",
        ".kilo/hooks/guard.js",
        ".opencode/plugins/harness/index.js",
        "AGENTS.md",
        ".harness.lock",
    ],
)
def test_control_and_production_paths_are_production(path):
    assert review_pack.is_production(path)


def test_a_test_file_is_summarised_not_inlined(monkeypatch):
    """Tests are summarised, not dropped: the reviewer can still read them.

    `is_production` is a prefix test and a test lives under tools/, so the
    separation happens in build_brief(), which is what this pins.
    """
    assert review_pack.is_test("tools/test_garden.py")
    seen = []
    monkeypatch.setattr(
        review_pack, "diff_for", lambda paths, since: seen.append(list(paths)) or ""
    )

    review_pack.build_brief(["tools/test_garden.py", "tools/garden.py"], None, [], None)

    assert "tools/test_garden.py" not in seen[0]


def test_a_vendored_readme_is_neither():
    assert not review_pack.is_production("docs/guide.md")
    assert not review_pack.is_test("docs/guide.md")


# --- the transport budget ---------------------------------------------------


def test_the_brief_fits_the_transport_limit(monkeypatch):
    """A 138 KB diff must become a brief the wrapper accepts.

    Measured on B1: the raw staged diff is 138 811 chars against a 30 000
    MAX_PROMPT_CHARS, so the reviewer could not be given the diff at all until
    the production hunks were separated from the test hunks.
    """
    huge = "+" + "x" * 200_000
    files = ["tools/garden.py"] + [f"tools/test_x{i}.py" for i in range(40)]
    monkeypatch.setattr(review_pack, "diff_for", lambda paths, since: huge)

    brief = review_pack.build_brief(files, None, [], None)

    assert len(brief) <= review_pack.MAX_PROMPT_CHARS


def test_a_truncated_diff_tells_the_reviewer_to_read_the_file(monkeypatch):
    monkeypatch.setattr(
        review_pack, "diff_for", lambda paths, since: "+" + "y" * 90_000
    )

    brief = review_pack.build_brief(["tools/garden.py"], None, [], None)

    assert "truncated" in brief
    assert "Read the full file with a tool" in brief


def test_a_small_diff_is_not_truncated(monkeypatch):
    monkeypatch.setattr(
        review_pack, "diff_for", lambda paths, since: "--- a\n+++ b\n+one line\n"
    )

    brief = review_pack.build_brief(["tools/garden.py"], None, [], None)

    assert "one line" in brief
    assert "truncated" not in brief


# --- ordering ---------------------------------------------------------------


def test_production_files_are_listed_before_tests():
    files = ["tools/test_garden.py", "tools/garden.py", "docs/readme.md"]

    brief = review_pack.build_brief(files, None, [], None)

    production = brief.index("PRODUCTION tools/garden.py")
    summarised = brief.index("test (summarised) tools/test_garden.py")
    other = brief.index("other docs/readme.md")
    assert production < summarised < other


def test_the_test_diff_is_summarised_not_inlined(monkeypatch):
    seen = []

    def fake_diff(paths, since):
        seen.append(list(paths))
        return ""

    monkeypatch.setattr(review_pack, "diff_for", fake_diff)

    review_pack.build_brief(["tools/garden.py", "tools/test_garden.py"], None, [], None)

    assert seen == [["tools/garden.py"]], "the test diff must not be inlined"


def test_the_test_summary_tells_the_reviewer_it_may_read_it():
    brief = review_pack.build_brief(["tools/test_garden.py"], None, [], None)

    assert "you SHOULD" in brief


# --- evidence ---------------------------------------------------------------


def test_evidence_is_included_with_its_command_and_exit_code():
    evidence = [("Affected tests", "pytest tools/test_x.py -q", 0, "29 passed")]

    brief = review_pack.build_brief(["tools/garden.py"], None, evidence, None)

    assert "Affected tests" in brief
    assert "pytest tools/test_x.py -q" in brief
    assert "exit: 0" in brief
    assert "29 passed" in brief


def test_evidence_output_is_truncated_not_dropped():
    evidence = [("Ruff", "ruff check .", 1, "E501 " * 5_000)]

    brief = review_pack.build_brief(["tools/garden.py"], None, evidence, None)

    assert "E501" in brief
    assert "output truncated" in brief


def test_the_brief_tells_the_reviewer_not_to_re_run_the_gates():
    brief = review_pack.build_brief(["tools/garden.py"], None, [], None)

    assert "do not re-run these" in brief.lower()


def test_tool_calling_stays_on():
    """Turning tools off would break the `proof: ran` requirement outright.

    tools/review_check.py rejects every high and medium finding whose proof is
    not `ran <command>`, so a reviewer that cannot run a command either fails
    the gate, downgrades a real defect, or invents a proof.
    """
    brief = review_pack.build_brief(["tools/garden.py"], None, [], None)

    assert "Tool calling is ON" in brief
    assert "proof: ran" in brief
    assert "review_check.py" in brief


# --- rounds -----------------------------------------------------------------


def test_a_first_round_has_no_delta_header():
    brief = review_pack.build_brief(["tools/garden.py"], None, [], None)

    assert "Round 2+" not in brief


def test_a_delta_round_says_what_changed(monkeypatch):
    monkeypatch.setattr(review_pack, "diff_for", lambda paths, since: "")

    brief = review_pack.build_brief(["tools/garden.py"], "HEAD", [], None)

    assert "Round 2+" in brief
    assert "HEAD" in brief


def test_previous_findings_are_carried_into_the_delta(tmp_path):
    previous = tmp_path / "old.md"
    _write(previous, "1. high | code | a real defect\nproof: ran pytest -q\n")

    brief = review_pack.build_brief(["tools/garden.py"], "HEAD", [], previous)

    assert "Previous round findings" in brief
    assert "a real defect" in brief


def test_previous_findings_are_bounded(tmp_path):
    previous = tmp_path / "old.md"
    _write(previous, "x" * 50_000)

    brief = review_pack.build_brief(["tools/garden.py"], None, [], previous)

    assert len(brief) < review_pack.MAX_PROMPT_CHARS


# --- the receipt is deliberately untouched ----------------------------------


def test_this_module_does_not_import_the_receipt_machinery():
    """The brief and the gate stay separate: neither inherits the other's bug.

    The docstring NAMES compute_change_set to say where the decision lives, so
    the assertion is on the import, not on the word. A brief that imported the
    gate would let one wrong classification change both what the reviewer sees
    and what the receipt accepts.
    """
    source = (ROOT / "tools" / "review_pack.py").read_text(encoding="utf-8")
    code = "\n".join(
        line for line in source.splitlines() if not line.strip().startswith(("#", '"'))
    )

    assert "import review_receipt" not in code
    assert "from tools import" not in code


# --- change set and evidence helpers ----------------------------------------


def test_changed_files_reads_the_staged_set(monkeypatch):
    monkeypatch.setattr(
        review_pack,
        "_git",
        lambda *args: "--cached" in args and "b.py\na.py\na.py\n" or "",
    )

    assert review_pack.changed_files(None) == ["a.py", "b.py"]


def test_changed_files_reads_a_delta(monkeypatch):
    seen = []

    def fake_git(*args):
        seen.append(args)
        return "c.py\n"

    monkeypatch.setattr(review_pack, "_git", fake_git)

    assert review_pack.changed_files("HEAD~1") == ["c.py"]
    assert "HEAD~1" in seen[0]


def test_diff_for_returns_empty_without_paths():
    assert review_pack.diff_for([], None) == ""


def test_a_failing_command_is_reported_not_raised(monkeypatch):
    """`_run` must never raise: a missing git is a message, not a traceback.

    The autouse fixture stubs `_run` for isolation, so this test restores the
    real one before patching subprocess underneath it.
    """
    from tools import review_pack as real

    monkeypatch.setattr(real, "_run", review_pack.__dict__["_run"])
    monkeypatch.undo()
    monkeypatch.setattr(
        review_pack.subprocess,
        "run",
        lambda *a, **k: (_ for _ in ()).throw(OSError("git not found")),
    )
    monkeypatch.setattr(review_pack, "_run", _real_run)

    code, out = review_pack._run(["git", "status"])

    assert code == 1
    assert "could not run" in out


def test_run_concatenates_stdout_and_stderr(monkeypatch):
    class _Result:
        returncode = 0
        stdout = "out"
        stderr = "err"

    monkeypatch.setattr(review_pack.subprocess, "run", lambda *a, **k: _Result())
    monkeypatch.setattr(review_pack, "_run", _real_run)

    code, out = review_pack._run(["git", "status"])

    assert code == 0
    assert out == "outerr"


def test_run_tolerates_empty_streams(monkeypatch):
    class _Result:
        returncode = 3
        stdout = None
        stderr = None

    monkeypatch.setattr(review_pack.subprocess, "run", lambda *a, **k: _Result())
    monkeypatch.setattr(review_pack, "_run", _real_run)

    code, out = review_pack._run(["git", "status"])

    assert code == 3
    assert out == ""


def test_run_decodes_output_as_utf8_not_the_locale_codec(monkeypatch):
    """A Windows console decodes child output with cp1252 unless told otherwise.

    git emits UTF-8 paths, so a non-ASCII filename raised UnicodeDecodeError
    inside subprocess's reader thread: the thread died, the output was silently
    truncated, and the brief listed fewer files than the change set.
    """
    seen: dict[str, object] = {}

    class _Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(argv, **kwargs):
        seen.update(kwargs)
        return _Result()

    monkeypatch.setattr(review_pack.subprocess, "run", _fake_run)
    monkeypatch.setattr(review_pack, "_run", _real_run)

    review_pack._run(["git", "status"])

    assert seen["encoding"] == "utf-8"
    assert seen["errors"] == "replace"


def test_git_reads_output_only_on_success(monkeypatch):
    monkeypatch.setattr(review_pack, "_run", lambda argv: (0, "main"))
    assert review_pack._git("branch", "--show-current") == "main"

    monkeypatch.setattr(review_pack, "_run", lambda argv: (1, "fatal: not a repo"))
    assert review_pack._git("branch") == ""


def test_the_cli_runs_the_selector_when_evidence_is_wanted(tmp_path, monkeypatch):
    """--no-evidence is the opt-out; the default path must consult the selector."""
    monkeypatch.setattr(review_pack, "changed_files", lambda since: ["tools/garden.py"])
    monkeypatch.setattr(review_pack, "diff_for", lambda paths, since: "")
    called = []

    def fake_affected():
        called.append(1)
        return ["tools/test_x.py"], "reverse dependency"

    monkeypatch.setattr(review_pack, "affected_test_paths", fake_affected)
    monkeypatch.setattr(
        review_pack,
        "gather_evidence",
        lambda paths: called.append(("ev", list(paths))) or [],
    )
    monkeypatch.setattr(
        sys, "argv", ["review_pack.py", "--out", str(tmp_path / "b.md")]
    )

    assert review_pack.main() == 0
    assert called[0] == 1
    assert called[1] == ("ev", ["tools/test_x.py"])


def test_gather_evidence_runs_the_affected_tests(monkeypatch):
    calls = []

    def fake_run(argv):
        calls.append(argv)
        return 0, "1 passed"

    monkeypatch.setattr(review_pack, "_run", fake_run)

    evidence = review_pack.gather_evidence(["tools/test_x.py"])

    assert calls[0][:3] == [sys.executable, "-m", "pytest"]
    assert evidence[0][0] == "Affected tests"


def test_gather_evidence_without_tests_still_runs_the_gates(monkeypatch):
    monkeypatch.setattr(review_pack, "_run", lambda argv: (0, ""))

    evidence = review_pack.gather_evidence([])

    labels = [row[0] for row in evidence]
    assert "Affected tests" not in labels
    assert "Ruff" in labels
    assert "Security scan" in labels


# --- CLI --------------------------------------------------------------------


def test_the_cli_refuses_an_empty_change_set(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(review_pack, "changed_files", lambda since: [])
    monkeypatch.setattr(
        sys, "argv", ["review_pack.py", "--out", str(tmp_path / "b.md")]
    )

    assert review_pack.main() == 1
    assert "no staged changes" in capsys.readouterr().err


def test_the_cli_writes_the_brief(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(review_pack, "changed_files", lambda since: ["tools/garden.py"])
    monkeypatch.setattr(review_pack, "diff_for", lambda paths, since: "+line\n")
    out = tmp_path / "sub" / "brief.md"
    monkeypatch.setattr(
        sys, "argv", ["review_pack.py", "--out", str(out), "--no-evidence"]
    )

    assert review_pack.main() == 0
    assert out.is_file()
    assert "tools/garden.py" in out.read_text(encoding="utf-8")
    assert "wrote" in capsys.readouterr().err


def test_the_cli_warns_when_the_brief_is_still_too_long(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(review_pack, "changed_files", lambda since: ["tools/garden.py"])
    monkeypatch.setattr(review_pack, "build_brief", lambda *args: "z" * 40_000)
    monkeypatch.setattr(
        sys,
        "argv",
        ["review_pack.py", "--out", str(tmp_path / "b.md"), "--no-evidence"],
    )

    assert review_pack.main() == 0
    assert "over the" in capsys.readouterr().err


def test_affected_test_paths_asks_the_selector(monkeypatch):
    monkeypatch.setattr(
        review_pack,
        "_run",
        lambda argv: (0, "tools/test_a.py\ntools/test_b.py\n"),
    )

    paths, reason = review_pack.affected_test_paths()

    assert paths == ["tools/test_a.py", "tools/test_b.py"]
    assert reason == "reverse dependency"


def test_affected_test_paths_treats_full_as_no_hint(monkeypatch):
    """FULL carries a reason on stderr; the caller needs it to say why."""
    monkeypatch.setattr(
        review_pack,
        "_run",
        lambda argv: (0, "FULL\n[affected] tools/rake.py is a cross-cutting input\n"),
    )

    paths, reason = review_pack.affected_test_paths()

    assert paths == []
    assert reason == "tools/rake.py is a cross-cutting input"

    # A bare FULL still has to yield a reason a reader can act on.
    monkeypatch.setattr(review_pack, "_run", lambda argv: (0, "FULL\n"))

    paths, reason = review_pack.affected_test_paths()

    assert paths == []
    assert reason


def test_affected_test_paths_admits_the_selector_failed(monkeypatch):
    """A selector that cannot run must not look like "no tests needed"."""
    monkeypatch.setattr(review_pack, "_run", lambda argv: (2, "boom"))

    paths, reason = review_pack.affected_test_paths()

    assert paths == []
    assert "could not be run" in reason


def test_the_module_entry_point_exits_with_the_main_status(tmp_path):
    """`python tools/review_pack.py` must reach main() through its own guard."""
    import runpy

    with pytest.raises(SystemExit) as excinfo:
        runpy.run_path(
            str(review_pack.__file__),
            run_name="__main__",
            init_globals={},
        )

    # --out is required, so argparse exits 2; anything else means it fell off.
    assert excinfo.value.code == 2


# --- single-shot prompts ----------------------------------------------------

_EVIDENCE = [("Affected tests", "pytest tools/test_x.py -q", 0, "35 passed")]


def _diff_by_file(texts: dict[str, str]):
    def fake_diff(paths, since):
        return texts[paths[0]]

    return fake_diff


@pytest.mark.parametrize(
    "evidence",
    [
        [],
        [("Ruff", "ruff check .", 0, "   ")],
    ],
)
def test_build_single_shot_refuses_blank_evidence(evidence, monkeypatch):
    """Without evidence a tool-less reviewer can verify nothing at all."""
    monkeypatch.setattr(review_pack, "diff_for", lambda paths, since: "+line\n")

    with pytest.raises(ValueError):
        review_pack.build_single_shot(["tools/garden.py"], evidence, None, 30_000)


def test_a_small_diff_yields_one_prompt_with_every_production_file(monkeypatch):
    texts = {
        "tools/garden.py": "--- a/tools/garden.py\n+++ b/tools/garden.py\n+hoed\n",
        "tools/rake.py": "--- a/tools/rake.py\n+++ b/tools/rake.py\n+raked\n",
    }
    monkeypatch.setattr(review_pack, "diff_for", _diff_by_file(texts))

    prompts = review_pack.build_single_shot(list(texts), _EVIDENCE, None, 30_000)

    assert len(prompts) == 1
    for name, diff in texts.items():
        assert diff in prompts[0], name
    assert "35 passed" in prompts[0]
    assert "NO tools" in prompts[0]
    assert "| # | Claim | Verdict | Evidence |" in prompts[0]
    assert "VERDICT: PASS or VERDICT: FAIL" in prompts[0]
    assert "High: N / Medium: M" in prompts[0]


def test_an_over_budget_diff_is_split_by_file_without_truncation(monkeypatch):
    names = ["tools/a.py", "tools/b.py", "tools/c.py"]
    texts = {name: f"--- a/{name}\n+++ b/{name}\n+" + "x" * 3_000 for name in names}
    monkeypatch.setattr(review_pack, "diff_for", _diff_by_file(texts))

    prompts = review_pack.build_single_shot(names, _EVIDENCE, None, 6_000)

    assert len(prompts) > 1
    assert all(len(prompt) <= 6_000 for prompt in prompts)
    for name, diff in texts.items():
        holders = [prompt for prompt in prompts if f"### {name}\n" in prompt]
        assert len(holders) == 1, name
        assert diff in holders[0], name
        assert "35 passed" in holders[0]


def test_single_shot_summarises_tests_instead_of_inlining(monkeypatch):
    seen = []

    def fake_diff(paths, since):
        seen.append(list(paths))
        return "+line\n"

    monkeypatch.setattr(review_pack, "diff_for", fake_diff)

    prompt = review_pack.build_single_shot(
        ["tools/garden.py", "tools/test_garden.py"], _EVIDENCE, None, 30_000
    )[0]

    assert seen == [["tools/garden.py"]]
    assert "test (summarised) tools/test_garden.py" in prompt


def test_single_shot_passes_the_since_revision_to_the_diff(monkeypatch):
    """Round 2 must re-send the delta, not the whole staged change."""
    seen = []

    def fake_diff(paths, since):
        seen.append((paths[0], since))
        return "+line\n"

    monkeypatch.setattr(review_pack, "diff_for", fake_diff)

    review_pack.build_single_shot(
        ["tools/garden.py"], _EVIDENCE, None, 30_000, "abc123"
    )

    assert seen == [("tools/garden.py", "abc123")]


def test_single_shot_defaults_to_the_staged_diff(monkeypatch):
    seen = []

    def fake_diff(paths, since):
        seen.append(since)
        return "+line\n"

    monkeypatch.setattr(review_pack, "diff_for", fake_diff)

    review_pack.build_single_shot(["tools/garden.py"], _EVIDENCE, None, 30_000)

    assert seen == [None]


def test_single_shot_since_limits_the_test_summary(monkeypatch):
    seen = []

    def fake_git(*args):
        seen.append(args)
        return ""

    monkeypatch.setattr(review_pack, "_git", fake_git)

    review_pack.build_single_shot(
        ["tools/garden.py", "tools/test_garden.py"], _EVIDENCE, None, 30_000, "abc123"
    )

    stat_calls = [args for args in seen if "--stat" in args]
    assert len(stat_calls) == 1
    assert "abc123" in stat_calls[0]
    assert "--cached" not in stat_calls[0]


# --- verdicts ---------------------------------------------------------------

_PASSING_ANSWER = """| # | Claim | Verdict | Evidence |
| --- | --- | --- | --- |
| 1 | the guard still runs before the write | PASS | ## Production diff, L12 |

VERDICT: PASS
High: 0 / Medium: 0
"""

_FAIL_ANSWER = """| # | Claim | Verdict | Evidence |
| --- | --- | --- | --- |
| 1 | the bound check is gone | HIGH | ## Production diff, L40 |
| 2 | no test covers an empty input | MEDIUM | ## Test changes |
| 3 | the helper name is clumsy | UNVERIFIED | not in this prompt |

VERDICT: FAIL
High: 1 / Medium: 1
"""


def test_parse_verdict_reads_a_pass_table():
    parsed = review_pack.parse_verdict(_PASSING_ANSWER)

    assert parsed["verdict"] == "PASS"
    assert parsed["rows"] == 1
    assert parsed["unverified"] == 0
    assert (parsed["high"], parsed["medium"]) == (0, 0)
    assert parsed["usable"] is True


def test_parse_verdict_reads_a_fail_table_with_counts():
    parsed = review_pack.parse_verdict(_FAIL_ANSWER)

    assert parsed["verdict"] == "FAIL"
    assert parsed["rows"] == 3
    assert parsed["unverified"] == 1
    assert (parsed["high"], parsed["medium"]) == (1, 1)
    assert parsed["usable"] is True


@pytest.mark.parametrize(
    "answer, reason",
    [
        (
            "| # | Claim | Verdict | Evidence |\n"
            "| --- | --- | --- | --- |\n"
            "| 1 | fine | PASS | L1 |\n\nHigh: 0 / Medium: 0\n",
            "reviewer did not state a verdict",
        ),
        (
            "VERDICT: PASS\nHigh: 0 / Medium: 0\n",
            "reviewer produced no findings table",
        ),
        (
            "| # | Claim | Verdict | Evidence |\n"
            "| --- | --- | --- | --- |\n"
            "| 1 | a | UNVERIFIED | none |\n"
            "| 2 | b | UNVERIFIED | none |\n\nVERDICT: FAIL\nHigh: 0 / Medium: 0\n",
            "every finding is UNVERIFIED",
        ),
    ],
)
def test_verdict_is_usable_rejects_an_answer_that_verified_nothing(answer, reason):
    usable, why = review_pack.verdict_is_usable(answer)

    assert usable is False
    assert reason in why


def test_verdict_is_usable_accepts_a_mixed_table():
    usable, why = review_pack.verdict_is_usable(_FAIL_ANSWER)

    assert usable is True
    assert "usable" in why


def test_the_cli_check_verdict_rejects_an_all_unverified_answer(
    tmp_path, monkeypatch, capsys
):
    answer = tmp_path / "answer.md"
    _write(
        answer,
        "| # | Claim | Verdict | Evidence |\n"
        "| --- | --- | --- | --- |\n"
        "| 1 | a | UNVERIFIED | none |\n\nVERDICT: FAIL\nHigh: 0 / Medium: 0\n",
    )
    monkeypatch.setattr(sys, "argv", ["review_pack.py", "--check-verdict", str(answer)])

    assert review_pack.main() == 3
    assert "every finding is UNVERIFIED" in capsys.readouterr().out


def test_the_cli_check_verdict_accepts_a_usable_answer(tmp_path, monkeypatch, capsys):
    answer = tmp_path / "answer.md"
    _write(answer, _FAIL_ANSWER)
    monkeypatch.setattr(sys, "argv", ["review_pack.py", "--check-verdict", str(answer)])

    assert review_pack.main() == 0
    assert "usable" in capsys.readouterr().out


# --- coverage of the remaining single-shot and CLI paths --------------------


def test_single_shot_lists_files_outside_production_and_tests(monkeypatch):
    """A doc or config in the change set is named as `other`, not silently dropped."""
    monkeypatch.setattr(review_pack, "diff_for", lambda paths, since: "+line\n")

    prompts = review_pack.build_single_shot(
        ["tools/garden.py", "docs/note.md"], _EVIDENCE, None, 30_000
    )

    assert "other docs/note.md" in prompts[0]


def test_single_shot_carries_previous_findings(tmp_path, monkeypatch):
    """Round two must show the reviewer what round one found."""
    monkeypatch.setattr(review_pack, "diff_for", lambda paths, since: "+line\n")
    findings = tmp_path / "findings.md"
    _write(findings, "HIGH: the bound check is gone\n")

    prompts = review_pack.build_single_shot(
        ["tools/garden.py"], _EVIDENCE, findings, 30_000
    )

    assert "## Previous round findings" in prompts[0]
    assert "the bound check is gone" in prompts[0]


def test_check_verdict_reports_an_unreadable_file(tmp_path, capsys):
    """A missing answer file is a rejection with a reason, not a traceback."""
    assert review_pack.check_verdict(tmp_path / "nope.md") == 3
    assert "cannot read" in capsys.readouterr().err


def test_write_prompts_writes_one_file_for_a_single_part(tmp_path):
    total = review_pack.write_prompts(tmp_path / "out", ["one"])

    assert total == 3
    assert (tmp_path / "out" / "prompt.md").read_text(encoding="utf-8") == "one"
    assert not (tmp_path / "out" / "prompt-1.md").exists()


def test_write_prompts_numbers_the_parts_when_split(tmp_path):
    total = review_pack.write_prompts(tmp_path / "out", ["a", "bb"])

    assert total == 3
    assert (tmp_path / "out" / "prompt-1.md").read_text(encoding="utf-8") == "a"
    assert (tmp_path / "out" / "prompt-2.md").read_text(encoding="utf-8") == "bb"


def test_the_cli_requires_out_unless_checking_a_verdict(monkeypatch, capsys):
    """--out is the only place a brief can go, so its absence is a usage error."""
    monkeypatch.setattr(sys, "argv", ["review_pack.py"])

    with pytest.raises(SystemExit) as excinfo:
        review_pack.main()

    assert excinfo.value.code == 2
    assert "--out is required" in capsys.readouterr().err


def test_the_cli_writes_single_shot_prompts(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(review_pack, "changed_files", lambda since: ["tools/garden.py"])
    monkeypatch.setattr(review_pack, "diff_for", lambda paths, since: "+line\n")
    monkeypatch.setattr(
        review_pack,
        "affected_test_paths",
        lambda: (["tools/test_x.py"], "reverse dependency"),
    )
    monkeypatch.setattr(review_pack, "gather_evidence", lambda paths: _EVIDENCE)
    out = tmp_path / "p" / "prompt.md"
    monkeypatch.setattr(
        sys,
        "argv",
        ["review_pack.py", "--out", str(out), "--single-shot"],
    )

    assert review_pack.main() == 0
    assert (tmp_path / "p" / "prompt.md").is_file()
    assert "wrote 1 prompt part" in capsys.readouterr().err


def test_the_cli_reports_a_single_shot_value_error(tmp_path, monkeypatch, capsys):
    """Blank evidence is refused with a message, not a traceback."""

    def boom(*args, **kwargs):
        raise ValueError("single-shot review needs evidence")

    monkeypatch.setattr(review_pack, "changed_files", lambda since: ["tools/garden.py"])
    monkeypatch.setattr(review_pack, "build_single_shot", boom)
    monkeypatch.setattr(
        sys,
        "argv",
        ["review_pack.py", "--out", str(tmp_path / "b.md"), "--single-shot"],
    )

    assert review_pack.main() == 1
    assert "needs evidence" in capsys.readouterr().err


def test_write_prompts_removes_parts_from_a_longer_earlier_run(tmp_path):
    """A shorter run must not leave a part that describes a tree that is gone."""
    out = tmp_path / "out"
    review_pack.write_prompts(out, ["a", "bb", "ccc"])
    assert (out / "prompt-3.md").exists()

    review_pack.write_prompts(out, ["a", "bb"])

    assert not (out / "prompt-3.md").exists()
    assert (out / "prompt-2.md").is_file()


def test_write_prompts_leaves_an_unrelated_file_alone(tmp_path):
    """Only prompt.md and prompt-<n>.md belong to this tool."""
    out = tmp_path / "out"
    out.mkdir()
    _write(out / "prompts-notes.md", "keep me")

    review_pack.write_prompts(out, ["a"])

    assert (out / "prompts-notes.md").read_text(encoding="utf-8") == "keep me"


def test_the_cli_reports_where_the_prompts_went(tmp_path, monkeypatch, capsys):
    """The prompt directory is the only way to find the parts after the run."""
    monkeypatch.setattr(review_pack, "changed_files", lambda since: ["tools/garden.py"])
    monkeypatch.setattr(review_pack, "diff_for", lambda paths, since: "+line\n")
    monkeypatch.setattr(
        review_pack,
        "affected_test_paths",
        lambda: (["tools/test_x.py"], "reverse dependency"),
    )
    monkeypatch.setattr(review_pack, "gather_evidence", lambda paths: _EVIDENCE)
    monkeypatch.setattr(
        sys,
        "argv",
        ["review_pack.py", "--out", str(tmp_path / "p" / "prompt.md"), "--single-shot"],
    )

    assert review_pack.main() == 0
    assert str(tmp_path / "p") in capsys.readouterr().err


def test_extract_findings_keeps_only_the_part_b_block():
    """The markdown table is for a human; review_check reads only Part B."""
    answer = (
        "| # | Claim | Verdict | Evidence |\n"
        "|---|---|---|---|\n"
        "| 1 | x | PASS | y |\n"
        "\n"
        "VERDICT: FAIL\n"
        "High: 1 / Medium: 0\n"
        "\n"
        "1. high | code | the lock is never refreshed\n"
        "  proof: ran python tools/garden.py\n"
    )

    block = review_pack.extract_findings(answer)

    assert block.startswith("1. high | code |")
    assert "proof: ran" in block
    assert "| Claim |" not in block
    assert "VERDICT:" not in block


def test_extract_findings_accepts_a_deliberate_empty_report():
    """`No findings.` is a real answer, not a parse failure."""
    assert (
        review_pack.extract_findings("VERDICT: PASS\nNo findings.\n")
        == "No findings.\n"
    )


def test_extract_findings_returns_nothing_for_a_table_without_part_b():
    """A table with findings and no Part B is malformed, not empty."""
    answer = (
        "| # | Claim | Verdict | Evidence |\n|---|---|---|---|\n| 1 | x | HIGH | y |\n"
    )

    assert review_pack.extract_findings(answer) == ""


def test_the_cli_writes_the_findings_block(tmp_path, capsys, monkeypatch):
    """--extract-findings is what `record --findings` will be handed."""
    answer = tmp_path / "answer.md"
    _write(
        answer,
        "VERDICT: FAIL\nHigh: 1 / Medium: 0\n\n"
        "1. high | code | broken\n  proof: ran python -m pytest -q\n",
    )
    monkeypatch.setattr(
        sys, "argv", ["review_pack.py", "--extract-findings", str(answer)]
    )

    assert review_pack.main() == 0
    out = capsys.readouterr().out
    assert out.startswith("1. high | code | broken")
    assert out.endswith("\n")


def test_the_cli_rejects_an_unreadable_answer(tmp_path, capsys, monkeypatch):
    """A missing answer file is exit 3 with a reason, not a traceback."""
    missing = tmp_path / "nope.md"
    monkeypatch.setattr(
        sys, "argv", ["review_pack.py", "--extract-findings", str(missing)]
    )

    assert review_pack.main() == 3
    assert "cannot read" in capsys.readouterr().err


def test_the_cli_rejects_an_answer_with_no_finding_block(tmp_path, capsys, monkeypatch):
    """A table with findings and no Part B is refused, never passed on empty."""
    answer = tmp_path / "answer.md"
    _write(
        answer,
        "| # | Claim | Verdict | Evidence |\n"
        "| --- | --- | --- | --- |\n"
        "| 1 | a | HIGH | L4 |\n\nVERDICT: FAIL\nHigh: 1 / Medium: 0\n",
    )
    monkeypatch.setattr(
        sys, "argv", ["review_pack.py", "--extract-findings", str(answer)]
    )

    assert review_pack.main() == 3
    assert "no finding block" in capsys.readouterr().err


# --- test scope -------------------------------------------------------------


def test_scope_report_is_honest_when_no_subset_ran(monkeypatch):
    """`full` must not read as "the suite ran here" - it did not."""
    monkeypatch.setattr(
        review_pack, "_collect_test_count", lambda paths: pytest.fail("must not count")
    )

    text = review_pack.test_scope_report([], "the change set has no narrow mapping")

    assert text.startswith("full: no subset ran")
    assert "whole suite" in text


def test_scope_report_counts_the_tests_of_a_subset(monkeypatch):
    monkeypatch.setattr(review_pack, "_collect_test_count", lambda paths: 42)

    text = review_pack.test_scope_report(["tools/test_a.py", "tools/test_b.py"], "x")

    assert text == "affected: 2 file(s) / 42 test(s)"


def test_scope_report_admits_a_failed_collection(monkeypatch):
    monkeypatch.setattr(review_pack, "_collect_test_count", lambda paths: None)

    text = review_pack.test_scope_report(["tools/test_a.py"], "x")

    assert "collection failed" in text


def test_collect_test_count_reads_the_collect_only_output(monkeypatch):
    """One `path::name` line per test; anything else is not a test."""

    def fake_run(argv):
        return (
            0,
            "tools/test_a.py::test_one\ntools/test_a.py::test_two\ntools/test_b.py::t\n\n2 tests\n",
        )

    monkeypatch.setattr(review_pack, "_run", fake_run)

    assert review_pack._collect_test_count(["tools/test_a.py"]) == 3


def test_collect_test_count_returns_none_when_collection_fails(monkeypatch):
    monkeypatch.setattr(review_pack, "_run", lambda argv: (4, "usage error"))

    assert review_pack._collect_test_count(["tools/test_a.py"]) is None


def test_the_prompt_states_the_test_scope_first(tmp_path, monkeypatch):
    """The scope line is what tells a reviewer how far the evidence reaches."""
    monkeypatch.setattr(review_pack, "changed_files", lambda since: ["tools/garden.py"])
    monkeypatch.setattr(review_pack, "diff_for", lambda paths, since: "+line\n")
    monkeypatch.setattr(
        review_pack, "affected_test_paths", lambda: ([], "cross-cutting input")
    )
    monkeypatch.setattr(review_pack, "gather_evidence", lambda paths: _EVIDENCE)
    monkeypatch.setattr(
        sys,
        "argv",
        ["review_pack.py", "--out", str(tmp_path / "p" / "prompt.md"), "--single-shot"],
    )

    assert review_pack.main() == 0
    text = (tmp_path / "p" / "prompt.md").read_text(encoding="utf-8")
    assert "Test scope" in text
    assert "full: no subset ran" in text
    # The heading is emitted for the whole section, so the scope line is the first
    # ROW under it - ahead of every other piece of evidence.
    assert text.index("## Evidence already gathered") < text.index("### Test scope")
    assert text.index("### Test scope") < text.index("### Affected tests")
