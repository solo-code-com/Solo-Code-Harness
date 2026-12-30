#!/usr/bin/env python3
"""The governance-only deploy profile: what it ships, and that it runs.

Deploying the whole harness into a finance project drags 53 skills and three
engine mirrors the project never asked for. This profile ships the gate and the
checklist and nothing else, so the smoke test is behavioural rather than a file
count: every subcommand is executed against the deployed tree.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "tools" / "deploy.py"

#: Every path the profile promises to ship, relative to the target.
WHITELIST = (
    ".github/scripts/boundary_audit.py",
    ".github/scripts/check_skips.py",
    ".github/scripts/checklist.py",
    ".github/scripts/security_scan.py",
    ".pre-commit-config.yaml",
    "tools/__init__.py",
    "tools/_common.py",
    "tools/config/historical-docs.txt",
    "tools/config/review-policy.json",
    "tools/control_paths.py",
    "tools/gov_gate.py",
    "tools/guard_hook.py",
    "tools/guard_rules.py",
    "tools/decision_check.py",
    "tools/protected_state.py",
    "tools/review_check.py",
    "tools/review_pack.py",
    "tools/review_receipt.py",
    "tools/runtime_probe.py",
    "tools/tier_gate.py",
    "tools/validate_schemas.py",
    "tools/workspace_snapshot.py",
)

#: Directories the full deploy creates and this profile must not.
FORBIDDEN_DIRS = (".kilo", ".gemini", ".opencode", ".agents", ".contracts")


def _git(target: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(target), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
    )


def _fresh_repo(tmp_path: Path) -> Path:
    """A git repo with one commit, so HEAD exists and status is meaningful."""
    target = tmp_path / "target"
    target.mkdir()
    subprocess.run(["git", "init", "-q", str(target)], check=True, capture_output=True)
    (target / "README.md").write_text("t\n", encoding="utf-8")
    _git(target, "add", "-A")
    _git(target, "commit", "-qm", "init")
    return target


def _deploy(target: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(DEPLOY),
            "deploy",
            str(target),
            "--profile",
            "governance-only",
            "--yes",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(ROOT),
        check=False,
    )


def _gate(target: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(target / "tools" / "gov_gate.py"), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(target),
        check=False,
    )


def _with_executor_off(target: Path) -> None:
    """The gate defaults to ON when the toggle is absent, so turn it off."""
    state = target / ".solocode"
    state.mkdir(exist_ok=True)
    (state / "executor-mode").write_text("off", encoding="utf-8")


@pytest.fixture(scope="module")
def deployed(tmp_path_factory: pytest.TempPathFactory) -> Path:
    target = _fresh_repo(tmp_path_factory.mktemp("governance-profile"))
    result = _deploy(target)
    assert result.returncode == 0, result.stderr
    return target


def test_every_whitelisted_file_lands(deployed: Path) -> None:
    missing = [rel for rel in WHITELIST if not (deployed / rel).is_file()]
    assert missing == []


@pytest.mark.parametrize("name", FORBIDDEN_DIRS)
def test_no_engine_directory_is_shipped(deployed: Path, name: str) -> None:
    assert not (deployed / name).exists(), name


@pytest.mark.parametrize(
    "name", ["agent.yaml", "AGENTS.md", "opencode.json", "kilo.jsonc"]
)
def test_no_rulebook_or_engine_root_file_is_shipped(deployed: Path, name: str) -> None:
    assert not (deployed / name).exists(), name


def test_nothing_outside_the_whitelist_lands(deployed: Path) -> None:
    shipped = {
        path.relative_to(deployed).as_posix()
        for path in deployed.rglob("*")
        if path.is_file() and ".git/" not in path.relative_to(deployed).as_posix()
    }
    allowed = set(WHITELIST) | {".harness.lock", "README.md", ".gitignore"}
    assert shipped - allowed == set()


def test_status_runs_in_the_deployed_tree(deployed: Path) -> None:
    result = _gate(deployed, "status", "--json")

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert sorted(payload) == ["code", "details", "gate", "ok", "summary"]


def test_check_write_still_refuses_a_control_path(deployed: Path) -> None:
    result = _gate(deployed, "check-write", "tools/gov_gate.py", "--json")

    assert result.returncode == 4
    assert json.loads(result.stdout)["details"]["violations"] == ["tools/gov_gate.py"]


def test_check_write_allows_business_code_with_executor_off(deployed: Path) -> None:
    _with_executor_off(deployed)

    result = _gate(deployed, "check-write", "docs/x.md", "--json")

    assert result.returncode == 0, result.stdout


def test_verify_full_runs_without_a_missing_module(deployed: Path) -> None:
    result = _gate(deployed, "verify", "--full", "--json")

    assert result.returncode in (0, 4), result.stdout
    output = json.loads(result.stdout)["details"]["output"]
    assert "ModuleNotFoundError" not in output
    assert "No module named" not in output


def test_record_single_shot_writes_a_receipt(deployed: Path) -> None:
    answer = deployed / "answer.md"
    answer.write_text(
        "| # | Claim | Verdict | Evidence |\n"
        "|---|---|---|---|\n"
        "| 1 | x | PASS | y |\n\n"
        "VERDICT: PASS\nHigh: 0 / Medium: 0\n\nNo findings.\n",
        encoding="utf-8",
    )

    result = _gate(
        deployed,
        "record-single-shot",
        str(answer),
        "--reviewer",
        "t",
        "--model",
        "t",
        "--json",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert list((deployed / ".solocode" / "reviews").glob("*.json"))


def test_default_deploy_is_unchanged() -> None:
    """`--profile` must default to None, or every existing deploy changes shape."""
    result = subprocess.run(
        [sys.executable, str(DEPLOY), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )

    assert "--profile {governance-only,zipapp}" in result.stdout
    source = (ROOT / "tools" / "deploy.py").read_text(encoding="utf-8")
    assert 'add_argument(\n        "--profile"' in source or '"--profile"' in source
    assert 'choices=["governance-only", "zipapp"]' in source
    assert "default=None" in source


# --- in-process coverage of the profile itself ---------------------------------
#
# The tests above drive the real CLI in a subprocess, which is the honest smoke
# test but contributes no line coverage to deploy.py. These call the functions
# directly so the ratchet sees the new branch.


def test_deploy_forwards_the_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A `governance-only` run reaches deploy_governance_only, not the full path."""
    import tools.deploy as deploy_module

    seen: dict[str, object] = {}

    def fake_profile(target: Path, dry_run: bool) -> int:
        seen["target"] = target
        seen["dry_run"] = dry_run
        return 0

    monkeypatch.setattr(deploy_module, "deploy_governance_only", fake_profile)
    monkeypatch.setattr(deploy_module, "_confirm_unsafe_deploy", lambda *a, **k: True)
    target = tmp_path / "t"
    target.mkdir()

    assert deploy_module.deploy(str(target), profile="governance-only") == 0
    assert seen["dry_run"] is False


def test_deploy_governance_only_fails_on_a_missing_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A whitelisted file that does not exist must fail before anything is written."""
    import tools.deploy as deploy_module

    monkeypatch.setattr(
        deploy_module, "GOVERNANCE_PROFILE_FILES", ("tools/definitely-not-here.py",)
    )
    target = tmp_path / "target"
    target.mkdir()

    assert deploy_module.deploy_governance_only(target, dry_run=False) != 0
    assert not (target / "tools").exists()
    assert "missing" in capsys.readouterr().out.lower()


def test_deploy_governance_only_dry_run_writes_nothing(tmp_path: Path) -> None:
    """`--dry-run` lists the plan and leaves the target untouched."""
    import tools.deploy as deploy_module

    target = tmp_path / "target"
    target.mkdir()

    assert deploy_module.deploy_governance_only(target, dry_run=True) == 0
    assert list(target.iterdir()) == []


def test_the_parser_defaults_profile_to_none() -> None:
    """No `--profile` means the original deploy path, byte for byte."""
    import tools.deploy as deploy_module

    assert deploy_module.build_parser().parse_args([]).profile is None


def test_scaffold_refuses_a_profile(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scaffold builds a new project; a profile trims an existing one."""
    import tools.deploy as deploy_module

    target = tmp_path / "fresh"
    monkeypatch.setattr(
        sys,
        "argv",
        ["deploy.py", "scaffold", str(target), "--profile", "governance-only"],
    )

    code = deploy_module.main()

    assert code == 2
    assert "--profile applies to deploy mode" in capsys.readouterr().out
    assert not target.exists()
