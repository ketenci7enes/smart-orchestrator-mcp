"""Jev (TypeSafe System One) Decision Layer via OpenRouter `/api/alpha/decisions`."""

from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.error
import urllib.request
from typing import Any

from .config import TELEMETRY, OrchestratorConfig
from .telemetry_db import record_stage_event

_WORKING_JEV_MODEL: str | None = None

ARCH_RISK_KEYWORDS = re.compile(
    r"\b(auth|oauth|jwt|encryption|payment|billing|migration|drop\s+table|distributed|consensus|race\s+condition|deadlock|architecture)\b",
    re.IGNORECASE,
)
SIMPLE_TASK_KEYWORDS = re.compile(
    r"\b(test|pytest|jest|vitest|docstring|comment|type\s*hint|crud|dto|serializer|format|lint|rename|readme|log|helper|util)\b",
    re.IGNORECASE,
)


def _post_json_sync(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        try:
            parsed = json.loads(err_body)
        except Exception:
            parsed = {"error": err_body or str(exc)}
        return exc.code, parsed


async def call_jev_decisions(
    cfg: OrchestratorConfig,
    state: str | dict[str, Any],
    questions: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Execute a structured System One decision call on OpenRouter Jev with model slug auto-fallback."""
    global _WORKING_JEV_MODEL

    if not cfg.openrouter_api_key:
        return None

    headers = {
        "Authorization": f"Bearer {cfg.openrouter_api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://antigravity.local/smart-orchestrator",
        "X-Title": "Antigravity Smart Orchestrator MCP",
    }

    models_to_try = (
        [_WORKING_JEV_MODEL] + [m for m in cfg.jev_fallback_models if m != _WORKING_JEV_MODEL]
        if _WORKING_JEV_MODEL
        else cfg.jev_fallback_models
    )

    endpoints = [cfg.jev_decisions_url]
    if cfg.jev_fallback_url and cfg.jev_fallback_url not in endpoints:
        endpoints.append(cfg.jev_fallback_url)

    for model_slug in models_to_try:
        if not model_slug:
            continue
        payload = {
            "model": model_slug,
            "state": state,
            "questions": questions,
        }
        for ep in endpoints:
            try:
                status, data = await asyncio.to_thread(
                    _post_json_sync,
                    ep,
                    headers,
                    payload,
                    min(20.0, cfg.request_timeout_sec),
                )
                if 200 <= status < 300 and isinstance(data, dict) and "answers" in data:
                    _WORKING_JEV_MODEL = model_slug
                    TELEMETRY.jev_calls += 1
                    return data
                if status not in (400, 404, 422, 502, 503):
                    break
            except Exception:
                continue

    return None


def heuristic_route(
    goal: str,
    files_meta: list[dict[str, Any]],
    constraints: str | None,
    has_evren_key: bool,
    ernie_available: bool = False,
) -> dict[str, Any]:
    """Zero-token deterministic fallback router when Jev API key is absent or unreachable."""
    num_files = len(files_meta)
    total_lines = sum(int(f.get("line_count", 0)) for f in files_meta)
    combined = f"{goal}\n{constraints or ''}"

    score = 0
    if num_files == 0:
        score += 65
    elif num_files >= 5:
        score += 55
    elif num_files >= 3:
        score += 30
    else:
        score += 10

    if total_lines > 2000:
        score += 35
    elif total_lines > 800:
        score += 20

    has_arch_risk = bool(ARCH_RISK_KEYWORDS.search(combined))
    is_simple_mechanical = bool(SIMPLE_TASK_KEYWORDS.search(combined))
    if has_arch_risk:
        score += 30
    if is_simple_mechanical:
        score -= 20

    if num_files == 0 and "?" in goal:
        tier = "escalate_architect"
    elif ernie_available and num_files == 1 and total_lines <= 350 and is_simple_mechanical and not has_arch_risk:
        tier = "ernie_flash"
    elif has_evren_key and score <= 45:
        tier = "deepseek_flash"
    elif ernie_available and not has_evren_key and score <= 25:
        tier = "ernie_flash"
    elif score <= 80:
        tier = "antigravity_subagent"
    else:
        tier = "escalate_architect"

    subagent_model = "pro" if score > 55 else "flash"
    return {
        "router_source": "heuristic_zero_token",
        "tier": tier,
        "confidence": 0.80,
        "complexity_score": min(3, max(0, score // 30)),
        "patch_safe_prob": 0.85 if tier == "deepseek_flash" else 0.50,
        "recommended_subagent_model": subagent_model,
        "reason": f"Deterministic complexity={score} ({num_files} files, {total_lines} lines)",
    }


async def decide_task_route(
    cfg: OrchestratorConfig,
    goal: str,
    files_meta: list[dict[str, Any]],
    constraints: str | None = None,
) -> dict[str, Any]:
    """Route a coding task across DeepSeek v4.1 Flash, Native Antigravity Subagent, or Architect."""
    compact_state = {
        "goal": goal[:800],
        "constraints": (constraints or "")[:400],
        "target_file_count": len(files_meta),
        "files": [
            {
                "path": f.get("path", ""),
                "exists": f.get("exists", True),
                "lines": f.get("line_count", 0),
                "symbols": [s.get("name") for s in (f.get("symbols") or [])[:12]],
            }
            for f in files_meta[:8]
        ],
    }

    ernie_available = bool(cfg.openrouter_api_key and cfg.ernie_enabled)
    tier_criteria: dict[str, str] = {}
    if ernie_available:
        tier_criteria["ernie_flash"] = (
            "Strictly trivial, mechanical, zero-ambiguity 1-file tasks ONLY: adding docstrings/comments, "
            "simple unit tests, type annotations, basic DTO/boilerplate constants, or trivial string/return value edits."
        )
    tier_criteria["deepseek_flash"] = (
        "Trusted core coding worker for real logic (1-3 files): bug fixes, algorithms, state/validation logic, "
        "API handlers, refactoring functions, or any edit where behavioral correctness matters."
    )
    tier_criteria["antigravity_subagent"] = (
        "Complex multi-module coordination (4+ tightly coupled files), intricate concurrency/state bugs, "
        "or cross-cutting changes requiring multi-step autonomous codebase exploration."
    )
    tier_criteria["escalate_architect"] = (
        "Ambiguous product requirements, missing critical specifications, or high-stakes security/database "
        "architecture decisions that require top-level architect sign-off before coding."
    )

    questions: dict[str, dict[str, Any]] = {
        "tier": {
            "type": "choice",
            "instructions": (
                "Select the execution tier. Prefer `deepseek_flash` over `ernie_flash` whenever real business logic, "
                "edge cases, or bug fixing is involved; reserve `ernie_flash` strictly for simple mechanical edits."
            ),
            "criteria": tier_criteria,
        },
        "complexity": {
            "type": "score",
            "instructions": "Rate the engineering complexity and coupling risk of this change.",
            "criteria": [
                "Trivial single-scope edit or boilerplate",
                "Moderate well-scoped implementation",
                "Complex multi-file logic with coupling risk",
                "High-risk architectural or security-critical change",
            ],
        },
        "patch_safe": {
            "type": "noul",
            "instructions": "Can this task be safely implemented via localized search-and-replace patches on the listed target files?",
            "criteria": {
                "false": "Requires discovering unknown files across the repo or redesigning system architecture.",
                "true": "Target files are clear and localized edits or file creations can cleanly fulfill the goal.",
            },
        },
    }

    jev_resp = await call_jev_decisions(cfg, json.dumps(compact_state, ensure_ascii=False), questions)
    if not jev_resp:
        res = heuristic_route(goal, files_meta, constraints, bool(cfg.evren_api_key), ernie_available)
        record_stage_event(
            stage="jev_route",
            tool_name="route_and_execute",
            model="heuristic_zero_token",
            status="fallback",
            detail=f"tier={res['tier']} ({res['reason']})",
        )
        return res

    usage = jev_resp.get("usage", {})
    raw_jev_choice = str(jev_resp.get("answers", {}).get("tier", {}).get("choice", "?"))

    answers = jev_resp.get("answers", {})
    tier_ans = answers.get("tier", {})
    comp_ans = answers.get("complexity", {})
    safe_ans = answers.get("patch_safe", {})

    chosen_tier = tier_ans.get("choice", "deepseek_flash")
    probs = tier_ans.get("probabilities", {})
    choice_prob = float(probs.get(chosen_tier, tier_ans.get("confidence", 0.75)))
    complexity_idx = int(comp_ans.get("score", 1))
    patch_safe_prob = float(safe_ans.get("noul", 0.75))

    reason_parts = [
        f"Jev choice={chosen_tier} (p={choice_prob:.2f})",
        f"complexity={complexity_idx}/3",
        f"patch_safe={patch_safe_prob:.2f}",
    ]

    # Trust-biased safety & confidence gating (ERNIE -> DeepSeek -> Native Subagent)
    if chosen_tier == "ernie_flash":
        if not ernie_available:
            chosen_tier = "deepseek_flash" if cfg.evren_api_key else "antigravity_subagent"
            reason_parts.append("ernie disabled -> promoted")
        elif (
            len(files_meta) > 1
            or complexity_idx >= 1
            or choice_prob < 0.72
            or patch_safe_prob < 0.78
            or ARCH_RISK_KEYWORDS.search(f"{goal}\n{constraints or ''}")
        ):
            chosen_tier = "deepseek_flash" if cfg.evren_api_key else "antigravity_subagent"
            reason_parts.append("trust-gate promoted ernie -> deepseek")

    has_external_core = bool(cfg.evren_api_key or cfg.nvidia_api_keys or cfg.gemini_api_key)

    # Quota-saver guard: keep complexity<=1 (<=6 target files) on external DeepSeek/NVIDIA/Gemini instead of burning Antigravity /limit
    if chosen_tier == "antigravity_subagent":
        if has_external_core and complexity_idx <= 1 and 1 <= len(files_meta) <= 6 and patch_safe_prob >= 0.45:
            chosen_tier = "deepseek_flash"
            reason_parts.append("quota-guard kept complexity<=1 on external core")

    if not has_external_core and chosen_tier == "deepseek_flash":
        chosen_tier = "antigravity_subagent"
        reason_parts.append("upgraded: external core keys missing")
    elif chosen_tier == "deepseek_flash":
        if (choice_prob < cfg.jev_confidence_threshold and chosen_tier == tier_ans.get("choice")) or patch_safe_prob < 0.42 or complexity_idx >= 3:
            chosen_tier = "antigravity_subagent"
            reason_parts.append("upgraded by confidence/safety gate")

    recommended_subagent_model = "pro" if complexity_idx >= 2 else "flash"
    route_detail = (
        f"tier={chosen_tier} (jev={raw_jev_choice})"
        if chosen_tier != raw_jev_choice
        else f"tier={chosen_tier}"
    )
    record_stage_event(
        stage="jev_route",
        tool_name="route_and_execute",
        model=str(jev_resp.get("model", cfg.jev_model)),
        input_tokens=int(usage.get("input_tokens", usage.get("prompt_tokens", 0))),
        output_tokens=int(usage.get("output_tokens", usage.get("completion_tokens", 0))),
        cost_usd=float(usage.get("cost", 0.0) or 0.0),
        status="ok",
        detail=route_detail,
    )
    return {
        "router_source": f"openrouter_jev ({jev_resp.get('model', cfg.jev_model)})",
        "tier": chosen_tier,
        "confidence": round(choice_prob, 3),
        "complexity_score": complexity_idx,
        "patch_safe_prob": round(patch_safe_prob, 3),
        "recommended_subagent_model": recommended_subagent_model,
        "reason": ", ".join(reason_parts),
    }


async def verify_diff_with_jev(
    cfg: OrchestratorConfig,
    goal: str,
    constraints: str | None,
    diff_text: str,
    verify_summary: str,
    min_threshold: float = 0.55,
) -> dict[str, Any]:
    """Post-execution Jev `noul` verification gate on the generated diff."""
    if not cfg.jev_diff_gate_enabled or not cfg.openrouter_api_key or not diff_text.strip():
        return {"checked": False, "passed": True, "satisfies_goal": 1.0, "no_regression": 1.0, "threshold": min_threshold}

    state = (
        f"GOAL:\n{goal[:600]}\n"
        f"CONSTRAINTS:\n{(constraints or 'None')[:300]}\n"
        f"LOCAL_VERIFICATION:\n{verify_summary[:300]}\n"
        f"UNIFIED_DIFF:\n{diff_text[:4500]}"
    )
    questions = {
        "satisfies_goal": {
            "type": "noul",
            "instructions": "Does the unified diff accurately fulfill the stated goal and constraints without leaving TODO stubs?",
            "criteria": {
                "false": "The diff is incomplete, misses requirements, leaves placeholder stubs, or edits the wrong logic.",
                "true": "The diff cleanly and completely implements the requested change.",
            },
        },
        "no_regression": {
            "type": "noul",
            "instructions": "Is the diff free from accidental code deletion, broken imports, or obvious side-effect bugs?",
            "criteria": {
                "false": "The diff accidentally deletes unrelated logic, introduces syntax/type bugs, or breaks callers.",
                "true": "The diff is surgical, preserves unrelated code, and appears safe.",
            },
        },
    }

    resp = await call_jev_decisions(cfg, state, questions)
    if not resp:
        return {"checked": False, "passed": True, "satisfies_goal": 1.0, "no_regression": 1.0}

    ans = resp.get("answers", {})
    sat = float(ans.get("satisfies_goal", {}).get("noul", 0.8))
    noreg = float(ans.get("no_regression", {}).get("noul", 0.8))
    passed = sat >= min_threshold and noreg >= min_threshold
    usage = resp.get("usage", {})
    record_stage_event(
        stage="jev_gate",
        tool_name="route_and_execute",
        model=str(resp.get("model", cfg.jev_model)),
        input_tokens=int(usage.get("input_tokens", usage.get("prompt_tokens", 0))),
        output_tokens=int(usage.get("output_tokens", usage.get("completion_tokens", 0))),
        cost_usd=float(usage.get("cost", 0.0) or 0.0),
        status="ok" if passed else "rejected",
        detail=f"sat={sat:.2f}, noreg={noreg:.2f}, min={min_threshold:.2f}",
    )
    return {
        "checked": True,
        "passed": passed,
        "satisfies_goal": round(sat, 3),
        "no_regression": round(noreg, 3),
        "threshold": min_threshold,
    }


async def filter_candidates_with_jev(
    cfg: OrchestratorConfig,
    query: str,
    candidates: list[dict[str, Any]],
    max_keep: int = 8,
) -> tuple[list[dict[str, Any]], bool]:
    """Score up to 12 search candidates in ONE Jev decision call (`noul` per candidate) to prune noise."""
    if not cfg.openrouter_api_key or len(candidates) <= 2:
        return candidates[:max_keep], False

    batch = candidates[:12]
    state_items = [
        {
            "id": f"c_{idx}",
            "path": c["path"],
            "hit_lines": c["hit_lines"],
            "preview": c["snippet"][:380],
        }
        for idx, c in enumerate(batch)
    ]
    state_str = json.dumps({"search_query": query[:300], "candidates": state_items}, ensure_ascii=False)
    questions = {
        f"c_{idx}": {
            "type": "noul",
            "instructions": f"Is candidate c_{idx} ({c['path']}) directly relevant to answering or implementing `{query[:120]}`?",
        }
        for idx, c in enumerate(batch)
    }

    resp = await call_jev_decisions(cfg, state_str, questions)
    if not resp:
        return candidates[:max_keep], False

    ans = resp.get("answers", {})
    scored: list[dict[str, Any]] = []
    for idx, c in enumerate(batch):
        prob = float(ans.get(f"c_{idx}", {}).get("noul", 0.5))
        enriched = dict(c)
        enriched["jev_relevance"] = round(prob, 3)
        if prob >= 0.30:
            scored.append(enriched)

    if not scored:
        # Keep top 2 fallback if all scored low
        scored = [dict(c, jev_relevance=round(float(ans.get(f"c_{i}", {}).get("noul", 0.0)), 3)) for i, c in enumerate(batch[:2])]

    scored.sort(key=lambda item: (item.get("jev_relevance", 0.0), item.get("match_score", 0)), reverse=True)
    return scored[:max_keep], True
