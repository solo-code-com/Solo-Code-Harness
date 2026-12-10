#!/usr/bin/env python3
"""
opencode_engine.py — OpenCode engine generator (OpenCode v2).

Reads .kilo/ (source of truth) and emits .opencode/ (agents, commands,
instructions) plus root opencode.json targeting the OpenCode **v2** schema.

History:
  .opencode/ was removed in v4.0.0, reintroduced in v4.2.0 for OpenCode v1.18.
  v1.18 shipped as npm `opencode-ai`; the v2 line ships as `@opencode/cli`
  (verified 2026-09-27: `opencode-ai` latest = 1.18.32, `@opencode/cli`
  latest = 2.0.18, plugin SDK `@opencode-ai/plugin` -> `@opencode/plugin`).
  The v2 config surface is not backward compatible, so this engine now emits
  v2 shapes only. See opencode.ai/v2/docs/{config,permissions,agents,providers,
  instructions}.

Transform rules (source -> OpenCode v2):
  - agents:   .kilo/agents/*.md   -> .opencode/agents/*.md
              Kilo's `permission:` object is rewritten to v2's ordered
              `permissions:` array. `bash` -> `shell`, `task` -> `subagent`,
              and `codesearch`/`mcp` are dropped (no v2 action). Within a
              permission map the exact `*` rule is emitted first so the more
              specific rules follow it: v2 resolves with last-match-wins,
              while Kilo resolves the most specific match.
  - commands: .kilo/command/*.md  -> .opencode/commands/*.md (verbatim)
  - skills:   NOT mirrored. OpenCode v2 loads `.opencode/skills/` AND the
              vendor-neutral `.agents/skills/` (docs: Skills > Discovery).
              Mirroring .kilo/skill into a second location would register every
              skill twice, so OpenCode relies on `.agents/skills/` (published by
              tools/skills_engine.py) and this engine prunes any legacy
              `.opencode/skills/` mirror.
              Skills whose frontmatter sets `disable-model-invocation: true`
              become `permission.skill[name] = "ask"` in opencode.json, since
              OpenCode ignores that Claude-only field (see collect_disabled_skills).
  - instructions: OpenCode v2 accepts an `instructions` config array but does
              not resolve it, and loads only `AGENTS.md` (docs: Instructions >
              Configuration). File-type rules should not bloat the
              always-loaded AGENTS.md, so `.kilo/instruction/*.md` become
              on-demand skills under `.opencode/skills/<id>/SKILL.md`, which v2
              advertises by description and loads only when relevant. Any
              legacy `.opencode/instruction/` mirror is pruned.
  - config:   split across two files because the host IDE's OpenCode v1
              (`kilo.exe`) strictly validates the root config and hard-rejects
              v2-only keys. Root `opencode.json` keeps only v1-safe keys
              (`$schema`, `model`, `small_model`, `default_agent`, `agents`,
              `permission`); `.opencode/opencode.json` carries the v2-only
              self-contained `deepseek`, `openrouter`, `commandcode` and
              `silkcompute` provider blocks. OpenCode v2 merges the
              local file with higher precedence; Kilo's validator ignores it.
              The permission gate uses the legacy `permission` object for the
              same reason (v2 maps and enforces it).
"""

from __future__ import annotations

import contextlib
import json
import shutil
import sys
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import workspace_snapshot  # noqa: E402

TOOLS_DIR = Path(__file__).resolve().parent
ROOT_DIR = TOOLS_DIR.parent

# Kilo permission keys with no OpenCode v2 equivalent tool.
_DROP_PERMISSION_KEYS = {"codesearch", "mcp"}

# Kilo permission keys renamed in OpenCode v2 (docs: Permissions > Configure).
_PERMISSION_ACTION_RENAME = {"bash": "shell", "task": "subagent"}

# OpenCode-side action for skills whose Kilo/Claude frontmatter sets
# `disable-model-invocation: true`. OpenCode ignores that field and has no
# user-only skill invocation, so "ask" is the closest faithful mapping: the
# model may request the skill, but the user approves before it loads.
_DISABLED_SKILL_PERMISSION = "ask"

# The OpenCode model catalog, kept as the harness reference table:
# OpenCode v2 no longer needs a declared provider for these models (the
# opencode-go provider is configured globally), but
# tools/check_model_catalog.py still resolves role ids against this catalog.
_DEFAULT_MODEL = "opencode-go/deepseek-v4.1-flash"
_SMALL_MODEL = "opencode-go/deepseek-v4.1-flash"
_PROVIDER_MODELS: dict[str, dict[str, Any]] = {
    "deepseek-v4-pro": {
        "modelID": "deepseek/deepseek-v4-pro",
        "name": "DeepSeek V4 Pro",
        "limit": {"context": 1000000, "output": 384000},
    },
    "deepseek-v4-flash": {
        "modelID": "deepseek/deepseek-v4-flash",
        "name": "DeepSeek V4 Flash",
        "limit": {"context": 1000000, "output": 384000},
    },
    "deepseek-v4.1-flash": {
        "modelID": "deepseek/deepseek-v4.1-flash",
        "name": "DeepSeek V4.1 Flash",
        "limit": {"context": 1000000, "output": 384000},
    },
    "gpt-5.4-mini": {
        "modelID": "gpt-5.4-mini",
        "name": "GPT-5.4 Mini",
        "limit": {"context": 400000, "output": 128000},
    },
    "glm-5": {
        "modelID": "zai-org/GLM-5",
        "name": "GLM-5",
        "limit": {"context": 200000, "output": 131072},
    },
    "glm-5.1": {
        "modelID": "zai-org/GLM-5.1",
        "name": "GLM-5.1",
        "limit": {"context": 200000, "output": 131072},
    },
    "qwen3.7-max": {
        "modelID": "Qwen/Qwen3.7-Max",
        "name": "Qwen 3.7 Max",
        "limit": {"context": 1000000, "output": 131072},
    },
    "qwen3.6-plus": {
        "modelID": "Qwen/Qwen3.6-Plus",
        "name": "Qwen 3.6 Plus",
        "limit": {"context": 1000000, "output": 131072},
    },
    # Added 2026-10-06 from plan.md (Step 5 Preview). `modelID` and `context`
    # verified against the provider's published catalog (84-model catalog,
    # 2026-10-06); `output` caps are family estimates, not from the catalog.
    # "Muse Spark 1.3 Max" has no catalog id -- only `meta/muse-spark-1.3`;
    # "Space Bunny Alpha" and "Jev" are absent (Jev is an agent, not a model).
    "deepseek-v4.1-flash-fast": {
        "modelID": "deepseek/deepseek-v4.1-flash-fast",
        "name": "DeepSeek V4.1 Flash Fast",
        "limit": {"context": 1000000, "output": 384000},
    },
    "claude-sonnet-5.5": {
        "modelID": "claude-sonnet-5-5",
        "name": "Claude Sonnet 5.5",
        "limit": {"context": 1000000, "output": 131072},
    },
    "claude-opus-5.5": {
        "modelID": "claude-opus-5-5",
        "name": "Claude Opus 5.5",
        "limit": {"context": 1000000, "output": 131072},
    },
    "glm-5.3-flashx": {
        "modelID": "z-ai/glm-5.3-flashx",
        "name": "GLM-5.3 FlashX",
        "limit": {"context": 1000000, "output": 131072},
    },
    "muse-spark-1.3": {
        "modelID": "meta/muse-spark-1.3",
        "name": "Muse Spark 1.3",
        "limit": {"context": 1048576, "output": 131072},
    },
    "gpt-6.1-sol": {
        "modelID": "gpt-6.1-sol",
        "name": "GPT-6.1 Sol",
        "limit": {"context": 1050000, "output": 128000},
    },
    "gpt-6-sol": {
        "modelID": "gpt-6-sol",
        "name": "GPT-6 Sol",
        "limit": {"context": 1050000, "output": 128000},
    },
    "gpt-6-luna": {
        "modelID": "gpt-6-luna",
        "name": "GPT-6 Luna",
        "limit": {"context": 1050000, "output": 128000},
    },
    "mimo-v2.6-pro": {
        "modelID": "xiaomi/mimo-v2.6-pro",
        "name": "MiMo V2.6 Pro",
        "limit": {"context": 1048576, "output": 131072},
    },
    "mimo-v2.6-flash": {
        "modelID": "xiaomi/mimo-v2.6-flash",
        "name": "MiMo V2.6 Flash",
        "limit": {"context": 1048576, "output": 131072},
    },
    "grok-4.7": {
        "modelID": "xai/grok-4.7",
        "name": "Grok 4.7",
        "limit": {"context": 500000, "output": 131072},
    },
    "qwen3.8-omni-flash": {
        "modelID": "Qwen/Qwen3.8-Omni-Flash",
        "name": "Qwen 3.8 Omni Flash",
        "limit": {"context": 1000000, "output": 131072},
    },
    "step-5-preview": {
        "modelID": "stepfun/Step-5-Preview",
        "name": "Step 5 Preview",
        "limit": {"context": 1000000, "output": 131072},
    },
    # opencode-go catalog extended from model.csv (2026-10-15). `name` and
    # `context` mirror that file; `output` caps are family estimates, the same
    # convention as the 2026-10-06 block above. modelIDs verified against the
    # provider's public catalog (90 ids,
    # 2026-10-15); three rows were mapped by hand where the CSV name did not match
    # an id (Tencent Hy4 Preview, Tencent Hy3, MiMo V2.5 Pro-99%). `Jev` is an agent,
    # not a model, and the CSV's footer row is not a model either.
    # `output` is capped at 65536 for the non-DeepSeek families below, not 131072:
    # measured 2026-10-15, declaring 131072 against google/gemini-3.8-flash fails
    # with "maxOutputTokens value of 131072 but the supported range is from 1
    # (inclusive) to 65537 (exclusive)" -- the ceiling is a request parameter, so an
    # over-estimate makes the model unusable rather than merely optimistic.
    "minimax-m2.5": {
        "modelID": "MiniMaxAI/MiniMax-M2.5",
        "name": "MiniMax M2.5",
        "limit": {"context": 204800, "output": 65536},
    },
    "minimax-m2.7": {
        "modelID": "MiniMaxAI/MiniMax-M2.7",
        "name": "MiniMax M2.7",
        "limit": {"context": 204800, "output": 65536},
    },
    "minimax-m3": {
        "modelID": "MiniMaxAI/MiniMax-M3",
        "name": "MiniMax M3-50%",
        "limit": {"context": 1024000, "output": 65536},
    },
    "minimax-m3.1-flash": {
        "modelID": "minimax/minimax-m3.1-flash",
        "name": "MiniMax M3.1 Flash",
        "limit": {"context": 1000000},
    },
    "minimax-m3.1-flash-free": {
        "modelID": "minimax/minimax-m3.1-flash:free",
        "name": "MiniMax M3.1 Flash (free)",
        "limit": {"context": 1000000},
    },
    "qwen3.6-max-preview": {
        "modelID": "Qwen/Qwen3.6-Max-Preview",
        "name": "Qwen 3.6 Max Preview",
        "limit": {"context": 204800, "output": 65536},
    },
    "qwen3.7-flash": {
        "modelID": "Qwen/Qwen3.7-Flash",
        "name": "Qwen 3.7 Flash",
        "limit": {"context": 1024000, "output": 65536},
    },
    "qwen3.7-plus": {
        "modelID": "Qwen/Qwen3.7-Plus",
        "name": "Qwen 3.7 Plus",
        "limit": {"context": 1024000, "output": 65536},
    },
    "qwen3.8-27b": {
        "modelID": "Qwen/Qwen3.8-27B",
        "name": "Qwen 3.8 27B",
        "limit": {"context": 268288, "output": 65536},
    },
    "qwen3.8-flash": {
        "modelID": "Qwen/Qwen3.8-Flash",
        "name": "Qwen 3.8 Flash",
        "limit": {"context": 1024000, "output": 65536},
    },
    "qwen3.8-max": {
        "modelID": "Qwen/Qwen3.8-Max",
        "name": "Qwen 3.8 Max",
        "limit": {"context": 1024000, "output": 65536},
    },
    "qwen3.8-max-0902": {
        "modelID": "Qwen/Qwen3.8-Max-0902",
        "name": "Qwen 3.8 Max 0902",
        "limit": {"context": 1024000, "output": 65536},
    },
    "qwen3.8-max-prime": {
        "modelID": "Qwen/Qwen3.8-Max-Prime",
        "name": "Qwen 3.8 Max Prime",
        "limit": {"context": 1024000, "output": 65536},
    },
    "claude-haiku-5-5": {
        "modelID": "claude-haiku-5-5",
        "name": "Claude Haiku 5.5",
        "limit": {"context": 1024000, "output": 65536},
    },
    "deepseek-v4-flash-fast": {
        "modelID": "deepseek/deepseek-v4-flash-fast",
        "name": "DeepSeek V4 Flash Fast",
        "limit": {"context": 1024000, "output": 384000},
    },
    "deepseek-v4-flash-vision-exp": {
        "modelID": "deepseek/deepseek-v4-flash-vision-exp",
        "name": "DeepSeek V4 Flash Vision (exp)",
        "limit": {"context": 1024000, "output": 384000},
    },
    "gemini-3.7-flash": {
        "modelID": "google/gemini-3.7-flash",
        "name": "Gemini 3.7 Flash",
        "limit": {"context": 1024000, "output": 65536},
    },
    "gemini-3.8-flash": {
        "modelID": "google/gemini-3.8-flash",
        "name": "Gemini 3.8 Flash",
        "limit": {"context": 1024000, "output": 65536},
    },
    "gpt-5.6-luna": {
        "modelID": "gpt-5.6-luna",
        "name": "GPT-5.6 Luna",
        "limit": {"context": 1126400, "output": 128000},
    },
    "gpt-5.6-sol": {
        "modelID": "gpt-5.6-sol",
        "name": "GPT-5.6 Sol",
        "limit": {"context": 1126400, "output": 128000},
    },
    "ling-3.1-flash-paid": {
        "modelID": "inclusionai/ling-3.1-flash",
        "name": "Ling 3.1 Flash",
        "limit": {"context": 268288, "output": 65536},
    },
    "longcat-2.0": {
        "modelID": "meituan/LongCat-2.0",
        "name": "LongCat 2.0",
        "limit": {"context": 1024000, "output": 65536},
    },
    "muse-spark-1.2": {
        "modelID": "meta/muse-spark-1.2",
        "name": "Muse Spark 1.2",
        "limit": {"context": 1024000, "output": 65536},
    },
    "muse-spark-1.2-contributor": {
        "modelID": "meta/muse-spark-1.2-contributor",
        "name": "Muse Spark 1.2 Contributor",
        "limit": {"context": 1024000, "output": 65536},
    },
    "muse-spark-1.3-contributor": {
        "modelID": "meta/muse-spark-1.3-contributor",
        "name": "Muse Spark 1.3 Contributor",
        "limit": {"context": 1024000, "output": 65536},
    },
    "mistral-large-4": {
        "modelID": "mistral/mistral-large-4",
        "name": "Mistral Large 4",
        "limit": {"context": 536576, "output": 65536},
    },
    "kimi-k2.5": {
        "modelID": "moonshotai/Kimi-K2.5",
        "name": "Kimi K2.5",
        "limit": {"context": 262144, "output": 65536},
    },
    "kimi-k2.6": {
        "modelID": "moonshotai/Kimi-K2.6",
        "name": "Kimi K2.6",
        "limit": {"context": 262144, "output": 65536},
    },
    "kimi-k2.7-code": {
        "modelID": "moonshotai/Kimi-K2.7-Code",
        "name": "Kimi K2.7 Code",
        "limit": {"context": 262144, "output": 65536},
    },
    "kimi-k2.7-code-highspeed": {
        "modelID": "moonshotai/Kimi-K2.7-Code-Highspeed",
        "name": "Kimi K2.7 Code HighSpeed",
        "limit": {"context": 268288, "output": 65536},
    },
    "kimi-k3": {
        "modelID": "moonshotai/Kimi-K3",
        "name": "Kimi K3",
        "limit": {"context": 1024000, "output": 65536},
    },
    "nemotron-3-ultra-550b-a55b": {
        "modelID": "nvidia/nemotron-3-ultra-550b-a55b",
        "name": "Nemotron 3 Ultra",
        "limit": {"context": 1024000, "output": 65536},
    },
    "laguna-s-2.1-free": {
        "modelID": "poolside/laguna-s-2.1-free",
        "name": "Laguna S 2.1Free",
        "limit": {"context": 262144, "output": 65536},
    },
    "glyph-cluster": {
        "modelID": "stealth/glyph-cluster:free",
        "name": "Glyph ClusterFree",
        "limit": {"context": 262144, "output": 65536},
    },
    "beam-free": {
        "modelID": "reflection/beam:free",
        "name": "Beam 1.0 (free)",
        "limit": {"context": 1048576},
    },
    "step-3.5-flash": {
        "modelID": "stepfun/Step-3.5-Flash",
        "name": "Step 3.5 Flash",
        "limit": {"context": 268288, "output": 65536},
    },
    "step-3.7-flash": {
        "modelID": "stepfun/Step-3.7-Flash",
        "name": "Step 3.7 Flash",
        "limit": {"context": 262144, "output": 65536},
    },
    "hy3-paid": {
        "modelID": "tencent/hy3-paid",
        "name": "Tencent Hy3",
        "limit": {"context": 268288, "output": 65536},
    },
    "hy4-preview": {
        "modelID": "tencent/hy4-preview",
        "name": "Tencent Hy4 Preview",
        "limit": {"context": 1024000, "output": 65536},
    },
    "inkling": {
        "modelID": "thinkingmachines/inkling",
        "name": "Inkling",
        "limit": {"context": 262144, "output": 65536},
    },
    "inkling-small": {
        "modelID": "thinkingmachines/inkling-small",
        "name": "Inkling Small",
        "limit": {"context": 1024000, "output": 65536},
    },
    "grok-4.5": {
        "modelID": "xai/grok-4.5",
        "name": "Grok 4.5",
        "limit": {"context": 512000, "output": 65536},
    },
    "grok-4.6": {
        "modelID": "xai/grok-4.6",
        "name": "Grok 4.6",
        "limit": {"context": 512000, "output": 65536},
    },
    "mimo-v2.5": {
        "modelID": "xiaomi/mimo-v2.5",
        "name": "MiMo V2.5-98%",
        "limit": {"context": 1024000, "output": 65536},
    },
    "mimo-v2.5-pro": {
        "modelID": "xiaomi/mimo-v2.5-pro",
        "name": "MiMo V2.5 Pro-99%",
        "limit": {"context": 1024000, "output": 65536},
    },
    "mimo-v2.6-pro-ultraspeed": {
        "modelID": "xiaomi/mimo-v2.6-pro-ultraspeed",
        "name": "MiMo V2.6 Pro UltraSpeed",
        "limit": {"context": 1024000, "output": 65536},
    },
    "glm-5.3-flash": {
        "modelID": "z-ai/glm-5.3-flash",
        "name": "GLM-5.3 Flash",
        "limit": {"context": 1024000, "output": 65536},
    },
    "glm-5.2": {
        "modelID": "zai-org/GLM-5.2",
        "name": "GLM-5.2",
        "limit": {"context": 1024000, "output": 65536},
    },
    "glm-5.2-fast": {
        "modelID": "zai-org/GLM-5.2-Fast",
        "name": "GLM-5.2 Fast",
        "limit": {"context": 1024000, "output": 65536},
    },
    "glm-5.3": {
        "modelID": "zai-org/GLM-5.3",
        "name": "GLM-5.3",
        "limit": {"context": 1024000, "output": 65536},
    },
    # Added 2026-10-16 from the live catalog (GET /models): ids, names and context
    # lengths as the provider reports them. `output` is omitted rather than invented.
    "claude-sonnet-5": {
        "modelID": "claude-sonnet-5",
        "name": "Claude Sonnet 5",
        "limit": {"context": 1000000},
    },
    "claude-sonnet-4-6": {
        "modelID": "claude-sonnet-4-6",
        "name": "Claude Sonnet 4.6",
        "limit": {"context": 1000000},
    },
    "claude-fable-5-1": {
        "modelID": "claude-fable-5-1",
        "name": "Claude Fable 5.1",
        "limit": {"context": 1000000},
    },
    "claude-fable-5": {
        "modelID": "claude-fable-5",
        "name": "Claude Fable 5",
        "limit": {"context": 1000000},
    },
    "claude-opus-5": {
        "modelID": "claude-opus-5",
        "name": "Claude Opus 5",
        "limit": {"context": 1000000},
    },
    "claude-opus-4-8": {
        "modelID": "claude-opus-4-8",
        "name": "Claude Opus 4.8",
        "limit": {"context": 1000000},
    },
    "claude-opus-4-7": {
        "modelID": "claude-opus-4-7",
        "name": "Claude Opus 4.7",
        "limit": {"context": 1000000},
    },
    "claude-haiku-4-5-20251001": {
        "modelID": "claude-haiku-4-5-20251001",
        "name": "Claude Haiku 4.5",
        "limit": {"context": 200000},
    },
    "gpt-6-astra": {
        "modelID": "gpt-6-astra",
        "name": "GPT-6 Astra",
        "limit": {"context": 1050000},
    },
    "gpt-5.6-terra": {
        "modelID": "gpt-5.6-terra",
        "name": "GPT-5.6 Terra",
        "limit": {"context": 1050000},
    },
    "gpt-5.5": {
        "modelID": "gpt-5.5",
        "name": "GPT-5.5",
        "limit": {"context": 400000},
    },
    "gpt-5.4": {
        "modelID": "gpt-5.4",
        "name": "GPT-5.4",
        "limit": {"context": 400000},
    },
    "gpt-5.3-codex": {
        "modelID": "gpt-5.3-codex",
        "name": "GPT-5.3 Codex",
        "limit": {"context": 400000},
    },
    "gemini-4-argon": {
        "modelID": "google/gemini-4-argon",
        "name": "Gemini 4 Argon",
        "limit": {"context": 1000000},
    },
    "gemini-4-argon-contributor": {
        "modelID": "google/gemini-4-argon-contributor",
        "name": "Gemini 4 Argon Contributor",
        "limit": {"context": 1000000},
    },
    "gemini-3.6-flash": {
        "modelID": "google/gemini-3.6-flash",
        "name": "Gemini 3.6 Flash",
        "limit": {"context": 1000000},
    },
    "gemini-3.5-flash": {
        "modelID": "google/gemini-3.5-flash",
        "name": "Gemini 3.5 Flash",
        "limit": {"context": 1000000},
    },
    "gemini-3.5-flash-lite": {
        "modelID": "google/gemini-3.5-flash-lite",
        "name": "Gemini 3.5 Flash Lite",
        "limit": {"context": 1000000},
    },
    "gemini-3.1-flash-lite": {
        "modelID": "google/gemini-3.1-flash-lite",
        "name": "Gemini 3.1 Flash Lite",
        "limit": {"context": 1000000},
    },
    "fugu-ultra": {
        "modelID": "sakana/fugu-ultra",
        "name": "Fugu Ultra",
        "limit": {"context": 1000000},
    },
    "nemotron-3.5-super-vl": {
        "modelID": "nvidia/nemotron-3.5-super-vl",
        "name": "Nemotron 3.5 Super VL",
        "limit": {"context": 262144},
    },
    "muse-spark-1.1": {
        "modelID": "meta/muse-spark-1.1",
        "name": "Muse Spark 1.1",
        "limit": {"context": 1048576},
    },
    "muse-spark-open": {
        "modelID": "meta/muse-spark-open",
        "name": "Muse Spark Open",
        "limit": {"context": 1048576},
    },
    "muse-wonder-1.0": {
        "modelID": "meta/muse-wonder-1.0",
        "name": "Muse Wonder",
        "limit": {"context": 1048576},
    },
}

# Official DeepSeek API provider (plan.md A1). OpenAI-compatible endpoint whose key
# comes from .env; the endpoint is the public constant below, so an OpenCode session
# started without the launcher still resolves the provider.
# Verified 2026-10-06 against GET https://api.deepseek.com/v1/models: the official API
# serves two ids -- `deepseek-flash`, whose reported model name is
# "DeepSeek-V4.1-Flash", and `deepseek-v4-pro`. So V4.1 Flash IS on the direct
# API, under the id `deepseek-flash` (there is no `deepseek-v4.1-flash` here).
# Both report context_window 1,048,576 and max_output_tokens 393,216.
_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
_DEEPSEEK_MODELS: dict[str, dict[str, Any]] = {
    "deepseek-flash": {
        "modelID": "deepseek-flash",
        "name": "DeepSeek V4.1 Flash (official)",
        "limit": {"context": 1048576, "output": 393216},
    },
    "deepseek-v4-pro": {
        "modelID": "deepseek-v4-pro",
        "name": "DeepSeek V4 Pro (official)",
        "limit": {"context": 1048576, "output": 393216},
    },
}

# OpenRouter provider -- an extra route to the DeepSeek models (plan.md A1, D2).
# OpenRouter's endpoint is a fixed public constant, so it is written here rather
# than read from .env; only the key is secret. DeepSeek ids verified against
# GET https://openrouter.ai/api/v1/models (465 models, 2026-10-06); OpenRouter
# reports a 1,048,576-token context for the V4 family. The `:batch` and
# `~`-prefixed alias ids are intentionally excluded.
_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
_OPENROUTER_MODELS: dict[str, dict[str, Any]] = {
    "deepseek-v4.1-flash": {
        "modelID": "deepseek/deepseek-v4.1-flash",
        "name": "DeepSeek V4.1 Flash (OpenRouter)",
        "limit": {"context": 1048576, "output": 384000},
    },
    "deepseek-v4-pro": {
        "modelID": "deepseek/deepseek-v4-pro",
        "name": "DeepSeek V4 Pro (OpenRouter)",
        "limit": {"context": 1048576, "output": 384000},
    },
    "deepseek-v4-flash": {
        "modelID": "deepseek/deepseek-v4-flash",
        "name": "DeepSeek V4 Flash (OpenRouter)",
        "limit": {"context": 1048576, "output": 384000},
    },
    "deepseek-v4-flash-vision-exp": {
        "modelID": "deepseek/deepseek-v4-flash-vision-exp",
        "name": "DeepSeek V4 Flash Vision Exp (OpenRouter)",
        "limit": {"context": 1048576, "output": 384000},
    },
    # The model named "Jev": TypeSafe's router, which picks a model and a reasoning
    # effort per request. Verified callable 2026-10-15 -- a trivial prompt returned
    # 200 and the router reported `model: deepseek/deepseek-v4.1-flash`, i.e. it
    # did the dispatch itself. OpenRouter prices it dynamically (-1 per token)
    # because the cost depends on the model chosen; its reported context is 1M,
    # while the harness's model.csv row (32K, $0.04/$0.00) describes the underlying
    # Jev system model rather than this router.
    "jev-router": {
        "modelID": "typesafe/jev-router",
        "name": "Jev Router (TypeSafe)",
        "limit": {"context": 1000000, "output": 131072},
    },
}

# Command Code provider (https://commandcode.ai). OpenAI-compatible multi-model
# gateway. The OpenCode config uses the public base-URL constant below; the
# direct-API tools (env_file.py, check_model_catalog.py) still read
# COMMANDCODE_BASE_URL from .env.
# Primary default executor is DeepSeek V4.1 Flash, with frontier and decision models.

# Command Code's endpoint is a fixed public constant, so it is written here
# rather than read from .env; only the key is secret.
_COMMANDCODE_BASE_URL = "https://api.commandcode.ai/provider/v1"
_COMMANDCODE_MODELS: dict[str, dict[str, Any]] = {
    "deepseek-v4.1-flash": {
        "modelID": "deepseek/deepseek-v4.1-flash",
        "name": "DeepSeek V4.1 Flash (Command Code)",
        "limit": {"context": 1048576, "output": 384000},
    },
    "deepseek-v4-pro": {
        "modelID": "deepseek/deepseek-v4-pro",
        "name": "DeepSeek V4 Pro (Command Code)",
        "limit": {"context": 1048576, "output": 384000},
    },
    "deepseek-v4.1-flash-fast": {
        "modelID": "deepseek/deepseek-v4.1-flash-fast",
        "name": "DeepSeek V4.1 Flash Fast (Command Code)",
        "limit": {"context": 1048576, "output": 384000},
    },
    "claude-sonnet-5.5": {
        "modelID": "claude-sonnet-5-5",
        "name": "Claude Sonnet 5.5 (Command Code)",
        "limit": {"context": 1000000, "output": 131072},
    },
    "gpt-6.1-sol": {
        "modelID": "gpt-6.1-sol",
        "name": "GPT-6.1 Sol (Command Code)",
        "limit": {"context": 1050000, "output": 128000},
    },
}

# Silk Compute provider (https://silkcompute.com): an "abliterated" API -- the
# same open-weight models with their refusal behaviour removed, served over an
# OpenAI-compatible route. Only the key is secret, so the endpoint is the public
# constant below (same rationale as _OPENROUTER_BASE_URL). The OpenAI-compatible
# provider POSTs to `<baseURL>/chat/completions`, and Silk serves that route at
# the host root, so no `/v1` segment belongs in the base URL.
# Specs verified 2026-11-17 against https://silkcompute.com/llms.txt and each
# model page: all ten ids report a 1,048,576-token context, output caps are
# 131,072 except hy4 at 65,536 and deepseek-v4.1-flash-1017 at 262,144, every
# model accepts reasoning_effort low/high/max and returns reasoning in
# `reasoning_content`, only kimi-k3.1-pro takes video, and glm-5.3 is
# text-only. The four ids added 2026-12-10 were measured against GET /models
# and a single tool-calling request: all four return a tool_call. `cost` is
# omitted on purpose: the docs and the price table disagreed on Kimi by 2x the
# same day, so any number here would be a guess.
_SILK_BASE_URL = "https://api.silkcompute.com"
_SILK_EFFORT_VARIANTS: list[dict[str, Any]] = [
    {"id": "low", "body": {"reasoning_effort": "low"}},
    {"id": "high", "body": {"reasoning_effort": "high"}},
    {"id": "max", "body": {"reasoning_effort": "max"}},
]
_SILK_MODELS: dict[str, dict[str, Any]] = {
    "kimi-k3.1-pro-uncensored": {
        "modelID": "kimi-k3.1-pro-uncensored",
        "name": "Kimi K3.1 Pro Uncensored (Silk)",
        "limit": {"context": 1048576, "output": 131072},
        "capabilities": {
            "tools": True,
            "input": ["text", "image", "video"],
            "output": ["text"],
        },
        "compatibility": {"reasoningField": "reasoning_content"},
        "variants": _SILK_EFFORT_VARIANTS,
    },
    "deepseek-v4.1-flash-1017-uncensored": {
        "modelID": "deepseek-v4.1-flash-1017-uncensored",
        "name": "DeepSeek V4.1 Flash 1017 Uncensored (Silk)",
        "limit": {"context": 1048576, "output": 131072},
        "capabilities": {
            "tools": True,
            "input": ["text", "image"],
            "output": ["text"],
        },
        "compatibility": {"reasoningField": "reasoning_content"},
        "variants": _SILK_EFFORT_VARIANTS,
    },
    "deepseek-v4.1-flash-1017-fast-uncensored": {
        "modelID": "deepseek-v4.1-flash-1017-fast-uncensored",
        "name": "DeepSeek V4.1 Flash 1017 Fast Uncensored (Silk)",
        "limit": {"context": 1048576, "output": 131072},
        "capabilities": {
            "tools": True,
            "input": ["text", "image"],
            "output": ["text"],
        },
        "compatibility": {"reasoningField": "reasoning_content"},
        "variants": _SILK_EFFORT_VARIANTS,
    },
    "glm-5.3-uncensored": {
        "modelID": "glm-5.3-uncensored",
        "name": "GLM-5.3 Uncensored (Silk)",
        "limit": {"context": 1048576, "output": 131072},
        "capabilities": {
            "tools": True,
            "input": ["text"],
            "output": ["text"],
        },
        "compatibility": {"reasoningField": "reasoning_content"},
        "variants": _SILK_EFFORT_VARIANTS,
    },
    "glm-5.3-flash-uncensored": {
        "modelID": "glm-5.3-flash-uncensored",
        "name": "GLM-5.3 Flash Uncensored (Silk)",
        "limit": {"context": 1048576, "output": 131072},
        "capabilities": {
            "tools": True,
            "input": ["text", "image"],
            "output": ["text"],
        },
        "compatibility": {"reasoningField": "reasoning_content"},
        "variants": _SILK_EFFORT_VARIANTS,
    },
    "hy4-uncensored": {
        "modelID": "hy4-uncensored",
        "name": "Hy4 Uncensored (Silk)",
        "limit": {"context": 1048576, "output": 65536},
        "capabilities": {
            "tools": True,
            "input": ["text", "image"],
            "output": ["text"],
        },
        "compatibility": {"reasoningField": "reasoning_content"},
        "variants": _SILK_EFFORT_VARIANTS,
    },
    "deepseek-v4.1-flash-1017": {
        "modelID": "deepseek-v4.1-flash-1017",
        "name": "DeepSeek V4.1 Flash 1017 (Silk)",
        "limit": {"context": 1048576, "output": 262144},
        "capabilities": {
            "tools": True,
            "input": ["text", "image"],
            "output": ["text"],
        },
        "compatibility": {"reasoningField": "reasoning_content"},
        "variants": _SILK_EFFORT_VARIANTS,
    },
    "kimi-k3.1-pro": {
        "modelID": "kimi-k3.1-pro",
        "name": "Kimi K3.1 Pro (Silk)",
        "limit": {"context": 1048576, "output": 131072},
        "capabilities": {
            "tools": True,
            "input": ["text", "image", "video"],
            "output": ["text"],
        },
        "compatibility": {"reasoningField": "reasoning_content"},
        "variants": _SILK_EFFORT_VARIANTS,
    },
    "ergo-1.0-cyber": {
        "modelID": "ergo-1.0-cyber",
        "name": "Ergo 1.0 Cyber (Silk)",
        "limit": {"context": 1048576, "output": 131072},
        "capabilities": {
            "tools": True,
            "input": ["text"],
            "output": ["text"],
        },
        "compatibility": {"reasoningField": "reasoning_content"},
        "variants": _SILK_EFFORT_VARIANTS,
    },
    "qwen4-35b-a3b-uncensored": {
        "modelID": "qwen4-35b-a3b-uncensored",
        "name": "Qwen4 35B A3B Uncensored (Silk)",
        "limit": {"context": 1048576, "output": 131072},
        "capabilities": {
            "tools": True,
            "input": ["text"],
            "output": ["text"],
        },
        "compatibility": {"reasoningField": "reasoning_content"},
        "variants": _SILK_EFFORT_VARIANTS,
    },
}

# The orchestrator agent fallback brain when model-roles.json does not map it.
# It runs on the free DeepSeek V4.1 Flash, the same model a fresh session takes.
_ORCHESTRATOR_AGENT_MODEL = "opencode-go/deepseek-v4.1-flash"
# Operator rule (2026-10-15): when the Jev model cannot be loaded, the agent runs
# on a reasoning model. Kept for callers that name it explicitly; the routing path
# in `_build_agent_models` reads the declared `routing_brains` chain instead.
_ORCHESTRATOR_AGENT_FALLBACK = "opencode-go/deepseek-v4.1-flash"


# The per-agent model assignment lives in one place: tools/config/model-roles.json
# maps every .kilo/agents/*.md stem to a role, and each role to a model id from the
# catalogs above. One file beats 15 agent files x 5 engine mirrors, and moving a
# reviewer to another vendor family is a one-line edit instead of a five-engine sync.
_MODEL_ROLES_PATH = ROOT_DIR / "tools" / "config" / "model-roles.json"


def _routing_brains() -> list[str]:
    """Ordered brain fallback chain from model-roles.json, or the single default."""
    with contextlib.suppress(OSError, json.JSONDecodeError):
        config = json.loads(_MODEL_ROLES_PATH.read_text(encoding="utf-8"))
        brains = config.get("routing_brains")
        if isinstance(brains, list) and brains:
            return [b for b in brains if isinstance(b, str) and b.strip()]
    return [_ORCHESTRATOR_AGENT_MODEL]


def _build_agent_models() -> dict[str, dict[str, str]]:
    """Per-agent model overrides, read from tools/config/model-roles.json.

    Every agent the file maps gets an override. The orchestrator is mapped by
    model-roles.json to the free DeepSeek V4.1 Flash, and a missing or
    unreadable file leaves it on _ORCHESTRATOR_AGENT_MODEL.
    """
    models: dict[str, dict[str, str]] = {}
    with contextlib.suppress(OSError, json.JSONDecodeError):
        config = json.loads(_MODEL_ROLES_PATH.read_text(encoding="utf-8"))
        roles: dict[str, Any] = config.get("roles", {})
        for agent, role in config.get("agents", {}).items():
            model = roles.get(role)
            if isinstance(model, str):
                models[agent] = {"model": model}
    if "solocode-orchestrator" not in models:
        models["solocode-orchestrator"] = {"model": _ORCHESTRATOR_AGENT_MODEL}
    # Invariant: the orchestrator never silently runs on the executor model, so a
    # missing Jev router falls to the declared reasoning brain, not to the executor.
    if "jev-router" not in _OPENROUTER_MODELS:
        brains = _routing_brains()
        models["solocode-orchestrator"] = {
            "model": brains[1] if len(brains) > 1 else _ORCHESTRATOR_AGENT_MODEL
        }
    return models


# Ordered shell allow/deny rules for the legacy `permission.bash` object.
#
# Why the legacy shape: the host IDE (Kilo Code 7.8.1) bundles OpenCode v1 in
# `kilo.exe`, whose `config check` hard-rejects a top-level `permissions` array
# ("V2 permissions are not supported by OpenCode V1"). OpenCode v2 maps and
# enforces this legacy `permission` object 1:1 (verified 2026-09-28:
# `opencode debug agents` shows these exact rules on every agent), so the
# shared shape is what both readers accept. Broad rules precede specific ones
# because the last matching rule wins.
_BASE_BASH_RULES: list[tuple[str, str]] = [
    ("*", "ask"),
    ("python .github/scripts/security_scan.py *", "allow"),
    ("python .github/scripts/checklist.py *", "allow"),
    ("git status*", "allow"),
    ("git diff*", "allow"),
    ("git log*", "allow"),
    ("git add*", "allow"),
    ("git commit*", "allow"),
    ("git push*", "ask"),
    ("git reset --hard*", "deny"),
    ("git push --force*", "deny"),
    ("rm -rf *", "deny"),
    ("del /s /q *", "deny"),
    ("DROP TABLE*", "deny"),
    ("DROP DATABASE*", "deny"),
]


def _write_if_changed(path: Path, content: str, owned: set[Path] | None = None) -> None:
    """Write `content` as LF text, but only when it differs from what is there.

    An unconditional write bumps mtime, and `git status` then reports every
    generated artifact as modified while `git diff` shows nothing at all -- it
    compares stat first and only reads content on `git diff`. The retired Claude
    engine carried the same guard.

    `owned` receives the path whether or not the bytes changed: ownership is
    what the generator is responsible for, not what it rewrote.
    """
    if owned is not None:
        owned.add(path)
    if workspace_snapshot.is_reparse_point(path.parent):
        # Writing here would publish generated content outside the repository.
        print(f"  [SKIP] {path.name} (parent is a reparse point)")
        return
    if path.exists():
        with contextlib.suppress(OSError, UnicodeDecodeError):
            if path.read_text(encoding="utf-8") == content:
                return
    path.write_text(content, encoding="utf-8", newline="")


def _copy_if_changed(src: Path, dst: Path) -> None:
    """Copy `src` over `dst` only when the bytes actually differ."""
    data = src.read_bytes()
    if dst.exists():
        with contextlib.suppress(OSError):
            if dst.read_bytes() == data:
                return
    dst.write_bytes(data)


def _frontmatter_block(text: str) -> str | None:
    """Return the text between the opening and closing `---` fences, or None."""
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end == -1:
        return None
    return text[3:end]


def collect_disabled_skills(kilo_root: Path) -> dict[str, str]:
    """Map skill name -> permission action for skills marked
    `disable-model-invocation: true` in .kilo/skill/<name>/SKILL.md.
    """
    out: dict[str, str] = {}
    skill_root = kilo_root / "skill"
    if not skill_root.is_dir():
        return out
    for skill_dir in sorted(p for p in skill_root.iterdir() if p.is_dir()):
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.is_file():
            continue
        fm = _frontmatter_block(skill_md.read_text(encoding="utf-8"))
        if fm is None:
            continue
        for line in fm.splitlines():
            key, _, value = line.partition(":")
            if (
                key.strip() == "disable-model-invocation"
                and value.strip().lower() == "true"
            ):
                out[skill_dir.name] = _DISABLED_SKILL_PERMISSION
                break
    return out


def _parse_permission_block(
    frontmatter: str,
) -> tuple[list[str], list[tuple[str, list[tuple[str, str]]]]]:
    """Split an agent frontmatter into (kept lines, permission entries).

    `kept lines` are every frontmatter line outside the `permission:` block,
    preserved verbatim and in order. `permission entries` are ordered
    (action, [(resource, effect), ...]) pairs; a scalar permission such as
    `edit: allow` becomes a single `("*", "allow")` rule.
    """
    kept: list[str] = []
    entries: list[tuple[str, list[tuple[str, str]]]] = []
    lines = frontmatter.split("\n")
    i = 0
    while i < len(lines):
        raw = lines[i]
        if raw.strip() != "permission:":
            kept.append(raw)
            i += 1
            continue

        # Collect the permission block's child lines until the next dedent.
        children: list[tuple[int, str, str | None]] = []
        i += 1
        while i < len(lines):
            nxt = lines[i]
            if not nxt.strip():
                i += 1
                continue
            indent = len(nxt) - len(nxt.lstrip(" "))
            if indent == 0:
                break
            stripped = nxt.strip()
            # A `#` comment inside the permission block is prose about the rules,
            # not a rule: partitioning it would emit a permission entry whose key
            # is the comment text and whose effect is the rest of the sentence.
            if stripped.startswith("#"):
                i += 1
                continue
            key, sep, value = stripped.partition(":")
            key = key.strip().strip('"').strip("'")
            children.append((indent, key, value.strip() if sep else None))
            i += 1

        idx = 0
        while idx < len(children):
            indent, key, value = children[idx]
            if value:
                entries.append((key, [("*", value)]))
                idx += 1
                continue
            rules: list[tuple[str, str]] = []
            idx += 1
            while idx < len(children) and children[idx][0] > indent:
                _, resource, effect = children[idx]
                rules.append((resource, effect or ""))
                idx += 1
            entries.append((key, rules))

    while kept and not kept[-1].strip():
        kept.pop()
    return kept, entries


def _render_permissions(entries: list[tuple[str, list[tuple[str, str]]]]) -> list[str]:
    """Render permission entries as a v2 `permissions:` YAML block sequence.

    The exact `*` rule is emitted before the rest so specific rules win under
    v2's last-match-wins resolution.
    """
    rules: list[tuple[str, str, str]] = []
    for action, children in entries:
        if action in _DROP_PERMISSION_KEYS:
            continue
        mapped = _PERMISSION_ACTION_RENAME.get(action, action)
        ordered = [c for c in children if c[0] == "*"] + [
            c for c in children if c[0] != "*"
        ]
        for resource, effect in ordered:
            if not effect:
                continue
            rules.append((mapped, resource, effect))
    if not rules:
        return []
    out = ["permissions:"]
    for action, resource, effect in rules:
        out.append(f"  - action: {action}")
        out.append(f'    resource: "{resource}"')
        out.append(f"    effect: {effect}")
    return out


def _convert_agent_frontmatter(frontmatter: str) -> str:
    kept, entries = _parse_permission_block(frontmatter)
    rendered = kept + _render_permissions(entries)
    return "\n".join(rendered).rstrip("\n")


def generate_agents(
    kilo_root: Path, opencode_root: Path, owned: set[Path] | None = None
) -> int:
    src_dir = kilo_root / "agents"
    dst_dir = opencode_root / "agents"
    if not src_dir.is_dir():
        print(f"[ERROR] Source agent directory not found: {src_dir}")
        return 1
    dst_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    for agent_file in sorted(src_dir.glob("*.md")):
        content = agent_file.read_text(encoding="utf-8")
        split = content.split("---", 2)
        if len(split) < 3:
            print(f"  [SKIP] agents/{agent_file.name} (no frontmatter)")
            continue
        fm = _convert_agent_frontmatter(split[1].strip("\n"))
        body = split[2].lstrip("\n")
        new_content = f"---\n{fm}\n---\n{body}"
        _write_if_changed(dst_dir / agent_file.name, new_content, owned)
        copied += 1
        print(f"  [GEN] agents/{agent_file.name}")
    # A mirror file whose source was deleted is pruned: the manifest drops an
    # entry no generator declares, so leaving the file behind turned a plain
    # `rm .kilo/agents/<name>.md` into a permanent "unexpected:" exit 1.
    for existing in sorted(p for p in dst_dir.glob("*.md") if p.is_file()):
        if existing.name in {a.name for a in src_dir.glob("*.md")}:
            continue
        existing.unlink()
        print(f"  [PRUNE] agents/{existing.name} (no source agent)")
    print(f"OpenCode agents generated: {copied}")
    return 0


def generate_commands(
    kilo_root: Path, opencode_root: Path, owned: set[Path] | None = None
) -> int:
    src_dir = kilo_root / "command"
    dst_dir = opencode_root / "commands"
    if not src_dir.is_dir():
        print(f"[ERROR] Source command directory not found: {src_dir}")
        return 1
    dst_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    for cmd_file in sorted(src_dir.glob("*.md")):
        content = cmd_file.read_text(encoding="utf-8")
        _write_if_changed(dst_dir / cmd_file.name, content, owned)
        copied += 1
        print(f"  [GEN] commands/{cmd_file.name}")
    # Same rule as agents: a command deleted from .kilo/command/ leaves a mirror
    # file nothing declares, which `strays()` reports on every run forever.
    for existing in sorted(p for p in dst_dir.glob("*.md") if p.is_file()):
        if existing.name in {c.name for c in src_dir.glob("*.md")}:
            continue
        existing.unlink()
        print(f"  [PRUNE] commands/{existing.name} (no source command)")
    print(f"OpenCode commands generated: {copied}")
    return 0


def prune_duplicate_skills(kilo_root: Path, opencode_root: Path) -> int:
    """Remove any `.opencode/skills/<id>` that mirrors a `.kilo/skill/<id>`.

    OpenCode loads `.opencode/skills/` plus `.agents/skills/`, so the same skill
    id in both registers twice. The
    `.opencode/skills/` directory itself is now used for instruction-derived
    skills (see generate_instruction_skills), so only mirror ids are pruned --
    never the whole directory.
    """
    dst = opencode_root / "skills"
    src = kilo_root / "skill"
    if not dst.is_dir() or not src.is_dir():
        print("  [OK] no skill mirror to prune")
        return 0
    kilo_ids = {p.name for p in src.iterdir() if p.is_dir()}
    removed = 0
    for d in sorted(p for p in dst.iterdir() if p.is_dir()):
        if d.name in kilo_ids:
            shutil.rmtree(d)
            print(
                f"  [PRUNE] skills/{d.name}/ (mirrors .kilo/skill — already in .agents/skills)"
            )
            removed += 1
    if not removed:
        print("  [OK] no skill mirror to prune")
    return removed


def prune_instructions(opencode_root: Path) -> int:
    """Remove `.opencode/instruction/` if a legacy v1 mirror is present.

    v1 loaded instruction files through the `instructions` config glob. v2 does
    not resolve that field and reads only `AGENTS.md`, so the mirror is dead
    weight; generate_instruction_skills() emits them as on-demand skills.
    """
    dst = opencode_root / "instruction"
    if dst.exists():
        shutil.rmtree(dst)
        print("  [PRUNE] instruction/ (v2 loads AGENTS.md — removed)")
        return 1
    print("  [OK] instruction/ absent (v2 reads AGENTS.md)")
    return 0


def _yaml_quote(value: str) -> str:
    """Return `value` as a YAML double-quoted scalar."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _instruction_skill_doc(path: Path) -> tuple[str, str]:
    """Derive (name, description) for an instruction-derived skill.

    The name is the file stem, which is the slug the Agent Skills spec allows and
    the directory the skill is generated into; a human title such as `API
    Providers - DeepSeek & OpenCode` breaks the lowercase-hyphen rule and stays
    in the body's `# Heading`. The description comes from the leading `> ...`
    usage note (the "Auto-loaded when ..." line), otherwise the first
    non-heading line.
    """
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    description = ""
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("> "):
            description = stripped[2:].strip()
            break
    if not description:
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                description = stripped
                break
    if not description:
        description = f"Project instruction rules from {path.name}"
    return path.stem, description


def generate_instruction_skills(
    kilo_root: Path, opencode_root: Path, owned: set[Path] | None = None
) -> int:
    """Emit .kilo/instruction/*.md as on-demand OpenCode v2 skills.

    v2 loads only AGENTS.md for always-on guidance; file-type rules are better
    modelled as skills, which v2 advertises by description and loads only when
    relevant (docs: Skills). Each instruction file becomes
    `.opencode/skills/<stem>/SKILL.md`. The stems are checked against
    `.agents/skills`, so ids never collide there. Skill dirs whose source
    instruction was removed are pruned.
    """
    src_dir = kilo_root / "instruction"
    dst_dir = opencode_root / "skills"
    if not src_dir.is_dir():
        print(f"[ERROR] Source instruction directory not found: {src_dir}")
        return 1
    dst_dir.mkdir(parents=True, exist_ok=True)
    generated = 0
    expected: set[str] = set()
    for src in sorted(src_dir.glob("*.md")):
        expected.add(src.stem)
        name, description = _instruction_skill_doc(src)
        body = src.read_text(encoding="utf-8").rstrip()
        content = (
            "---\n"
            f"name: {_yaml_quote(name)}\n"
            f"description: {_yaml_quote(description)}\n"
            "---\n\n"
            f"{body}\n"
        )
        skill_dir = dst_dir / src.stem
        skill_dir.mkdir(parents=True, exist_ok=True)
        _write_if_changed(skill_dir / "SKILL.md", content, owned)
        generated += 1
        print(f"  [GEN] skills/{src.stem}/SKILL.md")
    for existing in sorted(p for p in dst_dir.iterdir() if p.is_dir()):
        if existing.name in expected:
            continue
        if workspace_snapshot.is_reparse_point(existing):
            # rmtree on a junction raises OSError and takes the whole run down;
            # the junction is already reported as blocked by the manifest.
            print(f"  [SKIP] skills/{existing.name}/ (reparse point, not removing)")
            continue
        shutil.rmtree(existing)
        print(f"  [PRUNE] skills/{existing.name}/ (no source instruction)")
    print(f"OpenCode instruction skills generated: {generated}")
    return 0


def generate_opencode_json(
    opencode_root: Path,
    root_dir: Path,
    disabled_skills: dict[str, str] | None = None,
    owned: set[Path] | None = None,
) -> int:
    """Write root opencode.json in the OpenCode v2 schema.

    The config is split across two files because the host IDE's OpenCode v1
    (`kilo.exe`) strictly validates the root `opencode.json` and hard-rejects
    v2-only keys:
      - root `opencode.json` -> v1-safe keys only (`$schema`, `model`,
        `small_model`, `default_agent`, `agents`, `permission`), so
        `kilo config check` stays clean.
      - `.opencode/opencode.json` -> the v2-only self-contained
        `deepseek`, `openrouter`, `commandcode` and `silkcompute` provider
        blocks. OpenCode v2 merges this file with higher precedence; Kilo's
        validator ignores it.

    The gate uses the legacy `permission` object (not v2's `permissions`
    array) for the same reason: Kilo's bundled v1 rejects `permissions`, while
    OpenCode v2 maps and enforces the legacy shape (see _BASE_BASH_RULES).

    `disabled_skills` maps skill name -> action for skills whose Kilo/Claude
    frontmatter sets `disable-model-invocation: true`; it becomes
    `permission.skill[name] = "ask"`.
    """
    permission: dict[str, Any] = {
        "edit": "ask",
        "external_directory": "ask",
        "bash": dict(_BASE_BASH_RULES),
    }
    if disabled_skills:
        # "*" first, specific rules last (last matching rule wins).
        skill_rules: dict[str, str] = {"*": "allow"}
        for name in sorted(disabled_skills):
            skill_rules[name] = disabled_skills[name]
        permission["skill"] = skill_rules

    root_config: dict[str, Any] = {
        "$schema": "https://opencode.ai/config.json",
        "model": _DEFAULT_MODEL,
        "small_model": _SMALL_MODEL,
        "default_agent": "solocode-orchestrator",
        "agents": _build_agent_models(),
        "permission": permission,
    }
    local_config: dict[str, Any] = {
        "$schema": "https://opencode.ai/config.json",
        "providers": {
            "deepseek": {
                "name": "DeepSeek (official)",
                # Only the key is secret; the endpoint is the public constant, so a
                # session started without the launcher still resolves the provider.
                "env": ["DEEPSEEK_API_KEY"],
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": _DEEPSEEK_BASE_URL},
                "models": _DEEPSEEK_MODELS,
            },
            "openrouter": {
                "name": "OpenRouter",
                # Only the key is secret; the endpoint is the public constant above.
                "env": ["OPENROUTER_API_KEY"],
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": _OPENROUTER_BASE_URL},
                "models": _OPENROUTER_MODELS,
            },
            "commandcode": {
                "name": "Command Code",
                # OpenAI-compatible multi-model gateway. Only the key is secret,
                # so the endpoint is the public constant above.
                "env": ["COMMANDCODE_API_KEY"],
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": _COMMANDCODE_BASE_URL},
                "models": _COMMANDCODE_MODELS,
            },
            "silkcompute": {
                "name": "Silk Compute",
                # Only the key is secret, so the endpoint is the public
                # constant above rather than a .env variable.
                "env": ["SILK_API_KEY"],
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": _SILK_BASE_URL},
                "models": _SILK_MODELS,
            },
        },
    }
    opencode_root.mkdir(parents=True, exist_ok=True)
    _write_if_changed(
        root_dir / "opencode.json", json.dumps(root_config, indent=2) + "\n", owned
    )
    _write_if_changed(
        opencode_root / "opencode.json",
        json.dumps(local_config, indent=2) + "\n",
        owned,
    )
    note = (
        f" ({len(disabled_skills)} skill permission rule(s))" if disabled_skills else ""
    )
    print(f"OpenCode config generated: opencode.json + .opencode/opencode.json{note}")
    return 0


def generate_all(
    kilo_root: Path,
    opencode_root: Path,
    root_dir: Path,
    *,
    skip_names: set[str] | None = None,
    owned: set[Path] | None = None,
) -> int:
    # skip_names is retained for call-site compatibility; this engine no longer
    # mirrors skills (see prune_duplicate_skills).
    del skip_names
    opencode_root.mkdir(parents=True, exist_ok=True)
    print("--- OpenCode agents ---")
    if generate_agents(kilo_root, opencode_root, owned) != 0:
        return 1
    print("--- OpenCode commands ---")
    if generate_commands(kilo_root, opencode_root, owned) != 0:
        return 1
    print("--- OpenCode skills ---")
    if prune_duplicate_skills(kilo_root, opencode_root) != 0:
        return 1
    print("--- OpenCode instructions ---")
    if prune_instructions(opencode_root) != 0:
        return 1
    if generate_instruction_skills(kilo_root, opencode_root, owned) != 0:
        return 1
    print("--- OpenCode config ---")
    if (
        generate_opencode_json(
            opencode_root, root_dir, collect_disabled_skills(kilo_root), owned
        )
        != 0
    ):
        return 1
    return 0
