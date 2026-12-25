#!/usr/bin/env python3
"""
Bench garden tests
==================
Offline coverage for tools/bench_garden.py -- the 17-check differential bench
and its `--mutate` drift drill. The git side (reading a ref, copying tracked
files) is injected, so every test stays fast and network-free.

Usage:
    python -m pytest tools/test_bench_garden.py -v
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import pytest  # noqa: E402

from tools import bench_garden as bg  # noqa: E402


def _fake_module(calls=None, fail=None, skip=frozenset({"skip-me"})):
    module = types.SimpleNamespace()
    module._load_skip_skills = lambda: skip

    def bind(name):
        def fn(*args, **kwargs):
            if calls is not None:
                calls.append((name, args, kwargs))
            if fail == name:
                raise RuntimeError("boom")
            return [f"{name}-issue"]

        return fn

    for name in bg.CHECK_ORDER:
        setattr(module, name, bind(name))
    return module


def _check_result(name, issues=(), error="", secs=0.5):
    return (name, secs, list(issues), error)


def _run_bench(monkeypatch, old_results, new_results, *, new_only=False):
    loaded: list[str] = []
    root = Path("fake-root")

    def fake_load(source, file_path, tag):
        loaded.append(tag)
        return types.SimpleNamespace(tag=tag, source=source)

    def fake_checks(module, passed_root):
        assert passed_root == root
        return old_results if module.tag == "garden_old" else new_results

    monkeypatch.setattr(bg, "load_module", fake_load)
    monkeypatch.setattr(bg, "_source_at", lambda ref: "OLD SOURCE")
    monkeypatch.setattr(bg, "run_checks", fake_checks)
    monkeypatch.setattr(bg, "ROOT", root)
    return bg.bench("abc123", new_only=new_only), loaded


def test_load_module_sets_file_and_loads_source(tmp_path):
    target = tmp_path / "garden.py"
    module = bg.load_module("VALUE = 7\nROOT = __file__\n", target, "garden_test")

    assert module.VALUE == 7
    assert str(target) == module.ROOT


def test_source_at_reads_the_garden_blob_from_git(monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return types.SimpleNamespace(stdout="SOURCE TEXT")

    monkeypatch.setattr(bg.subprocess, "run", fake_run)

    assert bg._source_at("6bcc84e") == "SOURCE TEXT"
    argv, kwargs = calls[0]
    assert argv == ["git", "-C", str(bg.ROOT), "show", "6bcc84e:tools/garden.py"]
    assert kwargs["check"] is True
    assert kwargs["timeout"] == 120


def test_run_checks_passes_each_check_the_expected_arguments(tmp_path):
    calls = []
    module = _fake_module(calls=calls)
    root = tmp_path / "tree"

    results = bg.run_checks(module, root)

    assert [name for name, *_ in results] == list(bg.CHECK_ORDER)
    assert all(issues == [f"{name}-issue"] for name, _, issues, _ in results)
    assert all(error == "" for _, _, _, error in results)
    by_name = {name: (args, kwargs) for name, args, kwargs in calls}
    assert by_name["check_gemini"] == (
        (root / ".kilo", root / ".gemini" / "antigravity"),
        {"skip_set": frozenset({"skip-me"})},
    )
    assert by_name["check_opencode"] == (
        (root / ".kilo", root / ".opencode"),
        {},
    )
    assert by_name["check_shared_state"] == ((), {})
    assert by_name["check_no_symlinks"] == ((root,), {})


def test_run_checks_records_a_crash_without_stopping_the_rest(tmp_path):
    module = _fake_module(fail="check_skill_proposals")

    results = bg.run_checks(module, tmp_path)
    crashed = {name: (issues, error) for name, _, issues, error in results}

    assert crashed["check_skill_proposals"] == ([], "RuntimeError: boom")
    assert crashed["check_no_symlinks"] == (["check_no_symlinks-issue"], "")


@pytest.mark.parametrize(
    ("old_issues", "new_issues", "expected"),
    [
        (None, ["a"], "MATCH"),
        (["a", "b"], ["a", "b"], "MATCH"),
        (["b", "a"], ["a", "b"], "ORDER"),
        (["a"], ["b"], "DIFF"),
    ],
)
def test_compare(old_issues, new_issues, expected):
    assert bg._compare(old_issues, new_issues) == expected


def test_format_row_and_print_table(capsys):
    row = bg._format_row(("check", "1.00", "2.00", "3", "4", "MATCH"), 5)
    assert row.split() == ["check", "1.00", "2.00", "3", "4", "MATCH"]
    assert not row.endswith(" ")

    bg._print_table(
        [
            ("a", "1.00", "2.00", "1", "2", "MATCH"),
            ("longer", "1.00", "2.00", "1", "2", "DIFF"),
        ]
    )
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("check")
    assert set(lines[1]) == {"-"}
    assert lines[2].split() == ["a", "1.00", "2.00", "1", "2", "MATCH"]
    assert lines[3].split()[0] == "longer"


def test_print_errors_reports_crashes_and_returns_flag(capsys):
    assert bg._print_errors("old", [("a", 0.1, [], "RuntimeError: x")]) is True
    assert "old a: RuntimeError: x" in capsys.readouterr().out

    assert bg._print_errors("new", [("a", 0.1, ["issue"], "")]) is False
    assert capsys.readouterr().out == ""


def test_bench_prints_both_sides_and_speedup(monkeypatch, capsys):
    old_results = [_check_result("check_a", ["issue-a"], secs=1.0)]
    new_results = [_check_result("check_a", ["issue-a"], secs=0.2)]

    code, loaded = _run_bench(monkeypatch, old_results, new_results)

    assert code == 0
    assert loaded == ["garden_old", "garden_new"]
    out = capsys.readouterr().out
    assert "wall old : " in out
    assert "wall new : " in out
    assert "SPEEDUP  : " in out
    assert "TOTAL" in out


def test_bench_new_only_skips_the_baseline(monkeypatch, capsys):
    new_results = [_check_result("check_a", ["issue-a"], secs=0.2)]

    code, loaded = _run_bench(monkeypatch, [], new_results, new_only=True)

    assert code == 0
    assert loaded == ["garden_new"]
    out = capsys.readouterr().out
    assert "wall old : -" in out
    assert "SPEEDUP" not in out
    assert "check_a" in out


def test_bench_new_only_reports_new_side_error(monkeypatch, capsys):
    new_results = [_check_result("check_a", [], error="Boom")]

    code, _ = _run_bench(monkeypatch, [], new_results, new_only=True)

    assert code == 1
    out = capsys.readouterr().out
    assert "new check_a: Boom" in out


@pytest.mark.parametrize(
    ("old_issues", "new_issues", "old_error", "new_error", "expected_code", "fragment"),
    [
        (["a"], ["a"], "", "", 0, "MATCH"),
        (["a", "b"], ["b", "a"], "", "", 1, "ORDER"),
        (["a"], ["b"], "", "", 1, "DIFF"),
        ([], [], "", "Boom", 1, "ERROR"),
        ([], [], "OldBoom", "", 0, "note: ERROR on the old side only"),
    ],
)
def test_bench_verdicts(
    monkeypatch,
    capsys,
    old_issues,
    new_issues,
    old_error,
    new_error,
    expected_code,
    fragment,
):
    old_results = [_check_result("check_a", old_issues, error=old_error)]
    new_results = [_check_result("check_a", new_issues, error=new_error)]

    code, _ = _run_bench(monkeypatch, old_results, new_results)

    assert code == expected_code
    assert fragment in capsys.readouterr().out


def test_copy_tracked_copies_listed_and_generated_mirrors(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    for rel, body in (
        ("a.txt", "a"),
        ("sub/b.txt", "b"),
        ("mirror.txt", "m"),
        ("mirror_dir/x.txt", "x"),
        ("mirror_dir/nested/y.txt", "y"),
    ):
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    monkeypatch.setattr(bg, "ROOT", repo)
    monkeypatch.setattr(
        bg,
        "GENERATED_MIRROR_IGNORES",
        ("mirror.txt", "mirror_dir", "absent.txt"),
    )

    def fake_run(argv, **kwargs):
        assert argv == ["git", "-C", str(repo), "ls-files", "-z"]
        assert kwargs["check"] is True
        return types.SimpleNamespace(stdout=b"a.txt\0sub/b.txt\0\0")

    monkeypatch.setattr(bg.subprocess, "run", fake_run)

    dest = tmp_path / "dest"
    copied = bg._copy_tracked(dest)

    assert copied == 5
    assert (dest / "a.txt").read_text(encoding="utf-8") == "a"
    assert (dest / "sub" / "b.txt").read_text(encoding="utf-8") == "b"
    assert (dest / "mirror.txt").read_text(encoding="utf-8") == "m"
    assert (dest / "mirror_dir" / "nested" / "y.txt").read_text(encoding="utf-8") == "y"


def test_mentions_and_issue_key():
    assert bg._mentions(["a \u2014 b", "c"], "b") is True
    assert bg._mentions(["a"], "z") is False
    assert bg._issue_key("identity \u2014 detail") == "identity"
    assert bg._issue_key("no separator") == "no separator"


def _patch_mutate(monkeypatch, tmp_path, old_results, new_results):
    fake_garden = tmp_path / "fake_garden.py"
    fake_garden.write_text("NEW SOURCE\n", encoding="utf-8")
    monkeypatch.setattr(bg, "GARDEN", fake_garden)
    monkeypatch.setattr(bg, "_source_at", lambda ref: "OLD SOURCE")

    def fake_copy(copy_root):
        (copy_root / "tools").mkdir(parents=True, exist_ok=True)
        (copy_root / "tools" / "garden.py").write_text("OLD\n", encoding="utf-8")
        return 2

    monkeypatch.setattr(bg, "_copy_tracked", fake_copy)

    def fake_load(source, file_path, tag):
        return types.SimpleNamespace(tag=tag)

    monkeypatch.setattr(bg, "load_module", fake_load)

    def fake_checks(module, root):
        return old_results if module.tag == "garden_old" else new_results

    monkeypatch.setattr(bg, "run_checks", fake_checks)


def _needles():
    return [needle for _, _, needle, _ in bg.MUTATIONS]


def test_mutate_ok_with_wording_only_note(monkeypatch, tmp_path, capsys):
    needles = _needles()
    old_results = [
        _check_result("check", [f"{needle} \u2014 old wording" for needle in needles])
    ]
    new_results = [
        _check_result("check", [f"{needle} \u2014 new wording" for needle in needles])
    ]
    _patch_mutate(monkeypatch, tmp_path, old_results, new_results)

    code = bg.mutate("abc123")

    assert code == 0
    out = capsys.readouterr().out
    assert "Copied 2 tracked file(s) into a throwaway tree." in out
    assert "differ only after the em dash (message renamed)" in out
    assert "[OK] both versions reported the injected drift identically" in out


def test_mutate_reports_mismatched_issue_identities(monkeypatch, tmp_path, capsys):
    needles = _needles()
    old_results = [
        _check_result(
            "check",
            [f"{needle} \u2014 old" for needle in needles],
        )
    ]
    new_results = [
        _check_result(
            "check",
            [f"{needles[0]} \u2014 old", f"{needles[1]} \u2014 old", "other \u2014 x"],
        )
    ]
    _patch_mutate(monkeypatch, tmp_path, old_results, new_results)

    code = bg.mutate("abc123")

    assert code == 1
    out = capsys.readouterr().out
    assert "issue identities equal : no" in out
    assert "old only:" in out
    assert "new only:" in out
    assert "[FAIL] the drill did not hold; see the rows above" in out


def test_mutate_fails_when_a_side_crashes(monkeypatch, tmp_path, capsys):
    needles = _needles()
    old_results = [
        _check_result(
            "check",
            [f"{needle} \u2014 wording" for needle in needles],
        )
    ]
    new_results = [
        _check_result(
            "check",
            [f"{needle} \u2014 wording" for needle in needles],
            error="RuntimeError: new boom",
        )
    ]
    _patch_mutate(monkeypatch, tmp_path, old_results, new_results)

    code = bg.mutate("abc123")

    assert code == 1
    out = capsys.readouterr().out
    assert "new check: RuntimeError: new boom" in out
    assert "[FAIL]" in out


def test_main_requires_baseline(capsys):
    with pytest.raises(SystemExit) as excinfo:
        bg.main([])
    assert excinfo.value.code == 2


def test_main_rejects_mutate_with_new_only(capsys):
    with pytest.raises(SystemExit) as excinfo:
        bg.main(["--baseline", "abc123", "--mutate", "--new-only"])
    assert excinfo.value.code == 2
    assert "--mutate and --new-only cannot be combined" in capsys.readouterr().err


def test_main_dispatches_to_bench_and_mutate(monkeypatch):
    seen = []

    def fake_bench(ref, *, new_only):
        seen.append(("bench", ref, new_only))
        return 0

    def fake_mutate(ref):
        seen.append(("mutate", ref, None))
        return 1

    monkeypatch.setattr(bg, "bench", fake_bench)
    monkeypatch.setattr(bg, "mutate", fake_mutate)

    assert bg.main(["--baseline", "abc123"]) == 0
    assert bg.main(["--baseline", "abc123", "--new-only"]) == 0
    assert bg.main(["--baseline", "abc123", "--mutate"]) == 1
    assert seen == [
        ("bench", "abc123", False),
        ("bench", "abc123", True),
        ("mutate", "abc123", None),
    ]


def test_main_reports_os_and_subprocess_errors(monkeypatch, capsys):
    def raising_bench(ref, *, new_only):
        raise OSError("disk gone")

    monkeypatch.setattr(bg, "bench", raising_bench)

    assert bg.main(["--baseline", "abc123"]) == 1
    assert "[FAIL] bench_garden: disk gone" in capsys.readouterr().out


def test_main_reports_subprocess_errors(monkeypatch, capsys):
    def raising_mutate(ref):
        raise bg.subprocess.SubprocessError("git failed")

    monkeypatch.setattr(bg, "mutate", raising_mutate)

    assert bg.main(["--baseline", "abc123", "--mutate"]) == 1
    assert "[FAIL] bench_garden: git failed" in capsys.readouterr().out
