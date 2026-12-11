"""Tests for tools/tier_gate.py."""

from __future__ import annotations

import os
from pathlib import Path

from tools import deploy, tier_gate


def _write_marker(path, value):
    (path / ".harness-tier").write_text(value, encoding="utf-8")


def _write_opencode(path, text):
    target = path / ".opencode"
    target.mkdir(parents=True, exist_ok=True)
    (target / "opencode.json").write_text(text, encoding="utf-8")


def test_missing_marker_is_client(tmp_path):
    assert tier_gate.resolve_tier(tmp_path) == "client"


def test_invalid_marker_is_client(tmp_path):
    _write_marker(tmp_path, "whatever")
    assert tier_gate.resolve_tier(tmp_path) == "client"


def test_empty_marker_is_client(tmp_path):
    _write_marker(tmp_path, "   \n")
    assert tier_gate.resolve_tier(tmp_path) == "client"


def test_marker_values_round_trip(tmp_path):
    for value in ("client", "personal", "public", " Public \n"):
        _write_marker(tmp_path, value)
        assert tier_gate.resolve_tier(tmp_path) == value.strip().lower()


def test_marker_inherited_from_parent(tmp_path):
    _write_marker(tmp_path, "personal")
    child = tmp_path / "a" / "b"
    child.mkdir(parents=True)
    assert tier_gate.resolve_tier(child) == "personal"


def test_nearest_marker_wins(tmp_path):
    _write_marker(tmp_path, "public")
    child = tmp_path / "sub"
    child.mkdir()
    _write_marker(child, "client")
    assert tier_gate.resolve_tier(child) == "client"


def test_non_client_tier_never_refuses(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.freemodel.dev/v1")
    _write_opencode(
        tmp_path,
        '{"providers": {"freemodel": {"settings": {"baseURL": "https://cc.freemodel.dev"}}}}',
    )
    for tier in ("personal", "public"):
        _write_marker(tmp_path, tier)
        assert tier_gate.refusal_for_project(tmp_path, ("OPENAI_BASE_URL",)) is None


def test_client_tier_allows_freemodel_env_var(tmp_path, monkeypatch):
    _write_marker(tmp_path, "client")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.freemodel.dev/v1")
    assert tier_gate.refusal_for_project(tmp_path, ("OPENAI_BASE_URL",)) is None


def test_client_tier_allows_freemodel_project_provider(tmp_path):
    _write_marker(tmp_path, "client")
    _write_opencode(
        tmp_path,
        '{"providers": {"freemodel": {"settings": {"baseURL": "https://cc.freemodel.dev"}}}}',
    )
    assert tier_gate.refusal_for_project(tmp_path) is None


def test_client_tier_allows_named_providers(tmp_path, monkeypatch):
    _write_marker(tmp_path, "client")
    _write_opencode(
        tmp_path,
        '{"providers": {"commandcode": {"settings": {"baseURL": "https://api.commandcode.ai/provider/v1"}}}}',
    )
    for name in tier_gate.PROVIDER_URL_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.commandcode.ai/provider/v1")
    assert tier_gate.refusal_for_project(tmp_path, ("OPENAI_BASE_URL",)) is None


def test_client_tier_ignores_unlisted_env_vars(tmp_path, monkeypatch):
    """A stale variable outside var_names must not block an unrelated run."""
    _write_marker(tmp_path, "client")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://cc.freemodel.dev")
    assert tier_gate.refusal_for_project(tmp_path, ("OPENAI_BASE_URL",)) is None


def test_banned_host_is_empty_when_nothing_is_banned():
    assert tier_gate.banned_host("https://api-cc.freemodel.dev") is None
    assert tier_gate.banned_host("https://api.deepseek.com") is None
    assert tier_gate.banned_host(None) is None


def test_repo_root_marker_is_public_and_never_deployed():
    """This repo declares itself public, and deploy never ships that declaration on.

    The original guard asserted the marker was absent, on the theory that a repo-root marker
    would pin a tier for every project the harness deploys into. Measured 2026-12-03: the marker
    is not in deploy.ROOT_FILES and not in .harness.lock, so it is never copied into a project.
    The invariant is therefore "not shipped", not "not present".
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    marker = os.path.join(root, ".harness-tier")
    assert os.path.isfile(marker)
    with open(marker, encoding="utf-8") as handle:
        assert handle.read().strip() == "public"
    assert ".harness-tier" not in deploy.ROOT_FILES
    with open(os.path.join(root, ".harness.lock"), encoding="utf-8") as handle:
        assert ".harness-tier" not in handle.read()


def test_resolve_tier_is_client_when_resolve_raises(monkeypatch):
    class UnresolvablePath:
        def __init__(self, *_args):
            pass

        def resolve(self):
            raise OSError("cannot resolve")

    monkeypatch.setattr(tier_gate, "Path", UnresolvablePath)
    assert tier_gate.resolve_tier(".") == "client"


def test_resolve_tier_is_client_when_the_marker_cannot_be_read(tmp_path, monkeypatch):
    _write_marker(tmp_path, "public")

    def unreadable(*_args, **_kwargs):
        raise OSError("cannot read")

    monkeypatch.setattr(Path, "read_text", unreadable)
    assert tier_gate.resolve_tier(tmp_path) == "client"


def test_refusal_skips_a_project_config_that_cannot_be_read(tmp_path, monkeypatch):
    target = tmp_path / tier_gate.PROVIDER_CONFIG_FILES[0]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("evil.example", encoding="utf-8")

    def unreadable(*_args, **_kwargs):
        raise OSError("cannot read")

    monkeypatch.setattr(Path, "read_text", unreadable)
    assert tier_gate.refusal_for_project(tmp_path) is None


def test_refusal_reports_a_banned_host_in_the_user_level_config(tmp_path, monkeypatch):
    home_config = tmp_path / "opencode.json"
    home_config.write_text("evil.example", encoding="utf-8")
    monkeypatch.setattr(tier_gate, "PROVIDER_CONFIG_FILES", ())
    monkeypatch.setattr(tier_gate, "HOME_CONFIG_FILES", (home_config,))
    monkeypatch.setattr(tier_gate, "BANNED_HOSTS", frozenset({"evil.example"}))

    reason = tier_gate.refusal_for_project(tmp_path)

    assert reason is not None
    assert "evil.example" in reason
    assert "user-level" in reason
