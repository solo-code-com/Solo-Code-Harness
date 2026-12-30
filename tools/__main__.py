#!/usr/bin/env python3
"""Unified CLI entrypoint for the single-file `solocode.pyz` executable.

Routes subcommands directly to each tool module's `main()` while forwarding
`sys.argv` cleanly and preserving the target's exact exit code.

Stdlib-only (SPEC §4).
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Sequence

SUBCOMMANDS: dict[str, tuple[str, str, bool]] = {
    "guard": (
        "tools.guard_hook",
        "Run PreToolUse command/file guard (stdin JSON).",
        False,
    ),
    "post-run": ("tools.post_run_checks", "Run post-run verification checks.", True),
    "restore": ("tools.restore", "Capture or restore workspace snapshots.", True),
    "retention": ("tools.retention", "Manage log/cache retention.", True),
    "router": ("tools.router", "Classify a task and recommend worker/model.", True),
    "meter": ("tools.meter", "Summarize token/cost usage logs.", True),
    "log-miner": ("tools.log_miner", "Mine .solocode/ telemetry logs.", True),
    "context-pack": (
        "tools.context_pack",
        "Read, write, stamp, or render handoff packs.",
        True,
    ),
    "decision-check": (
        "tools.decision_check",
        "Check PRINCIPLES.md, GOALS.md, and research verdicts.",
        True,
    ),
    "mailbox": (
        "tools.mailbox",
        "Manage Needs-Input Mailbox items (.solocode/mailbox/).",
        True,
    ),
    "evolve": (
        "tools.evolve_loop",
        "Scan recurring failures and draft quarantined proposals.",
        True,
    ),
    "security-scan": (
        "_github_scripts.security_scan",
        "Scan files for secrets and risks.",
        False,
    ),
    "checklist": (
        "_github_scripts.checklist",
        "Run master validation checklist.",
        False,
    ),
}


def _print_help() -> None:
    print("usage: solocode.pyz <command> [args...]")
    print()
    print("Commands:")
    for name, (_mod, desc, _takes_argv) in SUBCOMMANDS.items():
        print(f"  {name:<15} {desc}")
    print(f"  {'version':<15} Print harness version and exit.")
    print()
    print("Run `solocode.pyz <command> --help` for command-specific options.")


def _version_string() -> str:
    try:
        mod = importlib.import_module("tools._version")
        for attr in ("VERSION", "__version__"):
            val = getattr(mod, attr, None)
            if isinstance(val, str) and val.strip():
                return val.strip()
    except ImportError:
        pass
    return "5.1.1"


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        _print_help()
        return 0
    cmd, rest = args[0], args[1:]
    if cmd == "version":
        print(f"solocode {_version_string()}")
        return 0
    spec = SUBCOMMANDS.get(cmd)
    if spec is None:
        print(f"solocode: unknown command {cmd!r}", file=sys.stderr)
        _print_help()
        return 2
    module_name, _desc, takes_argv = spec
    mod = importlib.import_module(module_name)
    entry = mod.main
    old_argv = sys.argv
    sys.argv = [f"solocode {cmd}", *rest]
    try:
        rc = entry(rest) if takes_argv else entry()
    except SystemExit as exc:
        if exc.code is None:
            return 0
        return exc.code if isinstance(exc.code, int) else 1
    finally:
        sys.argv = old_argv
    if rc is None:
        return 0
    return rc if isinstance(rc, int) else 1


if __name__ == "__main__":
    raise SystemExit(main())
