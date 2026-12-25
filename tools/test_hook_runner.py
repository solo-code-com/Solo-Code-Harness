"""Tests for tools/hook_runner.py - the concurrent local-gate runner.

The runner exists because sequential pre-commit entries cost their sum.
These tests pin what makes the concurrency safe to trust: the gates really
overlap, the report keeps gate order regardless of completion order, a filter
that matches nothing is a skip, and a gate that writes or raises fails the run
instead of the process. Fake gates only - the real always-run gates are never
executed here.

Usage:
    python -m pytest tools/test_hook_runner.py -v
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import hook_runner  # noqa: E402


def _gate(gate_id, code=0, sleep=0.0, files=None, skip=None, output=""):
    """Build a fake gate so no test runs a real one."""

    def runner(names):
        time.sleep(sleep)
        return code, output

    return hook_runner.Gate(gate_id, runner, files, skip)


def test_gates_run_concurrently(capsys):
    windows: list[tuple[float, float]] = []

    def recording(gate_id):
        def runner(names):
            started = time.monotonic()
            time.sleep(0.3)
            windows.append((started, time.monotonic()))
            return 0, ""

        return hook_runner.Gate(gate_id, runner, None, None)

    gates = [recording(gate_id) for gate_id in ("a", "b", "c")]

    code = hook_runner.main(
        ["--jobs", "3"], gates=gates, root=ROOT, snapshot=lambda: ""
    )
    out = capsys.readouterr().out

    assert code == 0
    assert out.count("PASS") == 3
    assert len(windows) == 3
    # Every gate must start before any gate finishes. Overlap is the property
    # this test pins; a wall-clock bound flakes on a loaded runner.
    assert max(start for start, _ in windows) < min(end for _, end in windows)


def test_a_failing_gate_fails_the_run(capsys):
    gates = [_gate("garden-drift", code=1, output="boom")]

    code = hook_runner.main([], gates=gates, root=ROOT, snapshot=lambda: "")
    out = capsys.readouterr().out

    assert code == 1
    assert "FAIL" in out
    assert "garden-drift" in out
    assert "boom" in out


def test_the_report_keeps_gate_order_when_completion_is_reversed(capsys):
    gates = [_gate("slow", sleep=0.2), _gate("fast")]

    code = hook_runner.main(
        ["--jobs", "2"], gates=gates, root=ROOT, snapshot=lambda: ""
    )
    out = capsys.readouterr().out

    assert code == 0
    assert out.index("slow") < out.index("fast")


def test_list_prints_the_gate_ids(capsys):
    gates = [_gate("alpha"), _gate("beta")]

    assert hook_runner.main(["--list"], gates=gates, root=ROOT) == 0
    assert capsys.readouterr().out.splitlines() == ["alpha", "beta"]


def test_only_runs_the_named_gate(capsys):
    calls = []

    def recording(gate_id):
        def runner(names):
            calls.append(gate_id)
            return 0, ""

        return hook_runner.Gate(gate_id, runner, None, None)

    gates = [recording("a"), recording("b")]

    code = hook_runner.main(
        ["--only", "b"], gates=gates, root=ROOT, snapshot=lambda: ""
    )

    assert code == 0
    assert calls == ["b"]


def test_an_unknown_only_id_is_a_usage_error(capsys):
    gates = [_gate("a")]

    code = hook_runner.main(
        ["--only", "nope"], gates=gates, root=ROOT, snapshot=lambda: ""
    )
    captured = capsys.readouterr()

    assert code == 2
    assert "nope" in captured.err


def test_a_filtered_gate_is_skipped_without_a_matching_file(capsys):
    calls = []

    def runner(names):
        calls.append(names)
        return 0, ""

    gate = hook_runner.Gate("docs", runner, re.compile(r"^docs/"), None)

    code = hook_runner.main(
        ["tools/x.py"], gates=[gate], root=ROOT, snapshot=lambda: ""
    )
    out = capsys.readouterr().out

    assert code == 0
    assert "SKIP" in out
    assert calls == []


def test_a_filtered_gate_runs_when_a_file_matches(capsys):
    calls = []

    def runner(names):
        calls.append(names)
        return 0, ""

    gate = hook_runner.Gate("docs", runner, re.compile(r"^docs/"), None)

    code = hook_runner.main(["docs/a.md"], gates=[gate], root=ROOT, snapshot=lambda: "")
    out = capsys.readouterr().out

    assert code == 0
    assert "PASS" in out
    assert calls == [["docs/a.md"]]


def test_no_filenames_runs_every_filtered_gate(capsys):
    calls = []

    def runner(names):
        calls.append(names)
        return 0, ""

    gate = hook_runner.Gate("docs", runner, re.compile(r"^docs/"), None)

    code = hook_runner.main([], gates=[gate], root=ROOT, snapshot=lambda: "")
    out = capsys.readouterr().out

    assert code == 0
    assert "PASS" in out
    assert calls == [[]]


def test_a_gate_that_modifies_the_tree_fails_the_run(capsys):
    snapshots = iter(["", " M tools/x.py\n"])

    code = hook_runner.main(
        [], gates=[_gate("ok")], root=ROOT, snapshot=lambda: next(snapshots)
    )
    out = capsys.readouterr().out

    assert code == 1
    assert "modified the tree" in out


def test_a_gate_that_raises_becomes_a_failure(capsys):
    def runner(names):
        raise RuntimeError("kaboom")

    gate = hook_runner.Gate("broken", runner, None, None)

    code = hook_runner.main([], gates=[gate], root=ROOT, snapshot=lambda: "")
    out = capsys.readouterr().out

    assert code == 1
    assert "kaboom" in out


def test_build_gates_returns_the_five_always_run_ids_in_order(tmp_path):
    assert [gate.id for gate in hook_runner.build_gates()] == [
        "garden-drift",
        "security-scan",
        "review-advisory",
        "review-receipt",
        "prose-lint",
    ]
    assert all(
        gate.skip_reason is not None for gate in hook_runner.build_gates(tmp_path)
    )


def test_the_review_gates_share_one_review_receipt_subprocess(
    tmp_path, capsys, monkeypatch
):
    """One `verify --with-advisory` run feeds both review gates, in gate order."""
    tools = tmp_path / "tools"
    tools.mkdir()
    counter = tmp_path / "calls.txt"
    (tools / "review_receipt.py").write_text(
        "import json\n"
        "from pathlib import Path\n"
        f"counter = Path({repr(str(counter))})\n"
        "existing = counter.read_text(encoding='utf-8') if counter.exists() else ''\n"
        "counter.write_text(existing + 'x', encoding='utf-8')\n"
        "print(json.dumps({\n"
        '    "advisory": {"row": {}, "message": "[review-advisory] fired"},\n'
        '    "verify": {"exit_code": 1, "reason": "no receipt for tree abc"},\n'
        '    "exit_code": 1,\n'
        "}))\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(hook_runner, "ensure_mirrors_if_stale", lambda root: 0)

    code = hook_runner.main(
        ["--only", "review-advisory", "--only", "review-receipt", "--jobs", "2"],
        gates=hook_runner.build_gates(tmp_path),
        root=tmp_path,
        snapshot=lambda: "",
    )
    out = capsys.readouterr().out

    assert code == 1
    assert counter.read_text(encoding="utf-8") == "x"
    assert "  PASS  review-advisory" in out
    assert "no receipt for tree abc" in out
    assert out.index("review-advisory") < out.index("review-receipt")


def test_the_shared_review_runner_fails_both_gates_on_unparseable_output(
    tmp_path, capsys, monkeypatch
):
    """A broken payload is not a pass for either gate."""
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "review_receipt.py").write_text("print('not json')\n", encoding="utf-8")
    monkeypatch.setattr(hook_runner, "ensure_mirrors_if_stale", lambda root: 0)

    code = hook_runner.main(
        ["--only", "review-advisory", "--only", "review-receipt", "--jobs", "2"],
        gates=hook_runner.build_gates(tmp_path),
        root=tmp_path,
        snapshot=lambda: "",
    )
    out = capsys.readouterr().out

    assert code == 1
    assert out.count("FAIL") == 2
    assert "cannot parse" in out


def test_the_runner_materialises_mirrors_before_it_snapshots(tmp_path, monkeypatch):
    """A missing mirror tree is repaired before any gate reads it."""
    order = []
    monkeypatch.setattr(
        hook_runner, "ensure_mirrors_if_stale", lambda root: order.append("ensure") or 0
    )

    def fake_snapshot():
        order.append("snapshot")
        return ""

    gate = hook_runner.Gate("a", lambda names: (0, ""))
    assert (
        hook_runner.main([], gates=[gate], root=tmp_path, snapshot=fake_snapshot) == 0
    )
    assert order[0] == "ensure"
    assert "snapshot" in order


def test_the_runner_starts_when_python_runs_it_as_a_script(tmp_path):
    """pre-commit runs `python tools/hook_runner.py`, where `tools` is not importable.

    A unit test that monkeypatches the mirror helper proves nothing about that: the
    measured break was `ModuleNotFoundError: No module named 'tools'`, raised on the
    first line of main() by the local `from tools import generate_harness`. Only a real
    subprocess reproduces it.

    Running with `sys.path[0] == tools/` and `PYTHONPATH=""` reproduces the same
    import context, while `root=tmp_path` keeps `ensure_mirrors_if_stale` from
    rewriting `.kilo/mirror-manifest.json` on the real checkout during parallel
    xdist runs (which left `.tmp` files behind and tripped boundary audit).
    """
    program = (
        "import pathlib, sys; "
        "sys.path.insert(0, sys.argv[1]); "
        "import hook_runner; "
        "raise SystemExit(hook_runner.main("
        "['--only', 'review-advisory'], root=pathlib.Path(sys.argv[2])))"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            program,
            str(ROOT / "tools"),
            str(tmp_path),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env={**os.environ, "PYTHONPATH": ""},
    )

    assert result.returncode == 0, result.stderr
    assert "review-advisory" in result.stdout
    assert "ModuleNotFoundError" not in result.stderr


def test_the_shared_review_runner_fails_both_gates_when_the_subprocess_cannot_start(
    tmp_path, capsys, monkeypatch
):
    """An OSError launching the shared subprocess is a failure for both gates."""
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "review_receipt.py").write_text("print('{}')\n", encoding="utf-8")

    def broken_run(*args, **kwargs):
        raise OSError("boom")

    monkeypatch.setattr(hook_runner, "ensure_mirrors_if_stale", lambda root: 0)
    monkeypatch.setattr(hook_runner.subprocess, "run", broken_run)

    code = hook_runner.main(
        ["--only", "review-advisory", "--only", "review-receipt", "--jobs", "2"],
        gates=hook_runner.build_gates(tmp_path),
        root=tmp_path,
        snapshot=lambda: "",
    )
    out = capsys.readouterr().out

    assert code == 1
    assert out.count("FAIL") == 2
    assert "boom" in out


def test_the_shared_review_runner_fails_both_gates_on_non_object_json(
    tmp_path, capsys, monkeypatch
):
    """Valid JSON that is not a dict fails both gates instead of passing."""
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "review_receipt.py").write_text("print('[1, 2]')\n", encoding="utf-8")
    monkeypatch.setattr(hook_runner, "ensure_mirrors_if_stale", lambda root: 0)

    code = hook_runner.main(
        ["--only", "review-advisory", "--only", "review-receipt", "--jobs", "2"],
        gates=hook_runner.build_gates(tmp_path),
        root=tmp_path,
        snapshot=lambda: "",
    )
    out = capsys.readouterr().out

    assert code == 1
    assert out.count("FAIL") == 2
    assert "JSON object" in out


def test_the_advisory_gate_fails_when_the_payload_has_no_advisory_block(
    tmp_path, capsys, monkeypatch
):
    """A dict payload without an advisory block is an advisory failure."""
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "review_receipt.py").write_text(
        "import json\n"
        "print(json.dumps({'verify': {'exit_code': 0, 'reason': 'ok'}}))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(hook_runner, "ensure_mirrors_if_stale", lambda root: 0)

    code = hook_runner.main(
        ["--only", "review-advisory", "--only", "review-receipt", "--jobs", "2"],
        gates=hook_runner.build_gates(tmp_path),
        root=tmp_path,
        snapshot=lambda: "",
    )
    out = capsys.readouterr().out

    assert code == 1
    assert "no advisory block" in out


def test_the_receipt_gate_falls_back_to_the_error_text_without_a_verify_block(
    tmp_path, capsys, monkeypatch
):
    """A dict payload without `verify` reports the payload error as detail."""
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "review_receipt.py").write_text(
        "import json\n"
        "print(json.dumps({\n"
        '    "advisory": {"row": {}, "message": "[review-advisory] fired"},\n'
        '    "error": "verify stage aborted",\n'
        "}))\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(hook_runner, "ensure_mirrors_if_stale", lambda root: 0)

    code = hook_runner.main(
        ["--only", "review-advisory", "--only", "review-receipt", "--jobs", "2"],
        gates=hook_runner.build_gates(tmp_path),
        root=tmp_path,
        snapshot=lambda: "",
    )
    out = capsys.readouterr().out

    assert code == 1
    assert "review-receipt" in out
    assert "verify stage aborted" in out
