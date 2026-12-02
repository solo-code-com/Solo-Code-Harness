"""Guard: FreeModel is allowed again but must not reach the GENERATED opencode config or the
provider maps, which stay on the harness own providers.

Operator directive 2026-11-27 re-enabled FreeModel for less-sensitive projects, so the template
may carry FREEMODEL_API. The generated `.opencode/opencode.json`, `env_file.PROVIDERS` and
`agent.yaml` still must not declare it.

Usage:
    python -m pytest tools/test_no_freemodel.py -v
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import env_file  # noqa: E402


def test_env_template_carries_the_freemodel_key() -> None:
    """FreeModel is allowed again; the template shows the key to fill."""
    text = (ROOT / ".env.template").read_text(encoding="utf-8")
    assert "FREEMODEL_API" in text


def test_generated_opencode_config_has_no_freemodel_provider() -> None:
    """`.opencode/opencode.json` is generated, so a stale block would return on next run.

    The file is not tracked: a fresh clone has none until `make setup` runs the
    generator, and the same is true in CI before its generate step. Skipping
    keeps that state distinguishable from a real regression, and the reason
    names the command that fixes it.
    """
    generated = ROOT / ".opencode" / "opencode.json"
    if not generated.is_file():
        pytest.skip(f"{generated} is generated; run `make setup`")
    data = json.loads(generated.read_text(encoding="utf-8"))
    assert "freemodel" not in data["providers"]


def test_env_file_provider_map_has_no_freemodel_entry() -> None:
    """`provider_endpoint`/`check_model_catalog` resolve through this map."""
    assert "freemodel" not in env_file.PROVIDERS


def test_agent_yaml_tags_have_no_freemodel() -> None:
    text = (ROOT / "agent.yaml").read_text(encoding="utf-8")
    assert "freemodel" not in text


def test_the_generated_config_check_skips_when_the_mirror_is_absent(
    monkeypatch, tmp_path
) -> None:
    """A fresh clone has no generated config until `make setup`.

    Without this the check raised FileNotFoundError, so the first pytest run
    after a clone failed with a traceback that named neither the cause nor the
    fix. The skip reason is the only thing telling that developer what to do.
    """
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)

    with pytest.raises(pytest.skip.Exception) as excinfo:
        test_generated_opencode_config_has_no_freemodel_provider()

    assert "make setup" in str(excinfo.value)
