#!/usr/bin/env python3
"""Tests for tools/log_miner.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import log_miner  # noqa: E402


def _write_jsonl(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_pricing(root: Path) -> None:
    pricing = {
        "models": {
            "gpt-6.1-sol": {"input": 2.0, "cached_input": 0.1, "output": 10.0},
            "gemini-4-hydrogen-medium": {
                "promo": {
                    "cloud_input": 0.75,
                    "cached_input": 0.075,
                    "output": 3.75,
                }
            },
            "unpriced-alias": {"input": None, "output": None},
        }
    }
    target = root / "tools" / "config" / "model-pricing.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(pricing), encoding="utf-8")


def test_est_tokens_and_percentile():
    assert log_miner.est_tokens(0) == 0
    assert log_miner.est_tokens(-5) == 0
    assert log_miner.est_tokens(5) == 2
    assert log_miner.percentile([], 95) == 0.0
    assert log_miner.percentile([1.0, 2.0, 10.0, 20.0], 95) == 20.0


def test_normalize_error_folds_volatile_fields():
    raw = "Error at 2026-12-25T10:00:00Z uuid 12345678-1234-1234-1234-1234567890ab ptr 0xdeadbeef"
    sig = log_miner.normalize_error(raw)
    assert "<ts>" in sig
    assert "<uuid>" in sig
    assert "<hex>" in sig
    assert log_miner.normalize_error("") == "unknown_error"


def test_mine_handles_clean_and_malformed_logs_and_pricing(tmp_path: Path):
    _write_pricing(tmp_path)
    sc = tmp_path / ".solocode"
    _write_jsonl(
        sc / "opencode-usage.jsonl",
        [
            json.dumps(
                {
                    "model": "openai/gpt-6.1-sol",
                    "agent": "solo-code-engineer",
                    "elapsed_s": 10.0,
                    "prompt_chars": 400,
                    "cost": 0.02,
                    "usage": {
                        "input": 1000,
                        "output": 200,
                        "reasoning": 50,
                        "cache": {"read": 1000, "write": 100},
                    },
                    "error": None,
                }
            ),
            "{not valid json",
            json.dumps([1, 2, 3]),
            json.dumps(
                {
                    "model": "openai/gpt-6.1-sol",
                    "elapsed_s": 30.0,
                    "prompt_chars": 800,
                    "phase": "cascade-fallback",
                    "error": "HTTP 429 rate limit at 2026-12-25T01:02:03Z",
                }
            ),
        ],
    )
    _write_jsonl(
        sc / "antigravity-usage.jsonl",
        [
            json.dumps(
                {
                    "model": "gemini-4-hydrogen-medium",
                    "elapsed_s": 20.0,
                    "usage": {
                        "input_tokens": 2000,
                        "output_tokens": 100,
                        "thinking_tokens": 100,
                        "cache_read_tokens": 0,
                    },
                }
            )
        ],
    )
    _write_jsonl(
        sc / "model-api-usage.jsonl",
        [
            json.dumps(
                {
                    "model": "mystery-model",
                    "elapsed_s": 5.0,
                    "prompt_tokens": 500,
                    "completion_tokens": 50,
                    "ok": False,
                }
            )
        ],
    )
    _write_jsonl(
        sc / "route-decisions.jsonl",
        [
            json.dumps({"task_type": "simple_edit", "model": "gpt-6.1-sol"}),
            "bad-line",
        ],
    )
    (tmp_path / "AGENTS.md").write_text("A" * 400, encoding="utf-8")
    instr = tmp_path / ".kilo" / "instruction"
    instr.mkdir(parents=True)
    (instr / "rules.md").write_text("B" * 200, encoding="utf-8")

    report = log_miner.mine(tmp_path)

    assert report["total_runs"] == 4
    assert report["malformed_rows"] == 3
    assert report["total_errors"] == 2
    assert report["total_cascades"] == 1
    assert report["tokens"]["input"] == 3500
    assert report["tokens"]["output"] == 350
    assert report["tokens"]["reasoning"] == 150
    assert report["tokens"]["cache_read"] == 1000
    assert report["tokens"]["cache_hit_ratio"] == round(1000 / 4500, 4)
    assert report["tokens"]["logged_cost_usd"] == 0.02
    assert report["tokens"]["estimated_cost_usd"] > 0
    assert report["tokens"]["unpriced_runs"] == 1
    assert report["by_agent"] == {"solo-code-engineer": 1}
    assert report["route_decisions"]["total"] == 1
    assert report["route_decisions"]["malformed"] == 1
    assert report["static_context"]["total_chars"] >= 600
    assert report["top_errors"][0]["count"] == 1

    md = log_miner.format_markdown(report)
    assert "# Log Miner Report" in md
    assert "opencode" in md
    assert "AGENTS.md" in md


def test_cli_json_file_and_stdout(tmp_path: Path, capsys):
    _write_pricing(tmp_path)
    out_file = tmp_path / "out" / "mine.json"
    assert log_miner.main(["--root", str(tmp_path), "--json", str(out_file)]) == 0
    assert out_file.is_file()
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert loaded["total_runs"] == 0
    assert "# Log Miner Report" in capsys.readouterr().out

    assert log_miner.main(["--root", str(tmp_path), "--json", "-"]) == 0
    stdout_json = json.loads(capsys.readouterr().out)
    assert stdout_json["total_runs"] == 0


def test_skill_ablation_without_logs(tmp_path: Path):
    _write_pricing(tmp_path)
    skill_dir = tmp_path / ".kilo" / "skill" / "heavy-unused"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("X" * 4400, encoding="utf-8")

    report = log_miner.mine(tmp_path)
    ablation = report["skill_ablation"]
    assert ablation["total_skills"] == 1
    assert ablation["observed_runs"] == 0
    assert len(ablation["unused"]) == 1
    assert len(ablation["heavy_unused"]) == 1
    assert ablation["heavy_unused"][0]["est_tokens"] == 1100
    assert all(r["category"] != "skill-ablation" for r in report["recommendations"])


def test_skill_ablation_with_logs_and_markdown(tmp_path: Path):
    _write_pricing(tmp_path)
    for sid, size in (
        ("used-skill", 4400),
        ("heavy-unused", 5000),
        ("light-unused", 400),
    ):
        d = tmp_path / ".kilo" / "skill" / sid
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text("A" * size, encoding="utf-8")
    (tmp_path / ".kilo" / "skill-index.json").write_text(
        json.dumps(
            {
                "skills": [
                    {"id": "used-skill", "description": "used"},
                    {"id": "heavy-unused", "description": "heavy"},
                    {"id": "light-unused", "description": "light"},
                ]
            }
        ),
        encoding="utf-8",
    )
    solocode = tmp_path / ".solocode"
    solocode.mkdir(parents=True)
    (solocode / "route-decisions.jsonl").write_text(
        json.dumps({"skills": ["used-skill"]}) + "\n",
        encoding="utf-8",
    )

    report = log_miner.mine(tmp_path)
    ablation = report["skill_ablation"]
    assert ablation["total_skills"] == 3
    assert ablation["observed_runs"] == 1
    assert [s["id"] for s in ablation["active"]] == ["used-skill"]
    assert [s["id"] for s in ablation["heavy_unused"]] == ["heavy-unused"]
    assert any(r["category"] == "skill-ablation" for r in report["recommendations"])

    md = log_miner.format_markdown(report)
    assert "## Skill Ablation" in md
    assert "`heavy-unused`" in md
