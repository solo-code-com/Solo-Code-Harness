#!/usr/bin/env python3
"""decision_check.py — the hard-check layer for the three decision skills.

The skills are Markdown methodology. This single-file, standard-library-only
CLI enforces the parts an agent should not be trusted to remember:

  init [dir]              scaffold PRINCIPLES.md + GOALS.md + docs/research/
  check [dir] [--strict] [--as-of DATE]
                          structural checks; exit 1 on errors
  research new "title"    create a research note prefilled from your files
  audit [dir]             one-screen summary of the loop's health

No network. `check` and `audit` are read-only. `init` and `research new`
only create new files and never overwrite.
"""

from __future__ import annotations

import argparse
import datetime
import pathlib
import re
import unicodedata
from collections.abc import Sequence

VERDICTS = {"adopt", "adapt", "reject", "ask"}
GOAL_FIELDS = ["Metric", "Baseline", "Target", "Guardrail", "Method"]
PRINCIPLE_FIELDS = ["Rule", "Because", "Example"]
VAGUE = [
    "delightful",
    "world-class",
    "best-in-class",
    "high quality",
    "user-friendly",
    "robust and scalable",
    "seamless",
    "极致体验",
    "世界一流",
    "用户友好",
    "高质量",
]
# A rule should name the tradeoff it resolves. Checked for Latin-script rules only.
TRADEOFF_MARKERS = ["when", "if ", " over ", " vs"]
# Field values that are present but say nothing.
EMPTY_VALUES = {
    "",
    "...",
    "…",
    "none",
    "n/a",
    "na",
    "tbd",
    "todo",
    "-",
    "?",
    "yyyy-mm-dd",
    "无",
    "暂无",
    "待定",
}
# Tokens that look like P<n>/G<n> IDs but are everyday percentile labels.
PERCENTILES = {"P50", "P75", "P90", "P95", "P99", "P999", "P9999"}
HTML_TAGS = {
    "a",
    "b",
    "i",
    "u",
    "p",
    "br",
    "hr",
    "em",
    "strong",
    "code",
    "pre",
    "kbd",
    "sub",
    "sup",
    "div",
    "span",
    "img",
    "details",
    "summary",
    "table",
    "thead",
    "tbody",
    "tr",
    "td",
    "th",
    "ul",
    "ol",
    "li",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "blockquote",
    "del",
    "ins",
}
PLACEHOLDER = re.compile(r"(?<![\w`])<([A-Za-z][^<>\n]*)>")
CODE = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]*`", re.DOTALL)
COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
FIELD = re.compile(
    r"^[ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)?\*\*([^*:\n]+):\*\*(.*)$", re.MULTILINE
)
P_HEAD = re.compile(r"^(P\d+)\b")
G_HEAD = re.compile(r"^(G\d+)\b")
CITATION = re.compile(r"\b[PG]\d+\b")
LONGFORM = re.compile(r"\b(principle|goal)\s+#?(\d+)\b", re.IGNORECASE)
STALE_DAYS = 90


def find_file(root: pathlib.Path, name: str) -> pathlib.Path | None:
    """Return the first existing file at root/name or root/docs/name."""
    for cand in (root / name, root / "docs" / name):
        if cand.is_file():
            return cand
    return None


def read(path: pathlib.Path) -> str:
    """Read a file, hiding '#' lines inside code fences from the section parser."""
    out, fence = [], False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
        elif fence and line.startswith("#"):
            line = " " + line
        out.append(line)
    return "\n".join(out) + "\n"


def sections(text: str, level: int) -> list[tuple[str, str]]:
    """Split markdown into (heading, body) at the given heading level."""
    pat = re.compile(rf"^{'#' * level} +(.*)$", re.MULTILINE)
    parts = pat.split(text)
    out = []
    for i in range(1, len(parts), 2):
        out.append((parts[i].strip(), parts[i + 1] if i + 1 < len(parts) else ""))
    return out


def field_value(body: str, field: str) -> str | None:
    """Return the trimmed value for **field:** in body, or None if absent."""
    return next(
        (value.strip() for key, value in FIELD.findall(body) if key == field), None
    )


def is_empty(value: str) -> bool:
    """Return True if a field value is blank or a placeholder non-answer."""
    return (
        value.strip().strip("*_`").strip().rstrip(".。").strip().lower() in EMPTY_VALUES
    )


def check_fields(
    label: str,
    head: str,
    body: str,
    fields: list[str],
    errors: list[str],
) -> None:
    """Validate that all required fields exist and have non-empty values."""
    for f in fields:
        v = field_value(body, f)
        if v is None:
            errors.append(f"{label} [{head}]: missing **{f}:**")
        elif is_empty(v):
            errors.append(
                f"{label} [{head}]: **{f}:** is empty or a "
                f"non-answer ('{v}') — say what it is"
            )


def unfilled(text: str) -> str | None:
    """Return the first template placeholder or TODO left in prose, or None.

    Code spans, code fences, HTML comments, HTML tags and <https://…> links
    are not placeholders.
    """
    prose = CODE.sub("", COMMENT.sub("", text))
    for m in PLACEHOLDER.finditer(prose):
        inner = m.group(1)
        if "://" in inner or "@" in inner:
            continue
        tag_match = re.match(r"[A-Za-z0-9]+", inner)
        if tag_match and tag_match.group(0).lower() in HTML_TAGS:
            continue
        return m.group(0)
    m = re.search(r"\bTODO\b", prose)
    return m.group(0) if m else None


def load_principles(root: pathlib.Path) -> tuple[pathlib.Path | None, str, int]:
    """Return (path, text, heading level) for the project's principles.

    PRINCIPLES.md (root or docs/) wins; otherwise a '## Principles' section
    in AGENTS.md / CLAUDE.md, where each principle is a '### P<n> — Name'.
    """
    p = find_file(root, "PRINCIPLES.md")
    if p:
        return p, read(p), 2
    for name in ("AGENTS.md", "CLAUDE.md"):
        f = root / name
        if f.is_file():
            for head, body in sections(read(f), 2):
                if head.lower() in ("principles", "design principles"):
                    return f, body, 3
    return None, "", 2


def principle_sections(text: str, level: int) -> list[tuple[str, str]]:
    """Sections that are principles: headed P<n>, or carrying principle fields.

    Other headings (Changelog, Open questions, How to read this…) are prose.
    """
    out = []
    for head, body in sections(text, level):
        if P_HEAD.match(head) or any(
            field_value(body, f) is not None for f in PRINCIPLE_FIELDS
        ):
            out.append((head, body))
    return out


def goal_sections(text: str) -> list[tuple[str, str, bool]]:
    """(heading, body, is_project_goal) for every goal outside 'Met goals'."""
    out = []
    for head, body in sections(text, 2):
        if head.lower().startswith("met goals"):
            continue
        for ghead, gbody in sections(body, 3):
            out.append((ghead, gbody, head.lower().startswith("project")))
    return out


def check_principles(
    path: pathlib.Path,
    text: str,
    level: int,
    errors: list[str],
    warnings: list[str],
) -> tuple[int, set[str]]:
    """Validate structure, fields, tradeoff markers, and placeholders in principles."""
    label = path.name
    secs = principle_sections(text, level)
    mark = "#" * level
    if not secs:
        errors.append(
            f"{label}: no principles found (expected '{mark} P1 — Name' sections)"
        )
        return 0, set()
    if not 5 <= len(secs) <= 9:
        warnings.append(f"{label}: {len(secs)} principles; 5-9 is the usable range")
    ids: set[str] = set()
    for head, body in secs:
        m = P_HEAD.match(head)
        if not m:
            warnings.append(
                f"{label} [{head}]: no stable ID — "
                f"head it '{mark} P<n> — Name' so decisions can cite it"
            )
        elif m.group(1) in ids:
            errors.append(f"{label}: duplicate principle ID {m.group(1)}")
        else:
            ids.add(m.group(1))
        check_fields(label, head, body, PRINCIPLE_FIELDS, errors)
        rule = (field_value(body, "Rule") or "").lower()
        # Limit the English wording hint to Latin script, including accented letters.
        latin = all("LATIN" in unicodedata.name(c, "") for c in rule if c.isalpha())
        if (
            rule
            and latin
            and not is_empty(rule)
            and not any(t in rule for t in TRADEOFF_MARKERS)
        ):
            warnings.append(
                f"{label} [{head}]: rule has no 'when' — "
                "a principle should name the tradeoff it resolves"
            )
        for word in VAGUE:
            if word in body.lower():
                warnings.append(
                    f"{label} [{head}]: vague phrase '{word}' — "
                    "does this rule anything out?"
                )
    left = unfilled(text)
    if left:
        errors.append(f"{label}: unfilled placeholder '{left}' — not filled in yet")
    return len(secs), ids


def check_goals(
    path: pathlib.Path,
    errors: list[str],
    warnings: list[str],
    today: datetime.date,
) -> tuple[int, set[str]]:
    """Validate structure, fields, baseline dates, and placeholders in GOALS.md."""
    label = path.name
    text = read(path)
    goals = goal_sections(text)
    if not goals:
        errors.append(
            f"{label}: no goals found (expected '### G1 — Name' under a goals heading)"
        )
        return 0, set()
    ids: set[str] = set()
    for head, body, is_project in goals:
        m = G_HEAD.match(head)
        if is_project and not m:
            warnings.append(
                f"{label} [{head}]: no stable ID — "
                "head it '### G<n> — Name' so decisions can cite it"
            )
        elif m:
            if m.group(1) in ids:
                errors.append(f"{label}: duplicate goal ID {m.group(1)}")
            ids.add(m.group(1))
        check_fields(label, head, body, GOAL_FIELDS, errors)
        baseline = field_value(body, "Baseline") or ""
        if is_empty(baseline):
            continue
        dm = DATE.search(baseline)
        if not dm:
            warnings.append(f"{label} [{head}]: baseline has no measurement date")
            continue
        try:
            measured = datetime.date.fromisoformat(dm.group())
        except ValueError:
            errors.append(f"{label} [{head}]: invalid baseline date {dm.group()}")
            continue
        age = (today - measured).days
        if age < 0:
            warnings.append(
                f"{label} [{head}]: baseline date {dm.group(0)} is in "
                "the future — a baseline is measured, not planned"
            )
        elif age > STALE_DAYS:
            warnings.append(
                f"{label} [{head}]: baseline is {age} days old — re-measure"
            )
    left = unfilled(text)
    if left:
        errors.append(f"{label}: unfilled placeholder '{left}' — not filled in yet")
    return len(goals), ids


def research_dirs(root: pathlib.Path) -> list[pathlib.Path]:
    """Return existing research directories under root."""
    return [d for d in (root / "docs" / "research", root / "research") if d.is_dir()]


def research_notes(root: pathlib.Path) -> list[pathlib.Path]:
    """Return sorted Markdown research note paths under root."""
    notes: list[pathlib.Path] = []
    for d in research_dirs(root):
        notes += sorted(d.glob("*.md"))
    return notes


def citations(text: str) -> set[str]:
    """Principle/goal IDs a note cites: P2, G1, and 'Principle 2' / 'goal #1'."""
    cited: set[str] = set()
    for line in text.splitlines():
        if line.strip().startswith("- [ ]"):
            continue
        cited.update(CITATION.findall(line))
        for kind, n in LONGFORM.findall(line):
            cited.add(kind[0].upper() + n)
    return cited


def check_research(
    root: pathlib.Path,
    errors: list[str],
    warnings: list[str],
    known_ids: set[str],
    citable: bool = True,
) -> tuple[list[pathlib.Path], dict[str, int]]:
    """Validate verdicts, rationale, and principle/goal citations in research notes."""
    notes = research_notes(root)
    verdicts: dict[str, int] = {}
    for note in notes:
        label = str(note.relative_to(root).as_posix())
        text = note.read_text(encoding="utf-8")
        values = [
            v.strip().lower() for key, v in FIELD.findall(text) if key == "Verdict"
        ]
        if len(values) != 1:
            errors.append(
                f"{label}: expected exactly one **Verdict:** line, found {len(values)}"
            )
        elif values[0] not in VERDICTS:
            named = sorted(set(re.findall(r"[a-z]+", values[0])) & VERDICTS)
            hint = (
                f"names {len(named)} verdicts — pick exactly one"
                if len(named) > 1
                else "undecided template?"
                if not named
                else f"write just '{named[0]}'; the reasoning goes in the note body"
            )
            errors.append(
                f"{label}: verdict '{values[0]}' not one of {sorted(VERDICTS)} ({hint})"
            )
        else:
            verdicts[values[0]] = verdicts.get(values[0], 0) + 1
            for line in text.splitlines():
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                field = FIELD.match(line)
                if not field or field.group(1) not in ("Date", "Verdict", "Ask from"):
                    break
            else:
                warnings.append(f"{label}: no supporting text for the verdict")
        if not citable:
            continue
        cited = citations(text)
        unknown = sorted(cited - known_ids - PERCENTILES)
        if unknown:
            errors.append(
                f"{label}: cites unknown ID(s) "
                f"{', '.join(unknown)} — not in the principles/goals files "
                "(invented after the fact?)"
            )
        if known_ids and not (cited & known_ids):
            warnings.append(
                f"{label}: cites no principle/goal "
                "ID — which P<n>/G<n> does this verdict answer to?"
            )
    return notes, verdicts


def resolve_today(args: argparse.Namespace) -> datetime.date:
    """Resolve --as-of YYYY-MM-DD or default to today's date."""
    as_of = getattr(args, "as_of", None)
    if not as_of:
        return datetime.date.today()
    try:
        return datetime.date.fromisoformat(as_of)
    except ValueError:
        raise SystemExit(f"--as-of expects YYYY-MM-DD, got '{as_of}'") from None


def cmd_check(args: argparse.Namespace) -> int:
    """Run structural checks on principles, goals, and research notes."""
    root = pathlib.Path(args.dir).resolve()
    if not root.is_dir():
        print(f"ERROR   not a directory: {root}")
        return 1
    errors: list[str] = []
    warnings: list[str] = []
    today = resolve_today(args)

    p, p_text, p_level = load_principles(root)
    if p is None:
        errors.append(
            "PRINCIPLES.md not found (root or docs/, or a '## Principles' "
            "section in AGENTS.md/CLAUDE.md) — run the design-principles skill"
        )
        n_principles, p_ids = 0, set()
    else:
        n_principles, p_ids = check_principles(p, p_text, p_level, errors, warnings)

    g = find_file(root, "GOALS.md")
    if g is None:
        errors.append(
            "GOALS.md not found (root or docs/) — run the project-goals skill"
        )
        n_goals, g_ids = 0, set()
    else:
        n_goals, g_ids = check_goals(g, errors, warnings, today)

    notes, verdicts = check_research(
        root, errors, warnings, p_ids | g_ids, citable=bool(p or g)
    )
    if not notes:
        warnings.append(
            "no research notes in docs/research/ or research/ — "
            "empirical-research verdicts should be written down, not left in chat"
        )

    for e in errors:
        print(f"ERROR   {e}")
    for w in warnings:
        print(f"warning {w}")
    verdict_summary = (
        f" ({', '.join(f'{k}: {v}' for k, v in sorted(verdicts.items()))})"
        if verdicts
        else ""
    )
    print(
        f"\n{n_principles} principles, {n_goals} goals, {len(notes)} research notes"
        + verdict_summary
    )
    if errors or (args.strict and warnings):
        print("FAIL")
        return 1
    print("OK" + (" (with warnings)" if warnings else ""))
    return 0


PRINCIPLES_TEMPLATE = """# Design Principles

The durable decision rules for this project, in priority order. When two
principles conflict, the earlier one wins. Agents: load this file before
proposing options on any tradeoff. Humans approve changes to this file.

## P1 — TODO name the first principle

**Rule:** When TODO conflicts with TODO, we choose TODO.
**Because:** TODO the reason this tradeoff resolves this way.
**Example:** TODO a concrete decision this principle decided, or would decide.

## Changelog

- {today} — Initial scaffold from decision-check.
"""

GOALS_TEMPLATE = """# Project Goals

How success is measured, overall and per subsystem. Every goal has a metric,
a baseline, a target, and a guardrail. Ordering = priority when goals conflict.

## Project goals

### G1 — TODO the outcome this project exists for

- **Metric:** TODO what is measured, in what unit
- **Baseline:** TODO current value (measured {today})
- **Target:** TODO value by TODO date or milestone
- **Guardrail:** TODO metric that must not get worse, and its limit
- **Method:** TODO exact command / query / dashboard

## Subsystem goals

## Met goals

- (none yet)
"""


def cmd_init(args: argparse.Namespace) -> int:
    """Scaffold PRINCIPLES.md, GOALS.md, and docs/research/ without overwriting."""
    root = pathlib.Path(args.dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    today = datetime.date.today().isoformat()
    for name, tpl in (
        ("PRINCIPLES.md", PRINCIPLES_TEMPLATE),
        ("GOALS.md", GOALS_TEMPLATE),
    ):
        dest = find_file(root, name) or root / name
        if dest.exists():
            print(f"skip    {name} (already exists, not overwriting)")
        else:
            dest.write_text(tpl.format(today=today), encoding="utf-8")
            print(f"created {name}")
    research = root / "docs" / "research"
    research.mkdir(parents=True, exist_ok=True)
    keep = research / ".gitkeep"
    if not keep.exists():
        keep.write_text("", encoding="utf-8")
        print("created docs/research/")
    print(
        "\nNext: run /design-principles and /project-goals with your agent to "
        "fill these in, then `python tools/decision_check.py check .` to verify."
    )
    return 0


def slugify(title: str) -> str:
    """Filename slug. Keeps non-ASCII letters so CJK/Unicode titles stay distinct."""
    slug = re.sub(r"[\W_]+", "-", title.lower()).strip("-")
    return slug[:60].rstrip("-") or "research"


def cmd_research(args: argparse.Namespace) -> int:
    """Create a prefilled research note from PRINCIPLES.md and GOALS.md."""
    root = pathlib.Path(args.dir).resolve()
    if not root.is_dir():
        hint = ""
        if pathlib.Path(args.title).is_dir():
            hint = ' — the title comes first: research new "title" [dir]'
        print(f"ERROR   not a directory: {args.dir}{hint}")
        return 1
    today = resolve_today(args).isoformat()
    existing = research_dirs(root)
    dest_dir = existing[0] if existing else root / "docs" / "research"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{today}-{slugify(args.title)}.md"
    if dest.exists():
        print(f"already exists: {dest}")
        return 1
    _, p_text, p_level = load_principles(root)
    principles = [h for h, _ in principle_sections(p_text, p_level)]
    g = find_file(root, "GOALS.md")
    goals = [h for h, _, _ in goal_sections(read(g))] if g else []
    p_list = "\n".join(f"- [ ] {p}" for p in principles) or "- (no PRINCIPLES.md found)"
    g_list = "\n".join(f"- [ ] {x}" for x in goals) or "- (no GOALS.md found)"
    dest.write_text(
        f"""# Research: {args.title}

- **Date:** {today}
- **Verdict:** TODO adopt | adapt | reject | ask
- **Ask from:** TODO

## Claim

TODO the falsifiable version: doing X will improve TODO metric by TODO
without breaking TODO guardrail, consistent with TODO principles.

## Principles check

Which principles does this touch? Check the ones that bear on it:

{p_list}

## Goals check

Which goal metric should move, and which guardrails are at risk?

{g_list}

- Target metric + baseline: TODO
- Guardrails at risk: TODO

## Cheapest falsifying check

TODO what will be run, exactly. Thresholds decided in advance:
adopt if TODO, reject if TODO.

## Evidence

TODO observed numbers, target metric and guardrails, reproducible method.

## Verdict and next step

TODO the verdict and what happens next.
""",
        encoding="utf-8",
    )
    print(f"created {dest.relative_to(root).as_posix()}")
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    """Print skill summary (if present) and run structural check."""
    root = pathlib.Path(args.dir).resolve()
    skill_root = root / ".kilo" / "skill"
    if not skill_root.is_dir():
        skill_root = root / "skills"
    skills = sorted(skill_root.glob("*/SKILL.md")) if skill_root.is_dir() else []
    if skills:
        total = sum(len(s.read_text(encoding="utf-8").splitlines()) for s in skills)
        print(
            f"skills: {len(skills)} ({', '.join(s.parent.name for s in skills)}), "
            f"{total} SKILL.md lines total"
        )
    return cmd_check(args)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for decision-check."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser(
        "init", help="scaffold PRINCIPLES.md + GOALS.md + docs/research/"
    )
    p.add_argument("dir", nargs="?", default=".")
    p.set_defaults(fn=cmd_init)

    as_of_help = "judge baseline age as of YYYY-MM-DD instead of today"
    p = sub.add_parser("check", help="structural checks (read-only)")
    p.add_argument("dir", nargs="?", default=".")
    p.add_argument("--strict", action="store_true", help="warnings also fail")
    p.add_argument("--as-of", metavar="DATE", help=as_of_help)
    p.set_defaults(fn=cmd_check)

    p = sub.add_parser("research", help="research note helpers")
    rsub = p.add_subparsers(dest="rcmd", required=True)
    rp = rsub.add_parser("new", help="create a prefilled research note")
    rp.add_argument("title")
    rp.add_argument("dir", nargs="?", default=".")
    rp.set_defaults(fn=cmd_research)

    p = sub.add_parser("audit", help="one-screen loop health summary (read-only)")
    p.add_argument("dir", nargs="?", default=".")
    p.add_argument("--strict", action="store_true")
    p.add_argument("--as-of", metavar="DATE", help=as_of_help)
    p.set_defaults(fn=cmd_audit)

    args = ap.parse_args(list(argv) if argv is not None else None)
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
