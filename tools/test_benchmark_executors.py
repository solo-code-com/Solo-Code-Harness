"""Tests for tools/benchmark_executors.py — task setup and structure."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import benchmark_executors as bm  # noqa: E402


def test_tasks_do_not_contain_shell_heredocs():
    """Tasks must not use bash heredocs ('cat > ... << EOF') which fail on Windows."""
    for name, task in bm.TASKS.items():
        setup = task.get("setup")
        if isinstance(setup, str):
            assert "cat >" not in setup, f"Task {name} contains shell heredoc 'cat >'"
            assert "<<" not in setup, f"Task {name} contains redirection '<<'"


def test_setup_task_dict_writes_files(tmp_path, monkeypatch):
    """setup_task with a dict writes files directly without shell execution."""
    monkeypatch.chdir(tmp_path)
    task = {
        "setup": {
            "test_file.py": "x = 42\n",
            "nested/file.txt": "hello\n",
        }
    }
    (tmp_path / "nested").mkdir()
    bm.setup_task(task)

    assert (tmp_path / "test_file.py").read_text(encoding="utf-8") == "x = 42\n"
    assert (tmp_path / "nested" / "file.txt").read_text(encoding="utf-8") == "hello\n"


def test_refactor_code_setup(tmp_path, monkeypatch):
    """refactor_code task creates temp_messy.py with valid python code."""
    monkeypatch.chdir(tmp_path)
    bm.setup_task(bm.TASKS["refactor_code"])

    target = tmp_path / "temp_messy.py"
    assert target.is_file()
    content = target.read_text(encoding="utf-8")
    assert "def calc(a,b,op):" in content


def test_add_test_setup(tmp_path, monkeypatch):
    """add_test task creates temp_util.py with valid python code."""
    monkeypatch.chdir(tmp_path)
    bm.setup_task(bm.TASKS["add_test"])

    target = tmp_path / "temp_util.py"
    assert target.is_file()
    content = target.read_text(encoding="utf-8")
    assert "def parse_version(ver: str)" in content


def test_setup_task_without_setup_does_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bm.setup_task({"prompt": "no setup key"})

    assert list(tmp_path.iterdir()) == []


def test_setup_task_string_runs_fixed_argv(monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(bm.subprocess, "run", fake_run)

    bm.setup_task({"setup": "python -c 'print(1)'"})

    argv, kwargs = calls[0]
    assert argv == ["python", "-c", "print(1)"]
    assert kwargs["shell"] is False
    assert kwargs["timeout"] == 600


def test_setup_task_string_reports_timeout(monkeypatch, capsys):
    def raising_run(argv, **kwargs):
        raise bm.subprocess.TimeoutExpired(cmd=argv, timeout=600)

    monkeypatch.setattr(bm.subprocess, "run", raising_run)

    bm.setup_task({"setup": "python slow.py"})

    assert "[benchmark] setup timed out after 600s: 'python slow.py'" in (
        capsys.readouterr().out
    )


def _completed(returncode=0, stdout="", stderr=""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _install_run(monkeypatch, responses):
    calls = []
    iterator = iter(responses)

    def fake_run(argv, **kwargs):
        calls.append(argv)
        item = next(iterator)
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(bm.subprocess, "run", fake_run)
    return calls


def _result(
    model="Model",
    task="task",
    *,
    success=True,
    verified=True,
    elapsed=1.0,
    cost=0.01,
    tokens_in=10,
    tokens_out=20,
    tokens_reason=5,
):
    return bm.BenchmarkResult(
        model=model,
        task=task,
        success=success,
        elapsed_s=elapsed,
        tokens_input=tokens_in,
        tokens_output=tokens_out,
        tokens_reasoning=tokens_reason,
        tokens_cache_read=None,
        tokens_cache_write=None,
        cost_usd=cost,
        error=None,
        file_created=True,
        verification_passed=verified,
        timestamp="2026-01-01T00:00:00+00:00",
    )


def test_run_task_with_model_success_parses_tokens_and_verifies(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "temp_test_fib.py").write_text("x = 1\n", encoding="utf-8")
    stderr = (
        "noise\n"
        "tokens: in=12 out=34 reasoning=5 total=51 cache_read=2 "
        "cache_write=3 trailing\n"
        "cost: $0.012345\n"
    )
    calls = _install_run(
        monkeypatch,
        [
            _completed(returncode=0, stderr=stderr),
            _completed(returncode=0),
        ],
    )
    task = {
        "prompt": "write fib",
        "expected_file": "temp_test_fib.py",
        "verify": "python -c pass",
    }

    result = bm.run_task_with_model("simple_function", task, "m/id", "Model")

    assert result.model == "Model"
    assert result.task == "simple_function"
    assert result.success is True
    assert result.error is None
    assert result.tokens_input == 12
    assert result.tokens_output == 34
    assert result.tokens_reasoning == 5
    assert result.tokens_cache_read == 2
    assert result.tokens_cache_write == 3
    assert result.cost_usd == 0.012345
    assert result.file_created is True
    assert result.verification_passed is True
    assert result.timestamp
    assert calls == [
        [
            sys.executable,
            "tools/opencode_delegate.py",
            "write fib",
            "--model",
            "m/id",
            "--timeout",
            "180",
        ],
        ["python", "-c", "pass"],
    ]
    assert not (tmp_path / "temp_test_fib.py").exists()


def test_run_task_with_model_reports_nonzero_exit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _install_run(monkeypatch, [_completed(returncode=2, stderr="bad")])

    result = bm.run_task_with_model("t", {"prompt": "p"}, "m/id", "Model")

    assert result.success is False
    assert result.error == "Exit code 2"
    assert result.file_created is False
    assert result.verification_passed is False
    assert result.cost_usd is None


def test_run_task_with_model_skips_verify_when_file_is_missing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    calls = _install_run(
        monkeypatch, [_completed(returncode=0, stderr="nothing useful\n")]
    )

    result = bm.run_task_with_model(
        "t",
        {
            "prompt": "p",
            "expected_file": "missing.py",
            "verify": "python -c pass",
        },
        "m/id",
        "Model",
    )

    assert result.success is True
    assert result.file_created is False
    assert result.verification_passed is False
    assert result.tokens_input is None
    assert result.cost_usd is None
    assert len(calls) == 1


def test_run_task_with_model_without_expected_file_or_verify(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _install_run(monkeypatch, [_completed(returncode=0)])

    result = bm.run_task_with_model("t", {"prompt": "p"}, "m/id", "Model")

    assert result.success is True
    assert result.file_created is False
    assert result.verification_passed is False


def test_run_task_with_model_reports_timeout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _install_run(
        monkeypatch,
        [bm.subprocess.TimeoutExpired(cmd=["x"], timeout=200)],
    )

    result = bm.run_task_with_model("t", {"prompt": "p"}, "m/id", "Model")

    assert result.success is False
    assert result.error == "Timeout after 200s"


def test_run_task_with_model_reports_oserror(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _install_run(monkeypatch, [OSError("exec failed")])

    result = bm.run_task_with_model("t", {"prompt": "p"}, "m/id", "Model")

    assert result.success is False
    assert result.error == "exec failed"
    assert "ERROR: exec failed" in capsys.readouterr().out


def test_print_summary_reports_per_model_and_winners(capsys):
    results = [
        _result("Alpha", "simple", verified=True, elapsed=1.0, cost=0.02),
        _result(
            "Beta",
            "simple",
            success=False,
            verified=False,
            elapsed=3.0,
            cost=None,
            tokens_in=None,
            tokens_out=None,
            tokens_reason=None,
        ),
    ]

    bm.print_summary(results)

    out = capsys.readouterr().out
    assert "BENCHMARK SUMMARY" in out
    assert "Alpha" in out and "Beta" in out
    assert "Success rate: 1/1 (100%)" in out
    assert "Success rate: 0/1 (0%)" in out
    assert "Total cost: $0.020000" in out
    assert "Tokens: in=10 out=20 reasoning=5" in out
    assert "Tokens: in=0 out=0 reasoning=0" in out
    assert "[COST] Cheapest: Beta ($0.000000)" in out
    assert "[SPEED] Fastest: Alpha (1.0s avg)" in out
    assert "[QUALITY] Best quality: Alpha (100% pass)" in out
    assert "[VALUE] Best value (quality/cost): Alpha" in out


def test_main_resolves_tasks_writes_results_and_prints_summary(
    tmp_path, monkeypatch, capsys
):
    captured = []

    def fake_run(task_name, task, model_id, model_display):
        captured.append((task_name, task["complexity"], model_id, model_display))
        return _result(model_display, task_name)

    monkeypatch.setattr(bm, "run_task_with_model", fake_run)
    output_path = tmp_path / "nested" / "results.jsonl"

    code = bm.main(
        [
            "--models",
            "glm-5",
            "--tasks",
            "simple",
            "simple_function",
            "medium",
            "--output",
            str(output_path),
        ]
    )

    assert code == 0
    assert [entry[0] for entry in captured] == [
        "simple_function",
        "refactor_code",
        "add_test",
    ]
    model = bm.MODELS["glm-5"]
    assert all(
        model_id == model["id"] and display == model["display"]
        for _, _, model_id, display in captured
    )
    rows = [
        json.loads(line)
        for line in output_path.read_text(encoding="utf-8").splitlines()
    ]
    assert [row["task"] for row in rows] == [
        "simple_function",
        "refactor_code",
        "add_test",
    ]
    assert all(row["model"] == model["display"] for row in rows)
    out = capsys.readouterr().out
    assert "BENCHMARKING 1 models × 3 tasks" in out
    assert f"Raw results saved to {output_path}" in out
    assert "BENCHMARK SUMMARY" in out
