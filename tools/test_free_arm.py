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

import io
import json
import sys
import types
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import pytest  # noqa: E402

from tools import free_arm as fa  # noqa: E402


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


class _Response:
    """Minimal urlopen response with status and read()."""

    def __init__(self, payload, status=200):
        self._payload = payload.encode("utf-8") if isinstance(payload, str) else payload
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._payload


_ENV = {
    "FREEMODEL_API": "key",
    "FREEMODE_BASE_URL_Anthropic": "https://an.test",
    "FREEMODE_BASE_URL_OPENAI": "https://oa.test",
}


def _ask_args(tmp_path, *, model=None, platform="auto"):
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("hello world", encoding="utf-8")
    return types.SimpleNamespace(file=str(prompt), model=model, platform=platform)


def test_strip_zw_removes_zero_width_characters():
    assert fa.strip_zw("a\u200bb\u200c\u200d\u2060\ufeffc") == "abc"
    assert fa.strip_zw(None) == ""
    assert fa.strip_zw("plain") == "plain"


def test_load_env_parses_pairs_and_skips_noise(tmp_path, monkeypatch):
    monkeypatch.setattr(fa, "ROOT", tmp_path)
    assert fa.load_env() == {}

    (tmp_path / ".env").write_text(
        "# comment\n"
        "\n"
        "FREEMODEL_API = fe_key\n"
        "FREEMODE_BASE_URL_Anthropic=https://a.example/x?y=1\n"
        "NO_EQUALS_LINE\n"
        "EMPTY=\n",
        encoding="utf-8",
    )

    assert fa.load_env() == {
        "FREEMODEL_API": "fe_key",
        "FREEMODE_BASE_URL_Anthropic": "https://a.example/x?y=1",
        "EMPTY": "",
    }


def test_get_builds_request_and_reads_status(monkeypatch):
    calls = []

    def fake_urlopen(req, timeout=30):
        calls.append((req, timeout))
        return _Response('{"ok": 1}', status=201)

    monkeypatch.setattr(fa.urllib.request, "urlopen", fake_urlopen)

    status, body = fa._get(
        "https://example.test/v1/models", {"x-api-key": "k"}, timeout=5
    )

    assert (status, body) == (201, '{"ok": 1}')
    req, timeout = calls[0]
    assert req.full_url == "https://example.test/v1/models"
    assert req.headers.get("X-api-key") == "k"
    assert timeout == 5


def test_post_sends_json_body_and_content_type(monkeypatch):
    calls = []

    def fake_urlopen(req, timeout=45):
        calls.append((req, timeout))
        return _Response("response text")

    monkeypatch.setattr(fa.urllib.request, "urlopen", fake_urlopen)

    status, body = fa._post(
        "https://example.test/v1/messages",
        {"x-api-key": "k"},
        {"model": "m"},
        timeout=7,
    )

    assert (status, body) == (200, "response text")
    req, timeout = calls[0]
    assert req.full_url == "https://example.test/v1/messages"
    assert req.get_method() == "POST"
    assert json.loads(req.data.decode("utf-8")) == {"model": "m"}
    assert req.headers.get("Content-type") == "application/json"
    assert req.headers.get("X-api-key") == "k"
    assert timeout == 7


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (502, "overloaded"),
        (503, "overloaded"),
        (504, "overloaded"),
        (524, "overloaded"),
        (401, "denied"),
        (403, "denied"),
        (500, "http500"),
        (429, "http429"),
    ],
)
def test_classify_http_codes(code, expected):
    assert fa._classify(types.SimpleNamespace(code=code)) == expected


@pytest.mark.parametrize(
    ("payload", "expected_kind", "expected_note"),
    [
        (
            {"content": [{"text": "O\u200bK"}, "not-a-dict"]},
            "ok",
            "OK",
        ),
        ({"content": []}, "empty", ""),
    ],
)
def test_probe_claude_success_and_empty(
    monkeypatch, payload, expected_kind, expected_note
):
    posted = []

    def fake_post(url, headers, body, timeout=45):
        posted.append((url, headers, body))
        return 200, json.dumps(payload)

    monkeypatch.setattr(fa, "_post", fake_post)

    kind, secs, note = fa.probe_claude("https://an.test", "key", "claude-x")

    assert kind == expected_kind
    assert note == expected_note
    assert isinstance(secs, float)
    url, headers, body = posted[0]
    assert url == "https://an.test/v1/messages"
    assert headers == {"x-api-key": "key", "anthropic-version": "2023-06-01"}
    assert body["model"] == "claude-x"


def test_probe_claude_classifies_http_error(monkeypatch):
    def raising_post(url, headers, body, timeout=45):
        raise urllib.error.HTTPError(url, 503, "busy", {}, io.BytesIO(b"upstream busy"))

    monkeypatch.setattr(fa, "_post", raising_post)

    kind, secs, note = fa.probe_claude("https://an.test", "key", "m")

    assert kind == "overloaded"
    assert note == "upstream busy"
    assert isinstance(secs, float)


def test_probe_claude_reports_oserror(monkeypatch):
    def raising_post(*args, **kwargs):
        raise OSError("connection reset")

    monkeypatch.setattr(fa, "_post", raising_post)

    kind, _secs, note = fa.probe_claude("https://an.test", "key", "m")

    assert kind == "error"
    assert note.startswith("connection reset")


def test_probe_openai_stops_at_done_and_skips_noise(monkeypatch):
    lines = [
        b"event: ping\n",
        b"data: not-json\n",
        (
            "data: "
            + json.dumps({"type": "response.output_text.delta", "delta": "O\u200bK"})
            + "\n"
        ).encode(),
        b"data: [DONE]\n",
        (
            "data: "
            + json.dumps({"type": "response.output_text.delta", "delta": "LATE"})
            + "\n"
        ).encode(),
    ]
    monkeypatch.setattr(
        fa.urllib.request, "urlopen", lambda *a, **k: _FakeStream(lines)
    )

    kind, _secs, note = fa.probe_openai("https://example.test", "key", "gpt-6-sol")

    assert kind == "ok"
    assert note == "OK"


def test_probe_openai_stops_at_response_done(monkeypatch):
    _patch_stream(
        monkeypatch,
        [
            {"type": "response.output_text.delta", "delta": "OK"},
            {"type": "response.done"},
            {"type": "response.output_text.delta", "delta": "LATE"},
        ],
    )

    kind, _secs, note = fa.probe_openai("https://example.test", "key", "gpt-6-sol")

    assert kind == "ok"
    assert note == "OK"


@pytest.mark.parametrize(
    ("message", "expected_kind"),
    [("server OVERLOADED now", "overloaded"), ("boom", "error")],
)
def test_probe_openai_classifies_error_events(monkeypatch, message, expected_kind):
    _patch_stream(
        monkeypatch,
        [
            {"type": "response.error", "error": {"message": message}},
        ],
    )

    kind, _secs, note = fa.probe_openai("https://example.test", "key", "gpt-6-sol")

    assert kind == expected_kind
    assert note == ""


def test_probe_openai_reports_http_error(monkeypatch):
    def raising_urlopen(req, timeout=60):
        raise urllib.error.HTTPError(
            req.full_url, 429, "slow", {}, io.BytesIO(b"rate limited")
        )

    monkeypatch.setattr(fa.urllib.request, "urlopen", raising_urlopen)

    kind, _secs, note = fa.probe_openai("https://example.test", "key", "gpt-6-sol")

    assert kind == "http429"
    assert note == "rate limited"


def test_probe_openai_reports_oserror(monkeypatch):
    def raising_urlopen(req, timeout=60):
        raise OSError("socket down")

    monkeypatch.setattr(fa.urllib.request, "urlopen", raising_urlopen)

    kind, _secs, note = fa.probe_openai("https://example.test", "key", "gpt-6-sol")

    assert kind == "error"
    assert note.startswith("socket down")


def test_fetch_lists_models_from_both_endpoints(monkeypatch):
    seen = []

    def fake_get(url, headers, timeout=30):
        seen.append((url, headers))
        if url.startswith("https://cc."):
            return 200, json.dumps({"data": [{"id": "claude-a"}, {"name": "no-id"}]})
        return 200, json.dumps({"data": [{"id": "gpt-a"}]})

    monkeypatch.setattr(fa, "_get", fake_get)

    claude, gpt = fa.fetch("https://cc.test", "https://oa.test", "key")

    assert claude == ["claude-a"]
    assert gpt == ["gpt-a"]
    assert seen == [
        (
            "https://cc.test/v1/models",
            {"x-api-key": "key", "anthropic-version": "2023-06-01"},
        ),
        ("https://oa.test/v1/models", {"Authorization": "Bearer key"}),
    ]


def test_fetch_reports_list_failures_to_stderr(monkeypatch, capsys):
    def failing_get(url, headers, timeout=30):
        raise OSError("down")

    monkeypatch.setattr(fa, "_get", failing_get)

    claude, gpt = fa.fetch("https://cc.test", "https://oa.test", "key")

    assert claude == []
    assert gpt == []
    err = capsys.readouterr().err
    assert "claude list failed: down" in err
    assert "openai list failed: down" in err


def test_cache_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(fa, "CACHE", tmp_path / "nested" / "models.json")
    assert fa.read_cache() == {"models": {}}

    data = {"probed_at": "t", "models": {"m": {"kind": "ok"}}}
    fa.write_cache(data)

    assert fa.read_cache() == data
    assert (
        json.loads((tmp_path / "nested" / "models.json").read_text(encoding="utf-8"))
        == data
    )


def test_cmd_models_requires_key(monkeypatch, capsys):
    monkeypatch.setattr(fa, "load_env", lambda: {})

    code = fa.cmd_models(types.SimpleNamespace(refresh=False, json=False))

    assert code == 2
    assert "FREEMODEL_API missing in .env" in capsys.readouterr().err


def test_cmd_models_lists_in_text_and_json(monkeypatch, capsys):
    monkeypatch.setattr(fa, "load_env", lambda: dict(_ENV))
    fetched = []

    def fake_fetch(an, oa, key):
        fetched.append((an, oa, key))
        return ["c1", "c2"], ["g1"]

    monkeypatch.setattr(fa, "fetch", fake_fetch)

    assert fa.cmd_models(types.SimpleNamespace(refresh=False, json=False)) == 0
    out = capsys.readouterr().out
    assert "claude (2): c1, c2" in out
    assert "gpt (1): g1" in out

    assert fa.cmd_models(types.SimpleNamespace(refresh=False, json=True)) == 0
    assert json.loads(capsys.readouterr().out) == {
        "claude": ["c1", "c2"],
        "gpt": ["g1"],
    }
    assert fetched == [
        ("https://an.test", "https://oa.test", "key"),
        ("https://an.test", "https://oa.test", "key"),
    ]


def test_cmd_models_refresh_probes_and_caches(monkeypatch, tmp_path, capsys):
    cache_path = tmp_path / "models.json"
    monkeypatch.setattr(fa, "CACHE", cache_path)
    monkeypatch.setattr(fa, "load_env", lambda: dict(_ENV))
    monkeypatch.setattr(fa, "fetch", lambda an, oa, key: (["c1", "c2"], ["g1"]))
    probed = []

    def fake_probe_claude(an, key, model):
        probed.append(("claude", model))
        return ("ok" if model == "c1" else "empty"), 0.5, "OK"

    def fake_probe_openai(oa, key, model):
        probed.append(("openai", model))
        return "error", 1.0, "boom"

    monkeypatch.setattr(fa, "probe_claude", fake_probe_claude)
    monkeypatch.setattr(fa, "probe_openai", fake_probe_openai)

    code = fa.cmd_models(types.SimpleNamespace(refresh=True, json=False))

    assert code == 0
    assert probed == [
        ("claude", "c1"),
        ("claude", "c2"),
        ("openai", "g1"),
    ]
    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cached["models"] == {
        "c1": {"kind": "ok", "secs": 0.5, "platform": "claude"},
        "c2": {"kind": "empty", "secs": 0.5, "platform": "claude"},
        "g1": {"kind": "error", "secs": 1.0, "platform": "openai"},
    }
    out = capsys.readouterr().out
    assert "usable: 1/3" in out
    assert f"cache: {cache_path}" in out


@pytest.mark.parametrize(
    ("role", "models", "expected_code", "expected_out", "expected_err"),
    [
        (
            "exec",
            {"gpt-6.1-sol": {"kind": "ok"}, "claude-sonnet-4-6": {"kind": "ok"}},
            0,
            "gpt-6.1-sol",
            "",
        ),
        ("fast", {"zzz": {"kind": "ok"}}, 0, "zzz", ""),
        ("unknown-role", {"zzz": {"kind": "ok"}}, 0, "zzz", ""),
        ("discuss", {"claude-opus-5-5": {"kind": "empty"}}, 1, "", "none"),
    ],
)
def test_cmd_pick_selects_from_preferences_or_usable(
    monkeypatch, capsys, role, models, expected_code, expected_out, expected_err
):
    monkeypatch.setattr(fa, "read_cache", lambda: {"models": models})

    code = fa.cmd_pick(types.SimpleNamespace(role=role))

    captured = capsys.readouterr()
    assert code == expected_code
    assert captured.out.strip() == expected_out
    assert captured.err.strip() == expected_err


def test_cmd_ask_claude_uses_cached_model(tmp_path, monkeypatch, capsys):
    sleeps = []
    monkeypatch.setattr(fa, "load_env", lambda: dict(_ENV))
    monkeypatch.setattr(fa.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(
        fa, "read_cache", lambda: {"models": {"cached-model": {"kind": "ok"}}}
    )
    posted = []

    def fake_post(url, headers, body, timeout=45):
        posted.append((url, headers, body))
        return 200, json.dumps({"content": [{"type": "text", "text": "done \u200b "}]})

    monkeypatch.setattr(fa, "_post", fake_post)

    code = fa.cmd_ask(_ask_args(tmp_path))

    assert code == 0
    out = capsys.readouterr().out
    assert "[cached-model " in out
    assert "done" in out
    assert posted[0][0] == "https://an.test/v1/messages"
    assert posted[0][2]["model"] == "cached-model"
    assert posted[0][2]["messages"] == [{"role": "user", "content": "hello world"}]
    assert sleeps == []


def test_cmd_ask_claude_defaults_model_without_cache(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fa, "load_env", lambda: dict(_ENV))
    monkeypatch.setattr(fa.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(fa, "read_cache", lambda: {"models": {}})
    posted = []

    def fake_post(url, headers, body, timeout=45):
        posted.append(body)
        return 200, json.dumps({"content": [{"text": "hi"}]})

    monkeypatch.setattr(fa, "_post", fake_post)

    code = fa.cmd_ask(_ask_args(tmp_path))

    assert code == 0
    assert posted[0]["model"] == "claude-sonnet-4-6"
    assert "hi" in capsys.readouterr().out


def test_cmd_ask_claude_retries_after_empty_reply(tmp_path, monkeypatch, capsys):
    sleeps = []
    monkeypatch.setattr(fa, "load_env", lambda: dict(_ENV))
    monkeypatch.setattr(fa.time, "sleep", lambda seconds: sleeps.append(seconds))
    responses = iter(
        [
            json.dumps({"content": []}),
            json.dumps({"content": [{"text": "second"}]}),
        ]
    )

    def fake_post(url, headers, body, timeout=45):
        return 200, next(responses)

    monkeypatch.setattr(fa, "_post", fake_post)

    code = fa.cmd_ask(_ask_args(tmp_path, model="fixed-claude", platform="claude"))

    assert code == 0
    captured = capsys.readouterr()
    assert "attempt 1: empty" in captured.err
    assert "second" in captured.out
    assert sleeps == [1.5]


def test_cmd_ask_claude_fails_after_three_attempts(tmp_path, monkeypatch, capsys):
    sleeps = []
    attempts = []
    monkeypatch.setattr(fa, "load_env", lambda: dict(_ENV))
    monkeypatch.setattr(fa.time, "sleep", lambda seconds: sleeps.append(seconds))

    def raising_post(url, headers, body, timeout=45):
        attempts.append(url)
        raise OSError("boom")

    monkeypatch.setattr(fa, "_post", raising_post)

    code = fa.cmd_ask(_ask_args(tmp_path, model="m", platform="claude"))

    assert code == 1
    assert len(attempts) == 3
    assert sleeps == [1.5, 3.0, 4.5]
    err = capsys.readouterr().err
    assert "attempt 3: boom" in err
    assert "ask failed: boom" in err


def test_cmd_ask_auto_routes_gpt_model_to_openai(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fa, "load_env", lambda: dict(_ENV))
    seen = []

    def fake_probe(oa, key, model):
        seen.append((oa, key, model))
        return "ok", 0.4, "OK"

    monkeypatch.setattr(fa, "probe_openai", fake_probe)

    code = fa.cmd_ask(_ask_args(tmp_path, model="gpt-6.1-sol", platform="auto"))

    assert code == 0
    assert seen == [("https://oa.test", "key", "gpt-6.1-sol")]
    out = capsys.readouterr().out
    assert "[gpt-6.1-sol 0.4s]" in out
    assert "OK" in out


def test_cmd_ask_openai_default_model_fails_all_attempts(tmp_path, monkeypatch, capsys):
    sleeps = []
    probed = []
    monkeypatch.setattr(fa, "load_env", lambda: dict(_ENV))
    monkeypatch.setattr(fa.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(fa, "read_cache", lambda: {"models": {}})

    def fake_probe(oa, key, model):
        probed.append(model)
        return "error", 0.1, "boom"

    monkeypatch.setattr(fa, "probe_openai", fake_probe)

    code = fa.cmd_ask(_ask_args(tmp_path, model=None, platform="openai"))

    assert code == 1
    assert probed == ["gpt-6.1-sol", "gpt-6.1-sol", "gpt-6.1-sol"]
    assert sleeps == [1.5, 3.0, 4.5]
    err = capsys.readouterr().err
    assert "attempt 3: error boom" in err
    assert "ask failed: error boom" in err


@pytest.mark.parametrize(
    "env",
    [{}, {"FREEMODEL_API": "fe_oa-your-key"}],
)
def test_cmd_setup_requires_a_real_key(monkeypatch, capsys, env):
    monkeypatch.setattr(fa, "load_env", lambda: dict(env))

    code = fa.cmd_setup(types.SimpleNamespace())

    assert code == 2
    assert "Fill FREEMODEL_API in .env first" in capsys.readouterr().err


def test_cmd_setup_writes_fresh_configs(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(fa, "load_env", lambda: {"FREEMODEL_API": "fe_secret"})
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(fa.subprocess, "run", fake_run)

    code = fa.cmd_setup(types.SimpleNamespace())

    assert code == 0
    settings_path = tmp_path / ".claude" / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings["theme"] == "light"
    assert settings["env"] == {
        "ANTHROPIC_API_KEY": "fe_secret",
        "ANTHROPIC_BASE_URL": "https://cc.freemodel.dev",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    assert settings["permissions"] == {"allow": [], "deny": []}
    assert settings["customApiKeyResponses"] == {"approved": ["fe_secret"]}
    config = (tmp_path / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert 'model = "gpt-6.1-sol"' in config
    assert 'base_url = "https://api.freemodel.dev/v1"' in config
    assert 'env_key = "FREEMODEL_API"' in config
    if sys.platform == "win32":
        assert calls == [
            (
                ["setx", "FREEMODEL_API", "fe_secret"],
                {"capture_output": True, "check": False},
            )
        ]
    else:
        profile = (tmp_path / ".profile").read_text(encoding="utf-8")
        assert 'export FREEMODEL_API="fe_secret"' in profile
    out = capsys.readouterr().out
    assert f"configured Claude Code: {settings_path}" in out
    assert "configured Codex      :" in out
    assert "set FREEMODEL_API in env (new terminals)." in out


def test_cmd_setup_merges_existing_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    settings_path = tmp_path / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps(
            {
                "theme": "dark",
                "env": {"KEEP": "yes"},
                "permissions": {"allow": ["Bash"], "deny": []},
                "custom": "x",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        fa,
        "load_env",
        lambda: {
            "FREEMODEL_API": "fe_other",
            "FREEMODE_BASE_URL_Anthropic": "https://an.custom",
            "FREEMODE_BASE_URL_OPENAI": "https://oa.custom",
        },
    )
    monkeypatch.setattr(
        fa.subprocess,
        "run",
        lambda argv, **kwargs: types.SimpleNamespace(returncode=0),
    )

    code = fa.cmd_setup(types.SimpleNamespace())

    assert code == 0
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    assert data["theme"] == "dark"
    assert data["env"]["KEEP"] == "yes"
    assert data["env"]["ANTHROPIC_API_KEY"] == "fe_other"
    assert data["env"]["ANTHROPIC_BASE_URL"] == "https://an.custom"
    assert data["permissions"] == {"allow": ["Bash"], "deny": []}
    assert data["custom"] == "x"
    config = (tmp_path / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert 'base_url = "https://oa.custom/v1"' in config


@pytest.mark.parametrize(
    ("argv", "expected_call"),
    [
        (["models", "--refresh", "--json"], ("models", True, True)),
        (["models"], ("models", False, False)),
        (["pick"], ("pick", "discuss")),
        (["pick", "--role", "fast"], ("pick", "fast")),
        (["ask", "--file", "brief.md"], ("ask", "brief.md", None, "auto")),
        (
            [
                "ask",
                "--file",
                "brief.md",
                "--model",
                "gpt-6.1-sol",
                "--platform",
                "openai",
            ],
            ("ask", "brief.md", "gpt-6.1-sol", "openai"),
        ),
        (["setup"], ("setup",)),
    ],
)
def test_main_parses_subcommands_and_returns_handler_result(
    monkeypatch, argv, expected_call
):
    seen = []

    def fake_models(args):
        seen.append(("models", args.refresh, args.json))
        return 5

    def fake_pick(args):
        seen.append(("pick", args.role))
        return 5

    def fake_ask(args):
        seen.append(("ask", args.file, args.model, args.platform))
        return 5

    def fake_setup(args):
        seen.append(("setup",))
        return 5

    monkeypatch.setattr(fa, "cmd_models", fake_models)
    monkeypatch.setattr(fa, "cmd_pick", fake_pick)
    monkeypatch.setattr(fa, "cmd_ask", fake_ask)
    monkeypatch.setattr(fa, "cmd_setup", fake_setup)

    assert fa.main(argv) == 5
    assert seen == [expected_call]


def test_main_requires_a_subcommand():
    with pytest.raises(SystemExit) as excinfo:
        fa.main([])
    assert excinfo.value.code == 2
