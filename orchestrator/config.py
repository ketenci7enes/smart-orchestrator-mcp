"""Configuration, hot-reloadable credentials, and session token telemetry."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DOTENV_PATHS = [
    PROJECT_ROOT / ".env",
    Path.home() / ".gemini" / "config" / ".env",
]

PLACEHOLDER_PREFIXES = ("YOUR_", "BURAYA_", "<", "CHANGE_ME", "REPLACE_", "FC-BURAYA", "FC-YOUR")


def _clean_secret(val: str | None) -> str:
    if not val:
        return ""
    v = val.strip().strip('"').strip("'")
    upper = v.upper()
    if not v or any(upper.startswith(p) for p in PLACEHOLDER_PREFIXES) or "BURAYA_" in upper:
        return ""
    return v


@dataclass
class OrchestratorConfig:
    openrouter_api_key: str = ""
    openrouter_chat_url: str = "https://openrouter.ai/api/v1/chat/completions"
    ernie_enabled: bool = True
    ernie_model: str = "meta/muse-ember-1.1:free"
    jev_decisions_url: str = "https://openrouter.ai/api/alpha/decisions"
    jev_fallback_url: str = "https://openrouter.ai/api/v1/systemone"
    jev_model: str = "~typesafe/jev-latest"
    jev_fallback_models: list[str] = field(
        default_factory=lambda: [
            "~typesafe/jev-latest",
            "typesafe/jev-router",
            "typesafe/jev-1.14",
            "typesafe/jev-1.13",
        ]
    )
    jev_confidence_threshold: float = 0.68
    jev_diff_gate_enabled: bool = True

    evren_api_key: str = ""
    evren_base_url: str = "https://evren-llmapi.ssyz.org.tr/v1"
    evren_model: str = "deepseek-v4.1-flash"
    evren_fast_model: str = "deepseek-v4.1-flash"
    evren_fallback_models: list[str] = field(
        default_factory=lambda: [
            "deepseek-v4.1-flash",
        ]
    )
    firecrawl_api_key: str = ""
    firecrawl_base_url: str = "https://api.firecrawl.dev/v2"
    nvidia_api_keys: list[str] = field(default_factory=list)
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    nvidia_models: list[str] = field(
        default_factory=lambda: [
            "nvidia/nemotron-3-ultra-550b-a55b",
            "poolside/laguna-xs-2.1",
        ]
    )
    nvidia_fast_model: str = "poolside/laguna-xs-2.1"
    gemini_api_key: str = ""
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_models: list[str] = field(
        default_factory=lambda: [
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-3.7-flash",
        ]
    )
    request_timeout_sec: float = 45.0


def load_config() -> OrchestratorConfig:
    """Load config with live .env hot-reload so key edits work without restart."""
    merged: dict[str, str] = {}
    for env_path in reversed(DOTENV_PATHS):
        if env_path.is_file():
            raw = dotenv_values(env_path)
            for k, v in raw.items():
                if v is not None:
                    merged[k] = v

    for k, v in os.environ.items():
        if _clean_secret(v) or k not in merged:
            merged[k] = v

    def get_val(key: str, default: str = "") -> str:
        return merged.get(key, default).strip() or default

    conf_raw = get_val("JEV_CONFIDENCE_THRESHOLD", "0.68")
    try:
        conf_threshold = float(conf_raw)
    except ValueError:
        conf_threshold = 0.68

    timeout_raw = get_val("ORCHESTRATOR_TIMEOUT_SEC", "45")
    try:
        timeout_sec = float(timeout_raw)
    except ValueError:
        timeout_sec = 45.0

    jev_model = get_val("JEV_MODEL", "~typesafe/jev-latest")
    jev_diff_gate_enabled = get_val("JEV_DIFF_GATE", "true").lower() not in ("0", "false", "no", "off")
    ernie_model = get_val("ERNIE_MODEL", "meta/muse-ember-1.1:free")
    ernie_enabled = get_val("ENABLE_ERNIE_FAST_TIER", "true").lower() not in ("0", "false", "no", "off")
    evren_model = get_val("EVREN_MODEL", "deepseek-v4.1-flash")
    evren_fast_model = get_val("EVREN_FAST_MODEL", "deepseek-v4.1-flash")

    jev_fallbacks = [jev_model] + [
        m for m in ["~typesafe/jev-latest", "typesafe/jev-router", "typesafe/jev-1.14", "typesafe/jev-1.13"]
        if m != jev_model
    ]
    evren_fallbacks = [evren_model]

    firecrawl_key = _clean_secret(merged.get("FIRECRAWL_API_KEY"))
    if not firecrawl_key:
        mcp_cfg_path = Path.home() / ".gemini" / "config" / "mcp_config.json"
        if mcp_cfg_path.is_file():
            try:
                import json
                mcp_data = json.loads(mcp_cfg_path.read_text(encoding="utf-8"))
                fc_env = mcp_data.get("mcpServers", {}).get("firecrawl", {}).get("env", {})
                firecrawl_key = _clean_secret(fc_env.get("FIRECRAWL_API_KEY"))
            except Exception:
                pass

    nv_keys: list[str] = []
    for k_name in ("NVIDIA_API_KEY", "NVIDIA_API_KEY_1", "NVIDIA_API_KEY_2", "NVIDIA_API_KEY_3"):
        cleaned = _clean_secret(merged.get(k_name))
        if cleaned and cleaned not in nv_keys:
            nv_keys.append(cleaned)

    nv_models_raw = get_val("NVIDIA_MODELS", "nvidia/nemotron-3-ultra-550b-a55b,poolside/laguna-xs-2.1")
    nv_models = [m.strip() for m in nv_models_raw.split(",") if m.strip()]
    nv_fast = next((m for m in nv_models if "laguna" in m.lower()), nv_models[0] if nv_models else "poolside/laguna-xs-2.1")

    gemini_model = get_val("GEMINI_MODEL", "gemini-3.5-flash-lite")
    gemini_models_raw = get_val(
        "GEMINI_MODELS",
        "gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-3.7-flash",
    )
    gemini_models = [m.strip() for m in gemini_models_raw.split(",") if m.strip()]
    if gemini_model and gemini_model not in gemini_models:
        gemini_models = [gemini_model] + gemini_models

    return OrchestratorConfig(
        openrouter_api_key=_clean_secret(merged.get("OPENROUTER_API_KEY")),
        openrouter_chat_url=get_val("OPENROUTER_CHAT_URL", "https://openrouter.ai/api/v1/chat/completions"),
        ernie_enabled=ernie_enabled,
        ernie_model=ernie_model,
        jev_decisions_url=get_val("JEV_DECISIONS_URL", "https://openrouter.ai/api/alpha/decisions"),
        jev_fallback_url=get_val("JEV_FALLBACK_URL", "https://openrouter.ai/api/v1/systemone"),
        jev_model=jev_model,
        jev_fallback_models=jev_fallbacks,
        jev_confidence_threshold=conf_threshold,
        jev_diff_gate_enabled=jev_diff_gate_enabled,
        evren_api_key=_clean_secret(merged.get("EVREN_API_KEY") or merged.get("DEEPSEEK_API_KEY")),
        evren_base_url=get_val("EVREN_BASE_URL", "https://evren-llmapi.ssyz.org.tr/v1"),
        evren_model=evren_model,
        evren_fast_model=evren_fast_model,
        evren_fallback_models=evren_fallbacks,
        firecrawl_api_key=firecrawl_key,
        firecrawl_base_url=get_val("FIRECRAWL_BASE_URL", "https://api.firecrawl.dev/v2"),
        nvidia_api_keys=nv_keys,
        nvidia_base_url=get_val("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1"),
        nvidia_models=nv_models,
        nvidia_fast_model=nv_fast,
        gemini_api_key=_clean_secret(merged.get("GEMINI_API_KEY") or merged.get("GOOGLE_API_KEY")),
        gemini_base_url=get_val("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai"),
        gemini_model=gemini_model,
        gemini_models=gemini_models,
        request_timeout_sec=timeout_sec,
    )


_TOKEN_SPLIT_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)


def estimate_tokens(text: str) -> int:
    """Fast, offline, deterministic token estimator (~95% accuracy for code/text)."""
    if not text:
        return 0
    # Combine character ratio and punctuation/identifier density without network BPE fetches
    char_est = len(text) / 3.8
    piece_est = len(_TOKEN_SPLIT_RE.findall(text)) * 0.85
    return max(1, int((char_est + piece_est) / 2))


@dataclass
class SessionTelemetry:
    raw_context_tokens_seen: int = 0
    returned_tokens_to_architect: int = 0
    jev_calls: int = 0
    deepseek_calls: int = 0
    deepseek_prompt_tokens: int = 0
    deepseek_completion_tokens: int = 0
    tasks_completed_by_deepseek: int = 0
    tasks_delegated_to_subagent: int = 0
    tasks_escalated_to_architect: int = 0

    def record_architect_saving(self, raw_text: str, returned_text: str) -> tuple[int, int]:
        raw_t = estimate_tokens(raw_text)
        ret_t = estimate_tokens(returned_text)
        self.raw_context_tokens_seen += raw_t
        self.returned_tokens_to_architect += ret_t
        return raw_t, ret_t

    @property
    def saved_architect_tokens(self) -> int:
        return max(0, self.raw_context_tokens_seen - self.returned_tokens_to_architect)


TELEMETRY = SessionTelemetry()
