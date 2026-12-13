#!/usr/bin/env python3
"""Governance gate facade tests.

Pin `tools/gov_gate.py`: each of the four subcommands returns the documented
exit code, every `--json` call emits exactly the five-key envelope, a missing
`--reviewer`/`--model` writes nothing, and importing the module alone does not
pull in the review chain (the check-write budget depends on that).

Each test builds its own throwaway git repository, so the receipt path is
measured against a real index instead of a stubbed change set.

Usage:
    python -m pytest tools/test_gov_gate.py -q
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools import gov_gate, runtime_probe

ROOT = Path(__file__).resolve().parent.parent

FIVE_KEYS = {"ok", "code", "gate", "summary", "details"}

POLICY = {
    "min_changed_files": 5,
    "min_changed_lines": 120,
    "receipt_dir": ".solocode/reviews",
}

#: A usable single-shot answer: a stated verdict, one non-UNVERIFIED table row,
#: and the literal "No findings." block review_check accepts.
CLEAN_ANSWER = (
    "VERDICT: PASS\n\n"
    "| # | Severity | Verdict | Note |\n"
    "| --- | --- | --- | --- |\n"
    "| 1 | none | VERIFIED | no issues found |\n\n"
    "No findings.\n"
)


def _git(root: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    )


def _set_executor(root: Path, value: str) -> None:
    """Write the per-machine toggle; "off" disables, anything else keeps it on."""
    state = root / ".solocode" / "executor-mode"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(value + "\n", encoding="utf-8")


def _repo(tmp_path: Path, tier: str = "public", executor: str = "off") -> Path:
    """A git repository with a review policy, a tier marker and a toggle."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "tests@example.com")
    _git(root, "config", "user.name", "Gov Gate Tests")

    (root / "README.md").write_text("baseline\n", encoding="utf-8")
    config = root / "tools" / "config"
    config.mkdir(parents=True)
    (config / "review-policy.json").write_text(json.dumps(POLICY), encoding="utf-8")
    _git(root, "add", "README.md", "tools/config/review-policy.json")
    _git(root, "commit", "-q", "-m", "baseline")

    (root / ".harness-tier").write_text(tier + "\n", encoding="utf-8")
    _set_executor(root, executor)
    return root


def _run(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, dict]:
    """Run main(), then read back the single JSON line it printed."""
    code = gov_gate.main(argv)
    payload = json.loads(capsys.readouterr().out)
    return code, payload


def _commit_test(root: Path, rel: str = "tests/test_existing.py") -> None:
    """Commit a test file, so `rel` exists on HEAD rather than in the work tree."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _git(root, "add", rel)
    _git(root, "commit", "-q", "-m", "add a test")


# --- check-write -------------------------------------------------------------


def test_a_control_path_is_refused(tmp_path: Path) -> None:
    """A path under tools/ is fencing the worker must not edit."""
    root = _repo(tmp_path)

    payload = gov_gate.check_write(["tools/guard_hook.py"], root)

    assert payload["code"] == 4
    assert payload["details"]["violations"] == ["tools/guard_hook.py"]


def test_a_harmless_path_passes(tmp_path: Path) -> None:
    """public tier and executor mode off: a document is writable."""
    root = _repo(tmp_path, tier="public", executor="off")

    payload = gov_gate.check_write(["docs/x.md"], root)

    assert payload["code"] == 0
    assert payload["details"] == {
        "checked": 1,
        "tier": "public",
        "executor_mode": False,
    }


def test_a_protected_path_is_refused(tmp_path: Path) -> None:
    """AGENTS.md is protected state; the gate reports it, never allows it."""
    root = _repo(tmp_path)

    payload = gov_gate.check_write(["AGENTS.md"], root)

    assert payload["code"] == 4
    assert "AGENTS.md" in json.dumps(payload["details"])


def test_a_gate_path_is_refused_as_protected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The protected-path rule stands on its own, not only behind control paths."""
    from tools import control_paths

    monkeypatch.setattr(control_paths, "violations_in", lambda paths: [])
    root = _repo(tmp_path)

    payload = gov_gate.check_write(["tools/guard_hook.py"], root)

    assert payload["code"] == 4
    assert payload["details"]["protected"] == ["tools/guard_hook.py"]


def test_client_tier_does_not_block_a_business_write(tmp_path: Path) -> None:
    """A client project is where this gate runs, so its writes must pass.

    Keeping client data away from an outside provider is tier_gate's job; a
    check-write gate that refused every write in a client repo would be useless
    in exactly the projects it is deployed into.
    """
    root = _repo(tmp_path, tier="client")

    payload = gov_gate.check_write(["src/app.py"], root)

    assert payload["code"] == 0
    assert payload["details"]["tier"] == "client"


def test_executor_mode_blocks(tmp_path: Path) -> None:
    """An orchestrator in executor mode must delegate the write."""
    root = _repo(tmp_path, tier="public", executor="on")

    payload = gov_gate.check_write(["docs/x.md"], root)

    assert payload["code"] == 4
    assert payload["details"]["executor_mode"] is True


# --- path normalisation: the ways a caller names the same file -----------------


@pytest.mark.parametrize(
    "spelling",
    [
        "AGENTS.md",
        "././AGENTS.md",
        "sub/../AGENTS.md",
        "tools/../AGENTS.md",
    ],
)
def test_a_protected_path_cannot_be_spelled_around(
    tmp_path: Path, spelling: str
) -> None:
    """Dot-noise and in-repo traversal reach the same file, so they must block."""
    root = _repo(tmp_path, tier="public", executor="off")

    payload = gov_gate.check_write([spelling], root)

    assert payload["code"] == 4, spelling


def test_an_absolute_path_inside_the_root_is_resolved(tmp_path: Path) -> None:
    """`<root>/AGENTS.md` is `AGENTS.md`; it must not slip past the check."""
    root = _repo(tmp_path, tier="public", executor="off")

    payload = gov_gate.check_write([str(root / "AGENTS.md")], root)

    assert payload["code"] == 4
    assert payload["details"]["violations"] == ["AGENTS.md"]


@pytest.mark.parametrize("spelling", ["../outside.txt", "sub/../../etc/passwd"])
def test_a_path_escaping_the_root_is_refused(tmp_path: Path, spelling: str) -> None:
    """A path outside the workspace is refused before any rule is consulted."""
    root = _repo(tmp_path, tier="public", executor="off")

    payload = gov_gate.check_write([spelling], root)

    assert payload["code"] == 4
    assert payload["details"]["escaped"] == [spelling]


def test_the_tier_marker_is_gated_in_any_case(tmp_path: Path) -> None:
    """`.harness-tier` decides every downstream rule, so no spelling passes."""
    root = _repo(tmp_path, tier="public", executor="off")

    lower = gov_gate.check_write([".harness-tier"], root)
    upper = gov_gate.check_write([".HARNESS-TIER"], root)

    assert lower["code"] == 4
    assert upper["code"] == 4


# --- existing-test protection: opt-in, so the default path pays nothing -------


def test_an_existing_test_passes_without_the_flag(tmp_path: Path) -> None:
    """Off by default: the flag is what turns the git call on."""
    root = _repo(tmp_path)
    _commit_test(root)

    payload = gov_gate.check_write(["tests/test_existing.py"], root)

    assert payload["code"] == 0


def test_an_existing_test_is_refused_with_the_flag(tmp_path: Path) -> None:
    """A test already on HEAD is refused: weakening it is the failure mode."""
    root = _repo(tmp_path)
    _commit_test(root)

    payload = gov_gate.check_write(
        ["tests/test_existing.py"], root, protect_existing_tests=True
    )

    assert payload["code"] == 4
    assert payload["details"]["existing_tests"] == ["tests/test_existing.py"]
    assert payload["details"]["base_ref"] == "HEAD"


def test_a_brand_new_test_passes_with_the_flag(tmp_path: Path) -> None:
    """A test file absent from HEAD is new work, so the flag must allow it."""
    root = _repo(tmp_path)
    _commit_test(root)

    payload = gov_gate.check_write(
        ["tests/test_brand_new.py"], root, protect_existing_tests=True
    )

    assert payload["code"] == 0


# --- verify ------------------------------------------------------------------


def test_verify_rejects_both_modes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--affected and --full cannot be combined; nothing runs."""
    root = _repo(tmp_path)

    code, payload = _run(
        capsys,
        ["verify", "--affected", "--full", "--root", str(root), "--json"],
    )

    assert code == 2
    assert payload["code"] == 2


def test_verify_rejects_neither_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A verify call must state which gate it wants; the default is not assumed."""
    root = _repo(tmp_path)

    code, payload = _run(capsys, ["verify", "--root", str(root), "--json"])

    assert code == 2
    assert payload["code"] == 2


# --- record-single-shot ------------------------------------------------------


@pytest.mark.parametrize(
    "flags",
    [["--model", "reviewer-model"], ["--reviewer", "a-reviewer"]],
)
def test_record_requires_both_names(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    """Either name missing is exit 2, and no receipt directory is created."""
    root = _repo(tmp_path)
    answer = tmp_path / "answer.md"
    answer.write_text(CLEAN_ANSWER, encoding="utf-8")

    code, payload = _run(
        capsys,
        ["record-single-shot", str(answer), *flags, "--root", str(root), "--json"],
    )

    assert code == 2
    assert "--reviewer" in payload["summary"]
    assert "--model" in payload["summary"]
    assert "required" in payload["summary"]
    assert not (root / ".solocode" / "reviews").exists()


def test_record_writes_a_receipt_for_a_usable_answer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A PASS answer with "No findings." is recorded and the file exists."""
    root = _repo(tmp_path)
    answer = tmp_path / "answer.md"
    answer.write_text(CLEAN_ANSWER, encoding="utf-8")

    code, payload = _run(
        capsys,
        [
            "record-single-shot",
            str(answer),
            "--reviewer",
            "gemini",
            "--model",
            "gemini-4-hydrogen-high",
            "--root",
            str(root),
            "--json",
        ],
    )

    assert code == 0
    receipt = Path(str(payload["details"]["receipt"]))
    assert receipt.is_file()
    stored = json.loads(receipt.read_text(encoding="utf-8"))
    assert stored["reviewer"] == "gemini"
    assert stored["model"] == "gemini-4-hydrogen-high"


def test_record_rejects_an_answer_without_a_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No VERDICT line is an unusable answer (exit 3) and writes no receipt."""
    root = _repo(tmp_path)
    answer = tmp_path / "answer.md"
    answer.write_text("No findings.\n", encoding="utf-8")

    code, payload = _run(
        capsys,
        [
            "record-single-shot",
            str(answer),
            "--reviewer",
            "gemini",
            "--model",
            "gemini-4-hydrogen-high",
            "--root",
            str(root),
            "--json",
        ],
    )

    assert code == 3
    assert payload["summary"] == "verdict unusable"
    assert not (root / ".solocode" / "reviews").exists()


# --- status ------------------------------------------------------------------


def test_status_reports_the_four_fields(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Status is informational: exit 0 with tier, mode, receipt and staged count."""
    root = _repo(tmp_path, tier="personal", executor="off")

    code, payload = _run(capsys, ["status", "--root", str(root), "--json"])

    assert code == 0
    details = payload["details"]
    assert details["tier"] == "personal"
    assert details["executor_mode"] is False
    # The default path is the fast one: it counts receipt files instead of paying
    # for review_receipt.verify's three git calls.
    assert set(details["receipt"]) == {"present", "verified"}
    assert details["receipt"]["present"] == 0
    assert details["staged"] == 0


def test_status_deep_reports_the_real_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--deep` opts into review_receipt.verify's three-key decision."""
    root = _repo(tmp_path, tier="personal", executor="off")

    code, payload = _run(capsys, ["status", "--root", str(root), "--deep", "--json"])

    assert code == 0
    receipt = payload["details"]["receipt"]
    assert set(receipt) == {"required", "exit_code", "tree_hash"}


# --- runtime evidence block --------------------------------------------------


def test_runtime_block_none_without_feature_map(tmp_path: Path) -> None:
    assert gov_gate._runtime_block(tmp_path) is None


def test_runtime_block_none_in_advisory_mode(tmp_path: Path) -> None:
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts" / "feature-map.json").write_text("{}", encoding="utf-8")
    assert gov_gate._runtime_block(tmp_path) is None


def test_runtime_block_enforce_without_report_is_code_5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts" / "feature-map.json").write_text("{}", encoding="utf-8")
    cfg = tmp_path / "tools" / "config" / "runtime-gate.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('{"mode": "enforce"}', encoding="utf-8")
    monkeypatch.setattr(runtime_probe, "current_index_tree", lambda *a, **k: "abc123")
    blocked = gov_gate._runtime_block(tmp_path)
    assert blocked is not None and blocked["code"] == 5


def test_runtime_block_enforce_with_report_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts" / "feature-map.json").write_text("{}", encoding="utf-8")
    cfg = tmp_path / "tools" / "config" / "runtime-gate.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('{"mode": "enforce"}', encoding="utf-8")
    report_dir = tmp_path / ".solocode" / "runtime"
    report_dir.mkdir(parents=True)
    (report_dir / "abc123.json").write_text(
        '{"schema": 1, "index_tree": "abc123", "summary": {"ok": true}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime_probe, "current_index_tree", lambda *a, **k: "abc123")
    assert gov_gate._runtime_block(tmp_path) is None


def test_runtime_block_enforce_unreadable_index_is_code_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts" / "feature-map.json").write_text("{}", encoding="utf-8")
    cfg = tmp_path / "tools" / "config" / "runtime-gate.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('{"mode": "enforce"}', encoding="utf-8")

    def _boom(*a, **k):
        raise RuntimeError("no git")

    monkeypatch.setattr(runtime_probe, "current_index_tree", _boom)
    blocked = gov_gate._runtime_block(tmp_path)
    assert blocked is not None and blocked["code"] == 2


# --- envelope contract -------------------------------------------------------


def test_every_subcommand_emits_the_five_key_envelope(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One shape across four subcommands: extra or missing keys are drift."""
    root = _repo(tmp_path)
    answer = tmp_path / "answer.md"
    answer.write_text(CLEAN_ANSWER, encoding="utf-8")

    invocations = [
        ["check-write", "docs/x.md", "--root", str(root), "--json"],
        ["verify", "--root", str(root), "--json"],
        ["record-single-shot", str(answer), "--root", str(root), "--json"],
        ["status", "--root", str(root), "--json"],
    ]

    for argv in invocations:
        code, payload = _run(capsys, argv)
        assert set(payload) == FIVE_KEYS
        assert payload["ok"] is (code == 0)
        assert payload["code"] == code
        assert payload["gate"] == argv[0]


# --- import budget -----------------------------------------------------------


def test_importing_gov_gate_does_not_import_review_receipt() -> None:
    """The 30 ms check-write budget depends on the review chain staying out."""
    code = "import sys\nimport tools.gov_gate\nprint('review_receipt' in sys.modules)\n"

    proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "False"


if __name__ == "__main__":
    sys.exit("Run with: python -m pytest tools/test_gov_gate.py -q")
