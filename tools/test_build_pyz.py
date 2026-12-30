#!/usr/bin/env python3
"""Tests for tools/build_pyz.py, tools/__main__.py, read_package_config, and zipapp deploy."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import _common, build_pyz, deploy  # noqa: E402


def _isolated_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}


def _run_pyz(archive: Path, cwd: Path, args: list[str], stdin_text: str | None = None):
    return subprocess.run(
        [sys.executable, str(archive), *args],
        cwd=cwd,
        env=_isolated_env(),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def test_read_package_config_from_disk_and_rejects_traversal():
    raw = _common.read_package_config("model-pricing.json")
    data = json.loads(raw)
    assert "models" in data

    with pytest.raises(ValueError, match="invalid config filename"):
        _common.read_package_config("../AGENTS.md")
    with pytest.raises(FileNotFoundError):
        _common.read_package_config("definitely-missing-config.json")


def test_build_pyz_under_budget_and_runs_isolated(tmp_path: Path):
    archive = tmp_path / "dist" / "solocode.pyz"
    meta = build_pyz.build_pyz(output=archive)
    assert archive.is_file()
    assert meta["size_bytes"] < build_pyz.MAX_SIZE_BYTES
    assert meta["tool_modules"] >= 10
    assert meta["config_files"] >= 1
    assert meta["github_scripts"] == 4

    ok, errors = build_pyz.check_pyz(archive)
    assert ok, errors

    run_dir = tmp_path / "sandbox"
    run_dir.mkdir()

    help_proc = _run_pyz(archive, run_dir, ["--help"])
    assert help_proc.returncode == 0
    assert "usage: solocode.pyz" in help_proc.stdout
    for cmd in ("guard", "post-run", "restore", "router", "log-miner", "version"):
        assert cmd in help_proc.stdout

    ver_proc = _run_pyz(archive, run_dir, ["version"])
    assert ver_proc.returncode == 0
    assert ver_proc.stdout.startswith("solocode ")

    unknown_proc = _run_pyz(archive, run_dir, ["no-such-cmd"])
    assert unknown_proc.returncode == 2
    assert "unknown command" in unknown_proc.stderr

    bad_guard = _run_pyz(
        archive,
        run_dir,
        ["guard"],
        stdin_text=json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "rm -rf /"}}
        ),
    )
    assert bad_guard.returncode == 2

    ok_guard = _run_pyz(
        archive,
        run_dir,
        ["guard"],
        stdin_text=json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "git status"}}
        ),
    )
    assert ok_guard.returncode == 0

    for sub in ("restore", "post-run", "router"):
        proc = _run_pyz(archive, run_dir, [sub, "--help"])
        assert proc.returncode == 0, f"{sub} failed: {proc.stderr}"

    cfg_proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                f"import sys; sys.path.insert(0, {str(archive)!r}); "
                "from tools._common import read_package_config; "
                "from tools import meter; "
                "assert len(read_package_config('model-pricing.json')) > 0; "
                "assert len(meter.load_pricing()) > 0; "
                "print('OK')"
            ),
        ],
        cwd=run_dir,
        env=_isolated_env(),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert cfg_proc.returncode == 0, cfg_proc.stderr
    assert cfg_proc.stdout.strip() == "OK"

    router_proc = _run_pyz(archive, run_dir, ["router", "fix login", "--dry-run"])
    assert router_proc.returncode == 0, router_proc.stderr
    assert "model-roles:unreadable" not in router_proc.stdout
    assert (run_dir / ".solocode" / "route-decisions.jsonl").is_file()


def test_log_miner_loads_pricing_from_pyz_without_target_config(tmp_path: Path):
    archive = tmp_path / "dist" / "solocode.pyz"
    build_pyz.build_pyz(output=archive)

    proj = tmp_path / "no-config-proj"
    sc = proj / ".solocode"
    sc.mkdir(parents=True)
    assert not (proj / "tools" / "config").exists()
    (sc / "opencode-usage.jsonl").write_text(
        json.dumps(
            {
                "model": "openai/gpt-6.1-sol",
                "elapsed_s": 4.2,
                "prompt_chars": 200,
                "usage": {
                    "input": 10000,
                    "output": 2000,
                    "reasoning": 0,
                    "cache": {"read": 0, "write": 0},
                },
                "error": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    mine_proc = _run_pyz(
        archive, proj, ["log-miner", "--root", str(proj), "--json", "-"]
    )
    assert mine_proc.returncode == 0, mine_proc.stderr
    report = json.loads(mine_proc.stdout)
    assert report["total_runs"] == 1
    assert report["tokens"]["unpriced_runs"] == 0
    assert report["tokens"]["estimated_cost_usd"] > 0

    direct_proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                f"import json, pathlib, sys; sys.path.insert(0, {str(archive)!r}); "
                "from tools import log_miner; "
                f"r = log_miner.mine(pathlib.Path({str(proj)!r})); "
                "print(json.dumps({'unpriced': r['tokens']['unpriced_runs'], "
                "'cost': r['tokens']['estimated_cost_usd']}))"
            ),
        ],
        cwd=proj,
        env=_isolated_env(),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert direct_proc.returncode == 0, direct_proc.stderr
    direct = json.loads(direct_proc.stdout)
    assert direct["unpriced"] == 0
    assert direct["cost"] > 0


def test_build_pyz_cli_check_and_missing_archive(tmp_path: Path, capsys):
    archive = tmp_path / "cli" / "solocode.pyz"
    assert build_pyz.main(["--output", str(archive), "--check"]) == 0
    out = capsys.readouterr().out
    assert "Check passed" in out

    ok, errors = build_pyz.check_pyz(tmp_path / "absent.pyz")
    assert not ok
    assert "not found" in errors[0]

    ok_big, big_errors = build_pyz.check_pyz(archive, max_bytes=1024)
    assert not ok_big
    assert "too large" in big_errors[0]


def test_deploy_profile_zipapp_dry_run_and_live(tmp_path: Path, capsys):
    target = tmp_path / "proj"
    target.mkdir()

    assert deploy.deploy(str(target), dry_run=True, profile="zipapp") == 0
    assert not (target / "tools" / "solocode.pyz").exists()
    assert "[DRY] tools/solocode.pyz" in capsys.readouterr().out

    # Ensure prebuilt artifact exists so we measure deploy-only latency (< 1s).
    prebuilt = ROOT / ".solocode" / "dist" / "solocode.pyz"
    if not prebuilt.is_file():
        build_pyz.build_pyz(output=prebuilt)

    started = time.perf_counter()
    assert deploy.deploy(str(target), assume_yes=True, profile="zipapp") == 0
    elapsed = time.perf_counter() - started
    assert elapsed < 1.0, f"zipapp deploy took {elapsed:.2f}s (expected < 1s)"

    tools_entries = [p.name for p in (target / "tools").iterdir()]
    assert tools_entries == ["solocode.pyz"]

    lock_text = (target / ".harness.lock").read_text(encoding="utf-8")
    assert 'profile = "zipapp"' in lock_text
    assert "[shared_files]" in lock_text
    assert 'paths = ["tools/solocode.pyz"]' in lock_text
    assert 'content_fingerprint = "sha256:' in lock_text

    proc = _run_pyz(target / "tools" / "solocode.pyz", target, ["--help"])
    assert proc.returncode == 0
    assert "usage: solocode.pyz" in proc.stdout
