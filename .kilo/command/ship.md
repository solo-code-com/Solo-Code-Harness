---
description: "Pre-launch checklist: security scan, test suite, lint, schema validation, garden drift detection. Gate all changes before deployment."
task: security-auditor, test-engineer
---
Run the complete pre-launch checklist in its full form:

```bash
python .github/scripts/checklist.py . --full
```

`--full` is stated rather than assumed on purpose. The local loop has an
`--affected` mode that runs a subset of the tests and enforces coverage only on the
modules a change touched; a ship gate that silently inherited it would ship on a
partial run. Ship is the last place that may happen.

If the command exits non-zero, report every failing check BY NAME with its output
tail, and give the overall verdict BLOCKED with the specific reasons. Do not run the
individual gates by hand instead of this command: the suite and the coverage ratchet
are wired so the suite runs once, and running them separately both doubles the time
and can measure two different trees.

If it exits zero, report every check the summary lists as PASS, and the overall
verdict READY.
