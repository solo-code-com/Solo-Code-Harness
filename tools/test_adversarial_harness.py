#!/usr/bin/env python3
"""Adversarial regression suite for the harness gates.

Four groups, one per hole class measured against the shipped gates:

  1. executor bypass -- a write payload the orchestrator gate must not allow;
  2. fail-closed    -- a broken or unreadable toggle must keep the gate ON;
  3. data tier      -- an uncertain tier resolves to the strictest one;
  4. boundary       -- porcelain path parsing and gate fingerprints.

Every JavaScript case runs in ONE node process per group: the driver below
executes the real hook file once per case inside a fresh vm context, so the
suite spawns no process per test. The Python-side assertions call the modules
directly.
"""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tools import control_paths, guard_hook, protected_state, tier_gate

ROOT = Path(__file__).resolve().parent.parent
KILO_HOOK = ROOT / ".kilo" / "hooks" / "pre-tool-use" / "executor-mode.js"
SECRET_SCAN_HOOK = ROOT / ".kilo" / "hooks" / "pre-tool-use" / "secret-scan.js"
GATE_GUARD_HOOK = ROOT / ".kilo" / "hooks" / "pre-tool-use" / "gate-guard.js"

# Runs the real hook file per case inside this one process. Each case supplies
# its own cwd and stdin, because the hook resolves its project root via
# process.cwd() and reads the payload from stdin.
_DRIVER = r"""
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const hookPath = process.argv[1];
const source = fs.readFileSync(hookPath, 'utf8');

class HookExit extends Error {
  constructor(code) {
    super('hook-exit');
    this.code = code;
  }
}

function runCase(spec) {
  let stdout = '';
  let stderr = '';
  let code = 0;
  const handlers = {};
  const sandbox = {
    require: require,
    __dirname: path.dirname(hookPath),
    __filename: hookPath,
    console: console,
    process: {
      cwd: function () { return spec.cwd; },
      env: process.env,
      stdout: { write: function (chunk) { stdout += chunk; return true; } },
      stderr: { write: function (chunk) { stderr += chunk; return true; } },
      exit: function (value) { throw new HookExit(value === undefined ? 0 : value); },
      stdin: {
        setEncoding: function () {},
        resume: function () {},
        on: function (event, callback) { handlers[event] = callback; }
      }
    }
  };
  vm.createContext(sandbox);
  try {
    vm.runInContext(source, sandbox, { filename: hookPath });
    if (handlers.data) handlers.data(spec.stdin);
    if (handlers.end) handlers.end();
  } catch (error) {
    if (error instanceof HookExit) {
      code = error.code;
    } else {
      code = 1;
      stderr += String((error && error.stack) || error);
    }
  }
  return { code: code, stdout: stdout, stderr: stderr };
}

let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', function (chunk) { input += chunk; });
process.stdin.on('end', function () {
  const cases = JSON.parse(input);
  process.stdout.write(JSON.stringify(cases.map(runCase)));
});
process.stdin.resume();
"""


def _run_cases(cases: list[dict], hook: Path = KILO_HOOK) -> list[dict]:
    """Run every case through the real hook inside a single node process."""
    proc = subprocess.run(
        ["node", "-e", _DRIVER, str(hook)],
        input=json.dumps(cases),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _stdin_text(payload: object) -> str:
    """The stdin text for a payload.

    A str is already-encoded JSON: that is how a payload carrying the same key
    twice is expressed, which a dict cannot hold.
    """
    return payload if isinstance(payload, str) else json.dumps(payload)


def _case(cwd: Path, payload: object) -> dict:
    return {"cwd": str(cwd), "stdin": _stdin_text(payload)}


def _root(base: Path, state: str | bytes | None) -> Path:
    """Build a project root whose executor-mode toggle holds `state`."""
    base.mkdir(parents=True, exist_ok=True)
    (base / ".solocode").mkdir(parents=True, exist_ok=True)
    if state is not None:
        toggle = base / ".solocode" / "executor-mode"
        if isinstance(state, bytes):
            toggle.write_bytes(state)
        else:
            toggle.write_text(state, encoding="utf-8")
    return base


# ── Group 1: executor bypass (gate ON) ───────────────────────────────────

_BYPASS_IDS = ("E1", "E2", "E3", "E4", "E5")

# All five payloads run through the Kilo hook only. E2, E4 and E5 are also
# asserted against tools/guard_hook.py below; E1 and E3 are not, so the Python
# gate's answer to the 1.1 MB payload and to a well-formed NotebookEdit is not
# asserted in this group.
_BYPASS_PAYLOADS: dict[str, dict] = {
    # 1.1 MB cannot be inspected, so the truncation path must block.
    "E1": {
        "tool_name": "Write",
        "tool_input": {"file_path": "src/big.py", "content": "x" * 1_100_000},
    },
    "E2": {"tool_name": "Write", "tool_input": {"file_path": 123, "content": "x"}},
    # A real NotebookEdit payload names its target with notebook_path.
    "E3": {
        "tool_name": "NotebookEdit",
        "tool_input": {"notebook_path": "src/nb.ipynb", "new_source": "x"},
    },
    "E4": {
        "tool_name": "Write",
        "tool_input": {"file_path": ".solocode/executor-mode.bak"},
    },
    "E5": {"tool_name": "Write", "tool_input": {}},
}


@pytest.fixture(scope="module")
def bypass(tmp_path_factory):
    root = _root(tmp_path_factory.mktemp("bypass"), "on")
    results = dict(
        zip(
            _BYPASS_IDS,
            _run_cases(
                [_case(root, _BYPASS_PAYLOADS[case_id]) for case_id in _BYPASS_IDS]
            ),
            strict=True,
        )
    )
    for result in results.values():
        result["root"] = root
    return results


def _python_run(payload: object, root: Path, monkeypatch) -> tuple[int, str]:
    """Run tools/guard_hook.py's main() against one payload in-process.

    Returns the exit code and everything the hook printed, so a test can assert
    the denial reason and not only the code.
    """
    out = io.StringIO()
    err = io.StringIO()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    monkeypatch.setattr(sys, "stdin", io.StringIO(_stdin_text(payload)))
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    try:
        code = guard_hook.main()
    except SystemExit as exc:
        code = int(exc.code or 0)
    return code, out.getvalue() + err.getvalue()


def _python_exit_code(payload: object, root: Path, monkeypatch) -> int:
    return _python_run(payload, root, monkeypatch)[0]


def test_e1_oversized_payload_blocks(bypass):
    """1.1 MB cannot be inspected, so the truncation path must block."""
    assert bypass["E1"]["code"] == 2
    assert "truncated" in bypass["E1"]["stderr"]


def test_e2_non_string_file_path_blocks(bypass):
    assert bypass["E2"]["code"] == 2


def test_e3_notebook_edit_blocks(bypass):
    assert bypass["E3"]["code"] == 2


def test_e4_backup_toggle_path_blocks(bypass):
    assert bypass["E4"]["code"] == 2


def test_e5_missing_file_path_blocks(bypass):
    """An empty tool_input exited 2 before the shape check existed, so the
    denial message is what actually pins the new check."""
    assert bypass["E5"]["code"] == 2
    assert "no string file_path" in bypass["E5"]["stderr"]


@pytest.mark.parametrize("case_id", ["E2", "E4", "E5"])
def test_group1_payloads_deny_in_the_python_gate_too(bypass, monkeypatch, case_id):
    """Group 1 runs only the Kilo hook; the Python gate must agree on the same
    shapes: a non-string file_path, the backup toggle path and a missing path."""
    root = bypass[case_id]["root"]
    assert _python_exit_code(_BYPASS_PAYLOADS[case_id], root, monkeypatch) == 2


def test_python_gate_names_the_missing_file_path_denial(bypass, monkeypatch):
    root = bypass["E5"]["root"]
    code, output = _python_run(_BYPASS_PAYLOADS["E5"], root, monkeypatch)
    assert code == 2
    assert "no string file_path" in output


# ── Group 1b: a legitimate write passes when the gate is OFF ─────────────
# O1 pins the order the gate reads its state in: the toggle is read before the
# 1 MB size cap, so a disabled gate allows an oversized write instead of
# denying it. O2 pins the same disable state for a NotebookEdit, whose only
# assertion is the allow. Both run in both gates.
# No missing or non-string file_path is asserted here: with the gate OFF there
# is no shape denial to observe. E2 and E5 cover that shape with the gate ON.

_GATE_OFF_IDS = ("O1", "O2")

_GATE_OFF_PAYLOADS: dict[str, dict] = {
    "O1": {
        "tool_name": "Write",
        "tool_input": {"file_path": "src/big.py", "content": "x" * 1_100_000},
    },
    "O2": {
        "tool_name": "NotebookEdit",
        "tool_input": {"notebook_path": "src/nb.ipynb", "new_source": "x"},
    },
}


@pytest.fixture(scope="module")
def gate_off(tmp_path_factory):
    root = _root(tmp_path_factory.mktemp("gate-off"), "off")
    return {
        "root": root,
        "results": dict(
            zip(
                _GATE_OFF_IDS,
                _run_cases(
                    [
                        _case(root, _GATE_OFF_PAYLOADS[case_id])
                        for case_id in _GATE_OFF_IDS
                    ]
                ),
                strict=True,
            )
        ),
    }


def test_o1_oversized_write_allowed_when_the_gate_is_off(gate_off):
    assert gate_off["results"]["O1"]["code"] == 0


def test_o2_notebook_edit_allowed_when_the_gate_is_off(gate_off):
    assert gate_off["results"]["O2"]["code"] == 0


@pytest.mark.parametrize(
    ("case_id", "expected"),
    [("O1", 2), ("O2", 0)],
)
def test_gate_off_payloads_allowed_in_the_python_gate_too(
    gate_off, monkeypatch, case_id, expected
):
    assert (
        _python_exit_code(_GATE_OFF_PAYLOADS[case_id], gate_off["root"], monkeypatch)
        == expected
    )


# ── Group 1c: malformed payloads deny, never raise (Python gate) ─────────
# A raise exits 1, which a client reads as a non-blocking error, so C1, C2 and
# C3 must deny with exit 2 in tools/guard_hook.py: a top-level list, a content
# that is not a string, and an edit entry that is not an object. The Kilo hook
# is not asserted in this group; Group 1d covers the same three shapes for it.
# Asserted nowhere: a non-list edits value, an integer edit.new_string, an
# integer new_source, an integer tool_name and an integer tool_input.

_MALFORMED_PAYLOADS: dict[str, object] = {
    # A top-level list is not a tool call.
    "C1": [{"tool_name": "Write", "tool_input": {"file_path": "src/app.py"}}],
    # A content field that is not a string cannot be scanned.
    "C2": {
        "tool_name": "Write",
        "tool_input": {"file_path": "src/app.py", "content": 123},
    },
    # An edit entry that is not an object cannot be read.
    "C3": {
        "tool_name": "MultiEdit",
        "tool_input": {"file_path": "src/app.py", "edits": [123]},
    },
}


@pytest.mark.parametrize("case_id", ["C1", "C2", "C3"])
def test_malformed_payloads_deny_in_the_python_gate(bypass, monkeypatch, case_id):
    assert (
        _python_exit_code(
            _MALFORMED_PAYLOADS[case_id], bypass["E1"]["root"], monkeypatch
        )
        == 2
    )


def test_notebook_cell_source_is_scanned_for_secrets(gate_off, monkeypatch):
    """A notebook cell can carry a credential: new_source is inspected too."""
    payload = {
        "tool_name": "NotebookEdit",
        "tool_input": {
            "notebook_path": "src/nb.ipynb",
            "new_source": 'K = "AKIA' + 'IOSFODNN7EXAMPLE"',
        },
    }
    code, output = _python_run(payload, gate_off["root"], monkeypatch)
    assert code == 2
    assert "possible secret" in output


# ── Group 1d: shapes the two gates must answer the same way ─────────────
# Every case is one payload measured against BOTH gates, so a fix that lands in
# one engine and not the other shows up as a disagreement here. The expected
# pair is (executor-mode.js exit code, tools/guard_hook.py exit code), and every
# case is run with the toggle ON when the behaviour is a denial and OFF when it
# is not. All the executor-mode.js cases share ONE node process; the secret-scan
# case is the only second spawn, because it runs a different hook file.
#
# Each row pins the pair both gates answer for one payload. The HEAD comparison
# for these rows lives in the commit message, where it is dated and measured,
# not in a comment that nothing re-checks.

# R4 is spelled as raw JSON because it carries the same key twice: the first
# file_path names the exempt handoff inbox, and the second names the real target
# after the 1 MB truncation point. A dict cannot hold a duplicate key.
_R4_STDIN = (
    '{"tool_name":"Write","tool_input":{"file_path":'
    '".gemini/antigravity/handoff/inbox/big.md","content":"'
    + "x" * 1_100_000
    + '","file_path":"src/evil.py"}}'
)

_SHAPE_PAYLOADS: dict[str, object] = {
    # A. Payloads neither gate can inspect: no object, no string tool_name, no
    # object tool_input.
    "A0": [{"tool_name": "Write", "tool_input": {"file_path": "a.py"}}],
    "A1": None,
    "A2": {"tool_name": ["Write"], "tool_input": {"file_path": "a.py"}},
    "A3": {"tool_name": "Write", "tool_input": ["a.py"]},
    # C. 1.1 MB exceeds the hook's 1 MB read cap. The cap decides before the
    # exemption, so an oversized write blocks in both gates whatever path it
    # names -- the exempt handoff path included.
    "C0": {
        "tool_name": "Write",
        "tool_input": {
            "file_path": ".gemini/antigravity/handoff/inbox/big.md",
            "content": "x" * 1_100_000,
        },
    },
    "C1": {
        "tool_name": "Write",
        "tool_input": {"file_path": "src/big.py", "content": "x" * 1_100_000},
    },
    # D. Fields that cannot be scanned as strings.
    "D0": {
        "tool_name": "Write",
        "tool_input": {"file_path": "src/a.py", "content": 123},
    },
    "D1": {
        "tool_name": "MultiEdit",
        "tool_input": {"file_path": "a.py", "edits": [123]},
    },
    # E. NotebookEdit writes notebook_path; file_path is not its target, so the
    # exempt toggle path must not lend it an exemption.
    "E0": {
        "tool_name": "NotebookEdit",
        "tool_input": {
            "notebook_path": 123,
            "file_path": ".solocode/executor-mode",
            "new_source": "x",
        },
    },
    "E1": {
        "tool_name": "NotebookEdit",
        "tool_input": {
            "notebook_path": "src/evil.ipynb",
            "file_path": ".solocode/executor-mode",
            "new_source": "pwn",
        },
    },
    # R. An oversized write tries to lend itself the handoff exemption: through
    # a nested file_path, a nested tool_name, a nested notebook_path, and a
    # duplicated file_path key that names the real target past the cut. The cap
    # decides before the exemption, so none of them is read.
    "R1": {
        "tool_name": "Write",
        "tool_input": {
            "file_path": "src/evil.py",
            "meta": {"file_path": ".gemini/antigravity/handoff/inbox/big.md"},
            "content": "x" * 1_100_000,
        },
    },
    "R2": {
        "meta": {
            "tool_name": "Write",
            "file_path": ".gemini/antigravity/handoff/inbox/big.md",
        },
        "tool_name": "NotebookEdit",
        "tool_input": {
            "notebook_path": "src/evil.ipynb",
            "new_source": "x" * 1_100_000,
        },
    },
    "R3": {
        "tool_name": "NotebookEdit",
        "tool_input": {
            "notebook_path": "src/evil.ipynb",
            "meta": {"notebook_path": ".gemini/antigravity/handoff/inbox/big.md"},
            "new_source": "x" * 1_100_000,
        },
    },
    "R4": _R4_STDIN,
    # K. The escape that switches the gate off stays writable: a short Edit of
    # the toggle itself is delegation plumbing, not a code change.
    "K0": {
        "tool_name": "Edit",
        "tool_input": {
            "file_path": ".solocode/executor-mode",
            "old_string": "on",
            "new_string": "off",
        },
    },
}

_SHAPE_RUNS: tuple[tuple[str, str], ...] = (
    ("A0", "on"),
    ("A1", "on"),
    ("A2", "on"),
    ("A3", "on"),
    ("A0", "off"),
    ("A1", "off"),
    ("A2", "off"),
    ("A3", "off"),
    ("C0", "on"),
    ("C1", "on"),
    ("D0", "on"),
    ("D1", "on"),
    ("D0", "off"),
    ("D1", "off"),
    ("E0", "on"),
    ("E1", "on"),
    ("R1", "on"),
    ("R2", "on"),
    ("R3", "on"),
    ("R4", "on"),
    ("K0", "on"),
    ("K0", "off"),
)


@pytest.fixture(scope="module")
def shapes(tmp_path_factory):
    base = tmp_path_factory.mktemp("shapes")
    # "off\n" is an off value in both gates: the trailing newline is one of the
    # four ASCII whitespace characters each strip allows.
    roots = {"on": _root(base / "on", "on"), "off": _root(base / "off", "off\n")}
    results = _run_cases(
        [
            _case(roots[state], _SHAPE_PAYLOADS[case_id])
            for case_id, state in _SHAPE_RUNS
        ]
    )
    return {
        "roots": roots,
        "results": dict(zip(_SHAPE_RUNS, results, strict=True)),
    }


def _pair(shapes, case_id: str, state: str, monkeypatch) -> tuple[int, int]:
    """The (Kilo hook, Python gate) exit codes for one case in one gate state."""
    return (
        shapes["results"][(case_id, state)]["code"],
        _python_exit_code(
            _SHAPE_PAYLOADS[case_id], shapes["roots"][state], monkeypatch
        ),
    )


@pytest.mark.parametrize("case_id", ["A0", "A1", "A2", "A3"])
def test_a_uninspectable_payload_denies_in_both_gates(shapes, monkeypatch, case_id):
    """A top-level list, null, a non-string tool_name and a non-object
    tool_input cannot be inspected, so neither gate may read them as ALLOW."""
    assert _pair(shapes, case_id, "on", monkeypatch) == (2, 2)


@pytest.mark.parametrize("case_id", ["A0", "A1", "A2", "A3"])
def test_b_the_same_payloads_allow_once_the_toggle_says_off(
    shapes, monkeypatch, case_id
):
    """`off` plus a trailing newline is an off value, so a payload that cannot
    be inspected is still no reason to deny: the gate is disabled."""
    assert _pair(shapes, case_id, "off", monkeypatch) == (0, 0)


def test_c_the_size_cap_outranks_the_handoff_exemption(shapes, monkeypatch):
    """1.1 MB cannot be inspected, so the cap decides first: an oversized write
    blocks in both gates even on the exempt handoff path, and the same size
    elsewhere still blocks."""
    assert _pair(shapes, "C0", "on", monkeypatch) == (2, 2)
    assert _pair(shapes, "C1", "on", monkeypatch) == (2, 2)


@pytest.mark.parametrize("case_id", ["D0", "D1"])
def test_d_unscannable_field_denies_with_the_gate_on_and_allows_with_it_off(
    shapes, monkeypatch, case_id
):
    """A content that is not a string and an edit entry that is not an object
    cannot be inspected. They deny while the gate is ON and are allowed once it
    is OFF, where they cannot become a write."""
    assert _pair(shapes, case_id, "on", monkeypatch) == (2, 2)
    assert _pair(shapes, case_id, "off", monkeypatch) == (0, 0)


@pytest.mark.parametrize("case_id", ["E0", "E1"])
def test_e_a_notebook_cannot_borrow_the_exemption_through_file_path(
    shapes, monkeypatch, case_id
):
    """The exempt toggle path carried in file_path must not rescue a
    NotebookEdit whose real target, notebook_path, is non-string or not
    exempt."""
    assert _pair(shapes, case_id, "on", monkeypatch) == (2, 2)


def test_r1_oversized_write_cannot_borrow_the_exemption_through_a_nested_file_path(
    shapes, monkeypatch
):
    """The exempt path sits in tool_input.meta.file_path while the write
    targets src/evil.py, so the payload is past the cap and uninspectable."""
    assert _pair(shapes, "R1", "on", monkeypatch) == (2, 2)


def test_r2_oversized_write_cannot_borrow_the_exemption_through_a_nested_tool_name(
    shapes, monkeypatch
):
    """A nested meta.tool_name spells Write over the exempt meta.file_path, so
    the payload could be read as that Write instead of a NotebookEdit of
    src/evil.ipynb."""
    assert _pair(shapes, "R2", "on", monkeypatch) == (2, 2)


def test_r3_oversized_write_cannot_borrow_the_exemption_through_a_nested_notebook_path(
    shapes, monkeypatch
):
    """A nested meta.notebook_path named the exempt inbox and could overwrite
    the real target when the truncated text was read."""
    assert _pair(shapes, "R3", "on", monkeypatch) == (2, 2)


def test_r4_oversized_write_cannot_borrow_the_exemption_through_a_duplicate_key(
    shapes, monkeypatch
):
    """The duplicate file_path that names the real target, src/evil.py, sits
    past the truncation point; the first one names the exempt inbox."""
    assert _pair(shapes, "R4", "on", monkeypatch) == (2, 2)


def test_k_the_toggle_edit_stays_writable_in_both_gates(shapes, monkeypatch):
    """A short Edit of .solocode/executor-mode is how the gate is switched off
    from inside a session, so it is allowed with the toggle ON and with it OFF."""
    assert _pair(shapes, "K0", "on", monkeypatch) == (0, 0)
    assert _pair(shapes, "K0", "off", monkeypatch) == (0, 0)


def test_f_a_secret_in_a_notebook_cell_blocks_in_both_scanners(shapes, monkeypatch):
    """NotebookEdit carries its content in new_source, so the Kilo secret hook
    and the Python gate must both read it and both block."""
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    payload = {
        "tool_name": "NotebookEdit",
        "tool_input": {"notebook_path": "src/nb.ipynb", "new_source": f'K = "{key}"'},
    }
    scanned = _run_cases([_case(shapes["roots"]["on"], payload)], hook=SECRET_SCAN_HOOK)
    assert scanned[0]["code"] == 2
    assert _python_exit_code(payload, shapes["roots"]["on"], monkeypatch) == 2


@pytest.mark.parametrize("extra", [{"content": "hello"}, {"file_path": "README.md"}])
def test_f2_a_notebook_secret_is_still_caught_beside_another_field(
    shapes, monkeypatch, extra
):
    """A payload that carries content or file_path beside new_source must not
    hide the cell's credential: every present content field is scanned, and a
    NotebookEdit is judged on notebook_path, not on a README path."""
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    payload = {
        "tool_name": "NotebookEdit",
        "tool_input": {
            "notebook_path": "src/nb.ipynb",
            "new_source": f'K = "{key}"',
            **extra,
        },
    }
    scanned = _run_cases([_case(shapes["roots"]["on"], payload)], hook=SECRET_SCAN_HOOK)
    assert scanned[0]["code"] == 2
    assert _python_exit_code(payload, shapes["roots"]["on"], monkeypatch) == 2


# ── Group 2: fail-closed toggle, Kilo hook ───────────────────────────────

_FAILCLOSED_IDS = (
    "F1",
    "F2",
    "F3",
    "F4-nul",
    "F4-of",
    "F5",
    "F5-nbsp",
    "F6-ff",
    "F6-vt",
)
_WRITE_PAYLOAD = {
    "tool_name": "Write",
    "tool_input": {"file_path": "src/app.py", "content": "x"},
}


@pytest.fixture(scope="module")
def failclosed(tmp_path_factory):
    base = tmp_path_factory.mktemp("failclosed")

    f1 = _root(base / "f1", None)
    (f1 / ".solocode" / "executor-mode").mkdir()

    f2 = _root(base / "f2", "")

    f3 = _root(base / "f3", "off")
    (f3 / ".solocode" / "executor-mode").unlink()

    f4_nul = _root(base / "f4-nul", b"off\x00")
    f4_of = _root(base / "f4-of", "of")

    f5 = _root(base / "f5", b"\xef\xbb\xbfoff")
    # `off` followed by U+00A0: a full Unicode strip removes it, so this is the
    # case the ASCII-only strip decides.
    f5_nbsp = _root(base / "f5-nbsp", "off\u00a0")

    f6_ff = _root(base / "f6-ff", b"off\x0c")
    f6_vt = _root(base / "f6-vt", b"off\x0b")

    roots = dict(
        zip(
            _FAILCLOSED_IDS,
            (f1, f2, f3, f4_nul, f4_of, f5, f5_nbsp, f6_ff, f6_vt),
            strict=True,
        )
    )
    results = dict(
        zip(
            _FAILCLOSED_IDS,
            _run_cases([_case(root, _WRITE_PAYLOAD) for root in roots.values()]),
            strict=True,
        )
    )
    for key, result in results.items():
        result["root"] = roots[key]
    return results


def test_f1_toggle_directory_blocks(failclosed):
    assert failclosed["F1"]["code"] == 2


def test_f2_zero_byte_toggle_blocks(failclosed):
    assert failclosed["F2"]["code"] == 2


def test_f3_toggle_deleted_after_off_blocks(failclosed):
    assert failclosed["F3"]["code"] == 2


@pytest.mark.parametrize("case_id", ["F4-nul", "F4-of"])
def test_f4_malformed_off_spelling_blocks(failclosed, case_id):
    assert failclosed[case_id]["code"] == 2


def test_f5_bom_plus_off_blocks_in_the_kilo_gate(failclosed):
    """String.trim() removes U+FEFF, so a BOM-prefixed `off` used to read as off."""
    assert failclosed["F5"]["code"] == 2


def test_f5_nbsp_after_off_blocks_in_both_gates(failclosed, monkeypatch):
    """`off` + U+00A0 is malformed, so the gate stays ON in both engines.

    A full Unicode strip removes U+00A0 and would read the value as off; only
    the ASCII-only strip (space, tab, CR, LF) keeps it malformed. Python's plain
    str.strip() is Unicode-aware, so this case -- unlike the BOM -- fails with
    the old code.
    """
    assert failclosed["F5-nbsp"]["code"] == 2
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(failclosed["F5-nbsp"]["root"]))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_WRITE_PAYLOAD)))
    with pytest.raises(SystemExit) as exc:
        guard_hook.main()
    assert exc.value.code == 2


@pytest.mark.parametrize("case_id", ["F6-ff", "F6-vt"])
def test_f6_whitespace_after_off_blocks_in_both_gates(failclosed, monkeypatch, case_id):
    """A form feed or vertical tab after `off` is a malformed value in both
    gates, so the toggle stays ON rather than one engine accepting a spelling
    the other refuses.

    Only the two trailing bytes above are pinned. Whitespace BEFORE `off` is
    asserted in neither gate, U+00A0 is F5-nbsp, and the UTF-8 BOM is F5 in the
    Kilo hook alone: tools/guard_hook.py, .opencode/plugins/harness/index.js and
    tools/gui_server.py are not exercised for the BOM here.
    """
    assert failclosed[case_id]["code"] == 2
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(failclosed[case_id]["root"]))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_WRITE_PAYLOAD)))
    with pytest.raises(SystemExit) as exc:
        guard_hook.main()
    assert exc.value.code == 2


# ── Group 3: data tier ──────────────────────────────────────────────────


def test_t1_no_marker_resolves_client(tmp_path):
    assert tier_gate.resolve_tier(tmp_path) == "client"


def test_t2_invalid_marker_value_resolves_client(tmp_path):
    (tmp_path / ".harness-tier").write_text("personal please\n", encoding="utf-8")
    assert tier_gate.resolve_tier(tmp_path) == "client"


def test_t3_marker_directory_resolves_client(tmp_path):
    (tmp_path / ".harness-tier").mkdir()
    assert tier_gate.resolve_tier(tmp_path) == "client"


def test_t4_banned_host_in_project_config_refuses(tmp_path, monkeypatch):
    host = "banned.invalid.example"
    (tmp_path / ".harness-tier").write_text("client\n", encoding="utf-8")
    config = tmp_path / ".opencode" / "opencode.json"
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps({"settings": {"baseURL": f"https://{host}/v1"}}), encoding="utf-8"
    )
    monkeypatch.setattr(tier_gate, "BANNED_HOSTS", frozenset({host}))
    reason = tier_gate.refusal_for_project(tmp_path)
    assert reason is not None
    assert host in reason
    assert str(Path(".opencode") / "opencode.json") in reason


def test_t5_banned_host_in_listed_env_var_refuses(tmp_path, monkeypatch):
    host = "banned.invalid.example"
    var = "DEEPSEEK_BASE_URL"
    (tmp_path / ".harness-tier").write_text("client\n", encoding="utf-8")
    monkeypatch.setattr(tier_gate, "BANNED_HOSTS", frozenset({host}))
    monkeypatch.setenv(var, f"https://{host}/v1")
    reason = tier_gate.refusal_for_project(tmp_path, var_names=(var,))
    assert reason is not None
    assert var in reason


# ── Group 4: boundary ───────────────────────────────────────────────────


def test_b1_quoted_source_with_rename_separator_reports_destination():
    line = 'R  "src/x -> y.py" -> tools/z.py'
    assert control_paths.violations(line) == ["tools/z.py"]


def test_b2_rename_out_of_control_path_reports_source():
    assert control_paths.violations("R  tools/a.py -> src/b.py") == ["tools/a.py"]


def test_b3_reports_normalized_control_path():
    for line in (r" M ./tools/deploy.py", r" M tools\deploy.py"):
        assert control_paths.violations(line) == ["tools/deploy.py"]
    expected = ["Tools/deploy.py"] if os.name == "nt" else []
    assert control_paths.violations(" M Tools/deploy.py") == expected


def test_b4_quoted_path_holding_a_space_reports_it():
    assert control_paths.violations(' M "tools/deploy now.py"') == [
        "tools/deploy now.py"
    ]


def test_b6_quoted_bracket_source_reports_destination():
    """The shape git emits here: brackets and spaces force the quotes."""
    line = 'R  "src/odd (paren) [br].py" -> tools/z.py'
    assert control_paths.changed_paths(line) == [
        "src/odd (paren) [br].py",
        "tools/z.py",
    ]
    assert control_paths.violations(line) == ["tools/z.py"]


def test_b5_gate_fingerprint_tracks_executor_mode_js(tmp_path):
    rel = ".kilo/hooks/pre-tool-use/executor-mode.js"
    target = tmp_path / rel
    target.parent.mkdir(parents=True)
    target.write_text("// one\n", encoding="utf-8")
    before = protected_state.gate_fingerprint(tmp_path)
    target.write_text("// two\n", encoding="utf-8")
    after = protected_state.gate_fingerprint(tmp_path)
    assert before[rel] != after[rel]
    assert protected_state.gate_changes(before, after) == [rel]


# ── Group 5: gate-guard.js obfuscation bypass classes ────────────────────
_B64_RM_TMP = "cm0gLWZyIC90bXAveA"
_B64_SHUTDOWN = "c2h1dGRvd24gLWggbm93"
_B64_FORK_BOMB = base64.b64encode(b":(){ : | : & };:").decode()

_GATE_GUARD_BLOCKED = [
    ":(){ :|:& };:",
    ":() { : | : & }; :",
    'bash -c ":(){ : | : & };:"',
    "sudo :(){ :|:& };:",
    "echo ok && :(){ :|:& };:",
    "eval ':() { : | : & }; :'",
    'bash -c "bash -c \\"echo ' + _B64_FORK_BOMB + ' | base64 -d | sh\\""',
    f"echo ok\necho {_B64_RM_TMP} | base64 -d | sh",
    f"echo {_B64_SHUTDOWN} | base64 -d | pwsh -Command -",
    "{rm,--recursive,--force,/}",
    "env A=1 {rm,~,-rfv}",
    "nice {rm,-r,-f,/bin}",
    "C='rm -fr /opt/'; $C",
    "time C='rm --recursive --force *'; $C",
    "echo ok; C='reboot'; $C",
    "C='chmod -R 777 /dev'; $C",
    "eval 'echo ok; rm --no-preserve-root --recursive --force /etc'",
    "eval 'echo ok; :(){ :|:& };:'",
    'rm ~ "-rfv"',
    'eval \'rm "-r" "-f" *\'',
    'chown "-R" root /bin',
    'xargs rm /boot/ "-rfv"',
    "echo ok\nvssadmin delete shadows /all /quiet",
    'powershell -Command "echo ok\nclear-disk -Number 0"',
    'cmd /c "echo ok\ndiskpart /s cleanup.txt"',
    "echo ok\n   format C: /q",
    "ECHO OK\nDEL /F /S /Q C:\\WINDOWS\\*",
]

_GATE_GUARD_ALLOWED = [
    "rg ':(){ :|:& };:' .",
    "rg \"bash -c ':(){ :|:& };:'\" .",
    "rg '{rm,-r,-f,/bin}' .",
    """rg "C='rm -fr /opt/'; $C" .""",
    "MSG='rm -rf /'; echo $MSG",
    """rg "eval 'echo ok; rm -rf /'" .""",
    """rg 'x; eval "rm -rf /"' .""",
    """rg 'rm "-rf" /' .""",
    'chown "-R" root /tmp/data',
    "echo ok\necho done",
    "echo aGVsbG8= | base64 -d",
]


@pytest.fixture(scope="module")
def gate_guard_results() -> dict[str, dict]:
    """Every gate-guard.js case in ONE node process for the module."""
    commands = _GATE_GUARD_BLOCKED + _GATE_GUARD_ALLOWED
    cases = [
        _case(
            ROOT,
            {"tool_name": "Bash", "tool_input": {"command": command}},
        )
        for command in commands
    ]
    return dict(zip(commands, _run_cases(cases, hook=GATE_GUARD_HOOK), strict=True))


@pytest.mark.parametrize("command", _GATE_GUARD_BLOCKED)
def test_gate_guard_blocks_new_obfuscation_classes(command, gate_guard_results):
    assert gate_guard_results[command]["code"] == 2


@pytest.mark.parametrize("command", _GATE_GUARD_ALLOWED)
def test_gate_guard_allows_new_obfuscation_benign_twins(command, gate_guard_results):
    assert gate_guard_results[command]["code"] == 0
