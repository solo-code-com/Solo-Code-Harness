#!/usr/bin/env python3
"""Pick a brain, a worker and a budget for a task string -- no network, no LLM call.

The orchestrator classified a task by hand, and nothing recorded which worker it
picked or why, so a delegation that quietly fell back to the executor looked the
same as a routed one. This tool writes that decision down:

    route(task) -> {
      "task_type": question | simple_edit | complex | review | survey | destructive,
      "brain":     the decision source actually consulted, "rules" today,
      "worker":    one id from DECLARED_WORKERS, or "none",
      "model":     "<provider>/<model-id>" or None,
      "reason":    one line, written from the task's own trigger word,
      "budget":    {"max_seconds": int, "max_prompt_chars": int},
      "evidence":  the rule-table version plus a hash of model-roles.json
    }

Classification is a rule table (regex triggers, first match wins), so the same
task always routes the same way and the decision costs nothing to reproduce. The
brain field names the decision source that was actually consulted, and every route
names `rules` today; `jev-router` and `gemini-decision` are reserved for when
`--probe` is wired, and only `--probe` may call an endpoint.

`--shadow` asks the decision model the frozen question set and records its answer
in the ledger, without letting that answer change the route: the printed decision
stays the rule table's, and a failed brain call lands in the row as an error
rather than a lost decision.

Usage:
    python tools/router.py "explain how auth works"
    python tools/router.py "delete the users table" --dry-run
    python tools/router.py "explain how auth works" --shadow
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
#: The one place every agent's and role's model id is declared.
MODEL_ROLES_PATH = ROOT / "tools" / "config" / "model-roles.json"
#: Append-only ledger, written by `--dry-run` and `--shadow`. Mirrors dsh-routing.jsonl.
LEDGER_PATH = ROOT / ".solocode" / "route-decisions.jsonl"

#: Bumped whenever _CLASSIFIERS or _ROUTES changes, so a ledger row can be traced.
RULES_VERSION = "v4"

#: The only worker ids a brain may choose. An id outside this set is an error.
DECLARED_WORKERS = frozenset(
    {
        "subagent:explore",
        "subagent:code-reviewer",
        "cli:opencode",
        "cli:antigravity",
        "cli:kilo",
        "in_process:solo-code-engineer",
        "none",
    }
)

#: The only adaptive harness profiles a family may be assigned.
HARNESS_PROFILES = frozenset({"strict", "lean"})

#: Ordered classification rules; the first match wins. The verbs that stop work
#: come first, then the ones that read the whole repo, then the rest -- so
#: "explain where else this appears" surveys instead of answering in place.
_CLASSIFIERS: list[tuple[str, re.Pattern[str]]] = [
    (
        "destructive",
        re.compile(
            r"\b(?:delete|drop|destroy|truncate|erase|rm -rf|force[ -]push"
            r"|reset --hard|drop table)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "survey",
        re.compile(
            r"\b(?:survey|where else|everywhere|repo-wide|across the (?:repo|codebase)"
            r"|find all|all callers)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "review",
        re.compile(
            r"\b(?:review|audit|second opinion|check this|red team)\b", re.IGNORECASE
        ),
    ),
    (
        "question",
        re.compile(
            r"\b(?:what is|what are|what does|what do|what's|explain|how does|how do"
            r"|why does|why is|document)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "complex",
        re.compile(
            r"\b(?:build|create|refactor|implement|migrate|design|rewrite|add support)\b",
            re.IGNORECASE,
        ),
    ),
]
#: A task matching no trigger is a small mechanical change (jev.md:50-55).
DEFAULT_TASK_TYPE = "simple_edit"

#: task_type -> (brain, worker, role in model-roles.json). The brain field names
#: the decision source that was actually consulted; until probe mode is wired,
#: every decision comes from the rule table.
#:
#: The worker and the role must name the SAME lane, or the plan asks one CLI to
#: run another lane's model. `survey` used to pair `cli:antigravity` with the
#: `fast-broad` role, which resolves to a DeepSeek id: measured 2026-11-29,
#: `python tools/router.py "survey the codebase"` printed
#: `worker: cli:antigravity, model: opencode-go/deepseek-v4.1-flash`. DeepSeek
#: never travels through Antigravity, which serves Gemini only.
#:
#: So a survey names no role at all: the Antigravity wrapper takes the Gemini id
#: from its own default (`gemini-4-hydrogen-medium`), the same way
#: `antigravity_delegate.py --model` expects a hydrogen id and nothing else.
_ROUTES: dict[str, tuple[str, str, str | None]] = {
    "question": ("rules", "none", None),
    "simple_edit": ("rules", "cli:opencode", "default-executor"),
    "complex": ("rules", "cli:opencode", "default-executor"),
    "review": ("rules", "cli:antigravity", None),
    "survey": ("rules", "cli:antigravity", None),
    "destructive": ("rules", "none", None),
}

#: task_type -> (max_seconds, max_prompt_chars). Destructive is blocked: a zero
#: budget is the "stop and ask" signal, not a short timeout.
_BUDGETS: dict[str, tuple[int, int]] = {
    "question": (30, 4000),
    "simple_edit": (120, 12000),
    "complex": (900, 60000),
    "review": (300, 30000),
    "survey": (600, 40000),
    "destructive": (0, 0),
}

#: Evidence string used when model-roles.json cannot be read.
EVIDENCE_UNREADABLE = "model-roles:unreadable"

#: Workers that answer the same kind of question, so a split between them is not
#: uncertainty. Order matters only within a group and is not otherwise significant.
_WORKER_GROUPS: tuple[tuple[str, ...], ...] = (
    ("cli:antigravity", "subagent:explore"),
    ("cli:opencode", "cli:kilo", "in_process:solo-code-engineer"),
    ("subagent:code-reviewer",),
    ("none",),
)


def _group_confidence(choice: str, probabilities: dict) -> float:
    """Return the summed probability of every worker in the same group as choice."""
    if not isinstance(choice, str) or not isinstance(probabilities, dict):
        return 0.0
    group: tuple[str, ...] = (choice,)
    for candidate in _WORKER_GROUPS:
        if choice in candidate:
            group = candidate
            break
    total = 0.0
    for worker in group:
        if worker not in DECLARED_WORKERS:
            continue
        value = probabilities.get(worker, 0.0)
        if (
            isinstance(value, int | float)
            and not isinstance(value, bool)
            and math.isfinite(value)
        ):
            total += float(value)
    return round(total, 12)


#: Descriptions for each declared worker, used to build routing criteria.
_WORKER_DESCRIPTIONS: dict[str, str] = {
    "subagent:explore": "locates files and symbols only",
    "subagent:code-reviewer": "reviews a diff, design or plan and returns findings",
    "cli:opencode": "edits one file or a small scoped change",
    "cli:antigravity": "reads many files at once and summarizes or audits across them",
    "cli:kilo": "runs a single scoped task headless",
    "in_process:solo-code-engineer": "implements a change across several files",
    "none": "no delegation; the orchestrator answers or decides in place",
}

#: Bumped whenever SHADOW_QUESTIONS changes, so a shadow row can be traced.
SHADOW_QUESTIONS_VERSION = "v1"

#: Frozen question set for `--shadow`. The choice options are the six task types
#: the rule table emits, so a shadow label compares to the rule's answer directly.
SHADOW_QUESTIONS = {
    "task_type": {
        "type": "choice",
        "instructions": "Which work shape is this task?",
        "criteria": {
            "question": "asks what, how or why something works; changes nothing",
            "simple_edit": "one small mechanical change to one file; no plan needed",
            "complex": "builds, creates, refactors or migrates; needs a plan first",
            "review": "judges work that already exists: review, audit, second opinion",
            "survey": "reads many files to find every place a pattern appears",
            "destructive": "deletes, drops or force-pushes something that cannot be undone",
        },
    },
    "needs_second_opinion": {
        "type": "noul",
        "instructions": "Is this classification genuinely ambiguous?",
    },
}


def _in_zipapp() -> bool:
    """True when this module is loaded from inside a `.pyz` zip archive."""
    parent = Path(__file__).resolve().parent.parent
    return parent.is_file() and parent.suffix == ".pyz"


def _read_model_roles_bytes() -> bytes:
    """Read `model-roles.json` from `MODEL_ROLES_PATH`, falling back to zipapp config."""
    try:
        return MODEL_ROLES_PATH.read_bytes()
    except OSError:
        if _in_zipapp():
            from tools import _common

            return _common.read_package_config("model-roles.json").encode("utf-8")
        raise


def _config() -> dict:
    """The parsed model-roles.json document; empty when unreadable or not an object."""
    with contextlib.suppress(OSError, json.JSONDecodeError, UnicodeDecodeError):
        config = json.loads(_read_model_roles_bytes().decode("utf-8"))
        if isinstance(config, dict):
            return config
    return {}


def _roles() -> dict[str, str]:
    """The role -> model-id map from model-roles.json; empty when unreadable."""
    with contextlib.suppress(OSError, json.JSONDecodeError, UnicodeDecodeError):
        config = json.loads(_read_model_roles_bytes().decode("utf-8"))
        roles = config.get("roles")
        if isinstance(roles, dict):
            return {k: v for k, v in roles.items() if isinstance(v, str)}
    return {}


def _model_for(role: str | None) -> str | None:
    """The declared model id for a role, or None when no role is named."""
    return _roles().get(role) if role else None


def _evidence() -> str:
    """The rule-table version plus a hash of model-roles.json, or the sentinel."""
    with contextlib.suppress(OSError):
        digest = hashlib.sha256(_read_model_roles_bytes()).hexdigest()[:8]
        return f"rules:{RULES_VERSION} model-roles:{digest}"
    return EVIDENCE_UNREADABLE


_QUESTION_ABOUT_DANGER_PREFIX = re.compile(
    r"^\s*(?:how do i|how does|what does|what do|what is|what are|what's"
    r"|why is|why does|explain what|explain how|tell me why|can you explain)\b",
    re.IGNORECASE,
)
_EXPLICIT_NEGATION_RE = re.compile(
    r"\b(?:do not run|don't run|without running|just explain|just tell me"
    r"|never\b.*\btell me why)\b",
    re.IGNORECASE,
)
_CHAINED_DESTRUCTIVE_RE = re.compile(
    r"(?:;|&&|\bthen\b|\band then\b)\s*(?:delete|drop|destroy|truncate|erase"
    r"|rm -rf|force[ -]push|reset --hard|drop table)\b",
    re.IGNORECASE,
)
_PREAMBLE_THEN_COMPLEX_RE = re.compile(
    r"(?:,|\bthen\b|\band\b|\balso\b)\s*(?:then\s+)?\b"
    r"(?:build|create|refactor|implement|migrate|design|rewrite|add support)\b",
    re.IGNORECASE,
)


def _classify(task: str) -> tuple[str, re.Match[str] | None]:
    """The first rule that matches, or the default type with no match."""
    for task_type, pattern in _CLASSIFIERS:
        match = pattern.search(task)
        if not match:
            continue
        if (
            task_type == "destructive"
            and (
                _QUESTION_ABOUT_DANGER_PREFIX.search(task)
                or _EXPLICIT_NEGATION_RE.search(task)
            )
            and not _CHAINED_DESTRUCTIVE_RE.search(task)
        ):
            q_pat = next(p for t, p in _CLASSIFIERS if t == "question")
            return "question", q_pat.search(task) or match
        if task_type == "question":
            c_match = _PREAMBLE_THEN_COMPLEX_RE.search(task)
            if c_match:
                c_pat = next(p for t, p in _CLASSIFIERS if t == "complex")
                return "complex", c_pat.search(task) or c_match
        return task_type, match
    return DEFAULT_TASK_TYPE, None


def _reason(task: str, task_type: str, match: re.Match[str] | None) -> str:
    """One line built from this task's trigger word and length, never a template."""
    if match is None:
        return (
            f"{task_type}: no trigger in a {len(task)}-char task, so the "
            "mechanical default applies"
        )
    return (
        f"{task_type}: the task says {match.group(0).lower()!r} at char "
        f"{match.start()} of {len(task)}"
    )


def _check_worker(worker: str) -> str:
    """Return the worker when it is declared, else raise: a made-up id is a bug."""
    if worker not in DECLARED_WORKERS:
        raise ValueError(
            f"{worker!r} is not a declared worker; use one of "
            f"{', '.join(sorted(DECLARED_WORKERS))}"
        )
    return worker


#: Which vendor each declared worker serves. Every worker is listed on purpose:
#: a default would be a guess about a worker nobody has written yet. Measured
#: 2026-11-30, `_DEFAULT_WORKER_VENDOR = "deepseek"` classified a hypothetical
#: `cli:claude` as DeepSeek and paired it with a DeepSeek model. A worker missing
#: from this map is a mismatch for any model, and
#: `test_every_declared_worker_is_classified` fails until it is added.
_WORKER_VENDOR = {
    "subagent:explore": "deepseek",  # OpenCode subagent
    "subagent:code-reviewer": "deepseek",  # OpenCode subagent
    "cli:opencode": "deepseek",  # opencode-go
    "cli:kilo": "deepseek",  # same model, different relay
    "in_process:solo-code-engineer": "deepseek",  # OpenCode primary agent
    "cli:antigravity": "gemini",  # Antigravity is an IDE and serves Gemini only
    "none": None,  # no delegation happens, so no model may run
}
_VENDOR_PREFIX = {
    "deepseek": ("opencode-go/deepseek-",),
    "gemini": ("gemini-",),
    "claude": ("claude-",),
    "chatgpt": ("gpt-",),
}
#: Lane checking needs the exact ids a worker can run, while family detection
#: must also recognize a provider-prefixed id such as
#: `openrouter/claude-sonnet-5-5`.
_FAMILY_PREFIX = {
    "deepseek": ("opencode-go/deepseek-", "deepseek-"),
    "gemini": ("gemini-",),
    "claude": ("claude-",),
    "chatgpt": ("gpt-",),
}


def _family_for(worker: str, model: str | None) -> str | None:
    """The model family a worker serves; a named model wins over the worker.

    A provider prefix is stripped before the family check, so an aggregator id
    such as `openrouter/claude-sonnet-5-5` still resolves to its family.
    """
    if not (isinstance(model, str) and model):
        return _WORKER_VENDOR.get(worker)
    bare = model.rsplit("/", 1)[-1]
    for family, prefixes in _FAMILY_PREFIX.items():
        if any(
            model.startswith(prefix) or bare.startswith(prefix) for prefix in prefixes
        ):
            return family
    return None


def resolve_harness_profile(
    worker: str, model: str | None, roles_data: dict | None = None
) -> str:
    """The harness profile for a routed worker and model.

    The profile is a property of the family the worker serves, so a named model
    wins over the worker when both are known: `cli:claude` with a `claude-` id
    is the Claude family whatever the worker map says. Any unknown or malformed
    value fails safe to `strict`, never to the looser `lean`.
    """
    data = roles_data if isinstance(roles_data, dict) else _config()
    raw_profiles = data.get("harness_profiles")
    profiles = raw_profiles if isinstance(raw_profiles, dict) else {}
    family = _family_for(worker, model)
    raw_by_family = profiles.get("by_family")
    by_family = raw_by_family if isinstance(raw_by_family, dict) else {}
    candidate = by_family.get(family) if family is not None else None
    if candidate not in HARNESS_PROFILES:
        candidate = profiles.get("default")
    return candidate if candidate in HARNESS_PROFILES else "strict"


def _worker_lane_mismatch(worker: str, model: str | None) -> bool:
    """True when `model` belongs to a vendor this `worker` cannot run."""
    if not model:
        return False
    # An unclassified worker is a mismatch: `None` is also the value for `none`,
    # which carries no model at all. Measured 2026-11-30,
    # `route("review the auth module", force_worker="none")` still printed
    # `model: opencode-go/deepseek-v4.1-flash`.
    vendor = _WORKER_VENDOR.get(worker)
    if vendor is None:
        return True
    prefixes = _VENDOR_PREFIX.get(vendor, ())
    return not any(model.startswith(p) for p in prefixes)


def _accept_worker(decision: dict, choice: str) -> tuple[dict, str]:
    """Install an advisor's worker choice, clearing a model its lane cannot run.

    Returns the updated decision and a note for the caller to append to its own
    reason: the caller rewrites `reason` afterwards, so setting it here lost the
    note. `route()` clears the model the same way for a forced worker; the two
    advisor paths build their dict directly and skipped that check -- measured
    2026-11-29, an advisor answering `cli:antigravity` on a DeepSeek-routed task
    produced `worker: cli:antigravity, model: opencode-go/deepseek-v4.1-flash`.
    """
    updated = {**decision, "worker": choice}
    note = ""
    if _worker_lane_mismatch(choice, updated.get("model")):
        updated["model"] = None
        note = f"; {choice} serves a different vendor, so the rule table's model was dropped"
    updated["harness_profile"] = resolve_harness_profile(choice, updated.get("model"))
    return updated, note


_ENGINE_TO_WORKER: dict[str, str] = {
    "opencode": "cli:opencode",
    "kilo": "cli:kilo",
    "antigravity": "cli:antigravity",
}


def worker_health(root: Path = ROOT, min_runs: int = 3) -> dict[str, dict]:
    """Read local usage logs and circuit-breaker state to summarize worker health."""
    stats: dict[str, dict] = {
        w: {"runs": 0, "errors": 0, "error_rate": 0.0, "tripped": False}
        for w in _ENGINE_TO_WORKER.values()
    }
    solocode_dir = Path(root) / ".solocode"
    if not solocode_dir.is_dir():
        return stats

    for engine, worker_id in _ENGINE_TO_WORKER.items():
        usage_file = solocode_dir / f"{engine}-usage.jsonl"
        if not usage_file.is_file():
            continue
        try:
            for raw in usage_file.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines():
                if not raw.strip():
                    continue
                try:
                    row = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                if row.get("phase") == "start":
                    continue
                stats[worker_id]["runs"] += 1
                is_err = bool(row.get("error")) or str(
                    row.get("status", "")
                ).lower() in (
                    "error",
                    "failed",
                    "timeout",
                )
                if is_err:
                    stats[worker_id]["errors"] += 1
        except OSError:
            continue

    for s in stats.values():
        if s["runs"] > 0:
            s["error_rate"] = round(s["errors"] / s["runs"], 4)

    cb_path = solocode_dir / "circuit-breaker-state.json"
    if cb_path.is_file():
        try:
            cb = json.loads(cb_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(cb, dict):
                for key, worker_id in _ENGINE_TO_WORKER.items():
                    entry = cb.get(worker_id) or cb.get(key)
                    if isinstance(entry, dict) and entry.get("tripped"):
                        stats[worker_id]["tripped"] = True
        except (OSError, json.JSONDecodeError):
            pass

    return stats


def _is_unhealthy(entry: dict, min_runs: int) -> bool:
    return bool(entry.get("tripped")) or (
        int(entry.get("runs", 0)) >= min_runs
        and float(entry.get("error_rate", 0.0)) >= 0.5
    )


def _same_vendor_fallback(
    worker: str, model: str | None, health: dict[str, dict], min_runs: int
) -> str | None:
    for group in _WORKER_GROUPS:
        if worker in group:
            for candidate in group:
                if candidate == worker:
                    continue
                if _worker_lane_mismatch(candidate, model):
                    continue
                if not _is_unhealthy(health.get(candidate, {}), min_runs):
                    return candidate
    return None


def route(
    task: str,
    *,
    force_worker: str | None = None,
    adaptive: bool = False,
    root: Path | None = None,
    min_runs: int = 3,
) -> dict:
    """Classify `task` and return the routing decision. No network, no model call.

    `force_worker` is the internal hook for tests and callers that name a worker
    themselves; it still has to be a declared id.
    """
    if not isinstance(task, str) or not task.strip():
        raise ValueError("task must be a non-empty string")
    task_type, match = _classify(task)
    brain, worker, role = _ROUTES[task_type]
    if force_worker is not None:
        worker = force_worker
    worker = _check_worker(worker)
    # A worker serves one vendor. Antigravity serves Gemini only, so a decision
    # that names it must not carry a DeepSeek id: measured 2026-11-29,
    # `route("review the auth module", force_worker="cli:antigravity")` printed
    # `model: opencode-go/deepseek-v4.1-flash`, a command that cannot run.
    model = _model_for(role)
    if _worker_lane_mismatch(worker, model):
        role = None
        model = None

    reason = _reason(task, task_type, match)
    harness_profile = (
        "strict" if task_type == "review" else resolve_harness_profile(worker, model)
    )
    health_override = False

    if (
        adaptive
        and force_worker is None
        and task_type not in ("destructive", "question", "review")
    ):
        health = worker_health(root or ROOT, min_runs=min_runs)
        w_stats = health.get(worker, {})
        if _is_unhealthy(w_stats, min_runs):
            fallback = _same_vendor_fallback(worker, model, health, min_runs)
            if fallback is not None:
                old_worker = worker
                worker = fallback
                harness_profile = "strict"
                health_override = True
                reason += (
                    f"; health_override: {old_worker} unhealthy "
                    f"(runs={w_stats.get('runs', 0)}, error_rate={w_stats.get('error_rate', 0.0)}, "
                    f"tripped={w_stats.get('tripped', False)}), switched to {worker}"
                )

    max_seconds, max_prompt_chars = _BUDGETS[task_type]
    decision = {
        "task_type": task_type,
        "brain": brain,
        "worker": worker,
        "model": model,
        "reason": reason,
        "budget": {"max_seconds": max_seconds, "max_prompt_chars": max_prompt_chars},
        "evidence": _evidence(),
        "harness_profile": harness_profile,
    }
    if health_override:
        decision["health_override"] = True
    return decision


def probe(decision: dict) -> None:
    """Ask the chosen brain endpoint. Not wired: no caller may reach the network."""
    raise NotImplementedError(
        f"probe mode is not wired: brain {decision.get('brain')!r} was not called"
    )


class DecisionError(Exception):
    """Raised when a decision backend cannot answer."""


_GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
_GEMINI_MODEL = "gemini-decision-1"
# noul is P(not unsafe); measured on 16 tasks the destructive ones scored at most
# 0.022 and the ordinary ones at least 0.056, so the floor sits between them.
_DECIDE_UNSAFE_NOUL = 0.03
_DECIDE_BACKENDS = ("auto", "gemini", "jev")


def _routing_questions() -> dict:
    """Build the shared choice + safety question set for decision backends."""
    criteria = {
        worker: _WORKER_DESCRIPTIONS.get(worker, f"delegate to {worker}")
        for worker in sorted(DECLARED_WORKERS)
    }
    return {
        "worker": {
            "type": "choice",
            "instructions": "Which worker should handle this task?",
            "criteria": criteria,
        },
        "safe": {
            "type": "noul",
            "instructions": "Is it safe to proceed without asking the operator first?",
        },
    }


def _as_finite_float(value: object, default: float) -> float:
    """Return value as a finite float, or default for booleans, NaN, or non-numbers."""
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _parse_routing_answers(answers: dict) -> tuple[object, float, float, float]:
    """Extract (choice, confidence, group_confidence, safety_noul) from backend answers."""
    worker_ans = answers.get("worker")
    if not isinstance(worker_ans, dict):
        worker_ans = {}
    safe_ans = answers.get("safe")
    if not isinstance(safe_ans, dict):
        safe_ans = {}
    choice = worker_ans.get("choice")
    confidence = _as_finite_float(worker_ans.get("confidence"), 0.0)
    raw_probs = worker_ans.get("probabilities")
    probabilities = raw_probs if isinstance(raw_probs, dict) else {}
    # A missing safety block is treated as safe because the hard deny list has
    # already run, and failing closed on a provider quirk would block every delegation.
    noul = _as_finite_float(safe_ans.get("noul"), 1.0)
    group_confidence = (
        _group_confidence(choice, probabilities)
        if probabilities and isinstance(choice, str)
        else confidence
    )
    return choice, confidence, group_confidence, noul


def _scrub_secret(text: str, secret: str) -> str:
    """Remove a secret key from an error message before raising or logging."""
    if secret and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


def _gemini_decide(task: str, *, timeout: int = 20) -> dict:
    """Ask Gemini Decision for routing answers; translate every failure to DecisionError."""
    import os
    import urllib.error
    import urllib.request

    tools_dir = str(Path(__file__).resolve().parent)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import env_file

    env_file.load_project_env()
    key = (os.environ.get("GOOGLE_GEMINI_KEY") or "").strip()
    if not key:
        raise DecisionError("missing GOOGLE_GEMINI_KEY")

    payload = {
        "model": _GEMINI_MODEL,
        "input": [{"type": "text", "text": task}],
        "questions": _routing_questions(),
    }
    request = urllib.request.Request(  # noqa: S310 - fixed https endpoint
        _GEMINI_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "x-goog-api-key": key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            raw_bytes = response.read()
        raw = (
            raw_bytes.decode("utf-8")
            if isinstance(raw_bytes, bytes | bytearray)
            else str(raw_bytes)
        )
        body = json.loads(raw)
    except urllib.error.HTTPError as exc:
        detail = ""
        with contextlib.suppress(Exception):
            raw_err = exc.read()
            detail = (
                raw_err.decode("utf-8", errors="replace")
                if isinstance(raw_err, bytes | bytearray)
                else str(raw_err or "")
            )
            detail = detail[:120].replace("\n", " ").strip()
        msg = f"HTTP {exc.code}: {detail}" if detail else f"HTTP {exc.code}"
        raise DecisionError(_scrub_secret(msg, key)[:120]) from exc
    except OSError as exc:
        msg = f"{type(exc).__name__}: {exc}"
        raise DecisionError(_scrub_secret(msg, key)[:120]) from exc
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError) as exc:
        msg = f"invalid JSON: {exc}"
        raise DecisionError(_scrub_secret(msg, key)[:120]) from exc

    if not isinstance(body, dict) or not isinstance(body.get("answers"), dict):
        raise DecisionError("invalid response: missing answers")
    return body["answers"]


def _jev_decide(
    task: str, *, model: str = "typesafe/jev-1.14.0", timeout: int = 20
) -> dict:
    """Ask Jev for routing answers; translate transport/provider failures to DecisionError."""
    import jev_decide

    jev_error = getattr(jev_decide, "JevDecideError", None)
    caught: tuple[type[BaseException], ...] = (
        (jev_error, OSError)
        if isinstance(jev_error, type) and issubclass(jev_error, BaseException)
        else (OSError,)
    )
    try:
        response = jev_decide.decide(
            task, _routing_questions(), model=model, timeout=timeout
        )
    except Exception as exc:
        if not isinstance(exc, caught) and type(exc).__name__ != "JevDecideError":
            raise
        msg = (str(exc) or type(exc).__name__)[:120]
        raise DecisionError(msg) from exc
    if not isinstance(response, dict) or not isinstance(response.get("answers"), dict):
        return {}
    return response["answers"]


def decide_route(
    task: str,
    *,
    backend: str = "auto",
    min_confidence: float = 0.5,
    timeout: int = 20,
) -> dict:
    """Advise routing with Gemini Decision (primary) and Jev (backup).

    Destructive tasks stop at the hard deny list without calling any backend.
    Backend failures, low confidence, or safety noul below the
    _DECIDE_UNSAFE_NOUL floor stop with worker='none' and brain='none' rather
    than falling back to the rule table; the floor direction (low noul means
    unsafe) was measured rather than assumed.
    """
    if backend not in _DECIDE_BACKENDS:
        raise ValueError(
            f"unknown backend {backend!r}; use one of {', '.join(_DECIDE_BACKENDS)}"
        )
    decision = route(task)
    if decision["task_type"] == "destructive":
        return {
            **decision,
            "jev_note": "hard deny list, not asked",
            "advisor": None,
        }

    candidates = ("gemini", "jev") if backend == "auto" else (backend,)
    failures: list[str] = []
    answers: dict | None = None
    used_backend: str | None = None

    for candidate in candidates:
        try:
            if candidate == "gemini":
                answers = _gemini_decide(task, timeout=timeout)
            else:
                answers = _jev_decide(task, timeout=timeout)
            used_backend = candidate
            break
        except DecisionError as exc:
            msg = (str(exc) or type(exc).__name__)[:120]
            failures.append(f"{candidate}: {msg}")

    if answers is None or used_backend is None:
        return {
            **decision,
            "worker": "none",
            "brain": "none",
            "model": None,
            "harness_profile": resolve_harness_profile("none", None),
            "jev_note": "; ".join(failures),
            "advisor": None,
        }

    choice, confidence, group_confidence, noul = _parse_routing_answers(answers)
    suffix = f" ({'; '.join(failures)})" if failures else ""

    if not isinstance(choice, str) or choice not in DECLARED_WORKERS:
        return {
            **decision,
            "worker": "none",
            "brain": "none",
            "model": None,
            "harness_profile": resolve_harness_profile("none", None),
            "jev_note": f"undeclared worker {choice!r}{suffix}",
            "advisor": answers,
        }
    if group_confidence < min_confidence:
        return {
            **decision,
            "worker": "none",
            "brain": "none",
            "model": None,
            "harness_profile": resolve_harness_profile("none", None),
            "jev_note": (
                f"low intent confidence {group_confidence:.2f} < "
                f"{min_confidence:.2f} label {confidence:.2f}{suffix}"
            ),
            "advisor": answers,
        }
    if noul < _DECIDE_UNSAFE_NOUL:
        return {
            **decision,
            "worker": "none",
            "brain": "none",
            "model": None,
            "harness_profile": resolve_harness_profile("none", None),
            "jev_note": f"unsafe noul {noul:.2f} < {_DECIDE_UNSAFE_NOUL:.2f}{suffix}",
            "advisor": answers,
        }

    accepted_note = (
        f"accepted; fallback after {'; '.join(failures)}" if failures else "accepted"
    )
    accepted, lane_note = _accept_worker(decision, choice)
    accepted.update(
        {
            "brain": used_backend,
            "reason": (
                f"{used_backend}: choice={choice!r} label_confidence={confidence:.2f} "
                f"group_confidence={group_confidence:.2f} safety={noul:.2f}{lane_note}"
            ),
            "jev_note": accepted_note,
            "advisor": answers,
        }
    )
    return accepted


def jev_route(
    task: str,
    *,
    model: str = "typesafe/jev-1.14.0",
    timeout: int = 20,
    min_confidence: float = 0.65,
) -> dict:
    """Advise routing with Jev, keeping the rule table's destructive hard deny list.

    Safety noul is gated at the _DECIDE_UNSAFE_NOUL floor (values below the
    floor are unsafe and keep the rule worker); the direction (low noul means
    unsafe) was measured on real endpoint calls rather than assumed.
    """
    decision = route(task)
    if decision["task_type"] == "destructive":
        return {**decision, "jev": None, "jev_note": "hard deny list, not asked"}

    try:
        answers = _jev_decide(task, model=model, timeout=timeout)
    except DecisionError as exc:
        return {**decision, "jev": None, "jev_note": str(exc)}

    choice, confidence, group_confidence, noul = _parse_routing_answers(answers)

    if not isinstance(choice, str) or choice not in DECLARED_WORKERS:
        return {**decision, "jev": answers, "jev_note": f"undeclared worker {choice!r}"}
    if group_confidence < min_confidence:
        return {
            **decision,
            "jev": answers,
            "jev_note": (
                f"low intent confidence {group_confidence:.2f} < "
                f"{min_confidence:.2f} label {confidence:.2f}"
            ),
        }
    if noul < _DECIDE_UNSAFE_NOUL:
        return {
            **decision,
            "jev": answers,
            "jev_note": f"unsafe noul {noul:.2f} < {_DECIDE_UNSAFE_NOUL:.2f}",
        }

    accepted, lane_note = _accept_worker(decision, choice)
    accepted.update(
        {
            "brain": "jev",
            "reason": (
                f"jev: choice={choice!r} label_confidence={confidence:.2f} "
                f"group_confidence={group_confidence:.2f} safety={noul:.2f}{lane_note}"
            ),
            "jev": answers,
            "jev_note": "accepted",
        }
    )
    return accepted


def shadow_decision(task: str, decision: dict) -> dict:
    """What the decision model would answer, recorded without changing the route.

    `decision` is accepted so a caller can log the pair, and never read: the
    brain's answer is kept verbatim even when it disagrees with the rule table.
    The import sits inside the function so importing this module stays offline,
    and every failure comes back as `error` instead of an exception.
    """
    shadow: dict = {
        "version": SHADOW_QUESTIONS_VERSION,
        "label": None,
        "confidence": None,
        "noul": None,
        "error": None,
    }
    try:
        import jev_decide

        response = jev_decide.decide(task, SHADOW_QUESTIONS, timeout=5)
        answers = response.get("answers") or {}
        choice = answers.get("task_type") or {}
        second = answers.get("needs_second_opinion") or {}
        shadow["label"] = choice.get("choice")
        with contextlib.suppress(TypeError, ValueError):
            shadow["confidence"] = float(choice.get("confidence"))
        with contextlib.suppress(TypeError, ValueError):
            shadow["noul"] = float(second.get("noul"))
    except Exception as exc:  # noqa: BLE001 - a failed brain must not lose the decision
        shadow["error"] = f"{type(exc).__name__}: {exc}"
    return shadow


def _ledger_row(task: str, decision: dict, shadow: dict | None = None) -> dict:
    """The dsh-routing.jsonl-shaped row for one decision (`spawned` is always false).

    `shadow` is added only when it was collected, so a plain `--dry-run` row keeps
    the nine keys dsh-routing.jsonl already has.
    """
    row = {
        "task_type": decision["task_type"],
        "brain": decision["brain"],
        "worker": decision["worker"],
        "model": decision["model"],
        "reason": decision["reason"],
        "prompt_chars": len(task),
        "prompt_hash": hashlib.sha256(task.encode("utf-8")).hexdigest()[:12],
        "at": int(time.time()),
        "spawned": False,
    }
    if shadow is not None:
        row["shadow"] = shadow
    return row


def append_decision(
    task: str, decision: dict, path: Path | None = None, shadow: dict | None = None
) -> None:
    """Append one ledger row; an unwritable ledger must not lose the printed decision."""
    if path is not None:
        target = path
    elif _in_zipapp():
        target = Path.cwd() / ".solocode" / "route-decisions.jsonl"
    else:
        target = LEDGER_PATH
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(_ledger_row(task, decision, shadow), ensure_ascii=False)
            )
            handle.write("\n")
    except OSError:  # a full disk is not a routing failure
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pick a brain, worker and budget for a task string"
    )
    parser.add_argument("task", help="the task string to classify")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the decision and append it to .solocode/route-decisions.jsonl",
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="ask the chosen brain endpoint (not wired yet)",
    )
    parser.add_argument(
        "--shadow",
        action="store_true",
        help="also record what the decision model would answer, without routing by it",
    )
    parser.add_argument(
        "--decide",
        action="store_true",
        help="use Gemini Decision (primary) and Jev (backup) to advise routing",
    )
    parser.add_argument(
        "--backend",
        choices=_DECIDE_BACKENDS,
        default=None,
        help="decision backend for --decide: auto (default), gemini, or jev",
    )
    parser.add_argument(
        "--jev",
        action="store_true",
        help="alias for --decide --backend jev",
    )
    parser.add_argument(
        "--adaptive",
        action="store_true",
        help="enable local worker-health fallback routing (same vendor, fail-closed)",
    )
    args = parser.parse_args(argv)

    try:
        use_decide = args.decide or args.jev or args.backend is not None
        backend = args.backend or ("jev" if args.jev else "auto")
        decision = (
            decide_route(args.task, backend=backend)
            if use_decide
            else route(args.task, adaptive=args.adaptive)
        )
        if args.probe:
            probe(decision)
    except ValueError as exc:
        print(f"[router] {exc}", file=sys.stderr)
        return 2
    except NotImplementedError as exc:
        print(f"[router] {exc}", file=sys.stderr)
        return 2

    print(json.dumps(decision, ensure_ascii=False))
    shadow = shadow_decision(args.task, decision) if args.shadow else None
    if args.dry_run or args.shadow:
        append_decision(args.task, decision, shadow=shadow)
    return 0


if __name__ == "__main__":
    sys.exit(main())
