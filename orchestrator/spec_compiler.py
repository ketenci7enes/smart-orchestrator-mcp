"""Cached Markdown Spec Compiler: zero-token English bypass, SHA-256 disk cache, and code-safe chunked translation."""

from __future__ import annotations

import asyncio
import hashlib
import re
from pathlib import Path
from typing import Any

from .ast_engine import read_text_safe
from .config import PROJECT_ROOT, OrchestratorConfig, load_config
from .deepseek_worker import (
    call_evren_deepseek,
    call_gemini_flash,
    call_openrouter_ernie,
)

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_TURKISH_CHAR_RE = re.compile(r"[çğıöşüÇĞİÖŞÜ]")
_TURKISH_WORD_RE = re.compile(
    r"\b(ve|için|ile|olarak|ancak|göre|dosyası|yapısı|gereksinimler)\b",
    re.IGNORECASE,
)
_HEADING_SPLIT_RE = re.compile(r"(?=^#{1,2}\s+)", flags=re.MULTILINE)
_PLACEHOLDER_RE = re.compile(r"__CODE_BLOCK_(\d+)__")

SPEC_TRANSLATE_SYSTEM_PROMPT = (
    "Convert the Turkish technical specification Markdown into concise, imperative English. "
    "Rules: 1) Keep Markdown structure (headings, lists, tables, bolding) intact. "
    "2) NEVER alter placeholders like __CODE_BLOCK_0__, file paths, CLI commands, or symbol names. "
    "3) Strip conversational filler; use dense software engineering phrasing. "
    "4) Return ONLY the translated Markdown."
)


def is_turkish_markdown(raw_md: str) -> bool:
    """Return True if raw Markdown (excluding fenced code blocks) contains >= 3 Turkish markers."""
    stripped = _FENCED_CODE_RE.sub("", raw_md)
    matches = len(_TURKISH_CHAR_RE.findall(stripped)) + len(_TURKISH_WORD_RE.findall(stripped))
    return matches >= 3


def _calc_saved_tokens(raw_md: str, en_md: str) -> int:
    """Estimate architect tokens saved by compiling Turkish Markdown into concise English."""
    return max(0, int((len(raw_md) / 2.6) - (len(en_md) / 4.0)))


def _mask_code_blocks(raw_md: str) -> tuple[str, list[str]]:
    """Replace fenced code blocks with __CODE_BLOCK_{idx}__ placeholders."""
    blocks: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        idx = len(blocks)
        blocks.append(match.group(0))
        return f"__CODE_BLOCK_{idx}__"

    return _FENCED_CODE_RE.sub(_replace, raw_md), blocks


def _restore_code_blocks(text: str, blocks: list[str]) -> str:
    """Restore __CODE_BLOCK_{idx}__ placeholders verbatim using a single-pass substitution."""
    if not blocks:
        return text

    def _replace(match: re.Match[str]) -> str:
        idx = int(match.group(1))
        if 0 <= idx < len(blocks):
            return blocks[idx]
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, text)


async def _call_fast_llm(
    cfg: OrchestratorConfig,
    system_prompt: str,
    user_text: str,
) -> str | None:
    """Try fast external tiers in order: OpenRouter ERNIE -> EVREN DeepSeek fast -> Gemini Flash."""
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_text},
    ]

    ok, content, _, _ = await call_openrouter_ernie(cfg, messages)
    if ok and content.strip():
        return content.strip()

    ok, content, _, _ = await call_evren_deepseek(cfg, messages, prefer_fast=True)
    if ok and content.strip():
        return content.strip()

    ok, content, _, _ = await call_gemini_flash(cfg, messages)
    if ok and content.strip():
        return content.strip()

    return None


async def _translate_chunk(
    cfg: OrchestratorConfig,
    chunk: str,
) -> tuple[bool, str]:
    """Translate a single Markdown chunk, returning (translated_ok, text)."""
    translated = await _call_fast_llm(cfg, SPEC_TRANSLATE_SYSTEM_PROMPT, chunk)
    if translated and translated.strip():
        return True, translated.strip()
    return False, chunk.strip()


async def compile_markdown(
    raw_md: str,
    stem: str = "spec",
    cache_dir: Path | None = None,
    cfg: OrchestratorConfig | None = None,
) -> dict[str, Any]:
    """Compile Turkish Markdown specs into cached, concise English; bypass English specs at 0 ms."""
    if not is_turkish_markdown(raw_md):
        return {
            "content": raw_md,
            "cache_path": None,
            "cached": False,
            "translated": False,
            "saved_tokens": 0,
        }

    sha256_hex = hashlib.sha256(raw_md.encode("utf-8")).hexdigest()
    specs_dir = (
        Path(cache_dir)
        if cache_dir is not None
        else (PROJECT_ROOT / ".orchestrator_cache" / "specs")
    )
    safe_stem = re.sub(r'[<>:"/\\|?*]+', "_", stem).strip() or "spec"
    cache_file = specs_dir / f"{safe_stem}_{sha256_hex[:16]}.en.md"

    if cache_file.is_file():
        cached_en = cache_file.read_text(encoding="utf-8")
        if cached_en:
            return {
                "content": cached_en,
                "cache_path": str(cache_file),
                "cached": True,
                "translated": True,
                "saved_tokens": _calc_saved_tokens(raw_md, cached_en),
            }

    active_cfg = cfg or load_config()
    masked_md, code_blocks = _mask_code_blocks(raw_md)
    raw_chunks = _HEADING_SPLIT_RE.split(masked_md)
    non_empty_chunks = [chunk for chunk in raw_chunks if chunk.strip()]

    if not non_empty_chunks:
        return {
            "content": raw_md,
            "cache_path": None,
            "cached": False,
            "translated": False,
            "saved_tokens": 0,
        }

    results = await asyncio.gather(
        *[_translate_chunk(active_cfg, chunk) for chunk in non_empty_chunks]
    )
    if not any(ok for ok, _ in results):
        return {
            "content": raw_md,
            "cache_path": None,
            "cached": False,
            "translated": False,
            "saved_tokens": 0,
        }

    joined = "\n\n".join(text for _, text in results if text)
    en_md = _restore_code_blocks(joined, code_blocks)

    specs_dir.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(en_md, encoding="utf-8")

    return {
        "content": en_md,
        "cache_path": str(cache_file),
        "cached": False,
        "translated": True,
        "saved_tokens": _calc_saved_tokens(raw_md, en_md),
    }


async def compile_file(
    file_path: str,
    cwd: str | None = None,
    cfg: OrchestratorConfig | None = None,
) -> dict[str, Any]:
    """Read a Markdown spec file from disk and compile it using cwd/parent-scoped SHA-256 cache."""
    info = read_text_safe(file_path, cwd=cwd)
    if not info.exists:
        raise FileNotFoundError(f"Spec file not found: {info.path}")
    if info.error:
        raise OSError(f"Cannot read spec file {info.path}: {info.error}")

    base_dir = Path(cwd).expanduser().resolve() if cwd else info.path.parent
    specs_dir = base_dir / ".orchestrator_cache" / "specs"
    return await compile_markdown(
        info.text,
        stem=info.path.stem,
        cache_dir=specs_dir,
        cfg=cfg,
    )
