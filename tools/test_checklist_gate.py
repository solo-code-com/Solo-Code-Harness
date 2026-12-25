#!/usr/bin/env python3
"""Checklist gate tests.

Pin the mandatory-vs-optional tool policy in `.github/scripts/checklist.py`:
a missing REQUIRED tool must fail the gate (the gate cannot verify what it
claims), while a missing OPTIONAL tool may skip cleanly. Before this policy,
`FileNotFoundError` returned `passed=True, skipped=True` for every tool,
so a machine without `ruff` reported a green gate.

Usage:
    python -m pytest tools/test_checklist_gate.py -v
"""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CHECKLIST = ROOT / ".github" / "scripts" / "checklist.py"

# A binary name that cannot exist; used to trigger FileNotFoundError.
_MISSING = "definitely-not-a-real-binary-xyz-12345"


def _load_checklist():
    """Load checklist.py by path (it lives outside the tools/ package)."""
    spec = importlib.util.spec_from_file_location("checklist_under_test", CHECKLIST)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _catalog_module():
    """Load tools/check_model_catalog.py by path (it lives in the tools package)."""
    spec = importlib.util.spec_from_file_location(
        "catalog_under_test", ROOT / "tools" / "check_model_catalog.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _budget_project(tmp_path: Path) -> Path:
    """A project that carries both the ratchet script and a budget file."""
    (tmp_path / "tools" / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tools" / "coverage_gate.py").write_text("", encoding="utf-8")
    (tmp_path / "tools" / "config" / "coverage-budget.json").write_text(
        "{}", encoding="utf-8"
    )
    return tmp_path


def test_build_parser_defaults_to_the_full_gate() -> None:
    """`--fast` is opt-in: a forgotten flag still runs the ratchet, and asking for
    the switch is what turns it off. Tested through the parser rather than by
    running main(), which would execute a five-minute checklist."""
    module = _load_checklist()
    parser = module.build_parser()
    assert parser.parse_args(["."]).fast is False
    assert parser.parse_args([".", "--fast"]).fast is True


def test_coverage_ratchet_skips_when_no_budget(tmp_path, capsys) -> None:
    """A project that never opted into a budget must not be failed by it."""
    module = _load_checklist()
    assert module.coverage_ratchet_check(tmp_path) is None
    assert "skipping coverage ratchet" in capsys.readouterr().out


def test_coverage_ratchet_skips_when_gate_script_absent(tmp_path) -> None:
    """Budget present but the script missing still skips rather than crashing."""
    module = _load_checklist()
    (tmp_path / "tools" / "config").mkdir(parents=True)
    (tmp_path / "tools" / "config" / "coverage-budget.json").write_text(
        "{}", encoding="utf-8"
    )
    assert module.coverage_ratchet_check(tmp_path) is None


def test_coverage_ratchet_runs_when_budget_present(tmp_path, monkeypatch) -> None:
    """With both files present the gate is invoked, with a raised timeout."""
    module = _load_checklist()
    captured: dict = {}

    def fake_run_check(name, command, timeout=120, required=True):
        captured.update(name=name, command=command, timeout=timeout)
        return {"name": name, "passed": True, "stderr": "", "skipped": False}

    monkeypatch.setattr(module, "run_check", fake_run_check)
    result = module.coverage_ratchet_check(_budget_project(tmp_path))

    assert result is not None and result["passed"] is True
    assert captured["name"] == "Coverage Ratchet"
    assert captured["command"][0] == sys.executable
    assert captured["command"][1].endswith("coverage_gate.py")
    # The ratchet runs the whole suite under coverage; the default 120s is too tight.
    # Asserted through the constant, and against the gate's own inner budget: the
    # outer wait has to exceed it, or the inner limit can never be reached.
    assert captured["timeout"] == module.COVERAGE_GATE_TIMEOUT
    assert captured["timeout"] > 1800


def test_boundary_audit_runs_in_strict_mode(tmp_path, monkeypatch) -> None:
    """Warn-only mode never fails, so the gate must pass --strict.

    checklist.py called boundary_audit.py without --strict, and that script
    returns 0 unless --strict, so the "Boundary Audit" gate could not fail.
    """
    module = _load_checklist()
    scripts = tmp_path / ".github" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "boundary_audit.py").write_text("", encoding="utf-8")
    captured: dict = {}

    def fake_run_check(name, command, timeout=120, required=True):
        captured.update(name=name, command=command)
        return {"name": name, "passed": True, "stderr": "", "skipped": False}

    monkeypatch.setattr(module, "run_check", fake_run_check)
    result = module.boundary_audit_check(tmp_path)

    assert result is not None and result["passed"] is True
    assert captured["name"] == "Boundary Audit"
    assert captured["command"][1].endswith("boundary_audit.py")
    assert "--strict" in captured["command"]


def test_boundary_audit_skips_when_script_absent(tmp_path, capsys) -> None:
    """A project that ships no auditor is not failed by it."""
    module = _load_checklist()
    assert module.boundary_audit_check(tmp_path) is None
    assert "skipping Boundary Audit" in capsys.readouterr().out


def test_missing_required_tool_fails() -> None:
    """A required tool missing from PATH must FAIL the check."""
    module = _load_checklist()
    result = module.run_check("Missing required", [_MISSING], required=True)
    assert result["passed"] is False
    assert result["skipped"] is False


def test_missing_optional_tool_is_skipped() -> None:
    """An optional tool missing from PATH may skip cleanly."""
    module = _load_checklist()
    result = module.run_check("Missing optional", [_MISSING], required=False)
    assert result["passed"] is True
    assert result["skipped"] is True


def test_failing_command_is_failure_not_skip() -> None:
    """A command that runs but exits non-zero must FAIL, not skip."""
    module = _load_checklist()
    result = module.run_check("Failing", [sys.executable, "-c", "raise SystemExit(1)"])
    assert result["passed"] is False
    assert result["skipped"] is False


def test_passing_command_passes() -> None:
    """A command that exits zero must PASS and not be marked skipped."""
    module = _load_checklist()
    result = module.run_check("Passing", [sys.executable, "-c", "raise SystemExit(0)"])
    assert result["passed"] is True
    assert result["skipped"] is False


def test_schema_validation_runs_as_a_required_check(tmp_path, monkeypatch) -> None:
    """The validator enforces the Agent Skills caps, and `make check` is not what CI
    calls, so a checklist that skipped it left the caps unenforced in CI."""
    module = _load_checklist()
    (tmp_path / "tools").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tools" / "validate_schemas.py").write_text("", encoding="utf-8")
    captured: dict = {}

    def fake_run_check(name, command, timeout=120, required=True):
        captured.update(name=name, command=command, timeout=timeout, required=required)
        return {"name": name, "passed": True, "stderr": "", "skipped": False}

    monkeypatch.setattr(module, "run_check", fake_run_check)
    result = module.schema_validation_check(tmp_path)

    assert result is not None and result["passed"] is True
    assert captured["name"] == "Validate Schemas"
    assert captured["command"][1].endswith("validate_schemas.py")
    assert captured["timeout"] == 120
    assert captured["required"] is True


def test_schema_validation_is_not_guarded_by_exists(tmp_path, monkeypatch) -> None:
    """A deleted validator must reach `run_check`, which fails a missing required tool.
    An `if path.exists()` guard turned that failure into a warning and a green gate."""
    module = _load_checklist()
    captured: dict = {}

    def fake_run_check(name, command, timeout=120, required=True):
        captured.update(command=command)
        return {"name": name, "passed": True, "stderr": "", "skipped": False}

    monkeypatch.setattr(module, "run_check", fake_run_check)
    module.schema_validation_check(tmp_path)

    assert str(tmp_path / "tools" / "validate_schemas.py") in captured["command"]


def test_missing_validator_exits_non_zero() -> None:
    """What `run_check` sees when the script is absent: python fails to open it."""
    module = _load_checklist()
    missing = ROOT / "tools" / "definitely-not-here-xyz.py"
    assert not missing.exists()

    result = module.run_check(
        "Validate Schemas", [sys.executable, str(missing)], timeout=60
    )

    assert result["passed"] is False
    assert result["skipped"] is False


def _evidence_lines(module, out: str) -> list[str]:
    """The console lines that carry the failure-evidence prefix."""
    return [
        line for line in out.splitlines() if line.startswith(module.EVIDENCE_PREFIX)
    ]


def _evidence_block(out: str, stream: str = "stdout") -> str:
    """The raw evidence block for one stream, label excluded.

    Needed for an over-long line: the block keeps that line's END, so it no
    longer starts with EVIDENCE_PREFIX and a prefix scan would miss it.
    """
    label = f"  --- {stream} (tail) ---\n"
    if label not in out:
        return ""
    block = out.split(label, 1)[1]
    for other in ("stdout", "stderr"):
        marker = f"  --- {other} (tail) ---\n"
        if marker in block:
            block = block.split(marker, 1)[0]
    return block


def test_failing_command_prints_stdout_evidence(capsys) -> None:
    """Pytest reports to stdout, and the gate printed only stderr, so a red
    Pytest gate showed `FAILED` and nothing else. The stdout tail must reach
    the console."""
    module = _load_checklist()
    result = module.run_check(
        "Failing stdout",
        [sys.executable, "-c", "print('boom-evidence'); raise SystemExit(1)"],
    )
    out = capsys.readouterr().out

    assert result["passed"] is False
    assert "boom-evidence" in out
    # Labelled, so a reader knows which stream the tail came from.
    assert "--- stdout (tail) ---" in out


def test_passing_command_prints_no_evidence(capsys) -> None:
    """A green check must stay quiet; evidence belongs to the failure path."""
    module = _load_checklist()
    result = module.run_check(
        "Passing quiet", [sys.executable, "-c", "print('all good')"]
    )
    out = capsys.readouterr().out

    assert result["passed"] is True
    assert "all good" not in out
    assert "--- stdout (tail) ---" not in out
    assert _evidence_lines(module, out) == []


def test_failure_dump_is_bounded(capsys) -> None:
    """200 lines of tool output must not flood the gate: the dump is capped at
    30 evidence lines, and it keeps the tail where the verdict sits."""
    module = _load_checklist()
    script = "for i in range(200):\n    print(f'line-{i}')\nraise SystemExit(1)"
    module.run_check("Chatty", [sys.executable, "-c", script])
    out = capsys.readouterr().out
    evidence = _evidence_lines(module, out)

    assert 0 < len(evidence) <= 30
    assert "line-199" in out


def test_failure_keeps_full_stdout_in_result(capsys) -> None:
    """The bounded dump is a console concern only: the returned dict keeps the
    untruncated stdout in `output`, as callers already expect."""
    module = _load_checklist()
    payload = "x" * 5000
    script = f"print({payload!r})\nraise SystemExit(1)"
    result = module.run_check("Long stdout", [sys.executable, "-c", script])
    out = capsys.readouterr().out
    block = _evidence_block(out)

    assert result["output"] == payload + "\n"
    # Non-vacuous: evidence must actually exist, and stay within the cap.
    assert 0 < len(block.splitlines()) <= module.EVIDENCE_MAX_LINES
    assert len(block.rstrip("\n")) <= module.EVIDENCE_MAX_CHARS


def test_over_long_line_keeps_its_end(capsys) -> None:
    """A single line longer than the character budget must keep its END, not its
    head: the verdict sits at the end. The whole block, prefix included, stays
    within EVIDENCE_MAX_CHARS."""
    module = _load_checklist()
    script = "print('x' * 4992 + 'ENDMARK')\nraise SystemExit(1)"
    module.run_check("One long line", [sys.executable, "-c", script])
    out = capsys.readouterr().out
    block = _evidence_block(out)

    assert "ENDMARK" in block
    assert len(block.rstrip("\n")) <= module.EVIDENCE_MAX_CHARS


def test_failing_command_prints_stderr_evidence(capsys) -> None:
    """stderr is a separate stream; the gate must label and show its tail too."""
    module = _load_checklist()
    writes_to_stderr = (
        "import sys; print('stderr-evidence', file=sys.stderr); raise SystemExit(1)"
    )
    module.run_check("Failing stderr", [sys.executable, "-c", writes_to_stderr])
    out = capsys.readouterr().out

    assert "--- stderr (tail) ---" in out
    assert "stderr-evidence" in out


def _main_called_names(source: str | None = None) -> set[str]:
    """Every function/method name called inside main()'s body."""
    text = source if source is not None else CHECKLIST.read_text(encoding="utf-8")
    tree = ast.parse(text)
    main = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    names: set[str] = set()
    for node in ast.walk(main):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def test_checklist_runs_the_documented_gates() -> None:
    """Two documented gates were never wired into main(), so they could not fail.

    Text is not evidence: each gate name also appears where its helper is
    defined, so `name in source` passed after the wiring was deleted. The call
    must be reached from main()'s body instead.
    """
    called = _main_called_names()

    assert {
        "no_skips_check",
        "ruff_step",
        "harness_fingerprint_check",
        "boundary_audit_check",
        "coverage_ratchet_check",
        "schema_validation_check",
        "stdlib_only_check",
        "model_catalog_check",
    } <= called

    # The inline gates pass their label to run_check as an argument, so the
    # label is not itself a called name.
    assert "run_check" in called
    source = CHECKLIST.read_text(encoding="utf-8")
    assert "Secret Scan" in source
    assert "Pytest" in source
    # The gate LABEL, not the phrase: the skip warning carries the same words, so a bare
    # `"Stdlib Only" in source` stays green when the label is renamed. Measured.
    assert '_script_gate(\n        "Stdlib Only",' in source

    # Making the call is not enough: a result nobody appends is printed nowhere
    # and can never fail the summary. A bare count would break on every gate
    # added or removed, so this asks only that the collection still exists
    # (measured 7 today).
    assert source.count("results.append") >= 5


def test_gate_parser_detects_a_missing_call() -> None:
    """Pins the parser: the same extraction must lose a gate that is not wired.

    The fixture is synthetic on purpose. Reading the live file would make this
    test go red for the wrong reason while checklist.py is being mutated, and
    then it could no longer tell a broken parser from a broken gate.
    """
    source = (
        "def main():\n"
        "    skips_result = no_skips_check(project_path)\n"
        "    return skips_result\n"
    )
    mutated = "\n".join(
        line
        for line in source.splitlines()
        if "no_skips_check(project_path)" not in line
    )

    assert "no_skips_check" in _main_called_names(source)
    assert "no_skips_check" not in _main_called_names(mutated)
    # Negative control for the collected-result check above: a fixture with no
    # results.append proves that assertion can fail, rather than always passing.
    assert "results.append" not in mutated


def test_failure_evidence_does_not_crash_on_an_ascii_console(monkeypatch) -> None:
    """A cp1252 console raised UnicodeEncodeError on a check mark in the
    evidence, so the gate died before it could print its summary. Undecodable
    characters degrade; they must not take the run down."""
    module = _load_checklist()

    class AsciiOnly:
        encoding = "ascii"

        def write(self, text):
            text.encode("ascii")
            return len(text)

        def flush(self):
            pass

    monkeypatch.setattr(sys, "stdout", AsciiOnly())
    module._print_failure_evidence("has \u2713 in it", "")

    # And a console that can encode it still receives the text: degrading is
    # not silencing.
    captured = io.StringIO()
    monkeypatch.setattr(sys, "stdout", captured)
    module._print_failure_evidence("has \u2713 in it", "")
    assert "has \u2713 in it" in captured.getvalue()


def test_no_skips_check_skips_a_project_without_the_script(tmp_path, capsys) -> None:
    """A project that never opted into the policy is not failed by it."""
    module = _load_checklist()
    assert module.no_skips_check(tmp_path) is None
    assert "skipping No-Skips Policy" in capsys.readouterr().out


def test_no_skips_check_fails_on_an_unjustified_skip(tmp_path) -> None:
    """Proves the gate inspects a tree rather than always passing."""
    module = _load_checklist()
    scripts = tmp_path / ".github" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "check_skips.py").write_text(
        (ROOT / ".github" / "scripts" / "check_skips.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    tools = tmp_path / "tools"
    tools.mkdir()
    # Split so the repo's own no-skips scan does not flag this fixture file.
    marker = "@pytest.mark." + "skip"
    (tools / "test_x.py").write_text(
        f"import pytest\n\n\n{marker}\ndef test_x():\n    assert True\n",
        encoding="utf-8",
    )

    result = module.no_skips_check(tmp_path)

    assert result is not None
    assert result["passed"] is False


def test_harness_fingerprint_check_returns_none_without_a_lock(
    tmp_path, capsys
) -> None:
    """A non-root checkout has no lock to compare and must not be failed."""
    module = _load_checklist()
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "garden.py").write_text("", encoding="utf-8")
    assert module.harness_fingerprint_check(tmp_path) is None
    assert "skipping Harness Fingerprint" in capsys.readouterr().out


def test_harness_fingerprint_check_detects_drift(tmp_path) -> None:
    """A stub garden is enough: copying the real one would be slow, not clearer.

    The `__init__.py` matters: without it the repo's regular `tools` package
    wins the import and the stub is never loaded.
    """
    module = _load_checklist()
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "__init__.py").write_text("", encoding="utf-8")
    (tools / "garden.py").write_text(
        "def check_harness_fingerprint(root):\n    return ['lock_stale: drift']\n",
        encoding="utf-8",
    )
    (tmp_path / ".harness.lock").write_text("", encoding="utf-8")

    result = module.harness_fingerprint_check(tmp_path)

    assert result is not None
    assert result["passed"] is False


def test_the_ratchet_suppresses_the_duplicate_pytest_run(tmp_path):
    """With a budget present, the suite runs once - inside the ratchet."""
    module = _load_checklist()
    (tmp_path / "tools" / "config").mkdir(parents=True)
    (tmp_path / "tools" / "coverage_gate.py").write_text("", encoding="utf-8")
    (tmp_path / "tools" / "config" / "coverage-budget.json").write_text(
        "{}", encoding="utf-8"
    )

    assert module.pytest_covered_by_ratchet(tmp_path, fast=False) is True


def test_a_project_without_a_budget_still_runs_pytest(tmp_path):
    """No budget means the ratchet is skipped, so Pytest must not be suppressed."""
    module = _load_checklist()

    assert module.pytest_covered_by_ratchet(tmp_path, fast=False) is False


def test_fast_mode_keeps_its_own_pytest_run(tmp_path):
    """--fast skips the ratchet, so the suite still has to run somewhere."""
    module = _load_checklist()
    (tmp_path / "tools" / "config").mkdir(parents=True)
    (tmp_path / "tools" / "coverage_gate.py").write_text("", encoding="utf-8")
    (tmp_path / "tools" / "config" / "coverage-budget.json").write_text(
        "{}", encoding="utf-8"
    )

    assert module.pytest_covered_by_ratchet(tmp_path, fast=True) is False


def test_affected_is_refused_when_any_ci_variable_is_set():
    module = _load_checklist()

    assert module.ci_reason({"CI": "true"}) == "CI=true"
    assert module.ci_reason({"GITHUB_ACTIONS": "true"}) == "GITHUB_ACTIONS=true"
    assert module.ci_reason({"GITLAB_CI": "1"}) == "GITLAB_CI=1"
    assert module.ci_reason({}) is None


def test_the_affected_flag_exists_and_defaults_to_off():
    module = _load_checklist()
    parser = module.build_parser()
    args = parser.parse_args(["."])

    assert args.affected is False
    args = parser.parse_args([".", "--affected"])
    assert args.affected is True


def test_the_ratchet_receives_the_affected_flag(tmp_path, monkeypatch):
    """The flag has to reach coverage_gate.py, or the mode is cosmetic."""
    module = _load_checklist()
    seen = {}

    def fake_run_check(name, command, timeout=120, required=True):
        seen["command"] = command
        return {
            "name": name,
            "passed": True,
            "output": "",
            "stderr": "",
            "skipped": False,
        }

    monkeypatch.setattr(module, "run_check", fake_run_check)

    module.coverage_ratchet_check(_budget_project(tmp_path), affected=True)
    assert "--affected" in seen["command"]

    module.coverage_ratchet_check(_budget_project(tmp_path), affected=False)
    assert "--affected" not in seen["command"]


def test_full_and_affected_are_mutually_exclusive():
    checklist = _load_checklist()
    parser = checklist.build_parser()

    assert parser.parse_args(["."]).full is False
    assert parser.parse_args([".", "--full"]).full is True


def test_ensure_mirrors_is_skipped_when_the_project_has_no_kilo(
    tmp_path, monkeypatch
) -> None:
    """A deployed target tracks its mirrors and has no generator to run."""
    module = _load_checklist()
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *a, **k: pytest.fail("must not run the generator without .kilo/"),
    )

    assert module.ensure_mirrors(tmp_path) is None


def test_ensure_mirrors_runs_the_generator_for_this_repository(
    tmp_path, monkeypatch
) -> None:
    """A checkout with .kilo/ gets the repair, in a subprocess with its own sys.path."""
    module = _load_checklist()
    (tmp_path / ".kilo").mkdir()
    seen: dict = {}

    class _Result:
        returncode = 0

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["cwd"] = kwargs.get("cwd")
        return _Result()

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    module.ensure_mirrors(tmp_path)

    assert seen["cwd"] == tmp_path
    program = seen["argv"][2]
    assert "ensure_mirrors_if_stale" in program
    # The path is embedded via repr(), so Windows backslashes arrive escaped.
    assert repr(str(tmp_path)) in program


class _Proc:
    """Minimal stand-in for `subprocess.CompletedProcess`."""

    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_lint_scope_returns_none_for_the_harness_repo() -> None:
    """Root mode: every file is the harness's, so no scope is passed.

    Runs the real probe against this repository, which proves the lock parses and that
    `harness_scope` answers `None` here - the invariant that keeps 22/22 meaningful.
    """
    checklist = _load_checklist()

    assert checklist.lint_scope(ROOT) is None


def test_lint_scope_returns_the_declared_paths(tmp_path, monkeypatch) -> None:
    checklist = _load_checklist()
    monkeypatch.setattr(
        checklist.subprocess,
        "run",
        lambda *a, **k: _Proc(stdout='["/p/tools/a.py", "/p/tools/b.py"]\n'),
    )

    assert checklist.lint_scope(tmp_path) == ["/p/tools/a.py", "/p/tools/b.py"]


def test_lint_scope_treats_a_null_answer_as_the_whole_project(
    tmp_path, monkeypatch
) -> None:
    checklist = _load_checklist()
    monkeypatch.setattr(
        checklist.subprocess, "run", lambda *a, **k: _Proc(stdout="null\n")
    )

    assert checklist.lint_scope(tmp_path) is None


def test_lint_scope_ignores_output_from_a_failed_probe(tmp_path, monkeypatch) -> None:
    """A failed probe is untrusted even when it printed parseable JSON."""
    checklist = _load_checklist()
    monkeypatch.setattr(
        checklist.subprocess,
        "run",
        lambda *a, **k: _Proc(returncode=1, stdout='["/p/tools/a.py"]\n'),
    )

    assert checklist.lint_scope(tmp_path) is None


def test_lint_scope_falls_back_on_unreadable_output(tmp_path, monkeypatch) -> None:
    checklist = _load_checklist()
    monkeypatch.setattr(
        checklist.subprocess, "run", lambda *a, **k: _Proc(stdout="not json\n")
    )

    assert checklist.lint_scope(tmp_path) is None


def test_lint_scope_falls_back_on_empty_output(tmp_path, monkeypatch) -> None:
    checklist = _load_checklist()
    monkeypatch.setattr(checklist.subprocess, "run", lambda *a, **k: _Proc(stdout=""))

    assert checklist.lint_scope(tmp_path) is None


def test_lint_scope_falls_back_when_the_probe_cannot_start(
    tmp_path, monkeypatch
) -> None:
    checklist = _load_checklist()

    def boom(*_a, **_k):
        raise OSError("no interpreter")

    monkeypatch.setattr(checklist.subprocess, "run", boom)

    assert checklist.lint_scope(tmp_path) is None


def test_lint_scope_resolves_a_relative_argument(tmp_path, monkeypatch) -> None:
    """The probe embeds the path AND runs with cwd=it, so a relative path must be resolved.

    Without the `.resolve()` the child would resolve "sub" against "sub/", landing on a
    directory that does not exist: the probe fails and the gate silently widens.
    """
    checklist = _load_checklist()
    seen: list[list[str]] = []

    def capture(cmd, **kwargs):
        seen.append(cmd)
        raise OSError("stop here: the argument is all this test needs")

    monkeypatch.setattr(checklist.subprocess, "run", capture)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "sub").mkdir()

    checklist.lint_scope(Path("sub"))

    program = seen[0][-1]
    assert repr(str((tmp_path / "sub").resolve())) in program


def test_ruff_step_passes_only_the_declared_files(tmp_path, monkeypatch) -> None:
    checklist = _load_checklist()
    seen: list[list[str]] = []
    monkeypatch.setattr(checklist, "lint_scope", lambda p: ["/p/tools/a.py"])
    monkeypatch.setattr(
        checklist, "run_check", lambda name, cmd, timeout=120: seen.append(cmd) or {}
    )

    checklist.ruff_step(tmp_path)

    assert seen == [["ruff", "check", "/p/tools/a.py"]]


def test_ruff_step_lints_the_whole_project_when_scope_is_none(
    tmp_path, monkeypatch
) -> None:
    checklist = _load_checklist()
    seen: list[list[str]] = []
    monkeypatch.setattr(checklist, "lint_scope", lambda p: None)
    monkeypatch.setattr(
        checklist, "run_check", lambda name, cmd, timeout=120: seen.append(cmd) or {}
    )

    checklist.ruff_step(tmp_path)

    assert seen == [["ruff", "check", str(tmp_path)]]


def test_ruff_step_adds_no_cache_only_when_requested(tmp_path, monkeypatch) -> None:
    """Both scopes stay cache-sharing locally and cold with no_cache=True."""
    checklist = _load_checklist()
    seen: list[list[str]] = []
    monkeypatch.setattr(
        checklist, "run_check", lambda name, cmd, timeout=120: seen.append(cmd) or {}
    )

    monkeypatch.setattr(checklist, "lint_scope", lambda p: ["/p/tools/a.py"])
    checklist.ruff_step(tmp_path, no_cache=True)
    monkeypatch.setattr(checklist, "lint_scope", lambda p: None)
    checklist.ruff_step(tmp_path, no_cache=True)

    assert seen == [
        ["ruff", "check", "--no-cache", "/p/tools/a.py"],
        ["ruff", "check", "--no-cache", str(tmp_path)],
    ]


def test_ruff_step_skips_a_target_with_no_harness_python(
    tmp_path, monkeypatch, capsys
) -> None:
    checklist = _load_checklist()
    monkeypatch.setattr(checklist, "lint_scope", lambda p: [])
    monkeypatch.setattr(
        checklist, "run_check", lambda *a, **k: pytest.fail("run_check must not run")
    )

    result = checklist.ruff_step(tmp_path)

    assert result == {
        "name": "Ruff Linter",
        "passed": True,
        "output": "",
        "skipped": True,
    }
    assert "skipping Ruff" in capsys.readouterr().out


def test_model_catalog_check_skips_when_the_script_is_absent(tmp_path, monkeypatch):
    """A target deployed before this gate existed has no script; SKIP, never fail."""
    checklist = _load_checklist()
    monkeypatch.setattr(
        checklist, "run_check", lambda *a, **k: pytest.fail("must not run")
    )

    assert checklist.model_catalog_check(tmp_path) is None


def test_model_catalog_check_runs_offline(tmp_path, monkeypatch):
    """The gate must never reach the network: it passes --offline and nothing else."""
    checklist = _load_checklist()
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "check_model_catalog.py").write_text("", encoding="utf-8")
    seen: list[list[str]] = []
    monkeypatch.setattr(
        checklist, "run_check", lambda name, cmd, timeout=120: seen.append(cmd) or {}
    )

    checklist.model_catalog_check(tmp_path)

    assert seen == [
        [sys.executable, str(tools / "check_model_catalog.py"), "--offline"]
    ]


def test_model_catalog_offline_exits_one_on_an_unresolvable_role(
    tmp_path, monkeypatch, capsys
):
    """Drives main(), not the helper: the exit code is what the gate reads.

    An earlier version asserted `model_role_issues()` directly, so making `--offline`
    always return 0 left it green - measured. The exit code is the contract.
    """
    catalog = _catalog_module()
    config = tmp_path / "model-roles.json"
    config.write_text(
        json.dumps({"roles": {"ghost": "nobody/does-not-exist"}}), encoding="utf-8"
    )
    # `model_role_issues(path=MODEL_ROLES)` binds its default at definition time, so
    # patching the module constant cannot reach it. Patch the function itself and keep
    # the real implementation for the path under test.
    real = catalog.model_role_issues
    monkeypatch.setattr(catalog, "model_role_issues", lambda: real(config))

    assert catalog.main(["--offline"]) == 1
    assert "ghost" in capsys.readouterr().out


def test_model_catalog_offline_passes_a_resolvable_role(tmp_path, monkeypatch):
    catalog = _catalog_module()
    good = sorted(catalog.role_catalog_ids())
    assert good, "the catalogs must declare at least one id"
    config = tmp_path / "model-roles.json"
    config.write_text(json.dumps({"roles": {"main": good[0]}}), encoding="utf-8")

    assert catalog.model_role_issues(config) == []


def test_guard_hook_syntax_check_skips_when_the_hook_is_absent(
    tmp_path, capsys
) -> None:
    """A governance-profile target ships no hook, so a missing file is a skip."""
    module = _load_checklist()
    assert module.guard_hook_syntax_check(tmp_path) is None
    assert "not found, skipping" in capsys.readouterr().out


def test_guard_hook_syntax_check_passes_a_valid_hook(tmp_path) -> None:
    """A parseable hook reports PASS in the run_check result shape."""
    module = _load_checklist()
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "guard_hook.py").write_text("def ok():\n    return 1\n", encoding="utf-8")

    result = module.guard_hook_syntax_check(tmp_path)

    assert result is not None
    assert result["name"] == "Guard Hook Syntax"
    assert result["passed"] is True
    assert result["output"] == ""
    assert result["stderr"] == ""
    assert result["skipped"] is False


def test_guard_hook_syntax_check_fails_a_broken_hook(tmp_path) -> None:
    """A syntax error must fail the gate, with the message as its output."""
    module = _load_checklist()
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "guard_hook.py").write_text("def broken(:\n", encoding="utf-8")

    result = module.guard_hook_syntax_check(tmp_path)

    assert result is not None
    assert result["name"] == "Guard Hook Syntax"
    assert result["passed"] is False
    assert result["skipped"] is False
    assert "line 1" in result["output"]


def test_runtime_contract_skips_without_feature_map(tmp_path):
    checklist = _load_checklist()
    assert checklist.runtime_contract_check(tmp_path) is None


def test_runtime_contract_advisory_never_fails(tmp_path, monkeypatch):
    checklist = _load_checklist()
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "runtime_probe.py").write_text("", encoding="utf-8")
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts" / "feature-map.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        checklist,
        "run_check",
        lambda *a, **k: {
            "name": "Runtime Contract",
            "passed": True,
            "output": "",
            "stderr": checklist.RUNTIME_ADVISORY_MARKER,
            "skipped": False,
        },
    )
    result = checklist.runtime_contract_check(tmp_path)
    assert result["passed"] is True and result["skipped"] is True


def test_runtime_contract_blocking_failure_returns_it(tmp_path, monkeypatch):
    checklist = _load_checklist()
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "runtime_probe.py").write_text("", encoding="utf-8")
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts" / "feature-map.json").write_text("{}", encoding="utf-8")
    blocked = {
        "name": "Runtime Contract",
        "passed": False,
        "output": "boom",
        "stderr": "",
        "skipped": False,
    }
    monkeypatch.setattr(checklist, "run_check", lambda *a, **k: blocked)
    result = checklist.runtime_contract_check(tmp_path)
    assert result == blocked


def test_the_sequential_flag_exists_and_defaults_to_off() -> None:
    """The parallel batch is the default; `--sequential` is the escape hatch."""
    module = _load_checklist()
    parser = module.build_parser()

    assert parser.parse_args(["."]).sequential is False
    assert parser.parse_args([".", "--sequential"]).sequential is True


def test_run_check_batch_overlaps_tasks_and_keeps_the_task_order(capsys) -> None:
    """Two tasks must run at once, and the console must still follow task order.

    No sleep: task A blocks on the event task B sets, so a batch that ran the
    tasks one after another would time A out instead of completing. B finishes
    first, so a completion-order replay would print B's line first.
    """
    module = _load_checklist()
    started = threading.Event()
    release = threading.Event()
    seen: dict[str, bool] = {}

    def task_a() -> dict:
        started.set()
        seen["a"] = release.wait(timeout=5)
        module.print_success("task A line")
        return {"name": "A", "passed": True, "skipped": False}

    def task_b() -> dict:
        started.wait(timeout=5)
        release.set()
        module.print_success("task B line")
        return {"name": "B", "passed": True, "skipped": False}

    results = module.run_check_batch([("A", task_a), ("B", task_b)], max_workers=2)
    out = capsys.readouterr().out

    assert [result["name"] for result in results] == ["A", "B"]
    assert seen["a"] is True
    assert out.index("task A line") < out.index("task B line")


def test_run_check_batch_drops_none_results_in_both_modes() -> None:
    """A gate that returns None contributes no row, parallel or sequential."""
    module = _load_checklist()
    kept = {"name": "Kept", "passed": True, "skipped": False}
    tasks = [
        ("skipped", lambda: None),
        ("kept", lambda: kept),
        ("also skipped", lambda: None),
    ]

    for sequential in (True, False):
        assert module.run_check_batch(tasks, sequential=sequential) == [kept]


def test_run_check_batch_matches_the_sequential_run(capsys) -> None:
    """Same results and same summary in both modes, including a failing gate."""
    module = _load_checklist()

    def task(name: str, passed: bool):
        def run() -> dict:
            module.print_success(name)
            return {"name": name, "passed": passed, "skipped": False}

        return run

    tasks = [
        ("first", task("first", True)),
        ("second", task("second", False)),
        ("third", task("third", True)),
    ]

    sequential_results = module.run_check_batch(tasks, sequential=True)
    sequential_out = capsys.readouterr().out
    parallel_results = module.run_check_batch(tasks, sequential=False)
    parallel_out = capsys.readouterr().out

    assert parallel_out == sequential_out
    assert [result["name"] for result in parallel_results] == [
        result["name"] for result in sequential_results
    ]

    module.print_summary(sequential_results)
    sequential_summary = capsys.readouterr().out
    module.print_summary(parallel_results)
    parallel_summary = capsys.readouterr().out

    assert parallel_summary == sequential_summary
    assert module.print_summary(parallel_results) is False


def test_run_check_batch_reraises_after_every_task_ran(capsys) -> None:
    """A raising gate must not cancel the others: join is ALL, then re-raise."""
    module = _load_checklist()
    ran: list[str] = []

    def exploding() -> dict:
        ran.append("exploding")
        raise RuntimeError("gate exploded")

    def survivor() -> dict:
        ran.append("survivor")
        module.print_success("survivor line")
        return {"name": "Survivor", "passed": True, "skipped": False}

    with pytest.raises(RuntimeError, match="gate exploded"):
        module.run_check_batch([("exploding", exploding), ("survivor", survivor)])

    assert sorted(ran) == ["exploding", "survivor"]
    assert getattr(module._THREAD_LOG, "lines", None) is None
    assert "survivor line" in capsys.readouterr().out


def test_pytest_parallel_args_uses_xdist_when_available(monkeypatch) -> None:
    module = _load_checklist()
    monkeypatch.setattr(
        module.importlib.util,
        "find_spec",
        lambda name: object() if name == "xdist" else None,
    )

    assert module._pytest_parallel_args() == ["-n", "auto", "--dist", "loadfile"]


def test_pytest_parallel_args_is_empty_without_xdist(monkeypatch) -> None:
    module = _load_checklist()
    monkeypatch.setattr(module.importlib.util, "find_spec", lambda name: None)

    assert module._pytest_parallel_args() == []


def _direct_pytest_command(module, tmp_path, monkeypatch) -> list[str]:
    """Run main() far enough to capture the direct Pytest run_check command."""
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "test_x.py").write_text("", encoding="utf-8")
    seen: list[list[str]] = []

    def fake_run_check(name, command, timeout=120, required=True):
        if name == "Pytest":
            seen.append(command)
        return {
            "name": name,
            "passed": True,
            "output": "",
            "stderr": "",
            "skipped": False,
        }

    monkeypatch.setattr(module, "ensure_mirrors", lambda path: None)
    monkeypatch.setattr(module, "run_check_batch", lambda tasks, sequential=False: [])
    monkeypatch.setattr(module, "run_check", fake_run_check)
    monkeypatch.setattr(module, "coverage_ratchet_check", lambda *a, **k: None)
    monkeypatch.setattr(module, "runtime_contract_check", lambda path: None)
    monkeypatch.setattr(module, "print_summary", lambda results: True)
    monkeypatch.setattr(sys, "argv", ["checklist.py", str(tmp_path)])
    with pytest.raises(SystemExit):
        module.main()
    assert len(seen) == 1
    return seen[0]


def test_the_direct_pytest_command_receives_the_flags_when_xdist_is_available(
    tmp_path, monkeypatch
) -> None:
    """A project the ratchet does not cover runs pytest with xdist when it is installed."""
    module = _load_checklist()
    monkeypatch.setattr(
        module.importlib.util,
        "find_spec",
        lambda name: object() if name == "xdist" else None,
    )

    command = _direct_pytest_command(module, tmp_path, monkeypatch)

    assert command[:4] == [sys.executable, "-m", "pytest", str(tmp_path / "tools")]
    assert command[-4:] == ["-n", "auto", "--dist", "loadfile"]


def test_the_direct_pytest_command_omits_the_flags_without_xdist(
    tmp_path, monkeypatch
) -> None:
    module = _load_checklist()
    monkeypatch.setattr(module.importlib.util, "find_spec", lambda name: None)

    command = _direct_pytest_command(module, tmp_path, monkeypatch)

    assert command[:4] == [sys.executable, "-m", "pytest", str(tmp_path / "tools")]
    assert "-n" not in command
    assert "--dist" not in command


# ── ascii fallback and error branches ───────────────────────────────────────


def test_ascii_stdout_falls_back_to_word_symbols(monkeypatch) -> None:
    class _AsciiStdout:
        encoding = "ascii"

    monkeypatch.setattr(sys, "stdout", _AsciiStdout())
    module = _load_checklist()
    assert module.SYM_OK == "PASS"
    assert module.SYM_BAD == "FAIL"
    assert module.SYM_WARN == "SKIP"


def test_runtime_contract_passes_without_advisory_marker(tmp_path, monkeypatch):
    module = _load_checklist()
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "runtime_probe.py").write_text("", encoding="utf-8")
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts" / "feature-map.json").write_text("{}", encoding="utf-8")
    passed = {
        "name": "Runtime Contract",
        "passed": True,
        "output": "ok",
        "stderr": "",
        "skipped": False,
    }
    monkeypatch.setattr(module, "run_check", lambda *a, **k: passed)
    assert module.runtime_contract_check(tmp_path) is passed


def test_run_check_handles_timeout(monkeypatch):
    module = _load_checklist()

    def timeout(*_a, **_k):
        raise module.subprocess.TimeoutExpired(cmd=["x"], timeout=1)

    monkeypatch.setattr(module.subprocess, "run", timeout)
    result = module.run_check("Slow", ["x"])
    assert result["passed"] is False
    assert result["name"] == "Slow"


def test_print_summary_returns_true_when_everything_passes(capsys):
    module = _load_checklist()
    assert module.print_summary([{"name": "ok", "passed": True, "skipped": False}])
    assert "All checks PASSED" in capsys.readouterr().out


def test_stdlib_only_check_runs_the_shipped_script(tmp_path, monkeypatch):
    module = _load_checklist()
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "check_stdlib_only.py").write_text("", encoding="utf-8")
    seen: list[list[str]] = []
    monkeypatch.setattr(
        module, "run_check", lambda name, cmd, timeout=120: seen.append(cmd) or {}
    )
    module.stdlib_only_check(tmp_path)
    assert seen == [
        [sys.executable, str(tools / "check_stdlib_only.py"), str(tmp_path)]
    ]


def test_text_hygiene_and_bypass_claims_checks(tmp_path, monkeypatch):
    module = _load_checklist()
    assert module.text_hygiene_check(tmp_path)["skipped"] is True
    assert module.bypass_claims_check(tmp_path)["skipped"] is True

    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "check_text_hygiene.py").write_text("", encoding="utf-8")
    (tools / "check_bypass_claims.py").write_text("", encoding="utf-8")
    result = {"name": "x", "passed": True, "output": "", "skipped": False}
    monkeypatch.setattr(module, "run_check", lambda *a, **k: result)
    assert module.text_hygiene_check(tmp_path) is result
    assert module.bypass_claims_check(tmp_path) is result


def _patch_main_helpers(module, monkeypatch, *, coverage, runtime):
    def fake_run_check(name, command, timeout=120, required=True):
        return {
            "name": name,
            "passed": True,
            "output": "",
            "stderr": "",
            "skipped": False,
        }

    run_results = []

    def fake_batch(tasks, sequential=False):
        results = []
        for _name, fn in tasks:
            value = fn()
            if value is not None:
                results.append(value)
        run_results.extend(results)
        return results

    for helper, name in (
        ("ruff_step", "Ruff Linter"),
        ("harness_fingerprint_check", "Harness Fingerprint"),
        ("boundary_audit_check", "Boundary Audit"),
        ("stdlib_only_check", "Stdlib Only"),
        ("model_catalog_check", "Model Catalog"),
        ("text_hygiene_check", "Text Hygiene"),
        ("bypass_claims_check", "Bypass Claims"),
        ("schema_validation_check", "Validate Schemas"),
        ("guard_hook_syntax_check", "Guard Hook Syntax"),
        ("no_skips_check", "No-Skips Policy"),
    ):
        monkeypatch.setattr(
            module,
            helper,
            lambda *a, _name=name, **k: {
                "name": _name,
                "passed": True,
                "output": "",
                "stderr": "",
                "skipped": False,
            },
        )
    monkeypatch.setattr(module, "ensure_mirrors", lambda path: None)
    monkeypatch.setattr(module, "run_check", fake_run_check)
    monkeypatch.setattr(module, "run_check_batch", fake_batch)
    monkeypatch.setattr(module, "coverage_ratchet_check", coverage)
    monkeypatch.setattr(module, "runtime_contract_check", runtime)
    monkeypatch.setattr(module, "print_summary", lambda results: True)
    return run_results


def test_main_dry_project_covers_all_gates(tmp_path, monkeypatch, capsys):
    module = _load_checklist()
    _patch_main_helpers(
        module,
        monkeypatch,
        coverage=lambda *a, **k: {
            "name": "Coverage Ratchet",
            "passed": True,
            "skipped": False,
        },
        runtime=lambda path: {
            "name": "Runtime Contract",
            "passed": True,
            "skipped": False,
        },
    )
    monkeypatch.setattr(sys, "argv", ["checklist.py", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "security_scan.py not found" in out
    assert "No tools/ test suite found" in out
    assert "No package.json found" in out


def test_main_project_with_all_scripts_and_npm(tmp_path, monkeypatch, capsys):
    module = _load_checklist()
    scripts = tmp_path / ".github" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "security_scan.py").write_text("", encoding="utf-8")
    (scripts / "eval_harness.py").write_text("", encoding="utf-8")
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "test_x.py").write_text("", encoding="utf-8")
    (tools / "config").mkdir()
    (tools / "coverage_gate.py").write_text("", encoding="utf-8")
    (tools / "config" / "coverage-budget.json").write_text("{}", encoding="utf-8")

    _patch_main_helpers(
        module,
        monkeypatch,
        coverage=lambda *a, **k: {
            "name": "Coverage Ratchet",
            "passed": True,
            "skipped": False,
        },
        runtime=lambda path: {
            "name": "Runtime Contract",
            "passed": True,
            "skipped": False,
        },
    )
    monkeypatch.setattr(sys, "argv", ["checklist.py", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "not repeated here" in out


def test_main_affected_flags_and_missing_project(tmp_path, monkeypatch, capsys):
    module = _load_checklist()
    monkeypatch.setattr(sys, "argv", ["checklist.py", ".", "--affected", "--full"])
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 2
    assert "mutually exclusive" in capsys.readouterr().out

    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(sys, "argv", ["checklist.py", ".", "--affected"])
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 2
    assert "CI=true" in capsys.readouterr().out
    monkeypatch.delenv("CI")

    missing = tmp_path / "does-not-exist"
    monkeypatch.setattr(sys, "argv", ["checklist.py", str(missing)])
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 1
    assert "does not exist" in capsys.readouterr().out
