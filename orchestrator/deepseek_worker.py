"""EVREN (SAYZEK) DeepSeek v4.1 Flash Worker & Subagent Context Pack Generator."""

from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .ast_engine import extract_smart_skeleton, read_text_safe
from .cli import build_cli_brief
from .config import TELEMETRY, OrchestratorConfig, estimate_tokens
from .jev_client import verify_diff_with_jev
from .patcher_and_verifier import (
    AtomicPatchTransaction,
    parse_patch_response,
    run_auto_typecheck,
    run_silent_verify,
)
from .repo_intelligence import find_symbol_callers, get_project_architecture_card
from .telemetry_db import record_stage_event

_WORKING_EVREN_MODEL: str | None = None
_MODEL_COOLDOWN: dict[tuple[str, str], float] = {}


def _is_cooled_down(provider: str, model_id: str) -> bool:
    return _MODEL_COOLDOWN.get((provider, model_id), 0.0) > time.time()


def _mark_cooldown(provider: str, model_id: str, status: int, detail: str = "") -> None:
    low = detail.lower()
    if status == 429:
        secs = 3600.0 if ("day" in low or "daily" in low) else 60.0
    elif status in (408, 502, 503, 504) or "timeout" in low:
        secs = 90.0
    elif status in (401, 403, 404):
        secs = 600.0
    else:
        return
    _MODEL_COOLDOWN[(provider, model_id)] = time.time() + secs

# Byte-static system prompt to maximize EVREN / DeepSeek prefix KV-cache hit rate
STATIC_PATCH_SYSTEM_PROMPT = """You are an elite, surgical code implementation engine.
Apply the requested changes with zero side effects, preserving existing code style, types, and imports.

OUTPUT FORMAT RULES (STRICT):
1. Start with a single line:
SUMMARY: <concise 1-sentence explanation of the change>

2. For editing an EXISTING file, output one block per file using EXACT verbatim lines from the source:
<<<< FILE: <exact file path> >>>>
<<<< SEARCH
<exact existing lines to find (include 2-4 surrounding lines so match is unique; NEVER include line numbers like `  12|` or `⋮|`)>
====
<new replacement lines>
>>>> REPLACE
<<<< END_FILE >>>>
(You may put multiple SEARCH/REPLACE blocks inside one FILE block, ordered top-to-bottom.)

3. For creating a BRAND NEW file that does not exist yet:
<<<< NEW_FILE: <exact file path> >>>>
<complete file content without markdown code fences>
<<<< END_FILE >>>>

4. NEVER rewrite an entire existing file unless explicitly asked. NEVER leave `// TODO` or `...` placeholders inside replacement code. Output ONLY `SUMMARY:` and patch blocks."""

STATIC_SUMMARY_SYSTEM_PROMPT = (
    "You are a concise codebase analyst. Given code search snippets, output a compact 4-8 bullet "
    "architectural map with exact `file:line` references answering the query. No fluff."
)

IDENT_RE = re.compile(r"\b[a-zA-Z_][a-zA-Z0-9_]{2,}\b")


def _infer_focus_symbols(goal: str, explicit_symbols: list[str] | None) -> list[str]:
    base = list(explicit_symbols or [])
    stop = {
        "the", "and", "for", "with", "from", "into", "that", "this", "file", "code", "function",
        "method", "class", "update", "fix", "add", "create", "remove", "refactor", "test",
        "olan", "icin", "olarak", "dosya", "fonksiyon", "hata", "ekle", "duzelt", "guncelle",
    }
    for tok in IDENT_RE.findall(goal):
        if tok.lower() not in stop and tok not in base:
            base.append(tok)
    return base[:20]


def _build_worker_file_context(
    target_files: list[str],
    reference_files: list[str] | None,
    goal: str,
    focus_symbols: list[str] | None,
    cwd: str | None,
) -> tuple[str, str]:
    """
    Build clean edit context for DeepSeek (and raw baseline for token-saving telemetry).
    - Existing files <= 360 lines: verbatim clean source so SEARCH blocks match 100%.
    - Existing files > 360 lines: AST skeleton with inferred + explicit focus_symbols expanded.
    """
    inferred = _infer_focus_symbols(goal, focus_symbols)
    sections: list[str] = []
    raw_accum: list[str] = []

    # A3: Inject mtime-cached project architecture card (0 LLM tokens)
    arch_card = get_project_architecture_card(target_files=target_files, cwd=cwd)
    if arch_card:
        sections.append(f"=== PROJECT ARCHITECTURE CARD (CACHED) ===\n{arch_card}")

    for tf in target_files:
        info = read_text_safe(tf, cwd=cwd)
        if not info.exists:
            sections.append(f"=== TARGET FILE (NEW - DOES NOT EXIST YET): {info.path} ===\n[Create using NEW_FILE block]")
            continue
        if info.error:
            sections.append(f"=== TARGET FILE (UNREADABLE): {info.path} ===\nError: {info.error}")
            continue

        raw_accum.append(info.text)
        if info.line_count <= 360:
            sections.append(
                f"=== TARGET FILE (EXISTING, {info.line_count} lines): {info.path} ===\n{info.text}"
            )
        else:
            skel = extract_smart_skeleton(
                info.path,
                focus_symbols=inferred,
                max_lines=320,
                cwd=cwd,
            )
            sections.append(
                f"=== TARGET FILE (AST SKELETON, {info.line_count} lines; strip `NNNN| ` prefixes in SEARCH): {info.path} ===\n"
                f"{skel['skeleton']}"
            )

    for rf in (reference_files or [])[:6]:
        r_info = read_text_safe(rf, cwd=cwd)
        if r_info.exists and not r_info.error:
            raw_accum.append(r_info.text)
            skel = extract_smart_skeleton(r_info.path, focus_symbols=inferred, max_lines=160, cwd=cwd)
            sections.append(f"=== READ-ONLY REFERENCE SKELETON: {r_info.path} ===\n{skel['skeleton']}")

    # A1: Inject zero-token Caller / Blast Radius references from sibling files
    callers_brief = find_symbol_callers(target_files=target_files, focus_symbols=inferred, cwd=cwd)
    if callers_brief:
        sections.append(
            "=== CALLER / BLAST RADIUS (READ-ONLY — DO NOT BREAK THESE CALL SITES) ===\n"
            + callers_brief
        )

    return "\n\n".join(sections), "\n".join(raw_accum)


def _evren_chat_sync(
    url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    timeout: float,
) -> tuple[int, dict[str, Any]]:
    """Call OpenAI-compatible chat endpoint using SSE streaming with per-chunk idle timeout (0 extra tokens)."""
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.0,
        "max_tokens": max_tokens,
        "stream": True,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    # Dual protection (0 extra tokens):
    # 1) idle_timeout (max 18s): fast-abort if no bytes arrive.
    # 2) total_timeout (max 45s): cap slow-drizzling streams so fast NVIDIA/Gemini failover runs in time.
    total_timeout = max(10.0, min(timeout, 45.0))
    idle_timeout = max(8.0, min(total_timeout, 18.0))
    stream_deadline = time.monotonic() + total_timeout
    chunks_received = 0
    content_parts: list[str] = []
    finish_reason: str | None = None
    usage_obj: dict[str, Any] = {}
    try:
        with urllib.request.urlopen(req, timeout=idle_timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" not in ctype:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, json.loads(raw) if raw else {}

            while True:
                if time.monotonic() > stream_deadline:
                    raise TimeoutError(
                        f"Stream exceeded {total_timeout:.0f}s model cap after {chunks_received} chunks"
                    )
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or line.startswith(":"):
                    continue
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        evt = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    chunks_received += 1
                    if isinstance(evt.get("usage"), dict):
                        usage_obj = evt["usage"]
                    choices = evt.get("choices") or []
                    if choices:
                        c0 = choices[0]
                        if c0.get("finish_reason"):
                            finish_reason = c0["finish_reason"]
                        delta = c0.get("delta") or {}
                        piece = delta.get("content")
                        if isinstance(piece, str) and piece:
                            content_parts.append(piece)

            return resp.status, {
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "".join(content_parts)},
                        "finish_reason": finish_reason or "stop",
                    }
                ],
                "usage": usage_obj,
                "_stream_chunks": chunks_received,
            }
    except TimeoutError as exc:
        if chunks_received > 0:
            raise TimeoutError(f"Stream stalled after {chunks_received} chunks ({idle_timeout:.0f}s idle): {exc}") from exc
        raise TimeoutError(f"No response bytes received within {idle_timeout:.0f}s: {exc}") from exc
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


_NON_CODE_MODEL_TOKENS = ("ocr", "embedding", "rerank", "asr", "vox", "guard", "tts", "whisper", "clef", "laya")


def _discover_evren_model_sync(base_url: str, api_key: str, timeout: float = 8.0) -> str | None:
    models_url = base_url.rstrip("/") + "/models"
    req = urllib.request.Request(
        models_url,
        headers={"Authorization": f"Bearer {api_key}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            items = data.get("data", []) if isinstance(data, dict) else []
            ids = [
                str(it.get("id", ""))
                for it in items
                if isinstance(it, dict)
                and it.get("id")
                and it.get("task", "chat") not in ("ocr", "embedding", "rerank", "asr", "tts", "moderation")
                and not any(tok in str(it.get("id", "")).lower() for tok in _NON_CODE_MODEL_TOKENS)
            ]
            for preferred in ("deepseek-v4.1-flash", "qwen3.8-flash", "glm-5", "gemma-4"):
                for mid in ids:
                    if preferred in mid.lower():
                        return mid
            return ids[0] if ids else None
    except Exception:
        return None


async def call_evren_deepseek(
    cfg: OrchestratorConfig,
    messages: list[dict[str, str]],
    max_tokens: int = 8192,
    prefer_fast: bool = False,
    deadline_monotonic: float | None = None,
) -> tuple[bool, str, str, dict[str, int]]:
    """Call EVREN (SAYZEK) DeepSeek API with cooldown tracking, length-truncation guard, and failover."""
    global _WORKING_EVREN_MODEL

    if not cfg.evren_api_key:
        return False, "", "EVREN_API_KEY is not configured.", {"prompt_tokens": 0, "completion_tokens": 0}

    budget_deadline = deadline_monotonic or (time.monotonic() + 120.0)
    chat_url = cfg.evren_base_url.rstrip("/") + "/chat/completions"
    if prefer_fast:
        candidates = [cfg.evren_fast_model] + [m for m in cfg.evren_fallback_models if m != cfg.evren_fast_model]
    elif _WORKING_EVREN_MODEL:
        candidates = [_WORKING_EVREN_MODEL] + [m for m in cfg.evren_fallback_models if m != _WORKING_EVREN_MODEL]
    else:
        candidates = list(cfg.evren_fallback_models)

    last_err = ""
    for model_id in candidates:
        remaining = budget_deadline - time.monotonic()
        if remaining <= 6.0:
            last_err = f"{last_err} | Stopped failover early to respect MCP tool timeout budget".strip(" |")
            break
        if not model_id or _is_cooled_down("evren", model_id):
            continue
        try:
            status, data = await asyncio.to_thread(
                _evren_chat_sync,
                chat_url,
                cfg.evren_api_key,
                model_id,
                messages,
                max_tokens,
                min(cfg.request_timeout_sec, max(6.0, remaining - 2.0)),
            )
            if 200 <= status < 300 and "choices" in data and data["choices"]:
                choice0 = data["choices"][0]
                if choice0.get("finish_reason") == "length":
                    last_err = f"Output truncated (finish_reason=length) on {model_id}"
                    continue
                _WORKING_EVREN_MODEL = model_id
                content = choice0.get("message", {}).get("content", "") or ""
                content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
                if not content:
                    last_err = f"Empty response from {model_id}"
                    continue
                usage = data.get("usage", {})
                p_tok = int(usage.get("prompt_tokens", 0) or estimate_tokens(json.dumps(messages)))
                c_tok = int(usage.get("completion_tokens", 0) or estimate_tokens(content))
                TELEMETRY.deepseek_calls += 1
                TELEMETRY.deepseek_prompt_tokens += p_tok
                TELEMETRY.deepseek_completion_tokens += c_tok
                return True, content, model_id, {"prompt_tokens": p_tok, "completion_tokens": c_tok}

            last_err = f"HTTP {status} ({model_id}): {str(data)[:220]}"
            _mark_cooldown("evren", model_id, status, last_err)
            if status in (401, 403):
                return False, "", last_err, {"prompt_tokens": 0, "completion_tokens": 0}
        except Exception as exc:
            last_err = f"Connection error ({model_id}): {exc}"
            _mark_cooldown("evren", model_id, 504, last_err)
            continue

    # Skip slow secondary EVREN model discovery when fast NVIDIA/Gemini fallbacks are configured
    if not (cfg.nvidia_api_keys or cfg.gemini_api_key) and (budget_deadline - time.monotonic()) > 10.0:
        discovered = await asyncio.to_thread(_discover_evren_model_sync, cfg.evren_base_url, cfg.evren_api_key)
    else:
        discovered = None
    if discovered and discovered not in candidates and not _is_cooled_down("evren", discovered):
        try:
            status, data = await asyncio.to_thread(
                _evren_chat_sync,
                chat_url,
                cfg.evren_api_key,
                discovered,
                messages,
                max_tokens,
                min(cfg.request_timeout_sec, max(6.0, budget_deadline - time.monotonic() - 2.0)),
            )
            if 200 <= status < 300 and "choices" in data and data["choices"]:
                choice0 = data["choices"][0]
                if choice0.get("finish_reason") != "length":
                    _WORKING_EVREN_MODEL = discovered
                    content = choice0.get("message", {}).get("content", "") or ""
                    content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
                    usage = data.get("usage", {})
                    p_tok = int(usage.get("prompt_tokens", 0) or estimate_tokens(json.dumps(messages)))
                    c_tok = int(usage.get("completion_tokens", 0) or estimate_tokens(content))
                    TELEMETRY.deepseek_calls += 1
                    TELEMETRY.deepseek_prompt_tokens += p_tok
                    TELEMETRY.deepseek_completion_tokens += c_tok
                    return True, content, discovered, {"prompt_tokens": p_tok, "completion_tokens": c_tok}
        except Exception as exc:
            last_err = f"Discovered model `{discovered}` failed: {exc}"

    # Ultimate external failover: NVIDIA NIM -> External Gemini Flash
    if cfg.nvidia_api_keys and (budget_deadline - time.monotonic()) > 8.0:
        nv_ok, nv_content, nv_model, nv_usage = await call_nvidia_nim(
            cfg,
            messages,
            max_tokens=max_tokens,
            prefer_fast=prefer_fast,
            deadline_monotonic=budget_deadline,
        )
        if nv_ok:
            return True, nv_content, f"nvidia/{nv_model}" if not nv_model.startswith("nvidia/") else nv_model, nv_usage
        last_err = f"{last_err} | NVIDIA NIM fallback: {nv_content}".strip(" |")

    if cfg.gemini_api_key and (budget_deadline - time.monotonic()) > 8.0:
        gm_ok, gm_content, gm_model, gm_usage = await call_gemini_flash(
            cfg,
            messages,
            max_tokens=max_tokens,
            deadline_monotonic=budget_deadline,
        )
        if gm_ok:
            return True, gm_content, f"google/{gm_model}", gm_usage
        last_err = f"{last_err} | Gemini Flash fallback: {gm_content}".strip(" |")

    return False, "", last_err or "Unknown EVREN/NVIDIA/Gemini API failure", {"prompt_tokens": 0, "completion_tokens": 0}


async def call_gemini_flash(
    cfg: OrchestratorConfig,
    messages: list[dict[str, str]],
    max_tokens: int = 8192,
    deadline_monotonic: float | None = None,
) -> tuple[bool, str, str, dict[str, int]]:
    """Call external Google Gemini models in priority order (protects Antigravity /limit)."""
    if not cfg.gemini_api_key:
        return False, "GEMINI_API_KEY is not configured.", "", {"prompt_tokens": 0, "completion_tokens": 0}

    budget_deadline = deadline_monotonic or (time.monotonic() + 75.0)
    chat_url = cfg.gemini_base_url.rstrip("/") + "/chat/completions"
    models_order = list(cfg.gemini_models or [cfg.gemini_model])
    last_err = ""

    for model_id in models_order:
        remaining = budget_deadline - time.monotonic()
        if remaining <= 6.0:
            break
        if not model_id or _is_cooled_down("gemini", model_id):
            continue
        try:
            status, data = await asyncio.to_thread(
                _evren_chat_sync,
                chat_url,
                cfg.gemini_api_key,
                model_id,
                messages,
                max_tokens,
                min(45.0, cfg.request_timeout_sec, max(10.0, remaining - 2.0)),
            )
            if 200 <= status < 300 and "choices" in data and data["choices"]:
                choice0 = data["choices"][0]
                if choice0.get("finish_reason") == "length":
                    last_err = f"Gemini output truncated (length) on {model_id}"
                    continue
                content = choice0.get("message", {}).get("content", "") or ""
                content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
                if not content:
                    last_err = f"Empty response from {model_id}"
                    continue
                usage = data.get("usage", {})
                p_tok = int(usage.get("prompt_tokens", 0) or estimate_tokens(json.dumps(messages)))
                c_tok = int(usage.get("completion_tokens", 0) or estimate_tokens(content))
                return True, content, model_id, {"prompt_tokens": p_tok, "completion_tokens": c_tok}

            last_err = f"HTTP {status} ({model_id}): {str(data)[:180]}"
            _mark_cooldown("gemini", model_id, status, last_err)
            if status in (401, 403):
                return False, last_err, "", {"prompt_tokens": 0, "completion_tokens": 0}
        except Exception as exc:
            last_err = f"Gemini connection error ({model_id}): {exc}"
            _mark_cooldown("gemini", model_id, 504, last_err)
            continue

    return False, last_err or "All Gemini models failed", "", {"prompt_tokens": 0, "completion_tokens": 0}


async def call_nvidia_nim(
    cfg: OrchestratorConfig,
    messages: list[dict[str, str]],
    max_tokens: int = 8192,
    prefer_fast: bool = False,
    deadline_monotonic: float | None = None,
) -> tuple[bool, str, str, dict[str, int]]:
    """Call NVIDIA NIM free-tier models (nemotron-3-ultra-550b-a55b / poolside/laguna-xs-2.1) with key rotation."""
    if not cfg.nvidia_api_keys:
        return False, "NVIDIA_API_KEY is not configured.", "", {"prompt_tokens": 0, "completion_tokens": 0}

    budget_deadline = deadline_monotonic or (time.monotonic() + 75.0)
    chat_url = cfg.nvidia_base_url.rstrip("/") + "/chat/completions"
    if prefer_fast:
        models_order = [cfg.nvidia_fast_model] + [m for m in cfg.nvidia_models if m != cfg.nvidia_fast_model]
    else:
        models_order = [m for m in cfg.nvidia_models if "nemotron" in m.lower()] + [
            m for m in cfg.nvidia_models if "nemotron" not in m.lower()
        ]

    last_err = ""
    for model_id in models_order:
        remaining = budget_deadline - time.monotonic()
        if remaining <= 6.0:
            break
        if not model_id or _is_cooled_down("nvidia", model_id):
            continue
        for key_idx, api_key in enumerate(cfg.nvidia_api_keys):
            remaining = budget_deadline - time.monotonic()
            if remaining <= 6.0:
                break
            try:
                status, data = await asyncio.to_thread(
                    _evren_chat_sync,
                    chat_url,
                    api_key,
                    model_id,
                    messages,
                    max_tokens,
                    min(45.0, cfg.request_timeout_sec, max(6.0, remaining - 2.0)),
                )
                if 200 <= status < 300 and "choices" in data and data["choices"]:
                    choice0 = data["choices"][0]
                    if choice0.get("finish_reason") == "length":
                        last_err = f"NVIDIA output truncated (length) on {model_id}"
                        break
                    content = choice0.get("message", {}).get("content", "") or ""
                    content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
                    if not content:
                        last_err = f"Empty response from {model_id}"
                        break
                    usage = data.get("usage", {})
                    p_tok = int(usage.get("prompt_tokens", 0) or estimate_tokens(json.dumps(messages)))
                    c_tok = int(usage.get("completion_tokens", 0) or estimate_tokens(content))
                    return True, content, model_id, {"prompt_tokens": p_tok, "completion_tokens": c_tok}

                last_err = f"HTTP {status} ({model_id}, key#{key_idx + 1}): {str(data)[:180]}"
                if status == 429:
                    continue  # Try next NVIDIA_API_KEY_1/2/3 before cooling down model
                _mark_cooldown("nvidia", model_id, status, last_err)
                break
            except Exception as exc:
                last_err = f"NVIDIA connection error ({model_id}): {exc}"
                _mark_cooldown("nvidia", model_id, 504, last_err)
                break

    return False, last_err or "All NVIDIA NIM candidates failed", "", {"prompt_tokens": 0, "completion_tokens": 0}


async def call_openrouter_ernie(
    cfg: OrchestratorConfig,
    messages: list[dict[str, str]],
    max_tokens: int = 4096,
) -> tuple[bool, str, str, dict[str, int]]:
    """Call OpenRouter Baidu ERNIE-5.5-Flash-Preview (free) with cooldown & length-truncation guard."""
    if not cfg.openrouter_api_key or not cfg.ernie_enabled:
        return False, "", "ERNIE fast tier disabled or OPENROUTER_API_KEY missing.", {"prompt_tokens": 0, "completion_tokens": 0}
    if _is_cooled_down("openrouter", cfg.ernie_model):
        return False, "", f"ERNIE ({cfg.ernie_model}) in cooldown.", {"prompt_tokens": 0, "completion_tokens": 0}

    # Clamp max_tokens for muse-ember models to reserve space for reasoning tokens
    effective_max_tokens = max(max_tokens, 2400) if "muse-ember" in cfg.ernie_model.lower() else max_tokens

    try:
        status, data = await asyncio.to_thread(
            _evren_chat_sync,
            cfg.openrouter_chat_url,
            cfg.openrouter_api_key,
            cfg.ernie_model,
            messages,
            effective_max_tokens,
            min(35.0, cfg.request_timeout_sec),
        )
        if 200 <= status < 300 and "choices" in data and data["choices"]:
            choice0 = data["choices"][0]
            if choice0.get("finish_reason") == "length":
                return False, "", f"ERNIE output truncated (finish_reason=length)", {"prompt_tokens": 0, "completion_tokens": 0}
            content = choice0.get("message", {}).get("content", "") or ""
            content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
            if not content:
                return False, "", "Empty response from ERNIE", {"prompt_tokens": 0, "completion_tokens": 0}
            usage = data.get("usage", {})
            p_tok = int(usage.get("prompt_tokens", 0) or estimate_tokens(json.dumps(messages)))
            c_tok = int(usage.get("completion_tokens", 0) or estimate_tokens(content))
            return True, content, cfg.ernie_model, {"prompt_tokens": p_tok, "completion_tokens": c_tok}
        err_msg = f"HTTP {status} ({cfg.ernie_model}): {str(data)[:180]}"
        _mark_cooldown("openrouter", cfg.ernie_model, status, err_msg)
        return False, "", err_msg, {"prompt_tokens": 0, "completion_tokens": 0}
    except Exception as exc:
        _mark_cooldown("openrouter", cfg.ernie_model, 504, str(exc))
        return False, "", f"ERNIE connection error: {exc}", {"prompt_tokens": 0, "completion_tokens": 0}


async def _explain_jev_rejection(
    cfg: OrchestratorConfig,
    goal: str,
    constraints: str | None,
    diff_text: str,
) -> str:
    """Called ONLY when Jev rejects a diff so retry #2 receives a concrete 1-sentence reason."""
    msgs = [
        {
            "role": "system",
            "content": "You are a terse code reviewer. In 1-2 sentences, state the exact missing requirement or bug in the diff.",
        },
        {
            "role": "user",
            "content": f"GOAL: {goal[:400]}\nCONSTRAINTS: {(constraints or 'None')[:200]}\nDIFF:\n{diff_text[:3000]}",
        },
    ]
    if cfg.evren_api_key:
        ok, txt, _, _ = await call_evren_deepseek(cfg, msgs, max_tokens=160, prefer_fast=True)
        if ok and txt.strip():
            return txt.strip()
    if cfg.openrouter_api_key and cfg.ernie_enabled:
        ok, txt, _, _ = await call_openrouter_ernie(cfg, msgs, max_tokens=160)
        if ok and txt.strip():
            return txt.strip()
    return "Ensure every requirement in GOAL & CONSTRAINTS is completely implemented without regressions."


async def summarize_snippets_fast(
    cfg: OrchestratorConfig,
    query: str,
    joined_snippets: str,
) -> tuple[str | None, str, dict[str, int]]:
    """Use free fast ERNIE first for read-only codebase summarization; fall back to fast EVREN model if rate-limited."""
    msgs = [
        {"role": "system", "content": STATIC_SUMMARY_SYSTEM_PROMPT},
        {"role": "user", "content": f"QUERY: {query}\n\nSNIPPETS:\n{joined_snippets}"},
    ]
    if cfg.openrouter_api_key and cfg.ernie_enabled:
        ok, txt, model_used, usage = await call_openrouter_ernie(cfg, msgs, max_tokens=900)
        if ok and txt.strip():
            return txt, model_used, usage
    if cfg.evren_api_key:
        ok, txt, model_used, usage = await call_evren_deepseek(cfg, msgs, max_tokens=700, prefer_fast=True)
        if ok and txt.strip():
            return txt, model_used, usage
    return None, "none", {"prompt_tokens": 0, "completion_tokens": 0}


def _extract_summary_line(response_text: str) -> str:
    for ln in response_text.splitlines()[:6]:
        if ln.upper().startswith("SUMMARY:"):
            return ln.split(":", 1)[1].strip()
    return "Applied requested changes via DeepSeek Flash."


def build_native_subagent_pack(
    goal: str,
    target_files: list[str],
    reference_files: list[str] | None,
    focus_symbols: list[str] | None,
    constraints: str | None,
    verify_cmd: str | None,
    cwd: str | None,
    recommended_model: str,
    escalation_reason: str,
) -> dict[str, Any]:
    """Create a compressed, ready-to-dispatch prompt for Antigravity's native `invoke_subagent`."""
    inferred = _infer_focus_symbols(goal, focus_symbols)
    skel_blocks: list[str] = []
    for fp in (target_files + (reference_files or []))[:6]:
        sk = extract_smart_skeleton(fp, focus_symbols=inferred, max_lines=140, cwd=cwd)
        if sk.get("exists") and sk.get("skeleton"):
            skel_blocks.append(f"File `{sk['path']}` ({sk['line_count']} lines):\n```\n{sk['skeleton']}\n```")
        else:
            resolved = str((Path(cwd) / fp).resolve()) if cwd and not Path(fp).is_absolute() else str(Path(fp).expanduser())
            skel_blocks.append(f"File `{resolved}` (new or not yet created)")

    prompt_parts = [
        f"## Task Goal\n{goal}",
        f"## Target Files\n" + "\n".join(f"- `{f}`" for f in target_files),
    ]
    if constraints:
        prompt_parts.append(f"## Constraints & Schema\n{constraints}")
    if cwd:
        prompt_parts.append(f"## Working Directory\n`{cwd}`")
    if verify_cmd:
        prompt_parts.append(f"## Required Verification Command\nRun `{verify_cmd}` and ensure it passes before finishing.")
    if skel_blocks:
        prompt_parts.append("## Pre-Sliced AST Context (Read full sections only where needed)\n" + "\n\n".join(skel_blocks))
    prompt_parts.append(build_cli_brief(cwd=cwd))

    TELEMETRY.tasks_delegated_to_subagent += 1
    packed_prompt = "\n\n".join(prompt_parts)
    raw_avoided = sum(
        estimate_tokens(read_text_safe(fp, cwd=cwd).text)
        for fp in (target_files + (reference_files or []))[:6]
        if read_text_safe(fp, cwd=cwd).exists
    )
    record_stage_event(
        stage="subagent_handoff",
        tool_name="route_and_execute",
        model=f"antigravity-subagent ({recommended_model})",
        raw_tokens_avoided=raw_avoided,
        returned_tokens=estimate_tokens(packed_prompt),
        status="handoff",
        detail=escalation_reason[:180],
    )
    return {
        "status": "DELEGATE_NATIVE_SUBAGENT",
        "reason": escalation_reason,
        "recommended_subagent_call": {
            "TypeName": "self",
            "Role": "Implementation Worker",
            "Model": recommended_model,  # "pro" or "flash"
            "Prompt": packed_prompt,
        },
    }


async def execute_with_deepseek(
    cfg: OrchestratorConfig,
    goal: str,
    target_files: list[str],
    reference_files: list[str] | None,
    focus_symbols: list[str] | None,
    constraints: str | None,
    verify_cmd: str | None,
    cwd: str | None,
    route_info: dict[str, Any],
) -> dict[str, Any]:
    """
    Execute task on EVREN DeepSeek with:
    1) Focused file/AST context
    2) Atomic Search/Replace patch + AST syntax check
    3) Optional `verify_cmd` + Jev `noul` diff quality gate
    4) 1-step self-repair retry on patch/test failure, else clean rollback + subagent fallback pack
    """
    file_context, raw_baseline = _build_worker_file_context(
        target_files=target_files,
        reference_files=reference_files,
        goal=goal,
        focus_symbols=focus_symbols,
        cwd=cwd,
    )

    default_single_file = None
    if len(target_files) == 1:
        p = Path(target_files[0]).expanduser()
        default_single_file = str((Path(cwd).expanduser() / p).resolve() if cwd and not p.is_absolute() else p.resolve())

    user_prompt = (
        f"TASK GOAL:\n{goal}\n\n"
        f"CONSTRAINTS:\n{constraints or 'Preserve existing public signatures unless requested.'}\n\n"
        f"FILES CONTEXT:\n{file_context}"
    )

    messages: list[dict[str, str]] = [
        {"role": "system", "content": STATIC_PATCH_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    last_failure_reason = ""
    total_ds_in = 0
    total_ds_out = 0
    t_start = time.perf_counter()
    last_failure_reason = ""
    total_ds_in = 0
    total_ds_out = 0
    t_start = time.perf_counter()
    # Hard 120s task deadline with asyncio.wait_for so Antigravity's 180s MCP timeout is never hit
    task_deadline = time.monotonic() + 120.0
    worker_max_tokens = 4096 if len(target_files) <= 1 else 6144
    for attempt in (1, 2):
        remaining = task_deadline - time.monotonic()
        if remaining <= 10.0:
            last_failure_reason = f"{last_failure_reason} | Task deadline reached before retry".strip(" |")
            break
        try:
            ok_api, worker_reply, used_model, ds_usage = await asyncio.wait_for(
                call_evren_deepseek(
                    cfg,
                    messages,
                    max_tokens=worker_max_tokens,
                    deadline_monotonic=task_deadline,
                ),
                timeout=max(5.0, remaining),
            )
        except asyncio.TimeoutError:
            ok_api = False
            worker_reply = ""
            used_model = f"Hard {120}s task budget exceeded"
            ds_usage = {"prompt_tokens": 0, "completion_tokens": 0}
        total_ds_in += ds_usage.get("prompt_tokens", 0)
        total_ds_out += ds_usage.get("completion_tokens", 0)
        if not ok_api:
            last_failure_reason = f"External worker API failed: {used_model or worker_reply}"
            break

        ops = parse_patch_response(worker_reply, default_target_file=default_single_file)
        tx = AtomicPatchTransaction(cwd=cwd)
        applied_ok, apply_msg = tx.apply_operations(ops)

        if not applied_ok:
            tx.rollback()
            last_failure_reason = f"Attempt {attempt} patch/syntax error: {apply_msg}"
            if attempt == 1:
                messages.append({"role": "assistant", "content": worker_reply})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"PATCH FAILED: {apply_msg}\n"
                            "Output corrected `<<<< FILE: ... >>>>` / `<<<< SEARCH ... ==== ... >>>> REPLACE` "
                            "or `<<<< NEW_FILE: ... >>>>` blocks matching exact verbatim lines."
                        ),
                    }
                )
                continue
            break

        # Run optional local command verification or A2 automatic language typecheck
        verify_result_summary = "AST syntax verified"
        if verify_cmd:
            vres = await run_silent_verify(verify_cmd, cwd=cwd, timeout_sec=min(90.0, cfg.request_timeout_sec))
            verify_result_summary = vres["summary"]
            if not vres["passed"]:
                tx.rollback()
                last_failure_reason = f"Attempt {attempt} verify_cmd failed: {vres['error_excerpt'][:400]}"
                if attempt == 1:
                    messages.append({"role": "assistant", "content": worker_reply})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                f"VERIFICATION COMMAND FAILED (`{verify_cmd}`):\n{vres['error_excerpt']}\n\n"
                                "Note: Your previous patch was rolled back to the original file state. "
                                "Output complete corrected patch blocks against the original file content."
                            ),
                        }
                    )
                    continue
                break
        else:
            tc_res = await run_auto_typecheck(tx.modified_paths, cwd=cwd)
            verify_result_summary = tc_res["summary"]
            if not tc_res["passed"]:
                tx.rollback()
                last_failure_reason = f"Attempt {attempt} auto_typecheck failed: {tc_res['error_excerpt'][:400]}"
                if attempt == 1:
                    messages.append({"role": "assistant", "content": worker_reply})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                f"AUTO TYPECHECK FAILED ({tc_res['summary']}):\n{tc_res['error_excerpt']}\n\n"
                                "Your previous patch was rolled back. Fix the type/static errors and output corrected patch blocks."
                            ),
                        }
                    )
                    continue
                break

        # Run Jev post-execution `noul` quality gate
        combined_diff = "\n".join(tx.diffs)
        jev_gate = await verify_diff_with_jev(cfg, goal, constraints, combined_diff, verify_result_summary)
        if jev_gate.get("checked") and not jev_gate.get("passed"):
            tx.rollback()
            reason_detail = await _explain_jev_rejection(cfg, goal, constraints, combined_diff)
            last_failure_reason = (
                f"Jev quality gate rejected diff (satisfies_goal={jev_gate['satisfies_goal']}, "
                f"no_regression={jev_gate['no_regression']}): {reason_detail}"
            )
            if attempt == 1:
                messages.append({"role": "assistant", "content": worker_reply})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"QUALITY GATE REJECTED DIFF: {reason_detail}\n"
                            "Previous patch was rolled back. Fix this exact issue and output corrected patch blocks."
                        ),
                    }
                )
                continue
            break

        # Success! Return ultra-compact summary to protect Neon/Carbon context
        TELEMETRY.tasks_completed_by_deepseek += 1
        result_obj = {
            "status": "COMPLETED_BY_DEEPSEEK",
            "routed_by": route_info.get("router_source"),
            "worker_model": used_model,
            "attempts": attempt,
            "modified_files": tx.file_stats,
            "verification": verify_result_summary,
            "jev_quality_gate": jev_gate,
            "summary": _extract_summary_line(worker_reply),
        }
        raw_t, ret_t = TELEMETRY.record_architect_saving(
            raw_baseline + "\n" + worker_reply,
            json.dumps(result_obj, ensure_ascii=False),
        )
        result_obj["architect_tokens_saved_est"] = max(0, raw_t - ret_t)
        record_stage_event(
            stage="deepseek_exec",
            tool_name="route_and_execute",
            model=used_model,
            input_tokens=total_ds_in,
            output_tokens=total_ds_out,
            raw_tokens_avoided=raw_t,
            returned_tokens=ret_t,
            duration_ms=int((time.perf_counter() - t_start) * 1000),
            status="ok",
            detail=f"attempts={attempt}, files={len(tx.file_stats)}",
        )
        return result_obj

    # Clean fallback: files are guaranteed rolled back; prepare native Antigravity subagent pack
    fallback_pack = build_native_subagent_pack(
        goal=goal,
        target_files=target_files,
        reference_files=reference_files,
        focus_symbols=focus_symbols,
        constraints=constraints,
        verify_cmd=verify_cmd,
        cwd=cwd,
        recommended_model=route_info.get("recommended_subagent_model", "pro"),
        escalation_reason=f"Auto-escalated after clean rollback: {last_failure_reason}",
    )
    return fallback_pack


async def execute_with_ernie_then_deepseek(
    cfg: OrchestratorConfig,
    goal: str,
    target_files: list[str],
    reference_files: list[str] | None,
    focus_symbols: list[str] | None,
    constraints: str | None,
    verify_cmd: str | None,
    cwd: str | None,
    route_info: dict[str, Any],
) -> dict[str, Any]:
    """
    Fast vanguard execution on free ERNIE-5.5-Flash-Preview with strict zero-trust guards:
    - 1 single fast shot (no slow retries on ERNIE)
    - Must pass exact SEARCH/REPLACE + AST syntax check + `verify_cmd` + strict 0.75 Jev `noul` diff gate
    - Any error, rate-limit, or <0.75 confidence immediately rolls back and falls back to trusted DeepSeek v4.1 Flash!
    """
    t_start = time.perf_counter()
    file_context, raw_baseline = _build_worker_file_context(
        target_files=target_files,
        reference_files=reference_files,
        goal=goal,
        focus_symbols=focus_symbols,
        cwd=cwd,
    )

    default_single_file = None
    if len(target_files) == 1:
        p = Path(target_files[0]).expanduser()
        default_single_file = str((Path(cwd).expanduser() / p).resolve() if cwd and not p.is_absolute() else p.resolve())

    messages = [
        {"role": "system", "content": STATIC_PATCH_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"TASK GOAL:\n{goal}\n\n"
                f"CONSTRAINTS:\n{constraints or 'Preserve existing public signatures unless requested.'}\n\n"
                f"FILES CONTEXT:\n{file_context}"
            ),
        },
    ]

    ok_api, worker_reply, used_model, e_usage = await call_openrouter_ernie(cfg, messages, max_tokens=4096)
    e_in = e_usage.get("prompt_tokens", 0)
    e_out = e_usage.get("completion_tokens", 0)

    fallback_reason = ""
    if not ok_api:
        fallback_reason = f"ERNIE API unavailable: {worker_reply[:120]}"
    else:
        ops = parse_patch_response(worker_reply, default_target_file=default_single_file)
        tx = AtomicPatchTransaction(cwd=cwd)
        applied_ok, apply_msg = tx.apply_operations(ops)
        if not applied_ok:
            tx.rollback()
            fallback_reason = f"ERNIE patch/syntax rejected: {apply_msg[:120]}"
        else:
            verify_result_summary = "AST syntax verified"
            verify_ok = True
            if verify_cmd:
                vres = await run_silent_verify(verify_cmd, cwd=cwd, timeout_sec=min(60.0, cfg.request_timeout_sec))
                verify_result_summary = vres["summary"]
                if not vres["passed"]:
                    verify_ok = False
                    tx.rollback()
                    fallback_reason = f"ERNIE verify_cmd failed: {vres['error_excerpt'][:140]}"
            else:
                tc_res = await run_auto_typecheck(tx.modified_paths, cwd=cwd)
                verify_result_summary = tc_res["summary"]
                if not tc_res["passed"]:
                    verify_ok = False
                    tx.rollback()
                    fallback_reason = f"ERNIE auto_typecheck failed: {tc_res['error_excerpt'][:140]}"

            if verify_ok:
                combined_diff = "\n".join(tx.diffs)
                # Strict 0.75 quality bar for ERNIE so trust is never compromised
                jev_gate = await verify_diff_with_jev(
                    cfg,
                    goal,
                    constraints,
                    combined_diff,
                    verify_result_summary,
                    min_threshold=0.75,
                )
                if jev_gate.get("checked") and not jev_gate.get("passed"):
                    tx.rollback()
                    fallback_reason = (
                        f"ERNIE below strict 0.75 Jev trust bar "
                        f"(sat={jev_gate['satisfies_goal']}, noreg={jev_gate['no_regression']})"
                    )
                else:
                    result_obj = {
                        "status": "COMPLETED_BY_ERNIE",
                        "routed_by": route_info.get("router_source"),
                        "worker_model": used_model,
                        "attempts": 1,
                        "modified_files": tx.file_stats,
                        "verification": verify_result_summary,
                        "jev_quality_gate": jev_gate,
                        "summary": _extract_summary_line(worker_reply),
                    }
                    raw_t, ret_t = TELEMETRY.record_architect_saving(
                        raw_baseline + "\n" + worker_reply,
                        json.dumps(result_obj, ensure_ascii=False),
                    )
                    result_obj["architect_tokens_saved_est"] = max(0, raw_t - ret_t)
                    record_stage_event(
                        stage="ernie_exec",
                        tool_name="route_and_execute",
                        model=used_model,
                        input_tokens=e_in,
                        output_tokens=e_out,
                        raw_tokens_avoided=raw_t,
                        returned_tokens=ret_t,
                        cost_usd=0.0,
                        duration_ms=int((time.perf_counter() - t_start) * 1000),
                        status="ok",
                        detail=f"passed strict 0.75 gate, files={len(tx.file_stats)}",
                    )
                    return result_obj

    # Automatic zero-trust fallback to trusted EVREN DeepSeek v4.1 Flash
    record_stage_event(
        stage="ernie_exec",
        tool_name="route_and_execute",
        model=cfg.ernie_model,
        input_tokens=e_in,
        output_tokens=e_out,
        cost_usd=0.0,
        duration_ms=int((time.perf_counter() - t_start) * 1000),
        status="fallback_to_deepseek",
        detail=fallback_reason[:180],
    )
    if cfg.evren_api_key:
        ds_res = await execute_with_deepseek(
            cfg=cfg,
            goal=goal,
            target_files=target_files,
            reference_files=reference_files,
            focus_symbols=focus_symbols,
            constraints=constraints,
            verify_cmd=verify_cmd,
            cwd=cwd,
            route_info={**route_info, "router_source": f"{route_info.get('router_source')} [fallback from ERNIE]"},
        )
        ds_res["ernie_fallback_reason"] = fallback_reason
        return ds_res

    return build_native_subagent_pack(
        goal=goal,
        target_files=target_files,
        reference_files=reference_files,
        focus_symbols=focus_symbols,
        constraints=constraints,
        verify_cmd=verify_cmd,
        cwd=cwd,
        recommended_model=route_info.get("recommended_subagent_model", "flash"),
        escalation_reason=fallback_reason,
    )
