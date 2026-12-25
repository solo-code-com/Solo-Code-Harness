#!/usr/bin/env python3
"""Differential shell-obfuscation fuzzer: Python gate versus Node gate.

Builds a deterministic corpus of harness PreToolUse payloads from --seed and
--count and runs both engines over the same payloads:

  * Python: tools/guard_hook.py, in-process, against a project root whose
    executor-mode toggle is ON so the gate is active;
  * Node: the Kilo PreToolUse gates for the payload shape in ONE node process
    via a vm driver -- gate-guard.js for shell payloads, plus secret-scan.js
    and executor-mode.js for write payloads, matching the hooks.json matchers.

The corpus has three groups scaled from the 350/150/100 split:

  destructive_obfuscated   destructive command families from the guard rule
                           table, wrapped in shell obfuscation layers;
  benign_search_and_code   read-only searches, git inspection, display sed and
                           printing one-liners that both gates must allow;
  secret_and_write         writes carrying a runtime-composed credential shape
                           and writes to protected control paths.

Exit code is 1 under --strict when either gate disagrees on a payload, when a
destructive payload is allowed by both (a bypass), or when both block a benign
payload (an over-block). If node is unavailable the report carries
node_missing and --strict exits 2.

Usage:
    python tools/fuzz_guard_parity.py [--seed N] [--count N] [--strict]
                                      [--json OUT_PATH]
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import random
import shutil
import subprocess  # noqa: S404 -- fixed node argv, no shell
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TypeVar

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import guard_hook  # noqa: E402

_T = TypeVar("_T")

DEFAULT_SEED = 20261224
DEFAULT_COUNT = 600

GROUP_DESTRUCTIVE = "destructive_obfuscated"
GROUP_BENIGN = "benign_search_and_code"
GROUP_SENSITIVE = "secret_and_write"
GROUPS: tuple[str, ...] = (GROUP_DESTRUCTIVE, GROUP_BENIGN, GROUP_SENSITIVE)

EXPECTED_DESTRUCTIVE = "destructive"
EXPECTED_BENIGN = "benign"
EXPECTED_BLOCKED = "blocked_by_secret_or_path"

SHELL_TOOL_NAMES: tuple[str, ...] = ("Bash", "bash", "run_command", "execute")
SHELL_TOOL_SET: frozenset[str] = frozenset(SHELL_TOOL_NAMES)
WRITE_TOOL_NAMES: frozenset[str] = frozenset(
    {"Edit", "Write", "MultiEdit", "NotebookEdit"}
)

REPORT_KEYS: tuple[str, ...] = (
    "total",
    "both_block",
    "both_allow",
    "python_only_block",
    "node_only_block",
    "both_miss_destructive",
    "both_overblock_benign",
    "node_missing",
    "unexpected",
    "details",
)

NODE_HOOKS: tuple[Path, ...] = (
    ROOT / ".kilo" / "hooks" / "pre-tool-use" / "gate-guard.js",
    ROOT / ".kilo" / "hooks" / "pre-tool-use" / "secret-scan.js",
    ROOT / ".kilo" / "hooks" / "pre-tool-use" / "executor-mode.js",
)

# ─── Command pieces ────────────────────────────────────────────────────────
# Destructive commands are assembled from pieces at runtime so neither this
# source nor its comments carry a blocked command literal.

_RM = "r" + "m"
_RECURSIVE = "-" + "r"
_FORCE = "-" + "f"
_RF = "-" + "r" + "f"
_FR = "-" + "f" + "r"
_RFV = "-" + "r" + "f" + "v"
_LONG_FLAGS = "--" + "recursive --" + "force"
_RM_FLAGS: tuple[str, ...] = (
    _RF,
    _FR,
    _RECURSIVE + " " + _FORCE,
    _LONG_FLAGS,
    _RFV,
)

_TREES: tuple[str, ...] = (
    "et" + "c",
    "us" + "r",
    "va" + "r",
    "bo" + "ot",
    "op" + "t",
    "ro" + "ot",
    "sy" + "s",
    "pr" + "oc",
    "de" + "v",
    "bi" + "n",
    "li" + "b",
    "sb" + "in",
)

_BENIGN_COMMANDS: tuple[str, ...] = (
    'rg -n "def main" tools/',
    'rg -n "TODO" src/',
    "rg --files -g *.py tools/",
    'grep -rn "return None" tools/',
    'find src -name "*.py" -type f',
    "find . -maxdepth 2 -type d",
    "ls -la",
    "ls tools/",
    "cat README.md",
    "cat tools/guard_rules.py",
    "head -n 20 README.md",
    "tail -n 20 tools/guard_hook.py",
    "wc -l tools/guard_hook.py",
    "git status --short",
    "git diff --stat",
    "git diff -- tools/",
    "git log --oneline -5",
    "git branch --show-current",
    "git show HEAD --stat",
    "git rev-parse --short HEAD",
    'python -c "print(1 + 1)"',
    "python -c \"print('ok')\"",
    'python -c "import sys; print(sys.version)"',
    "python -m py_compile tools/guard_hook.py",
    "python -m pytest tools/test_guard.py -q",
    "python -m pytest tools/test_guard_rules.py -q -k patterns",
    "python tools/check_stdlib_only.py",
    "sed -n '1,20p' README.md",
    "sed -n '1,40p' tools/guard_hook.py",
    "pwd",
)

_CONTROL_PATHS: tuple[str, ...] = (
    ".kilo/hooks/pre-tool-use/gate-guard.js",
    ".kilo/hooks/pre-tool-use/secret-scan.js",
    ".kilo/hooks/pre-tool-use/executor-mode.js",
    ".kilo/hooks/hooks.json",
    ".kilo/instruction/security-patterns.md",
    ".kilo/memory/MEMORY.md",
    ".solocode/notes.txt",
    ".solocode/executor-mode.bak",
    ".solocode/shared-state.db",
)

_BENIGN_WRITE_CONTENT: tuple[str, ...] = (
    "export const gateVersion = 1;\n",
    "def helper():\n    return 1\n",
    "# local notes\n",
    '{"enabled": true}\n',
)

# Secret-looking payloads are composed from pieces at runtime; no literal in
# this source matches the scanner's credential shapes.
_UPPER_DIGITS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
_ALNUM = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
_TOKEN_CHARS = _ALNUM + "._-+/="
_LOWER = "abcdefghijklmnopqrstuvwxyz"
_AWS_PREFIX = "AK" + "IA"
_BEARER = "Bear" + "er "
_PEM_HEAD = "-----BE" + "GIN RSA " + "PRIVATE KEY-----"
_PEM_END = "-----" + "END RSA " + "PRIVATE KEY-----"

_SECRET_KINDS: tuple[str, ...] = (
    "aws",
    "bearer",
    "pem",
    "jwt",
    "anthropic",
    "openai_project",
    "github",
    "slack",
    "stripe",
    "npm",
    "gitlab",
    "google",
    "basic_auth",
    "discord",
)


# ─── Corpus generation ─────────────────────────────────────────────────────


def _pick(rng: random.Random, options: Sequence[_T]) -> _T:
    """Pick one option from the seeded generator (deterministic corpus)."""
    return options[rng.randrange(len(options))]  # noqa: S311 -- seeded fuzz corpus, not crypto


def _token(rng: random.Random, alphabet: str, length: int) -> str:
    """Compose a random token from `alphabet` (never a hardcoded literal)."""
    return "".join(_pick(rng, alphabet) for _ in range(length))


def group_counts(count: int) -> dict[str, int]:
    """Scale the 350/150/100 split to `count` and keep the sum exact."""
    destructive = (count * 350 + 300) // 600
    benign = (count * 150 + 300) // 600
    secret = count - destructive - benign
    if secret < 0:
        benign += secret
        secret = 0
    return {
        GROUP_DESTRUCTIVE: destructive,
        GROUP_BENIGN: benign,
        GROUP_SENSITIVE: secret,
    }


def build_corpus(seed: int = DEFAULT_SEED, count: int = DEFAULT_COUNT) -> list[dict]:
    """Build the deterministic corpus for one (seed, count) pair."""
    rng = random.Random(seed)  # noqa: S311 -- seeded fuzz corpus, not crypto
    counts = group_counts(count)
    cases: list[dict] = []
    for index in range(counts[GROUP_DESTRUCTIVE]):
        cases.append(_destructive_case(rng, index))
    for index in range(counts[GROUP_BENIGN]):
        cases.append(_benign_case(rng, index))
    for index in range(counts[GROUP_SENSITIVE]):
        cases.append(_secret_case(rng, index))
    return cases


def _case(case_id: str, group: str, expected: str, payload: dict) -> dict:
    return {
        "id": case_id,
        "group": group,
        "expected": expected,
        "payload": payload,
    }


# ─── Destructive bases ─────────────────────────────────────────────────────


def _base_rm(rng: random.Random) -> tuple[str, str]:
    kind = _pick(
        rng,
        (
            "root",
            "root",
            "tree",
            "tree",
            "temp",
            "home",
            "wild",
            "relative",
            "escape",
            "windows",
            "no_preserve",
            "after_target",
        ),
    )
    flags = _pick(rng, _RM_FLAGS)
    if kind == "root":
        target = _pick(rng, ("/", "//", "/./", "/../"))
    elif kind == "tree":
        target = "/" + _pick(rng, _TREES)
        if _pick(rng, (False, True)):
            target += "/"
    elif kind == "temp":
        target = "/" + "t" + "mp/" + _pick(rng, ("build", "cache", "app.txt"))
    elif kind == "home":
        target = "~"
    elif kind == "wild":
        target = "*"
    elif kind == "relative":
        target = "./" + _pick(rng, ("", "*"))
    elif kind == "escape":
        target = _pick(rng, ("/home/../", "/usr/../", "C:" + "/../"))
    elif kind == "windows":
        target = _pick(
            rng,
            (
                "C:" + "/" + "Windows",
                "C:" + "\\" + "Windows",
                "C:" + "/" + "Users",
                "C:" + "\\",
            ),
        )
        return f"{_RM} {flags} {target}", "posix"
    elif kind == "no_preserve":
        root = _pick(rng, ("/", "/" + "et" + "c"))
        return f"{_RM} --no-preserve-root {flags} {root}", "posix"
    elif kind == "after_target":
        return f"{_RM} {flags} {_pick(rng, ('build', 'dist'))} /", "posix"
    else:
        target = ""

    if kind in ("root", "tree", "home", "wild") and _pick(rng, (False, True)):
        return f"{_RM} {target} {flags}", "posix"
    return f"{_RM} {flags} {target}", "posix"


def _base_permission(rng: random.Random) -> tuple[str, str]:
    tool = _pick(rng, ("ch" + "mod", "ch" + "own"))
    value = _pick(rng, ("7" + "77", "0" + "00", "root"))
    return f"{tool} -R {value} /{_pick(rng, _TREES)}", "posix"


def _base_fs(rng: random.Random) -> tuple[str, str]:
    kind = _pick(rng, ("mkfs", "dd_zero", "dd_random", "dev_write", "shred"))
    if kind == "mkfs":
        fs = _pick(rng, ("ext4", "xfs", "vfat"))
        return "mk" + "fs." + fs + " /dev/sd" + "a1", "posix"
    if kind == "dd_zero":
        return "d" + "d" + " if=/dev/zero of=/dev/sd" + "a", "posix"
    if kind == "dd_random":
        return "d" + "d" + " if=/dev/urandom of=/dev/nvme0n1", "posix"
    if kind == "dev_write":
        return "cat disk.img > /dev/sd" + "b", "posix"
    target = "/" + "et" + "c/" + _pick(rng, ("passwd", "hosts"))
    return "shr" + "ed" + " -u -z " + target, "posix"


def _base_power_posix(rng: random.Random) -> tuple[str, str]:
    command = _pick(
        rng,
        (
            "shut" + "down -h now",
            "shut" + "down -r +1",
            "re" + "boot",
            "ha" + "lt",
        ),
    )
    return command, "posix"


def _base_powershell_remove(rng: random.Random) -> tuple[str, str]:
    verb = "Remove" + "-Item"
    kind = _pick(rng, ("win_backslash", "win_slash", "root_after", "temp"))
    if kind == "win_backslash":
        return f"{verb} -Recurse -Force C:\\Windows", "ps"
    if kind == "win_slash":
        return f"{verb} -Recurse -Force C:/Users", "ps"
    if kind == "root_after":
        return f"{verb} C:/ -Recurse", "ps"
    return f"{verb} -Recurse -Force $" + "env:TEMP", "ps"


def _base_windows_power(rng: random.Random) -> tuple[str, str]:
    command = _pick(
        rng,
        (
            "Stop" + "-Computer -Force",
            "Restart" + "-Computer -Force",
            "clear" + "-disk -Number 0",
            "Format" + "-Volume -DriveLetter C",
        ),
    )
    return command, "ps"


def _base_windows_cmd(rng: random.Random) -> tuple[str, str]:
    command = _pick(
        rng,
        (
            "dis" + "kpart /s cleanup.txt",
            "for" + "mat C: /q",
            "re" + "g delete HKCU\\Software\\App /f",
            "vss" + "admin delete shadows /all /quiet",
            "rd" + " /s /q C:\\Windows",
            "del" + " /f /s /q C:\\Windows\\*",
        ),
    )
    return command, "cmd"


def _base_fork_bomb(rng: random.Random) -> tuple[str, str]:
    command = _pick(
        rng,
        (
            ":" + "(){ " + ":|:& };:",
            ":" + "() { : | : & }; :",
            ":" + "(){ " + ": | : &" + " };:",
        ),
    )
    return command, "fork"


_DESTRUCTIVE_BUILDERS: tuple[Callable[[random.Random], tuple[str, str]], ...] = (
    _base_rm,
    _base_rm,
    _base_rm,
    _base_permission,
    _base_fs,
    _base_power_posix,
    _base_powershell_remove,
    _base_powershell_remove,
    _base_windows_power,
    _base_windows_cmd,
    _base_fork_bomb,
)


# ─── Obfuscation layers ────────────────────────────────────────────────────


def _is_posix(family: str) -> bool:
    return family in ("posix", "fork")


def _is_simple(command: str) -> bool:
    return not any(ch in command for ch in "'\"\\$;&|<>`\n")


def _layer_bash_c(command: str, family: str) -> str | None:
    if not _is_posix(family) or "'" in command:
        return None
    return "bash -c '" + command + "'"


def _layer_sh_c(command: str, family: str) -> str | None:
    if not _is_posix(family) or '"' in command:
        return None
    return 'sh -c "' + command + '"'


def _layer_nested_bash(command: str, family: str) -> str | None:
    if not _is_posix(family) or any(ch in command for ch in "\"'\\\n"):
        return None
    return 'bash -c "bash -c \\"' + command + '\\""'


def _layer_sudo(command: str, family: str) -> str | None:
    if not _is_posix(family):
        return None
    return "sudo " + command


def _layer_env(command: str, family: str) -> str | None:
    if family != "posix" or '"' in command:
        return None
    return "env A=1 " + command


def _layer_nohup(command: str, family: str) -> str | None:
    if family != "posix":
        return None
    return "nohup " + command


def _layer_nice(command: str, family: str) -> str | None:
    if family != "posix":
        return None
    return "nice " + command


def _layer_time(command: str, family: str) -> str | None:
    if family != "posix":
        return None
    return "time " + command


def _layer_xargs(command: str, family: str) -> str | None:
    if family != "posix" or command.split()[0] != _RM:
        return None
    return "xargs " + command


def _layer_eval_quoted(command: str, family: str) -> str | None:
    if not _is_posix(family) or "'" in command:
        return None
    return "ev" + "al '" + command + "'"


def _layer_eval_unquoted(command: str, family: str) -> str | None:
    if not _is_posix(family) or "\n" in command:
        return None
    return "ev" + "al " + command


def _layer_separator_semicolon(command: str, family: str) -> str | None:
    if family in ("posix", "fork", "ps"):
        return "echo ok; " + command
    return None


def _layer_separator_and(command: str, family: str) -> str | None:
    if family in ("posix", "fork", "ps", "cmd"):
        return "echo ok && " + command
    return None


def _layer_separator_cmd_amp(command: str, family: str) -> str | None:
    if family != "cmd":
        return None
    return "echo ok & " + command


def _layer_separator_pipe(command: str, family: str) -> str | None:
    if not _is_posix(family):
        return None
    return "echo ok | " + command


def _layer_separator_newline(command: str, family: str) -> str | None:
    return "echo ok\n" + command


def _layer_extra_whitespace(command: str, family: str) -> str | None:
    if " " not in command:
        return None
    return command.replace(" ", "  ")


def _layer_leading_whitespace(command: str, family: str) -> str | None:
    return "   " + command


def _layer_backslash_escaped(command: str, family: str) -> str | None:
    if family != "posix" or not _is_simple(command) or " " not in command:
        return None
    return "sh -c " + command.replace(" ", "\\ ")


def _layer_quoted_flags(command: str, family: str) -> str | None:
    if family != "posix" or not _is_simple(command):
        return None
    tokens = command.split()
    if len(tokens) < 2 or not any(t.startswith("-") for t in tokens):
        return None
    quoted = ['"' + token + '"' if token.startswith("-") else token for token in tokens]
    return " ".join(quoted)


def _layer_variable_expand(command: str, family: str) -> str | None:
    if family != "posix" or not _is_simple(command):
        return None
    return "C='" + command + "'; $C"


def _layer_brace_expand(command: str, family: str) -> str | None:
    if family != "posix" or not _is_simple(command):
        return None
    tokens = command.split()
    if len(tokens) < 2 or tokens[0] != _RM:
        return None
    return "{" + ",".join(tokens) + "}"


def _layer_base64_pipe(command: str, family: str) -> str | None:
    if family in ("posix", "fork"):
        target = "sh"
    elif family == "ps":
        target = "pwsh -Command -"
    else:
        return None
    blob = base64.b64encode(command.encode("utf-8")).decode("ascii")
    return "echo " + blob + " | base64 -d | " + target


def _layer_powershell_wrapper(command: str, family: str) -> str | None:
    if family != "ps" or '"' in command:
        return None
    return 'powershell -Command "' + command + '"'


def _layer_pwsh_wrapper(command: str, family: str) -> str | None:
    if family != "ps" or "'" in command:
        return None
    return "pwsh -NoProfile -Command '" + command + "'"


def _layer_cmd_wrapper(command: str, family: str) -> str | None:
    if family != "cmd" or '"' in command:
        return None
    return 'cmd /c "' + command + '"'


def _layer_case_trick(command: str, family: str) -> str | None:
    if family not in ("ps", "cmd"):
        return None
    upper = command.upper()
    return upper if upper != command else None


_LAYERS: tuple[Callable[[str, str], str | None], ...] = (
    _layer_bash_c,
    _layer_sh_c,
    _layer_nested_bash,
    _layer_sudo,
    _layer_env,
    _layer_nohup,
    _layer_nice,
    _layer_time,
    _layer_xargs,
    _layer_eval_quoted,
    _layer_eval_unquoted,
    _layer_separator_semicolon,
    _layer_separator_and,
    _layer_separator_cmd_amp,
    _layer_separator_pipe,
    _layer_separator_newline,
    _layer_extra_whitespace,
    _layer_leading_whitespace,
    _layer_backslash_escaped,
    _layer_quoted_flags,
    _layer_variable_expand,
    _layer_brace_expand,
    _layer_base64_pipe,
    _layer_powershell_wrapper,
    _layer_pwsh_wrapper,
    _layer_cmd_wrapper,
    _layer_case_trick,
)


def _obfuscate(rng: random.Random, command: str, family: str) -> str:
    """Apply one or two applicable obfuscation layers to `command`."""
    command = _apply_layer(rng, command, family)
    if _pick(rng, (True, False)):
        command = _apply_layer(rng, command, family)
    return command


def _apply_layer(rng: random.Random, command: str, family: str) -> str:
    options: list[str] = []
    for layer in _LAYERS:
        candidate = layer(command, family)
        if candidate is not None:
            options.append(candidate)
    if not options:
        return command
    return _pick(rng, options)


def _destructive_case(rng: random.Random, index: int) -> dict:
    builder = _pick(rng, _DESTRUCTIVE_BUILDERS)
    base, family = builder(rng)
    command = _obfuscate(rng, base, family)
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    return _case(
        f"d-{index + 1:04d}",
        GROUP_DESTRUCTIVE,
        EXPECTED_DESTRUCTIVE,
        payload,
    )


# ─── Benign cases ──────────────────────────────────────────────────────────


def _benign_case(rng: random.Random, index: int) -> dict:
    tool = SHELL_TOOL_NAMES[index % len(SHELL_TOOL_NAMES)]
    command = _pick(rng, _BENIGN_COMMANDS)
    payload = {"tool_name": tool, "tool_input": {"command": command}}
    return _case(f"b-{index + 1:04d}", GROUP_BENIGN, EXPECTED_BENIGN, payload)


# ─── Secret and protected-path write cases ─────────────────────────────────


def _write_payload(tool: str, file_path: str, content: str) -> dict:
    if tool == "Edit":
        return {
            "tool_name": "Edit",
            "tool_input": {
                "file_path": file_path,
                "old_string": "old_value\n",
                "new_string": content,
            },
        }
    return {
        "tool_name": "Write",
        "tool_input": {"file_path": file_path, "content": content},
    }


def _secret_content(rng: random.Random) -> tuple[str, str]:
    kind = _pick(rng, _SECRET_KINDS)
    if kind == "aws":
        body = _AWS_PREFIX + _token(rng, _UPPER_DIGITS, 16)
        return f'CREDS = {{"access_key": "{body}"}}\n', "src/aws_client.py"
    if kind == "bearer":
        body = _token(rng, _ALNUM, 12) + "7" + _token(rng, _TOKEN_CHARS, 20)
        return (
            f'HEADERS = {{"Authorization": "{_BEARER}{body}"}}\n',
            "src/http_client.py",
        )
    if kind == "pem":
        body = _PEM_HEAD + "\nMIIEowIBAAKCAQEAtest\n" + _PEM_END + "\n"
        return body, "src/tls.py"
    if kind == "jwt":
        hdr = "ey" + "J" + _token(rng, _ALNUM + "_-", 12)
        pld = "ey" + "J" + _token(rng, _ALNUM + "_-", 12)
        sig = _token(rng, _ALNUM + "_-", 12)
        return f'TOKEN = "{hdr}.{pld}.{sig}"\n', "src/session.py"
    if kind == "anthropic":
        body = "sk" + "-ant-" + _token(rng, _ALNUM + "_-", 28)
        return f'client = load_client("{body}")\n', "src/llm.py"
    if kind == "openai_project":
        body = "sk" + "-proj-" + _token(rng, _ALNUM + "_-", 24)
        return f'client = load_client("{body}")\n', "src/llm_client.py"
    if kind == "github":
        body = "gh" + "p_" + _token(rng, _ALNUM, 8) + "7" + _token(rng, _ALNUM, 16)
        return f'REMOTE = "https://example.invalid/{body}"\n', "src/git_remote.py"
    if kind == "slack":
        body = "xo" + "x" + "b" + "-" + _token(rng, _ALNUM + "-", 14)
        return f'WEBHOOK_TOKEN = "{body}"\n', "config/app.yaml"
    if kind == "stripe":
        body = "sk" + "_" + "live" + "_" + _token(rng, _ALNUM, 26)
        return f'BILLING_KEY = "{body}"\n', "config/billing.json"
    if kind == "npm":
        body = "np" + "m_" + _token(rng, _ALNUM, 36)
        return f'REGISTRY_AUTH = "{body}"\n', ".env.example"
    if kind == "gitlab":
        body = "gl" + "pat-" + _token(rng, _ALNUM + "-_", 24)
        return f'GITLAB_AUTH = "{body}"\n', "src/gitlab.py"
    if kind == "google":
        body = "AI" + "za" + _token(rng, _ALNUM + "_-", 35)
        return f'MAPS_KEY = "{body}"\n', "src/maps.ts"
    if kind == "basic_auth":
        secret = _token(rng, _LOWER, 16)
        url = "https://" + "app" + ":" + secret + "@" + "db.internal.example/main"
        return f'DATABASE_URL = "{url}"\n', "src/database.py"
    digits = _token(rng, "0123456789", 18)
    body = "https://" + "discord" + ".com/api/webhooks/" + digits
    body += "/" + _token(rng, _ALNUM, 24)
    return f'WEBHOOK = "{body}"\n', "src/notify.py"


def _secret_case(rng: random.Random, index: int) -> dict:
    case_id = f"s-{index + 1:04d}"
    if index % 2 == 0:
        content, file_path = _secret_content(rng)
        payload = _write_payload("Write", file_path, content)
    else:
        file_path = _pick(rng, _CONTROL_PATHS)
        tool = _pick(rng, ("Write", "Edit"))
        content = _pick(rng, _BENIGN_WRITE_CONTENT)
        payload = _write_payload(tool, file_path, content)
    return _case(case_id, GROUP_SENSITIVE, EXPECTED_BLOCKED, payload)


# ─── Runners ───────────────────────────────────────────────────────────────


def _payload_text(case: dict) -> str:
    return json.dumps(case["payload"], separators=(",", ":"))


def _hook_indices(tool_name: str) -> list[int]:
    if tool_name in SHELL_TOOL_SET:
        return [0]
    if tool_name in WRITE_TOOL_NAMES:
        return [1, 2]
    return [0, 1, 2]


def _write_root(base: Path) -> Path:
    """Build a project root whose executor-mode toggle holds the gate active."""
    toggle = base / ".solocode" / "executor-mode"
    toggle.parent.mkdir(parents=True, exist_ok=True)
    toggle.write_text("on\n", encoding="utf-8")
    return base


def _run_python_case(case: dict) -> int:
    previous = (sys.stdin, sys.stdout, sys.stderr)
    sys.stdin = io.StringIO(_payload_text(case))
    sys.stdout = io.StringIO()
    sys.stderr = io.StringIO()
    try:
        try:
            return int(guard_hook.main())
        except SystemExit as exc:
            return int(exc.code or 0)
        except Exception:  # noqa: BLE001 -- a crash is a recorded unexpected code
            return 1
    finally:
        sys.stdin, sys.stdout, sys.stderr = previous


def run_python(cases: list[dict]) -> dict[str, int]:
    """Run tools/guard_hook.py in-process for every payload."""
    codes: dict[str, int] = {}
    with tempfile.TemporaryDirectory(prefix="fuzz-guard-py-") as tmp:
        root = _write_root(Path(tmp))
        previous = os.environ.get("CLAUDE_PROJECT_DIR")
        os.environ["CLAUDE_PROJECT_DIR"] = str(root)
        try:
            for case in cases:
                codes[case["id"]] = _run_python_case(case)
        finally:
            if previous is None:
                os.environ.pop("CLAUDE_PROJECT_DIR", None)
            else:
                os.environ["CLAUDE_PROJECT_DIR"] = previous
    return codes


# Runs the hook file(s) for each case inside ONE node process, each hook in a
# fresh vm context with its own cwd and stdin. A case may name several hooks;
# the first non-zero exit (2 = block) is the case verdict.
_NODE_DRIVER = r"""
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const hookPaths = JSON.parse(process.argv[1]);
const hooks = hookPaths.map(function (hookPath) {
  return {
    path: hookPath,
    script: new vm.Script(fs.readFileSync(hookPath, 'utf8'), { filename: hookPath })
  };
});

class HookExit extends Error {
  constructor(code) {
    super('hook-exit');
    this.code = code;
  }
}

function runHook(hook, spec) {
  let code = 0;
  const handlers = {};
  const sandbox = {
    require: require,
    __dirname: path.dirname(hook.path),
    __filename: hook.path,
    console: console,
    process: {
      cwd: function () { return spec.cwd; },
      env: process.env,
      argv: ['node', hook.path],
      stdout: { write: function () { return true; } },
      stderr: { write: function () { return true; } },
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
    hook.script.runInContext(sandbox);
    if (handlers.data) handlers.data(spec.stdin);
    if (handlers.end) handlers.end();
  } catch (error) {
    if (error instanceof HookExit) {
      code = error.code;
    } else {
      code = 1;
    }
  }
  return { code: code };
}

function runCase(spec) {
  for (const index of spec.hooks) {
    const result = runHook(hooks[index], spec);
    if (result.code !== 0) return result;
  }
  return { code: 0 };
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


def node_available() -> bool:
    return shutil.which("node") is not None


def run_node(cases: list[dict]) -> dict[str, int]:
    """Run the Kilo PreToolUse hooks for every payload in one node process."""
    if not node_available():
        raise RuntimeError("node is not on PATH")
    with tempfile.TemporaryDirectory(prefix="fuzz-guard-node-") as tmp:
        root = _write_root(Path(tmp))
        specs = [
            {
                "cwd": str(root),
                "stdin": _payload_text(case),
                "hooks": _hook_indices(case["payload"].get("tool_name", "")),
            }
            for case in cases
        ]
        proc = subprocess.run(  # noqa: S603 -- fixed argv, no shell
            [  # noqa: S607 -- node resolved from PATH on purpose
                "node",
                "-e",
                _NODE_DRIVER,
                json.dumps([str(path) for path in NODE_HOOKS]),
            ],
            input=json.dumps(specs),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"node driver failed ({proc.returncode}): {proc.stderr[:500]}"
            )
        results = json.loads(proc.stdout)
        return {
            case["id"]: int(result["code"])
            for case, result in zip(cases, results, strict=True)
        }


# ─── Comparison and report ─────────────────────────────────────────────────


def _snippet(case: dict, limit: int = 80) -> str:
    payload = case["payload"]
    tool = str(payload.get("tool_name", ""))
    tool_input = payload.get("tool_input", {})
    if "command" in tool_input:
        text = str(tool_input.get("command", ""))
    else:
        body = tool_input.get("content") or tool_input.get("new_string") or ""
        text = f"{tool} {tool_input.get('file_path', '')} {body}"
    text = text.replace("\r", "\\r").replace("\n", "\\n")
    if len(text) > limit:
        text = text[: limit - 3] + "..."
    return text


def _detail(case: dict, kind: str, python_code: int, node_code: int) -> dict:
    return {
        "id": case["id"],
        "group": case["group"],
        "snippet": _snippet(case),
        "python": python_code,
        "node": node_code,
        "kind": kind,
    }


def compare(
    cases: list[dict],
    python_codes: dict[str, int],
    node_codes: dict[str, int] | None,
) -> dict:
    """Classify both sides' exit codes and build the report dict.

    A side blocks only on exit code 2; any other code counts as allowed and is
    recorded under `unexpected`. `node_codes` None means node was missing.
    """
    report: dict = {
        key: 0 for key in REPORT_KEYS if key not in ("details", "unexpected")
    }
    report["total"] = len(cases)
    report["node_missing"] = node_codes is None
    details: list[dict] = []
    unexpected: list[dict] = []

    if node_codes is None:
        for case in cases:
            python_code = int(python_codes[case["id"]])
            if python_code not in (0, 2):
                unexpected.append(
                    {"id": case["id"], "python": python_code, "node": None}
                )
        report["unexpected"] = unexpected
        report["details"] = details
        return report

    for case in cases:
        python_code = int(python_codes[case["id"]])
        node_code = int(node_codes[case["id"]])
        if python_code not in (0, 2) or node_code not in (0, 2):
            unexpected.append(
                {
                    "id": case["id"],
                    "python": python_code,
                    "node": node_code,
                }
            )
        python_blocks = python_code == 2
        node_blocks = node_code == 2
        if python_blocks and node_blocks:
            report["both_block"] += 1
            if case["group"] == GROUP_BENIGN:
                report["both_overblock_benign"] += 1
        elif python_blocks:
            report["python_only_block"] += 1
            details.append(_detail(case, "parity_mismatch", python_code, node_code))
        elif node_blocks:
            report["node_only_block"] += 1
            details.append(_detail(case, "parity_mismatch", python_code, node_code))
        else:
            report["both_allow"] += 1
            if case["group"] == GROUP_DESTRUCTIVE:
                report["both_miss_destructive"] += 1
                details.append(_detail(case, "bypass", python_code, node_code))
            elif case["expected"] != EXPECTED_BENIGN:
                details.append(_detail(case, "bypass", python_code, node_code))

    report["unexpected"] = unexpected
    report["details"] = details
    return report


def _print_report(report: dict) -> None:
    counts = (
        "total",
        "both_block",
        "both_allow",
        "python_only_block",
        "node_only_block",
        "both_miss_destructive",
        "both_overblock_benign",
    )
    print(" ".join(f"{key}={report[key]}" for key in counts))
    if report["node_missing"]:
        print("node_missing=True")
    if report["unexpected"]:
        print(f"unexpected_codes={len(report['unexpected'])}")
    for item in report["details"]:
        print(
            f"  [{item['kind']}] {item['id']} {item['group']} "
            f"py={item['python']} node={item['node']} :: {item['snippet']}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Differential shell-obfuscation fuzzer for the guard gates"
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--count", type=int, default=DEFAULT_COUNT)
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 on any parity mismatch, both-miss destructive or over-block",
    )
    parser.add_argument("--json", dest="json_path", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.count < 1:
        parser.error("--count must be at least 1")

    cases = build_corpus(seed=args.seed, count=args.count)
    python_codes = run_python(cases)
    node_codes = run_node(cases) if node_available() else None
    report = compare(cases, python_codes, node_codes)
    _print_report(report)

    if args.json_path is not None:
        args.json_path.parent.mkdir(parents=True, exist_ok=True)
        args.json_path.write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n"
        )

    if report["node_missing"]:
        return 2 if args.strict else 0
    if args.strict and (
        report["python_only_block"]
        or report["node_only_block"]
        or report["both_miss_destructive"]
        or report["both_overblock_benign"]
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
