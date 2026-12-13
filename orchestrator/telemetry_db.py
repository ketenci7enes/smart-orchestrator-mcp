"""Persistent SQLite telemetry for per-stage token and /limit usage tracking."""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = PROJECT_ROOT / "data" / "telemetry.db"
_LOCK = threading.Lock()

STAGE_LABELS = {
    "spec_compiler": "0a. Spec Derleyici (load_spec)",
    "prompt_normalizer": "0b. Komut Normalizer (normalizer)",
    "web_research": "0. Web/Doküman (Firecrawl + ERNIE)",
    "discovery": "1. Kod Tarama (scout_symbols)",
    "context_slice": "2. AST İskelet (smart_skeleton)",
    "jev_route": "3. Jev Karar / Yönlendirme",
    "ernie_exec": "4a. ERNIE-5.5-Flash Öncü (Free)",
    "deepseek_exec": "4b. DeepSeek v4.1 Flash Çekirdek",
    "jev_gate": "5. Jev Diff Kalite Kapısı",
    "silent_verify": "6. Sessiz Test/Build (silent_verify)",
    "subagent_handoff": "7. Antigravity Alt Ajan Devri",
    "git_ship": "8. Git/GitHub (smart_git_ship)",
    "debug_trace": "9. Hata Analizi (smart_debug_trace)",
    "cli_bridge": "10. Subagent CLI Köprüsü (orchestrator.cli)",
}


def _get_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS stage_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            epoch REAL NOT NULL,
            stage TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            model TEXT NOT NULL,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            raw_tokens_avoided INTEGER NOT NULL DEFAULT 0,
            returned_tokens INTEGER NOT NULL DEFAULT 0,
            saved_tokens INTEGER NOT NULL DEFAULT 0,
            cost_usd REAL NOT NULL DEFAULT 0.0,
            duration_ms INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'ok',
            detail TEXT NOT NULL DEFAULT ''
        )
        """
    )
    return conn


def record_stage_event(
    *,
    stage: str,
    tool_name: str,
    model: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    raw_tokens_avoided: int = 0,
    returned_tokens: int = 0,
    cost_usd: float = 0.0,
    duration_ms: int = 0,
    status: str = "ok",
    detail: str = "",
) -> None:
    saved = max(0, int(raw_tokens_avoided) - int(returned_tokens))
    now_iso = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    with _LOCK:
        try:
            with _get_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO stage_events (
                        ts, epoch, stage, tool_name, model,
                        input_tokens, output_tokens, raw_tokens_avoided,
                        returned_tokens, saved_tokens, cost_usd,
                        duration_ms, status, detail
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now_iso,
                        time.time(),
                        stage,
                        tool_name,
                        model,
                        int(input_tokens),
                        int(output_tokens),
                        int(raw_tokens_avoided),
                        int(returned_tokens),
                        saved,
                        float(cost_usd),
                        int(duration_ms),
                        status,
                        detail[:220],
                    ),
                )
        except Exception:
            pass


def reset_telemetry_db() -> None:
    with _LOCK:
        try:
            with _get_conn() as conn:
                conn.execute("DELETE FROM stage_events")
        except Exception:
            pass


def get_dashboard_snapshot(limit_events: int = 25) -> dict[str, Any]:
    with _LOCK:
        with _get_conn() as conn:
            totals_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_events,
                    COALESCE(SUM(raw_tokens_avoided), 0) AS raw_tokens_avoided,
                    COALESCE(SUM(returned_tokens), 0) AS returned_tokens,
                    COALESCE(SUM(saved_tokens), 0) AS saved_tokens,
                    COALESCE(SUM(cost_usd), 0.0) AS total_cost_usd
                FROM stage_events
                """
            ).fetchone()

            jev_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS calls,
                    COALESCE(SUM(input_tokens), 0) AS in_tok,
                    COALESCE(SUM(output_tokens), 0) AS out_tok,
                    COALESCE(SUM(cost_usd), 0.0) AS cost_usd
                FROM stage_events
                WHERE stage IN ('jev_route', 'jev_gate') OR model LIKE '%jev%'
                """
            ).fetchone()

            ds_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS calls,
                    COALESCE(SUM(input_tokens), 0) AS in_tok,
                    COALESCE(SUM(output_tokens), 0) AS out_tok
                FROM stage_events
                WHERE model LIKE '%deepseek%'
                """
            ).fetchone()

            ernie_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS calls,
                    COALESCE(SUM(input_tokens), 0) AS in_tok,
                    COALESCE(SUM(output_tokens), 0) AS out_tok,
                    SUM(CASE WHEN status = 'fallback_to_deepseek' THEN 1 ELSE 0 END) AS fallbacks
                FROM stage_events
                WHERE model LIKE '%ernie%'
                """
            ).fetchone()

            sub_row = conn.execute(
                """
                SELECT COUNT(*) AS calls
                FROM stage_events
                WHERE stage = 'subagent_handoff'
                """
            ).fetchone()

            fc_row = conn.execute(
                """
                SELECT COUNT(*) AS calls
                FROM stage_events
                WHERE stage = 'web_research'
                """
            ).fetchone()

            stage_rows = conn.execute(
                """
                SELECT
                    stage,
                    COUNT(*) AS calls,
                    GROUP_CONCAT(DISTINCT model) AS models,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(raw_tokens_avoided), 0) AS raw_tokens_avoided,
                    COALESCE(SUM(returned_tokens), 0) AS returned_tokens,
                    COALESCE(SUM(saved_tokens), 0) AS saved_tokens,
                    COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                    CAST(COALESCE(AVG(duration_ms), 0) AS INTEGER) AS avg_ms
                FROM stage_events
                GROUP BY stage
                ORDER BY saved_tokens DESC, calls DESC
                """
            ).fetchall()

            recent_rows = conn.execute(
                """
                SELECT
                    id, ts, stage, tool_name, model,
                    input_tokens, output_tokens, raw_tokens_avoided,
                    returned_tokens, saved_tokens, cost_usd,
                    duration_ms, status, detail
                FROM stage_events
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit_events,),
            ).fetchall()

            handoff_rows = conn.execute(
                """
                SELECT id, ts, model, saved_tokens, detail
                FROM stage_events
                WHERE stage = 'subagent_handoff'
                ORDER BY id DESC
                LIMIT 12
                """
            ).fetchall()

            now_epoch = time.time()
            window_stats: dict[str, dict[str, Any]] = {}
            for w_key, secs in (("5h", 5 * 3600), ("7d", 7 * 86400)):
                cutoff = now_epoch - secs
                w_row = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS events,
                        COALESCE(SUM(raw_tokens_avoided), 0) AS raw_tokens,
                        COALESCE(SUM(returned_tokens), 0) AS ret_tokens,
                        COALESCE(SUM(saved_tokens), 0) AS saved_tokens,
                        SUM(CASE WHEN stage IN ('ernie_exec', 'deepseek_exec') AND status = 'ok' THEN 1 ELSE 0 END) AS offloaded_tasks,
                        SUM(CASE WHEN stage = 'subagent_handoff' THEN 1 ELSE 0 END) AS handoffs
                    FROM stage_events
                    WHERE epoch >= ?
                    """,
                    (cutoff,),
                ).fetchone()
                w_raw = int(w_row["raw_tokens"])
                w_ret = int(w_row["ret_tokens"])
                w_saved = int(w_row["saved_tokens"])
                w_pct = round((w_saved / w_raw) * 100.0, 1) if w_raw > 0 else 0.0
                w_mult = round(w_raw / max(1, w_ret), 2) if w_raw > 0 else 1.0
                window_stats[w_key] = {
                    "events": int(w_row["events"]),
                    "raw_tokens": w_raw,
                    "returned_tokens": w_ret,
                    "saved_tokens": w_saved,
                    "savings_pct": w_pct,
                    "load_multiplier": w_mult,
                    "offloaded_tasks": int(w_row["offloaded_tasks"] or 0),
                    "handoffs": int(w_row["handoffs"] or 0),
                }

    raw_total = int(totals_row["raw_tokens_avoided"])
    ret_total = int(totals_row["returned_tokens"])
    saved_total = int(totals_row["saved_tokens"])
    savings_pct = round((saved_total / raw_total) * 100.0, 1) if raw_total > 0 else 0.0

    by_stage = []
    for r in stage_rows:
        st_key = r["stage"]
        by_stage.append(
            {
                "stage": st_key,
                "label": STAGE_LABELS.get(st_key, st_key),
                "calls": int(r["calls"]),
                "models": r["models"] or "-",
                "input_tokens": int(r["input_tokens"]),
                "output_tokens": int(r["output_tokens"]),
                "raw_tokens_avoided": int(r["raw_tokens_avoided"]),
                "returned_tokens": int(r["returned_tokens"]),
                "saved_tokens": int(r["saved_tokens"]),
                "cost_usd": round(float(r["cost_usd"]), 6),
                "avg_ms": int(r["avg_ms"]),
            }
        )

    recent_events = [dict(r) for r in recent_rows]
    recent_handoffs = []
    for hr in handoff_rows:
        d = dict(hr)
        det = str(d.get("detail") or "")
        if "API failed" in det or "Auto-escalated" in det or "fallback" in det.lower():
            d["category"] = "API/Hata Devri"
        elif "Jev choice" in det:
            d["category"] = "Jev Yönlendirmesi"
        else:
            d["category"] = "Devir"
        recent_handoffs.append(d)

    return {
        "db_path": str(DB_PATH),
        "totals": {
            "total_events": int(totals_row["total_events"]),
            "architect_raw_tokens_avoided": raw_total,
            "architect_tokens_returned": ret_total,
            "architect_tokens_saved": saved_total,
            "architect_savings_pct": savings_pct,
            "jev_calls": int(jev_row["calls"]),
            "jev_input_tokens": int(jev_row["in_tok"]),
            "jev_output_tokens": int(jev_row["out_tok"]),
            "jev_cost_usd": round(float(jev_row["cost_usd"]), 6),
            "deepseek_calls": int(ds_row["calls"]),
            "deepseek_input_tokens": int(ds_row["in_tok"]),
            "deepseek_output_tokens": int(ds_row["out_tok"]),
            "ernie_calls": int(ernie_row["calls"]),
            "ernie_input_tokens": int(ernie_row["in_tok"]),
            "ernie_output_tokens": int(ernie_row["out_tok"]),
            "ernie_fallbacks_to_deepseek": int(ernie_row["fallbacks"] or 0),
            "firecrawl_calls": int(fc_row["calls"]),
            "subagent_handoffs": int(sub_row["calls"]),
            "total_cost_usd": round(float(totals_row["total_cost_usd"]), 6),
        },
        "by_stage": by_stage,
        "recent_events": recent_events,
        "recent_handoffs": recent_handoffs,
        "limit_windows": window_stats,
    }
