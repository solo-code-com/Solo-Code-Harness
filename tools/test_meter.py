#!/usr/bin/env python3
"""Tests for tools/meter.py -- usage aggregation, pricing fallback and CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tools import meter

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "meter.py"

HYDROGEN_PRICING = {
    "gemini-4-hydrogen-high": {"input": 2.0, "cached_input": 0.1, "output": 10.0}
}


def _ts(hours_ago: float = 0.0) -> str:
    """An ISO UTC timestamp relative to now."""
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()


def _write_usage(root: Path, worker: str, rows: list[dict]) -> Path:
    """Write one worker's usage file under ``root``/.solocode."""
    solocode = root / ".solocode"
    solocode.mkdir(parents=True, exist_ok=True)
    path = solocode / f"{worker}-usage.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _write_receipt(root: Path, name: str, status: str, hours_ago: float = 0.0) -> Path:
    """Write one task receipt under ``root``/.solocode/task-receipts."""
    receipts = root / ".solocode" / "task-receipts"
    receipts.mkdir(parents=True, exist_ok=True)
    path = receipts / f"{name}.json"
    path.write_text(
        json.dumps({"status": status, "created_at": _ts(hours_ago)}), encoding="utf-8"
    )
    return path


def _tokens(bucket: dict) -> tuple[int, int, int, int]:
    """The four token counters of one bucket, in a fixed order."""
    return (
        bucket["input_tokens"],
        bucket["output_tokens"],
        bucket["cached_tokens"],
        bucket["total_tokens"],
    )


def test_missing_solocode_returns_empty_summary(tmp_path: Path):
    summary = meter.summarize_usage(tmp_path)
    assert summary["runs"] == 0
    assert summary["input_tokens"] == 0
    assert summary["output_tokens"] == 0
    assert summary["cached_tokens"] == 0
    assert summary["total_tokens"] == 0
    assert summary["cache_hit_pct"] == 0.0
    assert summary["cost_usd"] == 0.0
    assert summary["by_worker"] == {}


def test_empty_solocode_returns_empty_summary(tmp_path: Path):
    (tmp_path / ".solocode").mkdir()
    summary = meter.summarize_usage(tmp_path)
    assert summary["runs"] == 0
    assert summary["total_tokens"] == 0
    assert summary["by_worker"] == {}


def test_corrupt_line_between_valid_rows_is_skipped(tmp_path: Path):
    first = {"ts": _ts(), "model": "opencode/demo", "usage": {"input": 10, "output": 5}}
    second = {
        "ts": _ts(),
        "model": "opencode/demo",
        "usage": {"input": 20, "output": 5},
    }
    solocode = tmp_path / ".solocode"
    solocode.mkdir()
    (solocode / "opencode-usage.jsonl").write_text(
        json.dumps(first) + "\n{not json\n" + json.dumps(second) + "\n",
        encoding="utf-8",
    )

    summary = meter.summarize_usage(tmp_path)
    assert summary["runs"] == 2
    assert summary["input_tokens"] == 30
    assert summary["output_tokens"] == 10


def test_rows_without_a_timestamp_are_skipped(tmp_path: Path):
    _write_usage(
        tmp_path,
        "opencode",
        [
            {"model": "opencode/demo", "usage": {"input": 999, "output": 999}},
            {"ts": "not-a-timestamp", "usage": {"input": 999, "output": 999}},
            {"ts": _ts(), "usage": {"input": 10, "output": 5}},
        ],
    )

    summary = meter.summarize_usage(tmp_path)
    assert summary["runs"] == 1
    assert summary["input_tokens"] == 10


def test_window_filters_old_rows_and_zero_window_keeps_all(tmp_path: Path):
    _write_usage(
        tmp_path,
        "opencode",
        [
            {"ts": _ts(), "usage": {"input": 10, "output": 5}},
            {"ts": _ts(hours_ago=48), "usage": {"input": 20, "output": 5}},
        ],
    )

    assert meter.summarize_usage(tmp_path, window_hours=24)["runs"] == 1
    assert meter.summarize_usage(tmp_path, window_hours=0)["runs"] == 2


def test_start_and_finish_rows_count_as_one_run(tmp_path: Path):
    _write_usage(
        tmp_path,
        "opencode",
        [
            {"ts": _ts(), "run_id": "run-1", "phase": "start"},
            {
                "ts": _ts(),
                "run_id": "run-1",
                "phase": "finish",
                "usage": {"input": 10, "output": 5},
            },
        ],
    )

    summary = meter.summarize_usage(tmp_path)
    assert summary["runs"] == 1
    assert summary["input_tokens"] == 10


def test_each_row_shape_contributes_expected_tokens(tmp_path: Path):
    _write_usage(
        tmp_path,
        "opencode",
        [
            {
                "ts": _ts(),
                "model": "opencode/demo",
                "usage": {
                    "input": 100,
                    "output": 20,
                    "reasoning": 5,
                    "total": 130,
                    "cache": {"read": 40, "write": 10},
                },
            }
        ],
    )
    _write_usage(
        tmp_path,
        "antigravity",
        [
            {
                "ts": _ts(),
                "model": "gemini-demo",
                "usage": {
                    "input_tokens": 200,
                    "output_tokens": 30,
                    "thinking_tokens": 7,
                    "cache_read_tokens": 50,
                    "total_tokens": 237,
                },
            }
        ],
    )
    _write_usage(
        tmp_path,
        "model-api",
        [
            {
                "ts": _ts(),
                "model": "provider/demo",
                "prompt_tokens": 300,
                "completion_tokens": 40,
            }
        ],
    )
    _write_usage(
        tmp_path,
        "jev-decide",
        [
            {
                "ts": _ts(),
                "model": "typesafe/jev",
                "input_tokens": 400,
                "output_tokens": 50,
            }
        ],
    )

    summary = meter.summarize_usage(tmp_path)
    assert _tokens(summary["by_worker"]["opencode"]) == (100, 20, 40, 165)
    assert _tokens(summary["by_worker"]["antigravity"]) == (200, 30, 50, 287)
    assert _tokens(summary["by_worker"]["model-api"]) == (300, 40, 0, 340)
    assert _tokens(summary["by_worker"]["jev-decide"]) == (400, 50, 0, 450)
    assert summary["runs"] == 4
    assert summary["input_tokens"] == 1000
    assert summary["output_tokens"] == 140
    assert summary["cached_tokens"] == 90
    assert summary["total_tokens"] == 1242
    assert summary["total_tokens"] >= summary["cached_tokens"]
    assert summary["cache_hit_pct"] == 8.3


def test_opencode_shape_without_total_adds_cached_to_total(tmp_path: Path):
    _write_usage(
        tmp_path,
        "opencode",
        [
            {
                "ts": _ts(),
                "usage": {
                    "input": 247,
                    "output": 669,
                    "reasoning": 153,
                    "cache": {"read": 29952},
                },
            }
        ],
    )

    summary = meter.summarize_usage(tmp_path)
    assert _tokens(summary["by_worker"]["opencode"]) == (247, 669, 29952, 31021)
    assert summary["cache_hit_pct"] == 99.2


def test_cached_larger_than_input_keeps_cache_hit_pct_below_100(tmp_path: Path):
    _write_usage(
        tmp_path,
        "opencode",
        [
            {
                "ts": _ts(),
                "usage": {"input": 1000, "output": 10, "cache": {"read": 9000}},
            }
        ],
    )

    summary = meter.summarize_usage(tmp_path)
    assert summary["cache_hit_pct"] == 90.0
    assert summary["cache_hit_pct"] < 100.0


def test_total_sums_derived_counters_ignoring_provider_total(tmp_path: Path):
    _write_usage(
        tmp_path,
        "kilo",
        [
            {
                "ts": _ts(),
                "usage": {
                    "input": 633,
                    "output": 92,
                    "reasoning": 442,
                    "total": 100879,
                    "cache": {"read": 99712},
                },
            }
        ],
    )
    _write_usage(
        tmp_path,
        "antigravity",
        [
            {
                "ts": _ts(),
                "usage": {
                    "input_tokens": 300744,
                    "output_tokens": 36123,
                    "thinking_tokens": 16076,
                    "cache_read_tokens": 2272307,
                    "total_tokens": 336867,
                },
            }
        ],
    )

    summary = meter.summarize_usage(tmp_path)
    assert _tokens(summary["by_worker"]["kilo"]) == (633, 92, 99712, 100879)
    antigravity = summary["by_worker"]["antigravity"]
    assert _tokens(antigravity) == (300744, 36123, 2272307, 2625250)
    assert antigravity["total_tokens"] > antigravity["cached_tokens"]


def test_cost_falls_back_to_the_pricing_table(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(meter, "load_pricing", lambda *args, **kwargs: HYDROGEN_PRICING)
    _write_usage(
        tmp_path,
        "antigravity",
        [
            {
                "ts": _ts(),
                "model": "antigravity/gemini-4-hydrogen-high",
                "cost": None,
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 100,
                    "cache_read_tokens": 400,
                },
            }
        ],
    )

    summary = meter.summarize_usage(tmp_path)
    # (1000 * 2.0 + 400 * 0.1 + 100 * 10.0) / 1e6
    assert summary["cost_usd"] == pytest.approx(0.00304)


def test_a_boolean_cost_is_ignored_and_the_table_prices_the_row(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(meter, "load_pricing", lambda *args, **kwargs: HYDROGEN_PRICING)
    _write_usage(
        tmp_path,
        "antigravity",
        [
            {
                "ts": _ts(),
                "model": "antigravity/gemini-4-hydrogen-high",
                "cost": True,
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 100,
                    "cache_read_tokens": 400,
                },
            }
        ],
    )

    summary = meter.summarize_usage(tmp_path)
    # A bool is an int subclass, so True must not become 1.0: the table wins.
    assert summary["cost_usd"] == pytest.approx(0.00304)


def test_explicit_zero_cost_is_used_instead_of_the_table(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(meter, "load_pricing", lambda *args, **kwargs: HYDROGEN_PRICING)
    _write_usage(
        tmp_path,
        "antigravity",
        [
            {
                "ts": _ts(),
                "model": "antigravity/gemini-4-hydrogen-high",
                "cost": 0,
                "usage": {"input_tokens": 1000, "output_tokens": 100},
            }
        ],
    )

    summary = meter.summarize_usage(tmp_path)
    assert summary["cost_usd"] == 0.0


def test_unpriced_model_contributes_no_cost(tmp_path: Path):
    _write_usage(
        tmp_path,
        "opencode",
        [
            {
                "ts": _ts(),
                "model": "acme/unlisted-9000",
                "cost": None,
                "usage": {"input": 1000, "output": 100},
            }
        ],
    )

    summary = meter.summarize_usage(tmp_path)
    assert summary["runs"] == 1
    assert summary["cost_usd"] == 0.0
    assert summary["by_worker"]["opencode"]["cost_usd"] == 0.0


def test_format_meter_tag_is_one_exact_line():
    summary = {
        "window_hours": 24.0,
        "runs": 12,
        "total_tokens": 48200,
        "cache_hit_pct": 35.0,
        "cost_usd": 0.0412,
    }
    assert meter.format_meter_tag(summary) == (
        '<harness meter window="24h" runs="12" tokens="48200" cache="35.0%" cost="$0.0412" />'
    )
    assert 'window="all"' in meter.format_meter_tag({**summary, "window_hours": 0})
    assert 'window="1.5h"' in meter.format_meter_tag({**summary, "window_hours": 1.5})


def test_cli_prints_json_and_tag(tmp_path: Path):
    _write_usage(
        tmp_path,
        "opencode",
        [
            {
                "ts": _ts(),
                "model": "opencode/demo",
                "cost": 0.001,
                "usage": {"input": 100, "output": 20},
            }
        ],
    )

    as_json = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert as_json.returncode == 0
    payload = json.loads(as_json.stdout)
    assert payload["runs"] == 1
    assert payload["by_worker"]["opencode"]["runs"] == 1

    as_tag = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path), "--tag"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert as_tag.returncode == 0
    assert as_tag.stdout.strip().startswith("<harness meter")


def test_missing_receipts_directory_reports_no_verified_tasks(tmp_path: Path):
    _write_usage(tmp_path, "opencode", [{"ts": _ts(), "cost": 0.02}])

    summary = meter.summarize_usage(tmp_path)
    assert summary["verified_tasks"] == 0
    assert summary["cost_per_success_usd"] is None
    assert "cost_per_success: n/a" in meter._human_lines(summary)


def test_only_verified_receipts_inside_the_window_are_counted(tmp_path: Path):
    _write_usage(tmp_path, "opencode", [{"ts": _ts(), "cost": 0.02}])
    _write_receipt(tmp_path, "fresh-a", "VERIFIED", hours_ago=1)
    _write_receipt(tmp_path, "fresh-b", "VERIFIED", hours_ago=2)
    _write_receipt(tmp_path, "rejected", "FAILED", hours_ago=3)
    _write_receipt(tmp_path, "old", "VERIFIED", hours_ago=72)
    torn = tmp_path / ".solocode" / "task-receipts" / "torn.json"
    torn.write_text("{not json", encoding="utf-8")

    summary = meter.summarize_usage(tmp_path)
    assert summary["verified_tasks"] == 2
    assert summary["cost_usd"] == 0.02
    assert summary["cost_per_success_usd"] == round(summary["cost_usd"] / 2, 6)
    assert summary["cost_per_success_usd"] == 0.01


def test_zero_window_counts_every_verified_receipt(tmp_path: Path):
    _write_usage(tmp_path, "opencode", [{"ts": _ts(), "cost": 0.02}])
    _write_receipt(tmp_path, "fresh-a", "VERIFIED", hours_ago=1)
    _write_receipt(tmp_path, "fresh-b", "VERIFIED", hours_ago=2)
    _write_receipt(tmp_path, "old", "VERIFIED", hours_ago=72)

    assert meter.summarize_usage(tmp_path, window_hours=24)["verified_tasks"] == 2
    assert meter.summarize_usage(tmp_path, window_hours=0)["verified_tasks"] == 3


def test_format_meter_tag_ignores_the_success_counters():
    summary = {
        "window_hours": 24.0,
        "runs": 12,
        "total_tokens": 48200,
        "cache_hit_pct": 35.0,
        "cost_usd": 0.0412,
        "verified_tasks": 3,
        "cost_per_success_usd": 0.013733,
    }
    assert meter.format_meter_tag(summary) == (
        '<harness meter window="24h" runs="12" tokens="48200" cache="35.0%" cost="$0.0412" />'
    )


def test_promo_and_standard_pricing_switches_on_effective_date():
    pricing = {
        "gemini-4-hydrogen-medium": {
            "promo": {"cloud_input": 0.75, "cached_input": 0.075, "output": 3.75},
            "standard": {
                "input": 1.5,
                "cached_input": 0.15,
                "output": 7.5,
                "effective_from": "2027-01-01",
            },
            "promo_until": "2026-12-31",
        }
    }
    promo_row = {
        "model": "gemini-4-hydrogen-medium",
        "timestamp": "2026-12-30T10:00:00Z",
    }
    std_row = {"model": "gemini-4-hydrogen-medium", "timestamp": "2027-01-01T00:00:00Z"}

    # 1M input tokens: $0.75 promo vs $1.50 standard
    assert meter._row_cost(promo_row, 1_000_000, 0, 0, pricing) == pytest.approx(0.75)
    assert meter._row_cost(std_row, 1_000_000, 0, 0, pricing) == pytest.approx(1.50)


def test_real_model_pricing_json_promo_standard_and_null_fail_closed():
    pricing = meter.load_pricing()
    for mid in ("gemini-4-hydrogen-medium", "gemini-4-hydrogen-high"):
        assert mid in pricing
        promo_row = {"model": mid, "timestamp": "2026-12-31T23:59:59Z"}
        std_row = {"model": mid, "timestamp": "2027-01-01T00:00:00Z"}
        promo_cost = meter._row_cost(
            promo_row, 1_000_000, 1_000_000, 1_000_000, pricing
        )
        std_cost = meter._row_cost(std_row, 1_000_000, 1_000_000, 1_000_000, pricing)
        assert promo_cost is not None and std_cost is not None
        assert std_cost > promo_cost

    # Fail-closed when rates are null or missing
    null_pricing = {
        "gemini-4-helium-medium": {
            "input": None,
            "cached_input": None,
            "output": None,
        }
    }
    assert (
        meter._row_cost(
            {"model": "gemini-4-helium-medium"},
            1_000_000,
            0,
            0,
            null_pricing,
        )
        is None
    )
