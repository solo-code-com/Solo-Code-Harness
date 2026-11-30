#!/usr/bin/env python3
"""
FreeModel off-core arm - unit tests
===================================
Network-free coverage for probe_openai's substitution check: the gateway answers
a request for one model with another, so the probe must report what actually
served the stream instead of trusting that the requested id ran. `gpt-6.2-astra`
is used deliberately as the requested id: it is a CLI-known id the gateway
substitutes, which is what the substitution test needs.

Usage:
    python -m pytest tools/test_free_arm.py -v
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import free_arm as fa  # noqa: E402


class _FakeStream:
    """Context manager yielding the SSE lines probe_openai iterates over."""

    def __init__(self, lines):
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter(self._lines)


def _patch_stream(monkeypatch, events):
    lines = [("data: " + json.dumps(e) + "\n").encode() for e in events]
    monkeypatch.setattr(
        fa.urllib.request, "urlopen", lambda *a, **k: _FakeStream(lines)
    )


def test_probe_openai_reports_substituted_model(monkeypatch):
    _patch_stream(
        monkeypatch,
        [
            {"type": "response.created", "response": {"model": "gpt-6-sol"}},
            {"type": "response.output_text.delta", "delta": "OK"},
            {"type": "response.completed"},
        ],
    )
    kind, _secs, note = fa.probe_openai("https://example.test", "key", "gpt-6.2-astra")
    assert kind == "substituted"
    assert "gpt-6-sol" in note


def test_probe_openai_ok_when_model_is_self(monkeypatch):
    _patch_stream(
        monkeypatch,
        [
            {"type": "response.created", "response": {"model": "gpt-6-sol"}},
            {"type": "response.output_text.delta", "delta": "OK"},
            {"type": "response.completed"},
        ],
    )
    kind, _secs, _note = fa.probe_openai("https://example.test", "key", "gpt-6-sol")
    assert kind == "ok"


def test_probe_openai_ok_without_a_model_field(monkeypatch):
    _patch_stream(
        monkeypatch,
        [
            {"type": "response.output_text.delta", "delta": "OK"},
            {"type": "response.completed"},
        ],
    )
    kind, _secs, _note = fa.probe_openai("https://example.test", "key", "gpt-6.2-astra")
    assert kind == "ok"


def test_probe_openai_error_beats_substituted(monkeypatch):
    _patch_stream(
        monkeypatch,
        [
            {"type": "response.created", "response": {"model": "gpt-6-sol"}},
            {"type": "error", "error": {"message": "boom"}},
        ],
    )
    kind, _secs, _note = fa.probe_openai("https://example.test", "key", "gpt-6.2-astra")
    assert kind == "error"
    assert kind != "substituted"
