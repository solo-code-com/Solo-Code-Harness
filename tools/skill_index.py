#!/usr/bin/env python3
"""
Skill Index — the router's metadata view of .kilo/skill
======================================================

An engine that loads every SKILL.md body on every turn pays for all of them:
measured here at 472,505 characters (~131k tokens) for the 54 source skills.
A router can choose one or three skills from a prompt, but only if it has a
small, reviewable index to score against. This module builds that index from
the `.kilo/skill/*/SKILL.md` source of truth, so the index can never drift into
a second copy of the descriptions.

The file this writes is committed: `.kilo/skill-index.json` sits beside the
source it indexes, not under a generated mirror tree (mirror_manifest would
report an undeclared file there as `unexpected:`), and a reviewer can diff it
as text.

    python tools/skill_index.py           # write .kilo/skill-index.json
    python tools/skill_index.py --print   # show the index without writing

Public API:
    build(root=ROOT)  -> dict   the index, read from .kilo/skill/*/SKILL.md
    write(root=ROOT)  -> int    build, write .kilo/skill-index.json, return count
    read(root=ROOT)   -> dict | None   the committed index, or None when unusable
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX_REL = Path(".kilo") / "skill-index.json"
SKILL_DIR_REL = Path(".kilo") / "skill"
SKILL_FILENAME = "SKILL.md"

SCHEMA = 1
DESCRIPTION_LIMIT = 300
KEYWORD_LIMIT = 12
# Two characters, not three: "ui", "ci" and "pr" are routing terms, and the
# three-character floor dropped all of them from the index.
MIN_TOKEN_LENGTH = 2

# Words that carry no routing signal. Deliberately small: the index keeps 12
# keywords per skill, and the first cut kept "any", "before" and "need" instead
# of "tests" and "pytest" -- a generic word repeated three times outranked the
# subject of the skill, so the router scored writing-great-skills for a prompt
# about pytest. The list below is function words plus verbs that appear in
# almost every skill description; anything domain-specific stays.
STOPWORDS = frozenset(
    {
        "about",
        "across",
        "add",
        "added",
        "adding",
        "adds",
        "after",
        "again",
        "against",
        "all",
        "also",
        "an",
        "and",
        "another",
        "any",
        "anything",
        "are",
        "around",
        "as",
        "at",
        "be",
        "before",
        "being",
        "both",
        "but",
        "by",
        "can",
        "could",
        "do",
        "does",
        "doesn",
        "don",
        "each",
        "either",
        "else",
        "even",
        "every",
        "exist",
        "exists",
        "for",
        "from",
        "get",
        "gets",
        "give",
        "gives",
        "has",
        "have",
        "here",
        "how",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "just",
        "like",
        "make",
        "makes",
        "making",
        "many",
        "may",
        "me",
        "might",
        "more",
        "most",
        "much",
        "my",
        "need",
        "needs",
        "no",
        "not",
        "now",
        "of",
        "off",
        "often",
        "on",
        "one",
        "only",
        "or",
        "other",
        "our",
        "out",
        "over",
        "own",
        "same",
        "see",
        "should",
        "since",
        "so",
        "something",
        "still",
        "such",
        "take",
        "takes",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "to",
        "under",
        "until",
        "up",
        "upon",
        "us",
        "use",
        "used",
        "uses",
        "using",
        "very",
        "want",
        "wants",
        "was",
        "we",
        "well",
        "were",
        "what",
        "when",
        "where",
        "whether",
        "which",
        "while",
        "who",
        "why",
        "will",
        "with",
        "without",
        "would",
        "you",
        "your",
    }
)

# One splitter for both the index and the router, so a keyword the index stores
# is a token the router can match. The range keeps Vietnamese diacritics
# (U+00C0..U+1EF9) rather than folding them away.
TOKEN_SPLIT = re.compile(r"[^0-9a-z\u00c0-\u1ef9]+")

WHEN_TO_USE = re.compile(r"^#{1,6}\s*when to use\b", re.IGNORECASE)


def _frontmatter_body(content: str) -> str | None:
    """Return the text between the fences, or None when the block is absent.

    The closing fence is a line of dashes only. A plain `find("\n---")` ends the
    block at a body line such as `----- two`, which truncates every value read
    from it.
    """
    stripped = content.lstrip("\ufeff").strip()
    if not stripped.startswith("---"):
        return None
    lines = stripped.splitlines()
    for index in range(1, len(lines)):
        if lines[index].rstrip() == "---":
            return "\n".join(lines[1:index])
    return None


def _schema_reader():
    """Import validate_schemas.read_frontmatter_scalar via its own directory.

    `tools/` is not on sys.path when garden or a test imports this module as
    `tools.skill_index`, and it is on sys.path when this file runs as a script.
    Importing the proven reader instead of copying it matters: it is the one
    place that unfolds `|-` and `|-`-style block scalars, and a second copy is
    how a description measured 2 characters while the skill carried a paragraph.
    """
    tools_dir = str(Path(__file__).resolve().parent)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    from validate_schemas import read_frontmatter_scalar

    return read_frontmatter_scalar


def _description(content: str) -> str:
    """Return the skill's description as folded whitespace, capped at 300 chars."""
    reader = _schema_reader()
    value = reader(content, "description") or ""
    return re.sub(r"\s+", " ", value).strip()[:DESCRIPTION_LIMIT]


def _body_after_frontmatter(content: str) -> str:
    """Return everything after the closing fence, or the whole file without one."""
    stripped = content.lstrip("\ufeff")
    lines = stripped.splitlines()
    if not lines or lines[0].strip() != "---":
        return stripped
    for index in range(1, len(lines)):
        if lines[index].rstrip() == "---":
            return "\n".join(lines[index + 1 :])
    return ""


def _category(content: str) -> str | None:
    """Return `metadata.category` when the frontmatter carries one."""
    body = _frontmatter_body(content)
    if body is None:
        return None
    inside = False
    for line in body.splitlines():
        if line.strip() == "metadata:":
            inside = True
            continue
        if not inside:
            continue
        if line.strip() and not line[:1].isspace():
            break  # dedent to the next top-level key ends the block
        match = re.match(r"\s+category:\s*(.+)$", line)
        if match is not None:
            return match.group(1).strip().strip("'\"")
    return None


def _when_to_use(content: str) -> str:
    """Return the text of the first "When to Use" section, or "".

    The section is the trigger text a reader wrote for a human; it is where the
    verbs a prompt would use actually appear ("refactor", "audit", "migrate"),
    while the one-line description often stays abstract.
    """
    lines = _body_after_frontmatter(content).splitlines()
    collected: list[str] = []
    inside = False
    for line in lines:
        if WHEN_TO_USE.match(line.strip()):
            inside = True
            continue
        if inside and re.match(r"^#{1,6}\s", line):
            break
        if inside:
            collected.append(line)
    return "\n".join(collected)


def keywords_from(text: str) -> list[str]:
    """Tokenise `text` for scoring: stopwords removed, two-character floor.

    This is the one tokeniser: the index builds `keywords` with it, and the
    router rebuilds a document from `keywords` + `description` with it, so a
    word the index dropped as noise cannot return as a scoring term through the
    description, and a query splits exactly the way the documents split.
    """
    return [
        token
        for token in TOKEN_SPLIT.split(text.lower())
        if len(token) >= MIN_TOKEN_LENGTH and token not in STOPWORDS
    ]


# Endings that take "es" rather than a bare "s": stripping "es" from anything
# else turns "files" into "fil", so only these five spellings lose two letters.
_PLURAL_ES_ENDINGS = ("ses", "xes", "zes", "ches", "shes")

# Of the twelve keyword slots, at most three hold a derived spelling, so the
# index still carries nine words the author actually wrote.
VARIANT_LIMIT = 3


def _variants(word: str) -> list[str]:
    """The word plus the singular/plural spelling that is cheap to derive.

    Not a stemmer: the claim is only that "endpoint" and "endpoints" both sit in
    the index, so a prompt using one spelling matches a skill that wrote the
    other. A trailing "s"/"es" is stripped and an "s" appended -- but only where
    the result is a real spelling. "bypass", "analysis", "automated" and
    "queries" derive nothing, because their stripped or appended form would be
    invented ("bypas", "analysi", "automateds", "querie"); the description is
    scored in full anyway, so a missing variant costs one keyword at most.

    The one morphological rule beyond the trailing "s" is the regular "-ing"
    stem, and a measured failure justified it: the skill that owns tests writes
    "testing" in its id, but a prompt says "test", and the blanket "-ing"
    refusal kept the two apart, so `testing-patterns` never matched "write a
    test for the login validator". Short "-ing" words are still refused -- a
    five-letter one has a two-letter stem ("being" -> "be", "thing" -> "th") --
    and "-ed"/"-ly" keep the blanket refusal, because they do not recover a real
    spelling ("automated" -> "automat").
    """
    forms = [word]
    if not word.isascii() or not word.isalpha():
        return forms
    if word.endswith("s"):
        if word.endswith(("ss", "us", "is", "ies")):
            return forms
        if len(word) >= 4 and word.endswith(_PLURAL_ES_ENDINGS):
            forms.append(word[:-2])
        else:
            forms.append(word[:-1])
        return forms
    if word.endswith(("x", "z", "ch", "sh")):
        return forms
    if word.endswith("ing"):
        if len(word) >= 6:
            stem = word[:-3]
            # doubled final consonant: "logging" -> "log", not "logg"
            if len(stem) >= 2 and stem[-1] == stem[-2]:
                stem = stem[:-1]
            if len(stem) >= 3 and stem not in forms:
                forms.append(stem)
        return forms
    if word.endswith(("ed", "ly")):
        return forms
    if len(word) < 4:
        return forms  # "ci"/"md"/"api" have no useful bare-s plural
    if word.endswith("y") and word[-2] not in "aeiou":
        return forms
    forms.append(word + "s")
    return forms


# A field's weight is what it claims about the skill: the id names the subject,
# the description is the author's one-line claim, and the "When to Use" prose
# is a trigger list where a repeated word is filler rather than signal.
ID_WEIGHT = 5
DESCRIPTION_WEIGHT = 3
WHEN_TO_USE_WEIGHT = 1


def _keywords(skill_id: str, description: str, when_to_use: str) -> list[str]:
    """Pick at most 12 keywords, weighting each field by what it claims.

    The skill id is the subject, so each of its tokens weighs 5; the
    description is the author's one-line claim, so it weighs 3; the "When to
    Use" section weighs 1, because repetition in prose is filler, not signal.
    Counting the three fields equally let a repeated generic word outrank the
    word in the skill's own name: `testing-patterns` indexed "behavior", "bug"
    and "change" but never `test`, `tests` or `testing`, so the router never
    offered it for "write a test for the login validator".

    Ties break alphabetically, which is what makes the file byte-identical
    between runs. The first nine slots are the highest-weighted words as
    written; the rest hold derived singular/plural spellings, so the index can
    match "endpoint" against a skill that only wrote "endpoints".
    """
    counts: dict[str, int] = {}
    for tokens, weight in (
        (keywords_from(skill_id), ID_WEIGHT),
        (keywords_from(description), DESCRIPTION_WEIGHT),
        (keywords_from(when_to_use), WHEN_TO_USE_WEIGHT),
    ):
        for token in tokens:
            counts[token] = counts.get(token, 0) + weight
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    primaries = [word for word, _ in ordered[:KEYWORD_LIMIT]]
    picked = primaries[: KEYWORD_LIMIT - VARIANT_LIMIT]
    for word in primaries:
        for form in _variants(word):
            if len(form) < MIN_TOKEN_LENGTH or form in STOPWORDS or form in picked:
                continue
            picked.append(form)
            if len(picked) >= KEYWORD_LIMIT:
                return picked
    return picked


def build(root: Path = ROOT) -> dict:
    """Build the index from `<root>/.kilo/skill/*/SKILL.md`."""
    skill_root = Path(root) / SKILL_DIR_REL
    skills: list[dict] = []
    if skill_root.is_dir():
        for skill_dir in sorted(p for p in skill_root.iterdir() if p.is_dir()):
            skill_md = skill_dir / SKILL_FILENAME
            if not skill_md.is_file():
                continue
            try:
                content = skill_md.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            description = _description(content)
            entry: dict = {
                "id": skill_dir.name,
                "description": description,
                "keywords": _keywords(
                    skill_dir.name, description, _when_to_use(content)
                ),
            }
            category = _category(content)
            if category:
                entry["category"] = category
            skills.append(entry)
    return {"schema": SCHEMA, "skills": skills}


def write(root: Path = ROOT) -> int:
    """Build and write `<root>/.kilo/skill-index.json`; return the skill count."""
    index = build(root)
    path = Path(root) / INDEX_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(index, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return len(index["skills"])


def read(root: Path = ROOT) -> dict | None:
    """Return the committed index, or None when it is absent or unusable.

    A wrong schema or a non-list `skills` value is treated as unusable rather
    than repaired here: a router that guesses at a corrupt file routes to the
    wrong skill, and a silent rewrite would hide that the generator never ran.
    """
    try:
        raw = (Path(root) / INDEX_REL).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        return None
    skills = data.get("skills")
    if not isinstance(skills, list) or not all(isinstance(s, dict) for s in skills):
        return None
    return data


def main(argv: list[str] | None = None) -> int:
    """Write the index (default), or print it with `--print`."""
    args = list(sys.argv[1:] if argv is None else argv)
    if "--print" in args:
        print(json.dumps(build(), indent=2, ensure_ascii=False))
        return 0
    count = write()
    print(f"Skill index written: {INDEX_REL.as_posix()} ({count} skills)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
