#!/usr/bin/env python3
"""
Skill Router — pick one to three skills for a prompt
====================================================

An engine that loads every skill body on every turn pays for all of them. The
measured cost here is 472,505 characters (~131k tokens) across the 54 source
skills, which is the load this router exists to prevent: score the prompt
against `.kilo/skill-index.json`, then name the one to three skills worth
loading.

Scoring is BM25 (k1=1.5, b=0.75) over each skill's keywords plus its
description, so a rare keyword outranks a word every skill shares. A skill id
written verbatim in the prompt adds a fixed bonus: "use api-patterns" is not a
lexical coincidence, it is an instruction.

    python tools/skill_router.py "refactor the checkout module"
    echo "why is the test flaky" | python tools/skill_router.py

Decision rule, on the top two scores s1 >= s2 (0.0 when the index has one skill):

    margin = (s1 - s2) / s1            # 0.0 when s1 == 0
    top1  s1 >= 2.0 and margin >= 0.25
    top3  s1 >= 1.0                    # and not top1
    none  otherwise, or when the index is missing/empty

Worked examples: s1/s2 = 3.0/1.0 gives margin 0.667 (top1), 2.0/2.0 gives
0.000 (top3), 2.5/2.4 gives 0.040 (top3).

The margin is the honest form of "a clear winner". The first cut tested
`s1 / (s1 + s2) >= 0.5`, which is dead code when scores are sorted descending:
s1 >= s2 makes the ratio always >= 0.5 (measured on 3.0/1.0, 2.0/2.0, 2.5/2.4,
2.1/2.09 and 1.9/0.1 -- all pass), so the only live condition was `s1 >= 2.0`.

`skills` is the ranking (up to `top` entries, highest first); `mode` is the
decision, and `hint` is the only text an agent needs to read. Returning the
ranking even in top1 mode is deliberate: a caller can show "also considered"
without a second call, and the decision itself is still one skill.
"""

from __future__ import annotations

import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import skill_index  # noqa: E402

K1 = 1.5
B = 0.75
ID_BONUS = 5.0

TOP1_MIN_SCORE = 2.0
TOP3_MIN_SCORE = 1.0
TOP1_MIN_MARGIN = 0.25

HINT_TOKEN_LIMIT = 300
CHARS_PER_TOKEN = 3.6
HINT_DESCRIPTION_CHARS = 120


def _document(skill: dict) -> list[str]:
    """The scored text of one skill: its keywords, then its description."""
    keywords = skill.get("keywords")
    description = skill.get("description")
    tokens = (
        skill_index.keywords_from(" ".join(keywords))
        if isinstance(keywords, list)
        else []
    )
    if isinstance(description, str):
        tokens.extend(skill_index.keywords_from(description))
    return tokens


def _bm25(documents: list[list[str]], query: list[str]) -> list[float]:
    """Score every document against the query with BM25 (k1, b fixed above).

    A query term absent from the corpus contributes nothing, and a repeated
    query term is counted once: the index stores keywords already deduplicated,
    so counting it twice would double-weight a user's repetition, not a skill's
    relevance.
    """
    total = len(documents)
    if total == 0:
        return []
    lengths = [len(doc) for doc in documents]
    avgdl = sum(lengths) / total if sum(lengths) else 0.0
    document_frequency: dict[str, int] = {}
    for doc in documents:
        for term in set(doc):
            document_frequency[term] = document_frequency.get(term, 0) + 1

    scores = [0.0] * total
    for term in dict.fromkeys(query):
        df = document_frequency.get(term, 0)
        if df == 0:
            continue
        idf = math.log(1 + (total - df + 0.5) / (df + 0.5))
        for index, doc in enumerate(documents):
            tf = doc.count(term)
            if tf == 0:
                continue
            norm = K1 * (1 - B + B * lengths[index] / avgdl) if avgdl else K1
            scores[index] += idf * (tf * (K1 + 1)) / (tf + norm)
    return scores


def _id_in_prompt(skill_id: str, prompt_lower: str) -> bool:
    """True when the skill id appears as a word, not inside a longer word."""
    pattern = r"(?<![0-9a-z-])" + re.escape(skill_id.lower()) + r"(?![0-9a-z-])"
    return re.search(pattern, prompt_lower) is not None


def _truncate(text: str, limit: int) -> str:
    """Trim to `limit` characters, ending on an ellipsis when it had to cut."""
    collapsed = re.sub(r"\s+", " ", text).strip()
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def _estimate_tokens(text: str) -> float:
    """The repo's own token estimate (chars / 3.6), used by the hint budget."""
    return len(text) / CHARS_PER_TOKEN


def _fit_hint(lines: list[str]) -> str:
    """Join hint lines, dropping whole lines rather than cutting mid-sentence."""
    text = "\n".join(lines)
    if _estimate_tokens(text) <= HINT_TOKEN_LIMIT:
        return text
    kept: list[str] = []
    for line in lines:
        candidate = "\n".join([*kept, line])
        if _estimate_tokens(candidate) > HINT_TOKEN_LIMIT:
            break
        kept.append(line)
    return (
        "\n".join(kept)
        if kept
        else _truncate(text, int(HINT_TOKEN_LIMIT * CHARS_PER_TOKEN))
    )


def _describe(skill: dict) -> str:
    """One `id — description` line, with the description capped at 120 chars."""
    description = _truncate(str(skill.get("description") or ""), HINT_DESCRIPTION_CHARS)
    if not description:
        return f"`{skill.get('id')}`"
    return f"`{skill.get('id')}` — {description}"


def _hint_for_ranking(ranked: list[dict], ids: list[str]) -> str:
    """Hint for top1/top3: the chosen skills, best first, each described once."""
    by_id = {skill.get("id"): skill for skill in ranked}
    if len(ids) == 1:
        return _fit_hint([f"Skill hint: load {_describe(by_id[ids[0]])}"])
    lines = ["Skill hints (best first):"]
    lines.extend(f"- {_describe(by_id[skill_id])}" for skill_id in ids)
    return _fit_hint(lines)


def _hint_for_none(ranked: list[tuple[dict, float]]) -> str:
    """Hint for `none`: say nothing matched strongly, then offer five near misses.

    The earlier version grouped every id by `metadata.category`, but the index
    carries a category for 1 of 54 skills, so 53 fell under "(uncategorized)"
    and the whole roster went out. Measured: 298.3 tokens for a prompt that
    matched nothing, identical for all seven negative benchmark cases -- 99.4%
    of the 300-token budget, spent on a list a reader cannot act on. That dump
    is removed; a prompt that matched nothing now gets a short sample of ids to
    name instead.

    `Closest:` lists at most five ids and only those that scored above zero, so
    a prompt sharing no vocabulary with the index gets no candidate at all.
    """
    lines = ["Skill hint: no skill matched this prompt strongly."]
    closest = [str(skill.get("id")) for skill, score in ranked if score > 0][:5]
    if closest:
        lines.append(
            "Closest: " + ", ".join(f"{skill_id} (weak)" for skill_id in closest)
        )
    sample = sorted(str(skill.get("id")) for skill, _ in ranked)[:3]
    if sample:
        lines.append("Or ask for a skill by name: " + ", ".join(sample))
    return _fit_hint(lines)


def _margin(s1: float, s2: float) -> float:
    """Relative gap between the top two scores; 0.0 when the top score is 0."""
    return (s1 - s2) / s1 if s1 > 0 else 0.0


def _decide(s1: float, s2: float) -> str:
    """Map the top two scores to a mode, exactly as the module docstring says."""
    if s1 >= TOP1_MIN_SCORE and _margin(s1, s2) >= TOP1_MIN_MARGIN:
        return "top1"
    if s1 >= TOP3_MIN_SCORE:
        return "top3"
    return "none"


def route(prompt: str, index: dict | None = None, top: int = 3) -> dict:
    """Score `prompt` against `index` and decide how many skills to load."""
    if index is None:
        index = skill_index.read()
    entries = index.get("skills") if isinstance(index, dict) else None
    if not isinstance(entries, list) or not entries:
        return {
            "mode": "none",
            "skills": [],
            "reason": "no skill index available (missing, unreadable or empty)",
            "hint": "Skill hint: no skill index is available, so no skill matched.",
        }

    skills = [entry for entry in entries if isinstance(entry, dict) and entry.get("id")]
    if not skills:
        return {
            "mode": "none",
            "skills": [],
            "reason": "skill index carries no usable entries",
            "hint": "Skill hint: no skill matched this prompt.",
        }

    query = skill_index.keywords_from(prompt)
    scores = _bm25([_document(skill) for skill in skills], query)
    prompt_lower = prompt.lower()
    for index_of, skill in enumerate(skills):
        if _id_in_prompt(str(skill["id"]), prompt_lower):
            scores[index_of] += ID_BONUS

    ranked = sorted(
        zip(skills, scores, strict=True),
        key=lambda pair: (-pair[1], str(pair[0]["id"])),
    )
    positive = [(skill, score) for skill, score in ranked if score > 0][: max(top, 1)]
    ranked_skills = [skill for skill, _ in positive]

    s1 = ranked[0][1]
    s2 = ranked[1][1] if len(ranked) > 1 else 0.0
    margin = _margin(s1, s2)
    mode = _decide(s1, s2)

    if mode == "top1":
        ids = [ranked_skills[0]["id"]] if ranked_skills else []
        reason = (
            f"top1: best score {s1:.2f} >= {TOP1_MIN_SCORE} and margin "
            f"{margin:.2f} >= {TOP1_MIN_MARGIN}"
        )
        hint = _hint_for_ranking(ranked_skills, ids) if ids else _hint_for_none(ranked)
    elif mode == "top3":
        ids = [skill["id"] for skill in ranked_skills]
        if s1 < TOP1_MIN_SCORE:
            reason = (
                f"top3: best score {s1:.2f} >= {TOP3_MIN_SCORE} but below "
                f"top1 threshold {TOP1_MIN_SCORE}"
            )
        else:
            reason = (
                f"top3: best score {s1:.2f} >= {TOP3_MIN_SCORE} but margin "
                f"{margin:.2f} < {TOP1_MIN_MARGIN} (no single skill dominates)"
            )
        hint = _hint_for_ranking(ranked_skills, ids) if ids else _hint_for_none(ranked)
    else:
        ids = []
        reason = f"none: best score {s1:.2f} below {TOP3_MIN_SCORE}"
        hint = _hint_for_none(ranked)

    return {
        "mode": mode,
        "skills": [
            {"id": skill["id"], "score": round(score, 3)} for skill, score in positive
        ],
        "reason": reason,
        "hint": hint,
    }


def main(argv: list[str] | None = None) -> int:
    """Print the hint for a prompt given on the command line or on stdin."""
    args = list(sys.argv[1:] if argv is None else argv)
    prompt = " ".join(args) if args else sys.stdin.read()
    result = route(prompt)
    print(result["hint"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
