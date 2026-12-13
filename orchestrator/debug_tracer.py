"""B6: `smart_debug_trace` — Stack trace frame parser + AST scope slicer + fast root-cause distiller."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from .ast_engine import extract_smart_skeleton, is_secret_file, read_text_safe
from .config import TELEMETRY, OrchestratorConfig, estimate_tokens
from .deepseek_worker import call_evren_deepseek, call_openrouter_ernie
from .telemetry_db import record_stage_event

FRAME_PATTERNS = [
    # Python: File "C:\path\foo.py", line 42, in bar
    re.compile(r'File\s+"([^"]+)",\s+line\s+(\d+)'),
    # JS/TS/Node/Go/Rust: (C:\path\foo.ts:42:10) or src/foo.ts:42:10 or foo.go:42
    re.compile(r'(?:at\s+.*?\(|-->\s*|^\s*|\s)((?:[A-Za-z]:)?[^:\s"\'()]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|go|rs|java|kt|cs|cpp|c|h|php|rb)):(\d+)'),
    # C#/.NET: in C:\path\Foo.cs:line 42
    re.compile(r'in\s+((?:[A-Za-z]:)?[^:\r\n]+\.cs):line\s+(\d+)', re.IGNORECASE),
]

LIB_PATH_HINTS = ("node_modules", "site-packages", "dist-packages", "\\lib\\python", "/lib/python", "<frozen", "<string>")

DEBUG_SYS_PROMPT = (
    "You are a surgical debugging assistant. Given an error trace and the exact AST slices of failing frames, "
    "return 3-5 crisp bullet points: (1) Exact root cause, (2) Exact `file:line` to change, (3) Concrete minimal fix. "
    "No generic advice."
)


def _extract_frames(error_log: str, cwd: str | None = None, max_frames: int = 6) -> list[tuple[Path, int]]:
    base = Path(cwd).expanduser().resolve() if cwd else None
    seen: set[tuple[str, int]] = set()
    user_frames: list[tuple[Path, int]] = []
    lib_frames: list[tuple[Path, int]] = []

    for line in error_log.splitlines():
        for pat in FRAME_PATTERNS:
            for m in pat.finditer(line):
                raw_path = m.group(1).strip().strip('"').strip("'")
                line_no = int(m.group(2))
                low = raw_path.lower()
                is_lib = any(h in low for h in LIB_PATH_HINTS)

                p = Path(raw_path).expanduser()
                if not p.is_absolute() and base:
                    p = (base / p).resolve()
                else:
                    try:
                        p = p.resolve()
                    except Exception:
                        continue

                if not p.is_file() or is_secret_file(p):
                    continue
                key = (str(p).lower(), line_no)
                if key in seen:
                    continue
                seen.add(key)
                if is_lib:
                    lib_frames.append((p, line_no))
                else:
                    user_frames.append((p, line_no))

    combined = user_frames + (lib_frames if not user_frames else [])
    return combined[:max_frames]


async def run_smart_debug_trace(
    cfg: OrchestratorConfig,
    error_log: str,
    cwd: str | None = None,
    analyze_root_cause: bool = True,
) -> dict[str, Any]:
    """Extract failing frames from any stack trace, slice AST scopes, and optionally diagnose root cause."""
    t0 = time.perf_counter()
    frames = _extract_frames(error_log, cwd=cwd, max_frames=6)

    # Group line numbers per file
    by_file: dict[Path, list[int]] = {}
    for fp, ln in frames:
        by_file.setdefault(fp, []).append(ln)

    raw_files_tokens = estimate_tokens(error_log)
    slices: list[dict[str, Any]] = []
    for fp, line_nums in by_file.items():
        raw_info = read_text_safe(fp)
        if raw_info.exists and raw_info.text:
            raw_files_tokens += estimate_tokens(raw_info.text)
        focus_ranges = [(max(1, ln - 10), ln + 10) for ln in line_nums]
        sk = extract_smart_skeleton(fp, focus_lines=focus_ranges, max_lines=110)
        slices.append(
            {
                "path": str(fp),
                "error_lines": sorted(set(line_nums)),
                "ast_slice": sk.get("skeleton", ""),
            }
        )

    # Keep only the head & tail of raw error log for diagnosis
    log_lines = [ln for ln in error_log.splitlines() if ln.strip()]
    compact_error = "\n".join(log_lines[:10] + (["..."] + log_lines[-15:] if len(log_lines) > 25 else log_lines[10:]))

    diagnosis = ""
    diag_model = "ast-only"
    d_in = 0
    d_out = 0

    if analyze_root_cause and (slices or compact_error):
        slice_txt = "\n\n".join(
            f"FILE: {s['path']} (error lines: {s['error_lines']})\n{s['ast_slice']}" for s in slices
        )
        msgs = [
            {"role": "system", "content": DEBUG_SYS_PROMPT},
            {"role": "user", "content": f"ERROR LOG:\n{compact_error[:2500]}\n\nAST SLICES:\n{slice_txt[:9000]}"},
        ]
        if cfg.openrouter_api_key and cfg.ernie_enabled:
            ok, txt, m, u = await call_openrouter_ernie(cfg, msgs, max_tokens=1500)
            if ok and txt.strip():
                diagnosis, diag_model, d_in, d_out = txt.strip(), m, u.get("prompt_tokens", 0), u.get("completion_tokens", 0)
        if not diagnosis and cfg.evren_api_key:
            ok, txt, m, u = await call_evren_deepseek(cfg, msgs, max_tokens=1500, prefer_fast=True)
            if ok and txt.strip():
                diagnosis, diag_model, d_in, d_out = txt.strip(), m, u.get("prompt_tokens", 0), u.get("completion_tokens", 0)

    res: dict[str, Any] = {
        "status": "OK",
        "frames_extracted": len(frames),
        "diag_model": diag_model,
        "error_summary": compact_error[:1200],
        "root_cause_diagnosis": diagnosis,
        "frames": [
            {"path": s["path"], "error_lines": s["error_lines"]}
            if diagnosis
            else s
            for s in slices
        ],
    }
    ret_tok = estimate_tokens(json.dumps(res, ensure_ascii=False))
    TELEMETRY.raw_context_tokens_seen += raw_files_tokens
    TELEMETRY.returned_tokens_to_architect += ret_tok
    res["architect_tokens_saved_est"] = max(0, raw_files_tokens - ret_tok)

    record_stage_event(
        stage="debug_trace",
        tool_name="smart_debug_trace",
        model=f"ast+{diag_model}",
        input_tokens=d_in,
        output_tokens=d_out,
        raw_tokens_avoided=raw_files_tokens,
        returned_tokens=ret_tok,
        duration_ms=int((time.perf_counter() - t0) * 1000),
        status="ok",
        detail=f"frames={len(frames)}, files={len(slices)}",
    )
    return res
