# Solo-Code Harness — Makefile
# ==============================
# All tooling runs through `python`. No `uv`, no `pip` required.
# The harness adapter has zero dependencies beyond Python stdlib.

# Resolve Python: try python3, then python, then py (Windows launcher)
PY := $(shell command -v python3 2>/dev/null || command -v python 2>/dev/null || echo py)

# Parallel pytest only when the optional dev dependency pytest-xdist is installed.
PYTEST_XDIST := $(shell $(PY) -c "import importlib.util; print('-n auto --dist loadfile' if importlib.util.find_spec('xdist') else '')" 2>/dev/null)

.PHONY: help setup generate validate garden lint-budget stdlib-only text-hygiene bypass-claims prose lint-pin test test-integration portfolio retention eval check check-fast security-scan gitleaks

help:
	@echo "Solo-Code Harness — Quality Gates"
	@echo "=================================="
	@echo ""
	@echo "Development:"
	@echo "  make setup              Generate the mirrors a fresh clone needs, then stop"
	@echo "  make generate           Regenerate every engine mirror from .kilo/ source"
	@echo "  make validate           Validate agent/skill frontmatter (.kilo/ + .opencode/skills)"
	@echo "  make garden             Drift detection (.kilo/ <-> generated engines)"
	@echo "  make lint-budget        Ratchet for S/BLE rules absent from .ruff.toml"
	@echo "  make stdlib-only        Enforce SPEC section 4: tools/ and .github/scripts/ are stdlib-only"
	@echo "  make text-hygiene      Enforce LF endings, no trailing space, final newline"
	@echo "  make bypass-claims     Documented bypass variables must be read by code"
	@echo "  make prose              Prose budget gate (long sentences, semicolons, em-dashes)"
	@echo "  make lint-pin           Run the pinned ruff (the version the commit hook uses)"
	@echo "  make test               Run full test suite (auto-discovers tools/test_*.py)"
	@echo "  make test-integration   shared-state schema checks"
	@echo "  make portfolio          Sync and print the seven-project index"
	@echo "  make retention          Dry run: what .solocode retention would do"
	@echo "  make check              Full CI gate: lint + validate + garden + test + security"
	@echo "  make check-fast         Local loop: checklist in --affected mode"
	@echo ""
	@echo "Security:"
	@echo "  make security-scan      Scan for hardcoded secrets"
	@echo "  make gitleaks           Scan with gitleaks (.gitleaks.toml config)"
	@echo ""

# A clone has no mirrors: they are gitignored build output. Run this once after
# cloning, before any gate or engine reads .opencode/, .gemini/ or .agents/.
setup:
	$(PY) tools/generate_harness.py --harness all

generate:
	$(PY) tools/generate_harness.py --harness all

validate:
	$(PY) tools/validate_schemas.py

garden:
	$(PY) tools/garden.py

lint-budget:
	$(PY) tools/check_lint_budget.py

stdlib-only:
	$(PY) tools/check_stdlib_only.py

text-hygiene:
	$(PY) tools/check_text_hygiene.py

bypass-claims:
	$(PY) tools/check_bypass_claims.py

prose:
	$(PY) tools/prose_lint.py

# The commit hook pins ruff 0.9.1, which still raises UP038; the ruff on PATH does not.
lint-pin:
	$(PY) -m pre_commit run ruff --all-files

test:
	$(PY) -m pytest tools/ -v $(PYTEST_XDIST)

test-integration:
	$(PY) tools/test_integration.py


portfolio:
	$(PY) tools/portfolio.py sync
	$(PY) tools/portfolio.py status

retention:
	$(PY) tools/retention.py

check:
	@echo "=== Lint (ruff) ==="
	ruff check . --exclude "Solo-Code-Harness" || exit 1
	@echo ""
	@echo "=== Lint Budget (S/BLE families absent from .ruff.toml) ==="
	$(PY) tools/check_lint_budget.py || exit 1
	@echo ""
	@echo "=== Stdlib-Only Gate (SPEC section 4) ==="
	$(PY) tools/check_stdlib_only.py || exit 1
	@echo ""
	@echo "=== Text Hygiene (LF, no trailing space, final newline) ==="
	$(PY) tools/check_text_hygiene.py || exit 1
	@echo ""
	@echo "=== Bypass Claims (documented hatch must be read by code) ==="
	$(PY) tools/check_bypass_claims.py || exit 1
	@echo ""
	@echo "=== Prose Budget ==="
	$(PY) tools/prose_lint.py || exit 1
	@echo ""
	@echo "=== Schema Validation ==="
	$(PY) tools/validate_schemas.py || exit 1
	@echo ""
	@echo "=== Garden (drift detection) ==="
	$(PY) tools/garden.py || exit 1
	@echo ""
	@echo "=== Harness Tests (auto-discovers all tools/test_*.py) ==="
	$(PY) -m pytest tools/ -q $(PYTEST_XDIST) || exit 1
	@echo ""
	@echo "=== Security Scan ==="
	$(PY) .github/scripts/security_scan.py . || exit 1
	@echo ""
	@echo "  All gates passed."

check-fast:
	$(PY) .github/scripts/checklist.py . --affected

security-scan:
	$(PY) .github/scripts/security_scan.py .

gitleaks:
	gitleaks dir . --no-banner -c .gitleaks.toml
