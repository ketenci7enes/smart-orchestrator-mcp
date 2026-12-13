"""Global Smart Multi-Model Orchestrator MCP Server (Jev + EVREN DeepSeek + AST Engine)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

# Ensure stderr-only logging so stdout stays pure JSON-RPC
logging.basicConfig(stream=sys.stderr, level=logging.WARNING)

import anyio
from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, TextContent

from orchestrator.ast_engine import extract_smart_skeleton, fast_scan_batch, fast_scan_files, read_text_safe
from orchestrator.config import DOTENV_PATHS, PROJECT_ROOT, TELEMETRY, estimate_tokens, load_config
from orchestrator.debug_tracer import run_smart_debug_trace
from orchestrator.deepseek_worker import (
    build_native_subagent_pack,
    execute_with_deepseek,
    execute_with_ernie_then_deepseek,
    summarize_snippets_fast,
)
from orchestrator.firecrawl_client import run_smart_web_research
from orchestrator.git_ship import run_smart_git_ship
from orchestrator.jev_client import (
    decide_task_route,
    filter_candidates_with_jev,
)
from orchestrator.normalizer import normalize_field
from orchestrator.patcher_and_verifier import run_silent_verify, run_silent_verify_batch
from orchestrator.spec_compiler import compile_file
from orchestrator.telemetry_db import get_dashboard_snapshot, record_stage_event, reset_telemetry_db

mcp = MCPServer(
    name="smart-orchestrator",
    title="Smart Multi-Model Orchestrator",
    instructions=(
        "Quota-saving multi-model orchestrator across all PC files. "
        "Prefer `scout_symbols` and `smart_skeleton` over reading large raw files into context. "
        "Prefer `route_and_execute` (or `delegate_parallel`) to analyze tasks with Jev and execute edits "
        "via EVREN DeepSeek Flash without burning top-tier architect tokens; if `DELEGATE_NATIVE_SUBAGENT` "
        "is returned, pass `recommended_subagent_call` directly to `invoke_subagent`. "
        "Use `silent_verify` to run tests/builds without flooding context logs."
    ),
    version="1.0.0",
    log_level="WARNING",
)

_FILE_LOCKS: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


def _parse_line_ranges(spec: str | None) -> list[tuple[int, int]]:
    if not spec:
        return []
    out: list[tuple[int, int]] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            if a.strip().isdigit() and b.strip().isdigit():
                out.append((int(a.strip()), int(b.strip())))
        elif part.isdigit():
            n = int(part)
            out.append((max(1, n - 3), n + 3))
    return out


def _compact_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool(
    description="Check orchestrator API keys (OpenRouter Jev + EVREN DeepSeek), active models, .env path, and per-stage token savings.",
    structured_output=False,
)
async def orchestrator_status() -> str:
    cfg = load_config()
    snap = get_dashboard_snapshot(limit_events=10)
    return _compact_json(
        {
            "jev_openrouter_configured": bool(cfg.openrouter_api_key),
            "jev_endpoint": cfg.jev_decisions_url,
            "jev_model": cfg.jev_model,
            "ernie_fast_tier_enabled": bool(cfg.openrouter_api_key and cfg.ernie_enabled),
            "ernie_model": cfg.ernie_model,
            "evren_deepseek_configured": bool(cfg.evren_api_key),
            "evren_base_url": cfg.evren_base_url,
            "evren_model": cfg.evren_model,
            "nvidia_nim_configured": bool(cfg.nvidia_api_keys),
            "nvidia_models": cfg.nvidia_models,
            "gemini_flash_configured": bool(cfg.gemini_api_key),
            "gemini_model": cfg.gemini_model,
            "gemini_models": cfg.gemini_models,
            "firecrawl_configured": bool(cfg.firecrawl_api_key),
            "dotenv_locations": [str(p) for p in DOTENV_PATHS],
            "telemetry_totals": snap["totals"],
            "by_stage": snap["by_stage"],
        }
    )


DASHBOARD_URI = "ui://orchestrator/dashboard.html"


def _build_dashboard_payload() -> dict[str, Any]:
    cfg = load_config()
    snap = get_dashboard_snapshot(limit_events=25)
    snap["config"] = {
        "jev_configured": bool(cfg.openrouter_api_key),
        "jev_model": cfg.jev_model,
        "ernie_enabled": bool(cfg.openrouter_api_key and cfg.ernie_enabled),
        "ernie_model": cfg.ernie_model,
        "evren_configured": bool(cfg.evren_api_key),
        "evren_model": cfg.evren_model,
        "nvidia_configured": bool(cfg.nvidia_api_keys),
        "gemini_configured": bool(cfg.gemini_api_key),
        "gemini_model": cfg.gemini_model,
        "gemini_models": cfg.gemini_models,
        "firecrawl_configured": bool(cfg.firecrawl_api_key),
    }
    return snap


@mcp.resource(
    DASHBOARD_URI,
    name="Token & /limit Dashboard",
    description="Per-stage token consumption and Antigravity /limit savings dashboard",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": True}},
)
def dashboard_html() -> str:
    html_path = PROJECT_ROOT / "ui" / "dashboard.html"
    return html_path.read_text(encoding="utf-8")


@mcp.tool(
    name="open_dashboard",
    title="Token & /limit",
    description="Open the interactive per-stage token and Antigravity /limit savings dashboard.",
    meta={
        "ui": {"resourceUri": DASHBOARD_URI},
        "com.google.antigravity/ui": {
            "entrypoints": [
                {"type": "aux_pane", "title": "Token & /limit"},
                {"type": "global", "title": "Orchestrator"},
            ]
        },
    },
    structured_output=False,
)
async def open_dashboard() -> CallToolResult:
    payload = _build_dashboard_payload()
    t = payload["totals"]
    summary = (
        f"Orchestrator Token Dashboard: {t['architect_tokens_saved']} Antigravity /limit tokens saved "
        f"({t['architect_savings_pct']}%), Jev={t['jev_calls']}, ERNIE={t.get('ernie_calls', 0)}, DeepSeek={t['deepseek_calls']}."
    )
    return CallToolResult(
        content=[TextContent(type="text", text=summary)],
        structured_content=payload,
    )


@mcp.tool(
    description="App-only tool to refresh dashboard telemetry.",
    meta={"ui": {"visibility": ["app"]}},
    structured_output=False,
)
async def app_get_dashboard_data() -> CallToolResult:
    payload = _build_dashboard_payload()
    return CallToolResult(
        content=[TextContent(type="text", text="ok")],
        structured_content=payload,
    )


@mcp.tool(
    description="App-only tool to reset persistent dashboard telemetry.",
    meta={"ui": {"visibility": ["app"]}},
    structured_output=False,
)
async def app_reset_telemetry() -> CallToolResult:
    reset_telemetry_db()
    payload = _build_dashboard_payload()
    return CallToolResult(
        content=[TextContent(type="text", text="reset")],
        structured_content=payload,
    )


@mcp.tool(
    description=(
        "Extract 0%-hallucination AST skeleton (imports, types, class/function signatures) for PC files, "
        "expanding only `focus_symbols` or `focus_lines` (e.g. '40-90,120-145'). Saves ~85% tokens vs raw read."
    ),
    structured_output=False,
)
async def smart_skeleton(
    file_paths: list[str],
    focus_symbols: list[str] | None = None,
    focus_lines: str | None = None,
    max_lines_per_file: int = 220,
    cwd: str | None = None,
) -> str:
    t0 = time.perf_counter()
    ranges = _parse_line_ranges(focus_lines)
    raw_texts: list[str] = []
    results: list[dict[str, Any]] = []

    for fp in file_paths[:12]:
        raw_info = read_text_safe(fp, cwd=cwd)
        if raw_info.exists and raw_info.text:
            raw_texts.append(raw_info.text)
        skel = extract_smart_skeleton(
            fp,
            focus_symbols=focus_symbols,
            focus_lines=ranges,
            max_lines=max_lines_per_file,
            cwd=cwd,
        )
        results.append(skel)

    rendered = _compact_json({"files": results})
    raw_t, ret_t = TELEMETRY.record_architect_saving("\n".join(raw_texts), rendered)
    record_stage_event(
        stage="context_slice",
        tool_name="smart_skeleton",
        model="tree-sitter-ast (0-token)",
        raw_tokens_avoided=raw_t,
        returned_tokens=ret_t,
        duration_ms=int((time.perf_counter() - t0) * 1000),
        status="ok",
        detail=f"files={len(results)}",
    )
    return _compact_json(
        {
            "tokens_raw_est": raw_t,
            "tokens_returned_est": ret_t,
            "tokens_saved_est": max(0, raw_t - ret_t),
            "files": results,
        }
    )


@mcp.tool(
    description=(
        "Search any PC folder/repo for symbols or regex with AST scope extraction and Jev relevance filtering. "
        "Supports single `query` OR batch `queries` (up to 15) plus read-only `git_ops` (up to 5) in one call. "
        "Set `summarize_with_deepseek=True` to get an architectural summary without reading raw files."
    ),
    structured_output=False,
)
async def scout_symbols(
    root_path: str,
    query: str | None = None,
    queries: list[str] | None = None,
    git_ops: list[str] | None = None,
    glob_pattern: str | None = None,
    max_results: int = 8,
    summarize_with_deepseek: bool = False,
) -> str:
    t0 = time.perf_counter()
    cfg = load_config()

    # Batch mode when `queries` or `git_ops` is provided
    if queries is not None or git_ops is not None:
        batch_queries = list(queries or [])
        if query and query.strip():
            batch_queries.insert(0, query.strip())
        batch = await asyncio.to_thread(
            fast_scan_batch,
            root_path,
            batch_queries,
            git_ops,
            glob_pattern,
            max_results,
        )
        out_str = _compact_json(batch)
        if not batch.get("error"):
            q_cnt = batch.get("queries_count", 0)
            g_cnt = batch.get("git_ops_count", 0)
            turns_saved = max(0, q_cnt + g_cnt - 1)
            record_stage_event(
                stage="discovery",
                tool_name="scout_symbols",
                model="ripgrep-ast (batch)",
                returned_tokens=estimate_tokens(out_str),
                duration_ms=int((time.perf_counter() - t0) * 1000),
                status="ok",
                detail=f"batch queries={q_cnt}, git_ops={g_cnt}, turns_saved_est={turns_saved}",
            )
        return out_str

    if not query or not query.strip():
        return _compact_json({"error": "Provide `query`, `queries`, or `git_ops`."})

    scan = await asyncio.to_thread(
        fast_scan_files,
        root_path,
        query,
        glob_pattern,
        max(max_results * 2, 12),
    )
    if scan.get("error"):
        return _compact_json(scan)

    candidates = scan.get("candidates", [])
    filtered, jev_used = await filter_candidates_with_jev(cfg, query, candidates, max_keep=max_results)

    deepseek_map = None
    summary_model = "ripgrep-ast"
    ds_in = 0
    ds_out = 0
    if summarize_with_deepseek and filtered:
        joined = "\n\n".join(
            f"FILE: {c['path']} (hits: {c['hit_lines']})\n{c['snippet']}" for c in filtered[:8]
        )
        summary_txt, summary_model, ds_usage = await summarize_snippets_fast(cfg, query, joined)
        ds_in = ds_usage.get("prompt_tokens", 0)
        ds_out = ds_usage.get("completion_tokens", 0)
        if summary_txt:
            deepseek_map = summary_txt

    payload: dict[str, Any] = {
        "root": scan["root"],
        "scanned_files": scan["scanned_files"],
        "total_matches": scan["total_matches"],
        "jev_filtered": jev_used,
    }
    if deepseek_map:
        payload["deepseek_architecture_map"] = deepseek_map
        payload["matched_files"] = [
            {"path": c["path"], "hit_lines": c["hit_lines"], "jev_relevance": c.get("jev_relevance")}
            for c in filtered
        ]
    else:
        payload["matches"] = filtered

    out_str = _compact_json(payload)
    raw_candidates_tok = sum(estimate_tokens(c.get("snippet", "")) for c in candidates)
    record_stage_event(
        stage="discovery",
        tool_name="scout_symbols",
        model=f"{summary_model}+jev" if deepseek_map else ("jev-filter" if jev_used else "ripgrep-ast"),
        input_tokens=ds_in,
        output_tokens=ds_out,
        raw_tokens_avoided=max(raw_candidates_tok, estimate_tokens(out_str)),
        returned_tokens=estimate_tokens(out_str),
        duration_ms=int((time.perf_counter() - t0) * 1000),
        status="ok",
        detail=f"scanned={scan['scanned_files']}, matches={scan['total_matches']}",
    )
    return out_str


@mcp.tool(
    description="Compile a Turkish or English Markdown spec file into token-compressed English (cached via SHA-256).",
    structured_output=False,
)
async def load_spec(file_path: str, cwd: str | None = None) -> str:
    p = Path(file_path)
    resolved_path = (Path(cwd) / p) if (cwd and not p.is_absolute()) else p
    res = await compile_file(str(resolved_path), cwd=cwd)
    saved_tokens = int(res.get("saved_tokens", 0))
    record_stage_event(
        stage="spec_compiler",
        tool_name="load_spec",
        model="spec_compiler",
        raw_tokens_avoided=saved_tokens,
        returned_tokens=0,
        status="cached" if res.get("cached") else "ok",
        detail=str(resolved_path),
    )
    return str(res["content"])


async def resolve_reference_files(
    reference_files: list[str] | None,
    cwd: str | None,
) -> list[str]:
    if not reference_files:
        return []

    resolved: list[str] = []
    for rf in reference_files:
        p = Path(rf)
        if cwd and not p.is_absolute():
            p = Path(cwd) / p
        if p.suffix.lower() == ".md" and p.is_file():
            res = await compile_file(str(p), cwd=cwd)
            saved_tokens = int(res.get("saved_tokens", 0))
            if saved_tokens > 0:
                record_stage_event(
                    stage="spec_compiler",
                    tool_name="resolve_reference_files",
                    model="spec_compiler",
                    raw_tokens_avoided=saved_tokens,
                    returned_tokens=0,
                    status="cached" if res.get("cached") else "ok",
                    detail=str(p),
                )
            cache_path = res.get("cache_path")
            if res.get("translated") and cache_path and Path(cache_path).is_file():
                resolved.append(str(cache_path))
                continue
        resolved.append(rf)
    return resolved


@mcp.tool(
    description=(
        "Search the web or scrape a documentation URL via Firecrawl v2, then distill the raw Markdown using "
        "free ERNIE-5.5-Flash into a compact ~300-token engineering brief (protects Neon/Carbon/Hydrogen /limit)."
    ),
    structured_output=False,
)
async def smart_web_research(
    query: str | None = None,
    url: str | None = None,
    limit: int = 4,
    focus: str | None = None,
) -> str:
    cfg = load_config()
    query, saved_query = await normalize_field(query, cfg=cfg)
    focus, saved_focus = await normalize_field(focus, cfg=cfg)
    total_saved = saved_query + saved_focus
    if total_saved > 0:
        record_stage_event(
            stage="prompt_normalizer",
            tool_name="smart_web_research",
            model="normalizer",
            raw_tokens_avoided=total_saved,
            returned_tokens=0,
            detail=(query or focus or "")[:120],
        )
    res = await run_smart_web_research(cfg, query=query, url=url, limit=limit, focus=focus)
    return _compact_json(res)


async def _execute_single_task(
    goal: str,
    target_files: list[str],
    reference_files: list[str] | None = None,
    focus_symbols: list[str] | None = None,
    constraints: str | None = None,
    verify_cmd: str | None = None,
    cwd: str | None = None,
    force_tier: str = "auto",
    doc_query: str | None = None,
) -> dict[str, Any]:
    cfg = load_config()
    norm_goal, saved_goal = await normalize_field(goal, cfg=cfg)
    if norm_goal is not None:
        goal = norm_goal
    constraints, saved_constraints = await normalize_field(constraints, cfg=cfg)
    total_saved = saved_goal + saved_constraints
    if total_saved > 0:
        record_stage_event(
            stage="prompt_normalizer",
            tool_name="_execute_single_task",
            model="normalizer",
            raw_tokens_avoided=total_saved,
            returned_tokens=0,
            detail=goal[:120],
        )
    resolved_refs = await resolve_reference_files(reference_files, cwd)
    reference_files = resolved_refs if (reference_files is not None or resolved_refs) else None

    if doc_query and cfg.firecrawl_api_key:
        web_res = await run_smart_web_research(cfg, query=doc_query, limit=3, focus=goal[:180])
        if web_res.get("status") == "OK" and web_res.get("distilled_brief"):
            doc_block = f"[FRESH DOCS VIA FIRECRAWL ({doc_query})]:\n{web_res['distilled_brief']}"
            constraints = f"{constraints}\n\n{doc_block}" if constraints else doc_block

    # Gather lightweight AST/line metadata for routing without polluting main model context
    files_meta: list[dict[str, Any]] = []
    resolved_lock_keys: list[str] = []
    for tf in target_files:
        sk = extract_smart_skeleton(tf, focus_symbols=focus_symbols, max_lines=90, cwd=cwd)
        files_meta.append(sk)
        resolved_lock_keys.append(str(sk.get("path", tf)).lower())

    if force_tier in ("ernie_flash", "deepseek_flash", "antigravity_subagent", "escalate_architect"):
        route_info = {
            "router_source": "forced_override",
            "tier": force_tier,
            "confidence": 1.0,
            "complexity_score": 1,
            "patch_safe_prob": 1.0,
            "recommended_subagent_model": "pro",
            "reason": f"Explicitly forced to {force_tier}",
        }
    else:
        route_info = await decide_task_route(cfg, goal, files_meta, constraints)

    chosen_tier = route_info["tier"]

    if chosen_tier == "escalate_architect":
        TELEMETRY.tasks_escalated_to_architect += 1
        return {
            "status": "ESCALATE_ARCHITECT",
            "route_info": route_info,
            "message": "Task requires top-level Neon/Carbon architectural decision or user clarification before editing.",
            "target_skeletons": [
                {"path": m.get("path"), "lines": m.get("line_count"), "symbols": m.get("symbols", [])[:15]}
                for m in files_meta
            ],
        }

    if chosen_tier == "antigravity_subagent":
        return build_native_subagent_pack(
            goal=goal,
            target_files=target_files,
            reference_files=reference_files,
            focus_symbols=focus_symbols,
            constraints=constraints,
            verify_cmd=verify_cmd,
            cwd=cwd,
            recommended_model=route_info.get("recommended_subagent_model", "pro"),
            escalation_reason=route_info.get("reason", "Routed to native Antigravity subagent"),
        )

    # Acquire sorted per-file locks so parallel tasks never collide on disk
    unique_locks = [_FILE_LOCKS[k] for k in sorted(set(resolved_lock_keys))]
    for lk in unique_locks:
        await lk.acquire()
    try:
        if chosen_tier == "ernie_flash":
            return await execute_with_ernie_then_deepseek(
                cfg=cfg,
                goal=goal,
                target_files=target_files,
                reference_files=reference_files,
                focus_symbols=focus_symbols,
                constraints=constraints,
                verify_cmd=verify_cmd,
                cwd=cwd,
                route_info=route_info,
            )
        return await execute_with_deepseek(
            cfg=cfg,
            goal=goal,
            target_files=target_files,
            reference_files=reference_files,
            focus_symbols=focus_symbols,
            constraints=constraints,
            verify_cmd=verify_cmd,
            cwd=cwd,
            route_info=route_info,
        )
    finally:
        for lk in reversed(unique_locks):
            lk.release()


@mcp.tool(
    description=(
        "Analyze task complexity via Jev and execute code changes via EVREN DeepSeek Flash (or fast ERNIE vanguard) "
        "with AST syntax checks, `verify_cmd`, Jev diff validation, optional `doc_query` (Firecrawl fresh docs), "
        "and atomic rollback. If too complex, returns a pre-sliced `DELEGATE_NATIVE_SUBAGENT` prompt."
    ),
    structured_output=False,
)
async def route_and_execute(
    goal: str,
    target_files: list[str],
    reference_files: list[str] | None = None,
    focus_symbols: list[str] | None = None,
    constraints: str | None = None,
    verify_cmd: str | None = None,
    cwd: str | None = None,
    force_tier: str = "auto",
    doc_query: str | None = None,
) -> str:
    res = await _execute_single_task(
        goal=goal,
        target_files=target_files,
        reference_files=reference_files,
        focus_symbols=focus_symbols,
        constraints=constraints,
        verify_cmd=verify_cmd,
        cwd=cwd,
        force_tier=force_tier,
        doc_query=doc_query,
    )
    return _compact_json(res)


@mcp.tool(
    description=(
        "Execute multiple independent coding tasks in parallel (`asyncio.gather`) with per-file locking. "
        "Each item in `tasks` accepts: {goal, target_files, reference_files?, focus_symbols?, constraints?, verify_cmd?, force_tier?, doc_query?}."
    ),
    structured_output=False,
)
async def delegate_parallel(
    tasks: list[dict[str, Any]],
    cwd: str | None = None,
) -> str:
    if not tasks:
        return _compact_json({"results": []})

    running_tasks = [
        asyncio.create_task(
            _execute_single_task(
                goal=str(t.get("goal", "")),
                target_files=list(t.get("target_files") or []),
                reference_files=t.get("reference_files"),
                focus_symbols=t.get("focus_symbols"),
                constraints=t.get("constraints"),
                verify_cmd=t.get("verify_cmd"),
                cwd=t.get("cwd") or cwd,
                force_tier=str(t.get("force_tier", "auto")),
                doc_query=t.get("doc_query"),
            )
        )
        for t in tasks[:8]
    ]
    try:
        results = await asyncio.gather(*running_tasks, return_exceptions=True)
    except BaseException:
        for rt in running_tasks:
            rt.cancel()
        raise

    formatted: list[Any] = []
    for idx, r in enumerate(results):
        if isinstance(r, BaseException):
            formatted.append({"task_index": idx, "status": "ERROR", "error": f"{type(r).__name__}: {r}"})
        elif isinstance(r, dict):
            formatted.append({"task_index": idx, **r})
        else:
            formatted.append({"task_index": idx, "status": "ERROR", "error": f"Unexpected result: {r!r}"})
    return _compact_json({"total_tasks": len(formatted), "results": formatted})


@mcp.tool(
    description=(
        "Run 1..12 test, build, or linter commands in `cwd` while swallowing verbose stdout on success "
        "(returns 1-line PASS, or distilled error lines on failure). Supports single `command` or batch `commands` "
        "with race-condition-safe `concurrency` (1..4), `fail_fast`, and `ci_env`."
    ),
    structured_output=False,
)
async def silent_verify(
    command: str | None = None,
    commands: list[str] | None = None,
    cwd: str | None = None,
    concurrency: int = 1,
    fail_fast: bool = False,
    timeout_sec: float = 60.0,
    ci_env: bool = True,
) -> str:
    if commands is not None:
        batch_cmds = list(commands)
        if command and command.strip():
            batch_cmds.insert(0, command.strip())
        res = await run_silent_verify_batch(
            commands=batch_cmds,
            cwd=cwd,
            concurrency=concurrency,
            fail_fast=fail_fast,
            timeout_sec=timeout_sec,
            ci_env=ci_env,
        )
        out_str = _compact_json(res)
        raw_tok = max(1, res.get("raw_chars", 0) // 4)
        ret_tok = estimate_tokens(out_str)
        TELEMETRY.raw_context_tokens_seen += max(0, raw_tok - ret_tok)
        turns_saved = max(0, int(res.get("total", 0)) - 1)
        record_stage_event(
            stage="silent_verify",
            tool_name="silent_verify",
            model="local-shell (batch 0-token)",
            raw_tokens_avoided=raw_tok,
            returned_tokens=ret_tok,
            duration_ms=int(float(res.get("elapsed_sec", 0.0)) * 1000),
            status="ok" if res.get("passed") else "fail",
            detail=f"{res.get('summary', '')} | turns_saved_est={turns_saved}",
        )
        return out_str

    if not command or not command.strip():
        return _compact_json({"passed": False, "error": "Provide `command` or `commands`."})

    res = await run_silent_verify(command=command, cwd=cwd, timeout_sec=timeout_sec, ci_env=ci_env)
    out_str = _compact_json(res)
    raw_tok = max(1, res.get("raw_chars", 0) // 4)
    ret_tok = estimate_tokens(out_str)
    TELEMETRY.raw_context_tokens_seen += max(0, raw_tok - ret_tok)
    record_stage_event(
        stage="silent_verify",
        tool_name="silent_verify",
        model="local-shell (0-token)",
        raw_tokens_avoided=raw_tok,
        returned_tokens=ret_tok,
        duration_ms=int(float(res.get("elapsed_sec", 0.0)) * 1000),
        status="ok" if res.get("passed") else "fail",
        detail=res.get("summary", ""),
    )
    return out_str


@mcp.tool(
    description=(
        "Single-call token-saving Git/GitHub tool: blocks secrets/.env, excludes noisy lock diffs, "
        "auto-generates Conventional Commit & PR text via free ERNIE/v4-flash, and runs inspect|commit|push|pr."
    ),
    structured_output=False,
)
async def smart_git_ship(
    repo_path: str,
    action: str = "inspect",
    files: list[str] | None = None,
    message: str | None = None,
    branch: str | None = None,
    base_branch: str | None = None,
) -> str:
    cfg = load_config()
    res = await run_smart_git_ship(
        cfg=cfg,
        repo_path=repo_path,
        action=action,
        files=files,
        message=message,
        branch=branch,
        base_branch=base_branch,
    )
    return _compact_json(res)


@mcp.tool(
    description=(
        "Compress any stack trace or error log: extracts failing file:line frames, slices exact Tree-sitter AST scopes, "
        "and diagnoses the root cause via free ERNIE/v4-flash without dumping raw files into architect context."
    ),
    structured_output=False,
)
async def smart_debug_trace(
    error_log: str,
    cwd: str | None = None,
    analyze_root_cause: bool = True,
) -> str:
    cfg = load_config()
    res = await run_smart_debug_trace(
        cfg=cfg,
        error_log=error_log,
        cwd=cwd,
        analyze_root_cause=analyze_root_cause,
    )
    return _compact_json(res)


import os


async def _serve_stdio() -> None:
    await mcp.run_stdio_async()
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    # Exit cleanly once stdio_server() has closed and flushed all streams so
    # abandoned urllib worker threads cannot block asyncio's shutdown_default_executor()
    # and trigger a Windows TerminateProcess(..., 1) ("exit status 1") on restart.
    os._exit(0)


def _main() -> None:
    parser = argparse.ArgumentParser(description="Smart Multi-Model Orchestrator MCP Server")
    parser.add_argument("--mode", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()

    try:
        if args.mode == "http":
            async def _serve_http() -> None:
                await mcp.run_streamable_http_async(
                    host=args.host,
                    port=args.port,
                    streamable_http_path="/mcp",
                )

            anyio.run(_serve_http)
        else:
            anyio.run(_serve_stdio)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    _main()
