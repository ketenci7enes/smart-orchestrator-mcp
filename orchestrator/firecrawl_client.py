"""Firecrawl v2 Web Search/Scrape + Free ERNIE-5.5-Flash Distiller."""

from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request
from typing import Any

from .config import TELEMETRY, OrchestratorConfig, estimate_tokens
from .deepseek_worker import call_evren_deepseek, call_openrouter_ernie
from .telemetry_db import record_stage_event

STATIC_WEB_DISTILL_PROMPT = """You are a senior technical documentation distiller.
Extract ONLY actionable engineering facts from the scraped web content:
- Exact API endpoints, SDK method signatures, parameter names, and model/config IDs
- Minimal working code snippet(s) if present
- Critical caveats, breaking changes, or rate limits
Keep the response under 350 words in crisp bullet points. Omit marketing fluff and navigation noise."""


def _firecrawl_post_sync(
    url: str,
    api_key: str,
    payload: dict[str, Any],
    timeout: float,
) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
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


def _extract_firecrawl_items(mode: str, data: dict[str, Any]) -> list[dict[str, str]]:
    """Normalize Firecrawl /v2/scrape and /v2/search responses into [{title, url, markdown}]."""
    items: list[dict[str, str]] = []
    if mode == "scrape":
        inner = data.get("data", data)
        if isinstance(inner, dict):
            meta = inner.get("metadata", {}) if isinstance(inner.get("metadata"), dict) else {}
            md = inner.get("markdown") or inner.get("content") or ""
            if md:
                items.append(
                    {
                        "title": str(meta.get("title") or ""),
                        "url": str(meta.get("sourceURL") or meta.get("url") or ""),
                        "markdown": str(md),
                    }
                )
        return items

    # search mode
    raw_data = data.get("data", [])
    if isinstance(raw_data, dict):
        raw_list = raw_data.get("web") or raw_data.get("results") or []
    elif isinstance(raw_data, list):
        raw_list = raw_data
    else:
        raw_list = []

    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        md = entry.get("markdown") or entry.get("description") or entry.get("snippet") or ""
        if md:
            items.append(
                {
                    "title": str(entry.get("title") or ""),
                    "url": str(entry.get("url") or ""),
                    "markdown": str(md),
                }
            )
    return items


async def run_smart_web_research(
    cfg: OrchestratorConfig,
    query: str | None = None,
    url: str | None = None,
    limit: int = 4,
    focus: str | None = None,
) -> dict[str, Any]:
    """Fetch web search or page via Firecrawl v2 and distill with ERNIE (or DeepSeek fallback)."""
    if not cfg.firecrawl_api_key:
        return {
            "status": "FIRECRAWL_KEY_MISSING",
            "error": (
                "FIRECRAWL_API_KEY is not configured. Add it to "
                "smart-orchestrator-mcp/.env or ~/.gemini/config/mcp_config.json."
            ),
        }
    if not query and not url:
        return {"status": "INVALID_ARGS", "error": "Provide at least `query` or `url`."}

    t0 = time.perf_counter()
    base = cfg.firecrawl_base_url.rstrip("/")

    if url:
        mode = "scrape"
        endpoint = f"{base}/scrape"
        payload: dict[str, Any] = {
            "url": url,
            "formats": ["markdown"],
            "onlyMainContent": True,
        }
    else:
        mode = "search"
        endpoint = f"{base}/search"
        payload = {
            "query": query,
            "limit": max(1, min(8, int(limit))),
            "scrapeOptions": {"formats": ["markdown"], "onlyMainContent": True},
        }

    try:
        status_code, resp_data = await asyncio.to_thread(
            _firecrawl_post_sync,
            endpoint,
            cfg.firecrawl_api_key,
            payload,
            min(45.0, cfg.request_timeout_sec),
        )
    except Exception as exc:
        return {"status": "FIRECRAWL_ERROR", "error": str(exc)}

    if not (200 <= status_code < 300) or resp_data.get("success") is False:
        return {
            "status": "FIRECRAWL_ERROR",
            "http_status": status_code,
            "error": str(resp_data.get("error") or resp_data)[:300],
        }

    items = _extract_firecrawl_items(mode, resp_data)
    if not items:
        return {
            "status": "NO_CONTENT",
            "mode": mode,
            "sources": [],
            "distilled_brief": "No readable markdown content returned by Firecrawl.",
        }

    raw_combined = "\n\n---\n\n".join(
        f"SOURCE: {it['title']} ({it['url']})\n{it['markdown']}" for it in items
    )
    raw_tokens = estimate_tokens(raw_combined)

    # Cap input to distiller at ~80k chars so ERNIE stays fast and clean
    distill_input = raw_combined[:80000]
    user_msg = (
        f"RESEARCH QUERY: {query or url}\n"
        f"SPECIFIC FOCUS: {focus or 'Exact API usage, parameters, and working code examples.'}\n\n"
        f"SCRAPED CONTENT:\n{distill_input}"
    )
    msgs = [
        {"role": "system", "content": STATIC_WEB_DISTILL_PROMPT},
        {"role": "user", "content": user_msg},
    ]

    distiller_model = "deterministic-truncate"
    d_in = 0
    d_out = 0
    distilled_text = ""

    if cfg.openrouter_api_key and cfg.ernie_enabled:
        ok, txt, used_m, usage = await call_openrouter_ernie(cfg, msgs, max_tokens=2400)
        if ok and txt.strip():
            distilled_text = txt.strip()
            distiller_model = used_m
            d_in = usage.get("prompt_tokens", 0)
            d_out = usage.get("completion_tokens", 0)

    if not distilled_text and cfg.evren_api_key:
        ok, txt, used_m, usage = await call_evren_deepseek(cfg, msgs, max_tokens=1000)
        if ok and txt.strip():
            distilled_text = txt.strip()
            distiller_model = used_m
            d_in = usage.get("prompt_tokens", 0)
            d_out = usage.get("completion_tokens", 0)

    if not distilled_text:
        distilled_text = raw_combined[:1800] + ("\n...[truncated]" if len(raw_combined) > 1800 else "")

    result = {
        "status": "OK",
        "mode": mode,
        "distiller_model": distiller_model,
        "sources": [{"title": it["title"], "url": it["url"]} for it in items],
        "distilled_brief": distilled_text,
    }
    ret_tokens = estimate_tokens(json.dumps(result, ensure_ascii=False))
    TELEMETRY.record_architect_saving(raw_combined, distilled_text)
    result["architect_tokens_saved_est"] = max(0, raw_tokens - ret_tokens)

    record_stage_event(
        stage="web_research",
        tool_name="smart_web_research",
        model=f"firecrawl+{distiller_model}",
        input_tokens=d_in,
        output_tokens=d_out,
        raw_tokens_avoided=raw_tokens,
        returned_tokens=ret_tokens,
        duration_ms=int((time.perf_counter() - t0) * 1000),
        status="ok",
        detail=f"{mode}: {(query or url or '')[:90]}",
    )
    return result
