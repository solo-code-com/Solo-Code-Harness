#!/usr/bin/env python3
"""Tests for tools/compaction.py — the budget policy, no model required."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "compaction.py"


def _load():
    spec = importlib.util.spec_from_file_location("compaction_under_test", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    # dataclasses resolves postponed annotations via sys.modules[cls.__module__];
    # without registering the module that lookup is None and the dataclass breaks.
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_unbounded_budget_accepts_everything():
    mod = _load()
    assert mod.Budget().exceeds("") == (False, "")
    assert mod.Budget().exceeds("anything at all") == (False, "")


def test_empty_text_never_exceeds_a_bounded_budget():
    mod = _load()
    assert mod.Budget(char_limit=0).exceeds("") == (False, "")
    assert mod.Budget(byte_limit=0).exceeds("") == (False, "")


def test_char_limit_is_off_by_one_correct():
    mod = _load()
    assert mod.Budget(char_limit=5).exceeds("hello") == (False, "")
    exceeded, reason = mod.Budget(char_limit=5).exceeds("hello!")
    assert exceeded is True
    assert "char budget" in reason


def test_byte_limit_counts_utf8_bytes_not_characters():
    mod = _load()
    assert mod.Budget(byte_limit=2).exceeds("é") == (False, "")  # "é" is 2 UTF-8 bytes
    exceeded, reason = mod.Budget(byte_limit=2).exceeds("é!")  # 3 bytes
    assert exceeded is True
    assert "byte budget" in reason


def test_byte_limit_is_reported_before_char_limit():
    mod = _load()
    exceeded, reason = mod.Budget(char_limit=10, byte_limit=1).exceeds("é")
    assert exceeded is True
    assert "byte budget" in reason


def test_self_test_helper_runs_clean():
    _load()._self_test()


def test_cli_self_test_exits_zero():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--self-test"],  # noqa: S603 — fixed argv, no shell
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "All tests passed." in result.stdout


def test_cli_without_args_prints_help_and_exits_zero():
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],  # noqa: S603 — fixed argv, no shell
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "compaction budget policy" in result.stdout.lower()


# ── control-sequence stripping ───────────────────────────────────────────────

ESC = "\x1b"


def test_strip_removes_ansi_colour():
    mod = _load()
    assert mod.strip_control_sequences(f"a{ESC}[31mred{ESC}[0mb") == "aredb"


def test_strip_removes_osc_sequence_ending_in_bel():
    mod = _load()
    assert mod.strip_control_sequences(f"{ESC}]0;title\x07text") == "text"


def test_strip_removes_osc_sequence_ending_in_st():
    mod = _load()
    assert mod.strip_control_sequences(f"{ESC}]0;title{ESC}\\text") == "text"


def test_strip_leaves_vietnamese_unchanged():
    mod = _load()
    text = "Tiếng Việt có dấu — ổn"
    assert mod.strip_control_sequences(text) == text


def test_strip_keeps_tab_newline_cr_and_drops_other_c0():
    mod = _load()
    text = "a\x00b\x08c\td\r\n\x0be\x0cf\x7f"
    assert mod.strip_control_sequences(text) == "abc\td\r\nef"


# ── spill_output ─────────────────────────────────────────────────────────────


def test_spill_under_the_threshold_returns_no_path_and_writes_nothing(tmp_path):
    mod = _load()
    preview, path = mod.spill_output("short answer", "run-1", tmp_path, spill_chars=100)
    assert preview == "short answer"
    assert path is None
    assert not (tmp_path / ".solocode").exists()


def test_spill_at_the_exact_threshold_writes_nothing(tmp_path):
    mod = _load()
    preview, path = mod.spill_output("a" * 20, "run-1", tmp_path, spill_chars=20)
    assert preview == "a" * 20
    assert path is None
    assert not (tmp_path / ".solocode").exists()


def test_spill_over_the_threshold_writes_the_sanitized_text_and_a_preview(tmp_path):
    mod = _load()
    clean = "H" * 100 + "m" * 4850 + "T" * 50
    preview, path = mod.spill_output(
        f"{ESC}[31m" + clean,
        "run-1",
        tmp_path,
        spill_chars=1000,
        head_chars=100,
        tail_chars=50,
    )
    assert path is not None
    assert path.read_text(encoding="utf-8") == clean
    assert len(list(path.parent.glob("*.md"))) == 1
    assert preview.startswith("H" * 100)
    assert "T" * 50 in preview
    assert "... [4850 characters omitted] ..." in preview
    assert "[report] 5000 characters; full output at " in preview
    assert len(preview) < len(clean) // 2


def test_spill_rejects_unsafe_run_ids(tmp_path):
    mod = _load()
    for bad in ("../x", "..", "a/b"):
        with pytest.raises(ValueError) as exc:
            mod.spill_output("A" * 50, bad, tmp_path, spill_chars=10)
        assert bad in str(exc.value)
