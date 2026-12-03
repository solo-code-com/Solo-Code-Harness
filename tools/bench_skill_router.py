#!/usr/bin/env python3
"""
Skill Router Benchmark — 30 prompts in four groups
==================================================

Evidence for `tools/skill_router.py`: does scoring the prompt against
`.kilo/skill-index.json` put the right skill first, and does it stay quiet on a
prompt that has nothing to do with the harness?

    python tools/bench_skill_router.py

Four groups, fixed sizes so the denominators do not drift when a prompt is
swapped:

    single      10  exactly one expected id
    multi        8  2-3 expected ids
    negative     7  ordinary sentences, nothing expected
    ambiguous    5  a short list where any one answer is acceptable

Every prompt was admitted only after `route()` was run against the committed
index and the matching tokens checked: a prompt may expect a skill only when
that skill's index vocabulary (its `keywords` plus its description) contains
the prompt's own words. Otherwise the prompt tests reach the router does not
claim, and a failure it reports would blame the router for the author's wording.

Thresholds, failing any one exits 1:

    latency p95 < 10 ms      a routing call sits on the turn's critical path
    top-1 accuracy >= 0.8    over `single`
    top-3 recall >= 0.8      over `single` + `multi`
    negatives: zero skills   a false positive loads a skill body for nothing

Latency is sampled from three repetitions of the whole set, then read with the
nearest-rank percentile. Accuracy runs off the last repetition; `route()` is
deterministic, so the repetition only buys timing samples.
"""

from __future__ import annotations

import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import skill_index  # noqa: E402
import skill_router  # noqa: E402

REPETITIONS = 3
TOP = 3
P95_LIMIT_MS = 10.0
TOP1_MIN = 0.8
TOP3_MIN = 0.8

GROUPS = ("single", "multi", "negative", "ambiguous")

PROMPTS: list[dict] = [
    # single — one skill owns the prompt.
    {
        "prompt": "refactor the bloated AGENTS.md instruction file",
        "expect": ["agent-md-refactor"],
        "group": "single",
    },
    {
        "prompt": "open chrome devtools and check the console errors",
        "expect": ["browser-testing-with-devtools"],
        "group": "single",
    },
    {
        "prompt": "hunt the mock data in the ui",
        "expect": ["ui-mock-hunter"],
        "group": "single",
    },
    {
        "prompt": "commit with a bypass flag",
        "expect": ["block-no-verify"],
        "group": "single",
    },
    {
        "prompt": "deprecate the old api and migrate the existing users",
        "expect": ["deprecation-and-migration"],
        "group": "single",
    },
    {
        "prompt": "count the tokens and caching for the claude anthropic model",
        "expect": ["claude-api"],
        "group": "single",
    },
    {
        "prompt": "resolve the merge conflict in the rebase",
        "expect": ["resolving-merge-conflicts"],
        "group": "single",
    },
    {
        "prompt": "prepare the production launch for beta users",
        "expect": ["shipping-and-launch"],
        "group": "single",
    },
    {
        "prompt": "build a glossary of the domain concepts",
        "expect": ["domain-modeling"],
        "group": "single",
    },
    {
        "prompt": "break the spec into implementable tasks",
        "expect": ["planning-and-task-breakdown"],
        "group": "single",
    },
    # multi — two or three skills genuinely apply.
    {
        "prompt": "delegate this task to a subagent in parallel",
        "expect": ["task-delegation", "subagent-driven-development"],
        "group": "multi",
    },
    {
        "prompt": "audit the codebase for security vulnerabilities",
        "expect": ["security-and-hardening", "dynamic-workflow-orchestration"],
        "group": "multi",
    },
    {
        "prompt": "debug the failing test and find the root cause",
        "expect": ["systematic-debugging", "debugging-and-error-recovery"],
        "group": "multi",
    },
    {
        "prompt": "write documentation and an adr for the public api",
        "expect": ["documentation-and-adrs", "api-patterns"],
        "group": "multi",
    },
    {
        "prompt": "design a REST endpoint contract",
        "expect": ["api-patterns", "codebase-design"],
        "group": "multi",
    },
    {
        "prompt": "review the code before merging the branch",
        "expect": ["code-review-expert", "requesting-code-review"],
        "group": "multi",
    },
    {
        "prompt": "refactor this module for clarity",
        "expect": ["simplify-code", "codebase-design"],
        "group": "multi",
    },
    {
        "prompt": "write a new skill for the harness and author its description",
        "expect": ["writing-great-skills", "solo-code-harness"],
        "group": "multi",
    },
    # negative — ordinary sentences, no skill vocabulary at all.
    {
        "prompt": "the cat sat on the mat in the sun",
        "expect": [],
        "group": "negative",
    },
    {
        "prompt": "she painted the fence with green paint",
        "expect": [],
        "group": "negative",
    },
    {
        "prompt": "our neighbour baked a loaf of sourdough bread",
        "expect": [],
        "group": "negative",
    },
    {
        "prompt": "the train to the coast leaves at noon",
        "expect": [],
        "group": "negative",
    },
    {
        "prompt": "the river flooded the lower meadow",
        "expect": [],
        "group": "negative",
    },
    {
        "prompt": "he plays the piano every sunday afternoon",
        "expect": [],
        "group": "negative",
    },
    {
        "prompt": "the kettle boiled and the tea went cold",
        "expect": [],
        "group": "negative",
    },
    # ambiguous — any one of the listed answers is acceptable.
    {
        "prompt": "fix this bug",
        "expect": ["testing-patterns", "systematic-debugging"],
        "group": "ambiguous",
    },
    {
        "prompt": "build the new feature",
        "expect": ["spec-driven-development", "incremental-implementation"],
        "group": "ambiguous",
    },
    {
        "prompt": "write documentation for the api",
        "expect": ["documentation-and-adrs", "api-patterns", "research"],
        "group": "ambiguous",
    },
    {
        "prompt": "decide the design approach for the module",
        "expect": ["codebase-design", "brainstorming"],
        "group": "ambiguous",
    },
    {
        "prompt": "review this code change",
        "expect": ["code-review-expert", "requesting-code-review"],
        "group": "ambiguous",
    },
]


def _percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile: no interpolation, so p95 is a measured sample."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


def _ids(result: dict) -> list[str]:
    """The returned ranking as ids, best first, capped at the top three."""
    return [str(skill.get("id")) for skill in result.get("skills", [])][:TOP]


def _recall(expect: list[str], ids: list[str]) -> float:
    """Share of the expected ids present in the returned top three."""
    if not expect:
        return 0.0
    return len([skill_id for skill_id in expect if skill_id in ids]) / len(expect)


def _judge(entry: dict, ids: list[str]) -> bool:
    """Group-specific pass rule for one prompt.

    `single` needs the top-1 answer; `multi` needs every expected id inside the
    top three; `negative` needs silence; `ambiguous` needs at least one accepted
    id, which is the only promise that group makes.
    """
    group = entry["group"]
    if group == "single":
        return ids[:1] == entry["expect"]
    if group == "multi":
        return _recall(entry["expect"], ids) == 1.0
    if group == "negative":
        return not ids
    return _recall(entry["expect"], ids) > 0.0


def _run(index: dict) -> tuple[list[dict], list[float], list[str]]:
    """Route the whole set `REPETITIONS` times; return results, latencies, hints."""
    results: list[dict] = []
    latencies: list[float] = []
    hints: list[str] = []
    for _ in range(REPETITIONS):
        results = []
        hints = []
        for entry in PROMPTS:
            started = time.perf_counter()
            result = skill_router.route(entry["prompt"], index)
            latencies.append((time.perf_counter() - started) * 1000.0)
            results.append(result)
            hints.append(str(result.get("hint") or ""))
    return results, latencies, hints


def _fmt(value: float) -> str:
    """Render a rate, or `-` where the group does not measure it."""
    return "-" if math.isnan(value) else f"{value:.3f}"


def _print_group_table(results: list[dict]) -> list[str]:
    """Print one row per group; return every line describing a failing prompt."""
    failures: list[str] = []
    print(
        f"{'group':<10} {'prompts':>7} {'pass':>6} {'top-1':>6} "
        f"{'top-3 recall':>12} {'hint tok':>8}"
    )
    for group in GROUPS:
        rows = [
            (entry, result)
            for entry, result in zip(PROMPTS, results, strict=True)
            if entry["group"] == group
        ]
        passed = sum(1 for entry, result in rows if _judge(entry, _ids(result)))
        hints = [str(result.get("hint") or "") for _, result in rows]
        mean_hint = (
            sum(len(hint) for hint in hints) / (len(hints) * 3.6) if hints else 0.0
        )
        if group == "single":
            top1 = sum(
                1 for entry, result in rows if _ids(result)[:1] == entry["expect"]
            ) / len(rows)
        else:
            top1 = float("nan")
        if group in ("single", "multi"):
            recall = sum(
                _recall(entry["expect"], _ids(result)) for entry, result in rows
            ) / len(rows)
        else:
            recall = float("nan")
        print(
            f"{group:<10} {len(rows):>7} {passed:>3}/{len(rows):<2} "
            f"{_fmt(top1):>6} {_fmt(recall):>12} {mean_hint:>8.1f}"
        )
        for entry, result in rows:
            ids = _ids(result)
            if _judge(entry, ids):
                continue
            failures.append(
                f"[{group}] {entry['prompt']!r} expected {entry['expect']} "
                f"got {ids} ({result.get('mode')})"
            )
    return failures


def _print_thresholds(
    p95: float, top1: float, top3: float, false_positives: int
) -> bool:
    """Print each threshold beside its measured value; return True when all pass."""
    checks = [
        (
            f"latency p95 < {P95_LIMIT_MS:.2f} ms",
            f"{p95:.3f} ms",
            p95 < P95_LIMIT_MS,
        ),
        (
            f"top-1 accuracy >= {TOP1_MIN:.2f}",
            f"{top1:.3f}",
            top1 >= TOP1_MIN,
        ),
        (
            f"top-3 recall >= {TOP3_MIN:.2f}",
            f"{top3:.3f}",
            top3 >= TOP3_MIN,
        ),
        ("negative false positives = 0", str(false_positives), false_positives == 0),
    ]
    ok = all(passed for _, _, passed in checks)
    print("\nThresholds:")
    for claim, measured, passed in checks:
        print(f"  {claim:<32} measured {measured:<12} {'PASS' if passed else 'FAIL'}")
    return ok


def main(argv: list[str] | None = None) -> int:
    """Run the benchmark and report; exit 1 when a threshold misses."""
    index = skill_index.read()
    if index is None:
        print("No usable .kilo/skill-index.json - run python tools/skill_index.py")
        return 1

    results, latencies, hints = _run(index)
    failures = _print_group_table(results)

    singles = [
        (entry, result)
        for entry, result in zip(PROMPTS, results, strict=True)
        if entry["group"] == "single"
    ]
    top1 = sum(
        1 for entry, result in singles if _ids(result)[:1] == entry["expect"]
    ) / len(singles)
    ranked = [
        (entry, result)
        for entry, result in zip(PROMPTS, results, strict=True)
        if entry["group"] in ("single", "multi")
    ]
    top3 = sum(
        _recall(entry["expect"], _ids(result)) for entry, result in ranked
    ) / len(ranked)
    negatives = [
        result
        for entry, result in zip(PROMPTS, results, strict=True)
        if entry["group"] == "negative"
    ]
    false_positives = sum(1 for result in negatives if _ids(result))

    p50 = _percentile(latencies, 0.50)
    p95 = _percentile(latencies, 0.95)
    hint_tokens = [len(hint) / 3.6 for hint in hints]
    print(
        f"\nLatency over {len(latencies)} calls ({REPETITIONS} x {len(PROMPTS)} prompts): "
        f"p50 {p50:.3f} ms, p95 {p95:.3f} ms"
    )
    print(
        f"Hint tokens: mean {sum(hint_tokens) / len(hint_tokens):.1f}, "
        f"max {max(hint_tokens):.1f}"
    )
    print(
        f"Negative prompts returning a skill: {false_positives}/{len(negatives)} "
        f"(false-positive rate {false_positives / len(negatives):.3f})"
    )

    if failures:
        print("\nFailing prompts:")
        for line in failures:
            print(f"  {line}")
    else:
        print("\nNo failing prompts.")

    ok = _print_thresholds(p95, top1, top3, false_positives)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
