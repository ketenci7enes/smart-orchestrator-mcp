"""Pre-Flight Prompt Normalizer for translating Turkish tool arguments into concise technical English."""

from __future__ import annotations

import re

from .config import OrchestratorConfig, load_config
from .deepseek_worker import call_evren_deepseek, call_gemini_flash, call_openrouter_ernie

_TURKISH_CHAR_RE = re.compile(r"[çğıöşüÇĞİÖŞÜ]")
_TURKISH_WORD_RE = re.compile(
    r"\b(ve|için|ile|ekle|düzelt|oluştur|güncelle|hatası|dosyası)\b",
    re.IGNORECASE,
)

NORMALIZER_SYSTEM_PROMPT = (
    "Convert the Turkish software engineering instruction into concise, imperative English. "
    "Rules: 1) Preserve all file paths, code identifiers, CLI commands, and symbol names verbatim. "
    "2) Remove conversational filler; use dense technical phrasing. "
    "3) If the task requires generating Turkish UI text or user messages, append: '[Output user-facing strings in Turkish]'. "
    "4) Return ONLY the translated English text."
)


def is_turkish_text(text: str) -> bool:
    """Fast regex gate to detect whether text likely contains Turkish instructions."""
    if not text or len(text.strip()) < 4:
        return False
    return bool(_TURKISH_CHAR_RE.search(text) or _TURKISH_WORD_RE.search(text))


async def _call_fast_llm(
    cfg: OrchestratorConfig,
    system_prompt: str,
    user_text: str,
) -> str | None:
    """Call fast/free LLM tiers in priority order to translate a single prompt field."""
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_text},
    ]

    ok, content, _, _ = await call_openrouter_ernie(cfg, messages, max_tokens=1024)
    if ok and content.strip():
        return content.strip()

    ok, content, _, _ = await call_evren_deepseek(cfg, messages, max_tokens=1024, prefer_fast=True)
    if ok and content.strip():
        return content.strip()

    ok, content, _, _ = await call_gemini_flash(cfg, messages, max_tokens=1024)
    if ok and content.strip():
        return content.strip()

    return None


async def normalize_field(
    text: str | None,
    cfg: OrchestratorConfig | None = None,
) -> tuple[str | None, int]:
    """
    Normalize a single text field to concise technical English if Turkish is detected.

    Returns (normalized_text, estimated_saved_tokens).
    """
    if text is None:
        return None, 0

    if not text or len(text.strip()) < 4 or not is_turkish_text(text):
        return text, 0

    active_cfg = cfg if cfg is not None else load_config()
    try:
        translated = await _call_fast_llm(active_cfg, NORMALIZER_SYSTEM_PROMPT, text)
    except Exception:
        return text, 0

    if not translated or not translated.strip():
        return text, 0

    cleaned = translated.strip()
    saved_tokens = max(0, int((len(text) / 2.6) - (len(cleaned) / 4.0)))
    return cleaned, saved_tokens
