#!/usr/bin/env python3
"""Unit tests for tools/check_model_catalog.py's model-role resolution."""

from __future__ import annotations

import io
import json
import sys
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import check_model_catalog  # noqa: E402


def test_role_issue_names_a_model_id_the_catalog_does_not_declare(tmp_path):
    """A role outside the catalogs is reported, naming both the role and its id."""
    roles = tmp_path / "model-roles.json"
    roles.write_text(
        json.dumps({"roles": {"default-executor": "deepseek/not-a-model"}}),
        encoding="utf-8",
    )

    issues = check_model_catalog.model_role_issues(roles)

    assert len(issues) == 1
    assert "default-executor" in issues[0]
    assert "deepseek/not-a-model" in issues[0]


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self) -> bytes:
        return self._body


def test_declared_ids_skips_entries_without_model_id():
    ids = check_model_catalog.declared_ids(
        {
            "a": {"modelID": "m1"},
            "b": {},
            "c": {"modelID": ""},
            "d": {"modelID": "m4"},
        }
    )
    assert ids == {"m1", "m4"}


def test_fetch_parses_payload_shapes_and_reports_errors(monkeypatch, capsys):
    def _fake_urlopen(body: bytes):
        def _inner(request, timeout):
            return _FakeResponse(body)

        return _inner

    monkeypatch.setattr(
        check_model_catalog.urllib.request,
        "urlopen",
        _fake_urlopen(b'{"data": [{"id": "m1"}]}'),
    )
    assert check_model_catalog.fetch("https://h/v1", "/models", "k", 5) == [
        {"id": "m1"}
    ]

    monkeypatch.setattr(
        check_model_catalog.urllib.request,
        "urlopen",
        _fake_urlopen(b'[{"id": "m2"}]'),
    )
    assert check_model_catalog.fetch("https://h/v1", "/models", "k", 5) == [
        {"id": "m2"}
    ]

    monkeypatch.setattr(
        check_model_catalog.urllib.request,
        "urlopen",
        _fake_urlopen(b'{"data": {"not": "a-list"}}'),
    )
    assert check_model_catalog.fetch("https://h/v1", "/models", "k", 5) is None

    monkeypatch.setattr(
        check_model_catalog.urllib.request,
        "urlopen",
        _fake_urlopen(b'"bare-string"'),
    )
    assert check_model_catalog.fetch("https://h/v1", "/models", "k", 5) is None

    def _raise_http(request, timeout):
        raise urllib.error.HTTPError(
            "https://h/v1/models", 403, "forbidden", None, io.BytesIO(b"no")
        )

    monkeypatch.setattr(check_model_catalog.urllib.request, "urlopen", _raise_http)
    assert check_model_catalog.fetch("https://h/v1", "/models", "k", 5) is None
    err = capsys.readouterr().err
    assert "HTTP 403" in err

    def _raise_other(request, timeout):
        raise RuntimeError("boom")

    monkeypatch.setattr(check_model_catalog.urllib.request, "urlopen", _raise_other)
    assert check_model_catalog.fetch("https://h/v1", "/models", "k", 5) is None
    err = capsys.readouterr().err
    assert "RuntimeError" in err


def test_resolve_reads_raw_env_env_and_commandcode_fallback(monkeypatch):
    monkeypatch.setattr(
        check_model_catalog,
        "RAW_ENV",
        {"DEEPSEEK_BASE_URL": "https://raw.deepseek/v1", "DEEPSEEK_API_KEY": "rk"},
    )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "env-key")
    assert check_model_catalog.resolve("deepseek") == (
        "https://raw.deepseek/v1",
        "rk",
    )

    monkeypatch.setattr(check_model_catalog, "RAW_ENV", {})
    monkeypatch.setenv("DEEPSEEK_API_KEY", "env-key")
    assert check_model_catalog.resolve("deepseek") == ("", "env-key")

    assert check_model_catalog.resolve("openrouter")[0] == (
        "https://openrouter.ai/api/v1"
    )

    monkeypatch.delenv("COMMANDCODE_API_KEY", raising=False)
    assert check_model_catalog.resolve("commandcode")[0] == (
        "https://api.commandcode.ai/provider/v1"
    )


def test_probe_validation_and_success_paths(monkeypatch):
    monkeypatch.setattr(
        check_model_catalog,
        "RAW_ENV",
        {"DEEPSEEK_BASE_URL": "https://d/v1", "DEEPSEEK_API_KEY": "k"},
    )
    assert check_model_catalog.probe("unknown/model", 5)[0] is False
    assert check_model_catalog.probe("deepseek", 5)[0] is False

    monkeypatch.setattr(check_model_catalog, "RAW_ENV", {})
    monkeypatch.delenv("DEEPSEEK_BASE_URL", raising=False)
    ok, detail = check_model_catalog.probe("deepseek/x", 5)
    assert ok is False
    assert "missing base url or key" in detail

    monkeypatch.setattr(
        check_model_catalog,
        "RAW_ENV",
        {"DEEPSEEK_BASE_URL": "https://d/v1", "DEEPSEEK_API_KEY": "k"},
    )

    def _respond(payload: dict):
        def _inner(request, timeout):
            return _FakeResponse(json.dumps(payload).encode("utf-8"))

        return _inner

    monkeypatch.setattr(
        check_model_catalog.urllib.request,
        "urlopen",
        _respond({"choices": [{"message": {"content": "  pong  "}}]}),
    )
    ok, detail = check_model_catalog.probe("deepseek/x", 5)
    assert ok is True
    assert detail == "pong"

    monkeypatch.setattr(
        check_model_catalog.urllib.request,
        "urlopen",
        _respond(
            {"choices": [{"message": {"content": "", "reasoning_content": "think"}}]}
        ),
    )
    ok, detail = check_model_catalog.probe("deepseek/x", 5)
    assert ok is True
    assert detail == "think"

    monkeypatch.setattr(
        check_model_catalog.urllib.request,
        "urlopen",
        _respond({"choices": [{"message": {"content": ""}}]}),
    )
    ok, detail = check_model_catalog.probe("deepseek/x", 5)
    assert ok is True
    assert detail == "(empty reply)"

    monkeypatch.setattr(
        check_model_catalog.urllib.request, "urlopen", _respond({"weird": 1})
    )
    ok, detail = check_model_catalog.probe("deepseek/x", 5)
    assert ok is False
    assert "unexpected body" in detail

    def _http_error(request, timeout):
        raise urllib.error.HTTPError(
            "https://d/v1/chat/completions",
            400,
            "bad",
            None,
            io.BytesIO(b"bad request detail"),
        )

    monkeypatch.setattr(check_model_catalog.urllib.request, "urlopen", _http_error)
    ok, detail = check_model_catalog.probe("deepseek/x", 5)
    assert ok is False
    assert detail.startswith("HTTP 400: bad request")

    def _generic_error(request, timeout):
        raise TimeoutError("slow")

    monkeypatch.setattr(check_model_catalog.urllib.request, "urlopen", _generic_error)
    assert check_model_catalog.probe("deepseek/x", 5) == (False, "TimeoutError")


def test_main_probe_mode(monkeypatch, capsys):
    results = {
        "deepseek/ok": (True, "pong"),
        "deepseek/bad": (False, "no"),
    }
    monkeypatch.setattr(
        check_model_catalog,
        "probe",
        lambda ref, timeout: results[ref],
    )
    rc = check_model_catalog.main(["--probe", "deepseek/ok", "deepseek/bad", "--json"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "unexpected" not in out
    payload = json.loads(out[out.index("[") :])
    assert [row["model"] for row in payload] == ["deepseek/ok", "deepseek/bad"]
    assert payload[0]["ok"] is True

    rc = check_model_catalog.main(["--probe", "deepseek/ok"])
    assert rc == 0
    assert "pong" in capsys.readouterr().out


def test_main_offline_mode(monkeypatch, capsys):
    monkeypatch.setattr(
        check_model_catalog,
        "model_role_issues",
        lambda *a, **k: ["role 'x' -> 'bad' (not in the declared catalogs)"],
    )
    rc = check_model_catalog.main(["--offline", "--json"])
    assert rc == 1
    out = capsys.readouterr().out
    assert '"unresolved"' in out

    monkeypatch.setattr(check_model_catalog, "model_role_issues", lambda *a, **k: [])
    rc = check_model_catalog.main(["--offline"])
    assert rc == 0


def _catalog(model_id: str) -> dict:
    return {model_id: {"modelID": model_id}}


def test_main_compare_mode_statuses_and_report(monkeypatch, capsys):
    providers = {
        "alpha": ("https://alpha/v1", "/models", "ALPHA_KEY", _catalog("m1"), False),
        "driftp": ("https://drift/v1", "/models", "DRIFT_KEY", _catalog("d1"), False),
        "curated": (
            "CURATED_BASE",
            "/models",
            "CURATED_KEY",
            _catalog("c1"),
            True,
        ),
        "nocat": ("https://nocat/v1", "/models", "NOCAT_KEY", {}, False),
        "unrel": ("https://unrel/v1", "/models", "UNREL_KEY", _catalog("u1"), False),
        "skipbase": ("MISSING_BASE", "/models", "SKIP_KEY", _catalog("s1"), False),
        "skipkey": ("https://skipkey/v1", "/models", "SKIP_KEY", _catalog("k1"), False),
        "down": ("https://down/v1", "/models", "DOWN_KEY", _catalog("x1"), False),
    }
    raw_env = {
        "CURATED_BASE": "https://curated/v1",
        "ALPHA_KEY": "k",
        "DRIFT_KEY": "k",
        "CURATED_KEY": "k",
        "NOCAT_KEY": "k",
        "UNREL_KEY": "k",
        "DOWN_KEY": "k",
    }
    live_by_base = {
        "https://alpha": [{"id": "m1"}],
        "https://drift": [{"id": "d2"}],
        "https://curated": [{"id": "c1"}, {"id": "extra"}],
        "https://nocat": [{"id": "x"}],
        "https://unrel": [{"id": "other"}],
        "https://down": None,
    }
    monkeypatch.setattr(check_model_catalog, "PROVIDERS", providers)
    monkeypatch.setattr(check_model_catalog, "RAW_ENV", raw_env)
    monkeypatch.setattr(check_model_catalog, "LISTING_UNRELIABLE", {"unrel"})
    monkeypatch.setattr(check_model_catalog.env_file, "load_project_env", lambda: None)
    monkeypatch.setattr(check_model_catalog, "model_role_issues", lambda *a, **k: [])

    def fake_fetch(base, path, key, timeout):
        for prefix, items in live_by_base.items():
            if base.startswith(prefix):
                return items
        return None

    monkeypatch.setattr(check_model_catalog, "fetch", fake_fetch)

    rc = check_model_catalog.main(["--json"])
    assert rc == 1
    report = json.loads(capsys.readouterr().out)
    by_provider = {row["provider"]: row for row in report}
    assert by_provider["alpha"]["status"] == "ok"
    assert by_provider["driftp"]["status"] == "drift"
    assert by_provider["curated"]["status"] == "curated"
    assert by_provider["nocat"]["status"] == "n/a (nothing declared)"
    assert by_provider["unrel"]["status"] == "listing stale (verify by call)"
    assert by_provider["skipbase"]["status"] == "skipped (base missing)"
    assert by_provider["skipkey"]["status"] == "skipped (key missing)"
    assert by_provider["down"]["status"] == "unreachable"
    assert by_provider["model-roles"]["status"] == "ok"

    monkeypatch.setattr(
        check_model_catalog,
        "model_role_issues",
        lambda *a, **k: ["role 'x' -> 'bad'"],
    )
    rc = check_model_catalog.main([])
    assert rc == 1
    out = capsys.readouterr().out
    assert "served but undeclared: d2" in out
    assert "declared but unserved: d1" in out
    assert "unresolved roles: role 'x' -> 'bad'" in out

    monkeypatch.setattr(check_model_catalog, "model_role_issues", lambda *a, **k: [])
    monkeypatch.setattr(
        check_model_catalog,
        "PROVIDERS",
        {
            "alpha": (
                "https://alpha/v1",
                "/models",
                "ALPHA_KEY",
                _catalog("m1"),
                False,
            )
        },
    )
    rc = check_model_catalog.main([])
    assert rc == 0
