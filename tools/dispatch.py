#!/usr/bin/env python3
"""Route a task to the right model-family arm among an ENABLED set. Config-driven fleet.

Fleet (families, per-role model, per-role effort, effort format, command, cost tiers, role
preference) lives in tools/config/dispatch.json and is overridable per project in
.solocode/dispatch.json:

  { "arms": ["deepseek","gemini"],
    "off": ["gemini"],   # an arm that is down now (account expired, provider swap, quota out)
    "models": { "claude": {"discuss": "claude-sonnet-4-6"} },
    "effort": { "chatgpt": {"review": "high"} } }

Swap a model or provider by editing config, never the code. Features:
  --cost auto|cheap|strong   use the family cost tier instead of the role model
  --record                   after planning a CODE task, remember the family so the next
                             review goes to a DIFFERENT family (review-by-different)
  --arms ...                 enabled set (else project file, then auto-detect)
A FreeModel family whose configured model the probe marks non-ok is skipped; a core arm
whose delegate file is missing is skipped; a family in "off" is skipped. When every
arm is filtered out the plan says so (family null, exit 2) instead of emitting a
command for the arm it just rejected.
Prints the plan JSON. Read-only planner: the orchestrator or the operator runs the command.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FLEET = ROOT / "tools" / "config" / "dispatch.json"
PROJECT = ROOT / ".solocode" / "dispatch.json"
LEGACY_ARMS = ROOT / ".solocode" / "dispatch-arms.json"
PROBE = ROOT / ".solocode" / "free_arm" / "models.json"
LAST_WRITE = ROOT / ".solocode" / "last-write.json"
TOOL_FOR = {
    "deepseek": "tools/opencode_delegate.py",
    "gemini": "tools/antigravity_delegate.py",
}


def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def load_env() -> dict:
    env = {}
    f = ROOT / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def probe_status() -> dict:
    data = load_json(PROBE).get("models", {})
    return {k: v.get("kind") for k, v in data.items() if isinstance(v, dict)}


def enabled_arms(spec, project, env, fleet) -> list:
    if spec:
        # Keep an unknown name so plan() can report it as :unknown. Silently
        # dropping it made `--arms typo` indistinguishable from an empty fleet.
        return [x.strip() for x in spec.split(",") if x.strip()]
    if project.get("arms"):
        return [a for a in project["arms"] if a in fleet["families"]]
    legacy = load_json(LEGACY_ARMS).get("arms")
    if legacy:
        return [a for a in legacy if a in fleet["families"]]
    arms = []
    if (ROOT / "tools" / "opencode_delegate.py").exists():
        arms.append("deepseek")
    if (ROOT / "tools" / "antigravity_delegate.py").exists():
        arms.append("gemini")
    if env.get("FREEMODEL_API"):
        arms += [
            f
            for f in ("claude", "chatgpt")
            if fleet["families"][f].get("kind") == "freemodel"
        ]
    return arms or list(fleet["families"])


def classify(task: str) -> str:
    t = task.lower()
    if re.search(
        r"review|audit|survey|read .*files|where is|kiem|kiểm|rà soát|soát", t
    ):
        return "review"
    if re.search(
        r"design|discuss|plan|architect|explain|why |thiet ke|thiết kế|bàn|kiến trúc|kế hoạch",
        t,
    ):
        return "discuss"
    if re.search(
        r"implement|fix|refactor|add |write|build|code|sua|sửa|viết|thêm|tạo|test", t
    ):
        return "code"
    if re.search(r"list|count|what file|quick|who |liet ke|liệt kê|đếm|nhanh", t):
        return "fast"
    return "code"


#: Every model id starts with the namespace its lane serves. A Gemini id begins
#: `gemini-`, a Claude id `claude-`, a GPT id `gpt-`, and a DeepSeek id carries
#: the `opencode-go/` prefix. This is what a lane boundary looks like in a string.
#: A prefix alone is too coarse for the `opencode-go` gateway: it serves a few
#: models from other families too, and measured 2026-11-29 a Claude id under that
#: prefix passed a `deepseek` lane check. The DeepSeek lane is the one place where
#: the model NAME has to be checked as well.
_LANE_PREFIX = {
    "deepseek": ("opencode-go/deepseek-",),
    "gemini": ("gemini-",),
    "claude": ("claude-",),
    "chatgpt": ("gpt-",),
}


PRICING = ROOT / "tools" / "config" / "model-pricing.json"


def _deepseek_ids() -> set[str]:
    """Every id the OpenCode catalog declares under `opencode-go/`.

    `python tools/dispatch.py ...` puts `tools/`, not the repo root, on sys.path,
    so `from tools import opencode_engine` failed and the empty set made the
    membership check a no-op for the DeepSeek lane: measured 2026-11-30, an
    invented `opencode-go/deepseek-invented` reached `--model`.
    """
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from tools import opencode_engine
    except Exception as exc:  # noqa: BLE001 - reported, not swallowed
        print(
            f"dispatch: cannot read the OpenCode catalog ({exc}); no DeepSeek id "
            "can be validated, so no DeepSeek arm is usable",
            file=sys.stderr,
        )
        return set()
    out: set[str] = set()
    for key, entry in opencode_engine._PROVIDER_MODELS.items():
        out.add(f"opencode-go/{key}")
        out.add(f"opencode-go/{entry['modelID']}")
    return out


def _pricing_ids_for_family(family_key: str) -> set[str]:
    """Every pricing id whose entry's own `family` is `family_key`.

    An entry with no `family` key belongs to no family, so it is excluded from
    every set (fail closed). An unreadable file yields the empty set.
    """
    try:
        data = json.loads(PRICING.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    return {
        key
        for key, entry in data.get("models", {}).items()
        if isinstance(entry, dict) and entry.get("family") == family_key
    }


def known_model_ids(family_key: str) -> set[str]:
    """The catalogue that decides whether an id exists for this family.

    Pricing ids are filtered by each entry's own `family` field, so this answers
    "which ids exist for this family", not "which ids exist anywhere".
    """
    if family_key == "deepseek":
        return _deepseek_ids()
    return _pricing_ids_for_family(family_key)


def model_exists_for_lane(family_key: str, model: str | None) -> bool:
    """True when `model` is both on `family_key`'s lane and in its catalogue.

    A lane check alone lets `claude-opus-5-unknown` through: it starts with
    `claude-` and resolves nowhere. Measured 2026-11-30, a hand-written fleet
    planned `free_delegate.py --platform claude ... --model claude-opus-5-unknown`.
    A family with no catalogue of its own (a project-defined arm) is not checked.
    """
    if not model or not model_matches_lane(family_key, model):
        return False
    if family_key not in _LANE_PREFIX:
        return True
    # An unreadable catalogue is not permission to emit any id: the caller skips
    # the arm and says why. The empty case is loud on stderr from _deepseek_ids.
    return model in known_model_ids(family_key)


def model_matches_lane(family_key: str, model: str | None) -> bool:
    """True when `model` belongs to `family_key`'s lane.

    Measured 2026-11-29: a project override could set
    `{"models": {"claude": {"review": "opencode-go/deepseek-v4.1-flash"}}}`, and
    `plan()` printed `free_delegate.py --platform claude ... --model
    opencode-go/deepseek-v4.1-flash` -- one CLI asked to run another lane's model.
    FreeModel's claude platform serves Claude ids only; DeepSeek never travels
    through it.
    """
    if not model:
        return False
    prefixes = _LANE_PREFIX.get(family_key)
    if not prefixes:
        return True
    return any(model.startswith(p) for p in prefixes)


def pick_model(family_key, role, fam_cfg, project, cost):
    tier = fam_cfg.get("cost", {})
    if cost in ("cheap", "strong") and tier.get(cost):
        if model_exists_for_lane(family_key, tier[cost]):
            return tier[cost]
        # Silence here was a real defect: measured 2026-11-30, `--cost cheap` on
        # a `claude` family whose cost.cheap was `gpt-6-luna` planned
        # `claude-opus-5-5` with no indication that the request was not honoured.
        import sys as _sys

        print(
            f"dispatch: ignored cost.{cost}={tier[cost]!r} for {family_key} -- "
            f"not a known model on the {family_key} lane",
            file=_sys.stderr,
        )
    override = project.get("models", {}).get(family_key, {}).get(role)
    if override and model_exists_for_lane(family_key, override):
        return override
    if override:
        # Refuse rather than emit a command for the wrong lane. Landing on the
        # family default is a working plan; a cross-lane id is a broken one.
        import sys as _sys

        print(
            f"dispatch: ignored models.{family_key}.{role}={override!r} -- "
            f"not a known model on the {family_key} lane",
            file=_sys.stderr,
        )
    default = fam_cfg.get("models", {}).get(role)
    if not model_exists_for_lane(family_key, default):
        # The family default itself is off-lane; that is a broken fleet config,
        # not a choice. Measured 2026-11-29: a `claude` family whose default was
        # `gpt-6.2-sol` planned `free_delegate.py --platform claude --model
        # gpt-6.2-sol`, and no test looked at `families.<arm>.models`. That id is
        # also not served as itself: measured 2026-11-30, the gateway answers
        # `gpt-6.2-sol` with `gpt-6-sol`, so it answers while a different model
        # does the work.
        import sys as _sys

        print(
            f"dispatch: families.{family_key}.models.{role}={default!r} is not a "
            f"known model on the {family_key} lane",
            file=_sys.stderr,
        )
        return None
    return default


def pick_effort(family_key, role, fam_cfg, project):
    override = project.get("effort", {}).get(family_key, {}).get(role)
    if override:
        return override
    return fam_cfg.get("effort", {}).get(role)


def fence_is_enforceable(directory: str | None) -> bool:
    """False when the target is the repo root, where no narrower scope exists.

    opencode_delegate refuses to enforce a root fence for the same reason: a check
    against "." can never report a path as outside it, so emitting --enforce-scope
    there would look like a gate while checking nothing.
    """
    if directory in (None, "", "."):
        return False
    try:
        return Path(directory).resolve() != ROOT.resolve()
    except OSError:
        return False


def fence_state(fam_cfg, role: str, directory: str) -> str:
    """Say what the emitted command actually guarantees, not what we wish it did.

    A code task with no write template runs read-only, so calling it "enforced"
    would claim a fence the command does not have.
    """
    if role != "code":
        return "read-only"
    if not fam_cfg.get("command_write"):
        return "read-only (no write template)"
    if not fence_is_enforceable(directory):
        return "repo-root (no enforceable fence)"
    return "enforced"


def build_command(fam_cfg, role, model, effort, task, directory="."):
    """Format the family command. {dir} is only present in a write template."""
    q = task.replace('"', "'")
    fmt = fam_cfg.get("effort_fmt", "")
    effort_str = fmt.format(e=effort) if (effort and fmt) else ""
    template = (
        fam_cfg.get("command_write")
        if (role == "code" and fam_cfg.get("command_write"))
        else fam_cfg.get("command")
    )
    command = template.format(
        task=q, model=model, effort=effort_str, dir=directory or "."
    )
    if "{dir}" in template and not fence_is_enforceable(directory):
        # A root-level write has no enforceable fence: drop the flag rather than
        # print a command that claims one.
        command = command.replace(" --enforce-scope", "")
    return command


def order_preference(role, pref, last_write):
    """For a review, prefer a family other than the one that last wrote the code."""
    if role != "review" or not last_write:
        return pref
    return [f for f in pref if f != last_write] + [f for f in pref if f == last_write]


_ARM_TO_WORKER = {
    "opencode": "cli:opencode",
    "kilo": "cli:kilo",
    "antigravity": "cli:antigravity",
}


def _read_worker_health() -> dict[str, dict]:
    try:
        from tools import router

        return router.worker_health(ROOT)
    except Exception:  # noqa: BLE001 - fail-open to default arm ordering
        return {}


def plan(task, enabled, fleet, project, probe, cost, last_write, directory="."):
    role = classify(task)
    unknown = [a for a in enabled if a not in fleet["families"]]
    pref = order_preference(
        role, list(fleet.get("preference", {}).get(role, list(enabled))), last_write
    )
    # Only an enabled arm is a candidate. Another family is not a fallback here,
    # it is outside the set the caller asked for.
    pref = [c for c in pref if c in enabled]
    # Preference orders the fleet; it does not define membership. A family enabled
    # by name but absent from the list would otherwise be silently unreachable.
    pref += [c for c in enabled if c not in pref]

    health = _read_worker_health()
    health_warnings: list[str] = []
    healthy_pref: list[str] = []
    unhealthy_pref: list[str] = []
    for cand in pref:
        w_id = _ARM_TO_WORKER.get(cand)
        w_stat = health.get(w_id, {}) if w_id else {}
        is_unhealthy = bool(w_stat.get("tripped")) or (
            int(w_stat.get("runs", 0)) >= 3
            and float(w_stat.get("error_rate", 0.0)) >= 0.5
        )
        if is_unhealthy:
            health_warnings.append(
                f"{cand}:unhealthy(error_rate={w_stat.get('error_rate', 0.0)},tripped={w_stat.get('tripped', False)})"
            )
            unhealthy_pref.append(cand)
        else:
            healthy_pref.append(cand)
    pref = healthy_pref + unhealthy_pref

    skipped: list[str] = []

    def note(entry: str) -> None:
        # One reason per arm: the loop and the unknown list can both see a name.
        if entry not in skipped:
            skipped.append(entry)

    for a in unknown:
        note(f"{a}:unknown")
    chosen = None
    off = set(project.get("off", []))
    for cand in pref:
        if cand not in fleet["families"]:
            note(cand + ":unknown")
            continue
        fam = fleet["families"][cand]
        if cand in off or fam.get("enabled", True) is False:
            note(cand + ":off")
            continue
        tool = TOOL_FOR.get(cand)
        if tool and not (ROOT / tool).exists():
            note(cand + ":tool-missing")
            continue
        model = pick_model(cand, role, fam, project, cost)
        if model is None:
            # `pick_model` warns when a family default is off-lane and returns
            # None for a role the family does not declare. Either way the arm
            # cannot run: measured 2026-11-29, `plan` selected it anyway and
            # formatted `--model None` into the command.
            note(f"{cand}:no-model-for-{role}")
            continue
        if fam.get("kind") == "freemodel" and probe.get(model) not in (None, "ok"):
            note(f"{cand}:{model}={probe.get(model)}")
            continue
        chosen = (cand, fam, model)
        break
    if chosen is None:
        # Every arm was filtered out. Re-selecting one anyway (the old behaviour)
        # printed a command for an arm marked off, missing, or failing its probe,
        # and raised StopIteration when no name in --arms was known at all.
        return {
            "task": task,
            "role": role,
            "family": None,
            "model": None,
            "effort": None,
            "cost": cost,
            "last_writer": last_write,
            "command": None,
            "fence": "none (no usable arm)",
            "enabled": enabled,
            "skipped": skipped,
            "reason": f"no usable arm; role={role}; enabled={enabled}; skipped={skipped}",
            "error": "no usable arm",
        }
    fam_key, fam, model = chosen
    effort = pick_effort(fam_key, role, fam, project)
    return {
        "task": task,
        "role": role,
        "family": fam_key,
        "model": model,
        "effort": effort,
        "cost": cost,
        "last_writer": last_write,
        "command": build_command(fam, role, model, effort, task, directory),
        "fence": fence_state(fam, role, directory),
        "enabled": enabled,
        "skipped": skipped,
        "health_warnings": health_warnings,
        "reason": f"role={role}; picked {fam_key}; cost={cost}; last_writer={last_write}; enabled={enabled}; skipped={skipped}",
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Route a task across the enabled model-family arms"
    )
    ap.add_argument("task")
    ap.add_argument("--arms", help="comma list (default: project/config/auto)")
    ap.add_argument("--cost", choices=["auto", "cheap", "strong"], default="auto")
    ap.add_argument(
        "--record",
        action="store_true",
        help="remember the family of a planned CODE task",
    )
    ap.add_argument(
        "--directory",
        default=".",
        help="target directory for a write task; a fence is only enforceable below the repo root",
    )
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    fleet = load_json(FLEET)
    if not fleet.get("families"):
        print("No fleet config at tools/config/dispatch.json", file=sys.stderr)
        return 2
    env = load_env()
    project = load_json(PROJECT)
    last_write = load_json(LAST_WRITE).get("family")
    enabled = enabled_arms(args.arms, project, env, fleet)
    decision = plan(
        args.task,
        enabled,
        fleet,
        project,
        probe_status(),
        args.cost,
        last_write,
        args.directory,
    )
    if decision["family"] is None:
        print(json.dumps(decision) if args.json else json.dumps(decision, indent=2))
        detail = ", ".join(decision["skipped"]) or "nothing enabled"
        print(f"dispatch: no usable arm ({detail})", file=sys.stderr)
        return 2
    if args.record and decision["role"] == "code":
        LAST_WRITE.parent.mkdir(parents=True, exist_ok=True)
        LAST_WRITE.write_text(
            json.dumps({"family": decision["family"]}, indent=2), encoding="utf-8"
        )
    print(json.dumps(decision) if args.json else json.dumps(decision, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
