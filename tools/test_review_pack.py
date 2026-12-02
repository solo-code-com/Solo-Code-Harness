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
    """Narrowing the hash would let a gutted security test ride on a receipt.

    The docstring NAMES compute_change_set to explain why it is not used, so the
    assertion is on the import, not on the word: a future "optimisation" that
    reaches for the receipt module is the change that reopens the hole.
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
    monkeypatch.setattr(
        review_pack,
        "affected_test_paths",
        lambda: called.append(1) or ["tools/test_x.py"],
    )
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

    assert review_pack.affected_test_paths() == ["tools/test_a.py", "tools/test_b.py"]


def test_affected_test_paths_treats_full_as_no_hint(monkeypatch):
    monkeypatch.setattr(review_pack, "_run", lambda argv: (0, "FULL\n"))

    assert review_pack.affected_test_paths() == []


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
