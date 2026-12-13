"""Subagent CLI Bridge for MCP-less native subagents and swarm workers.

Exposes the exact same core AST skeleton, batch scout, and batch silent_verify
functions over CLI with --json-stdin / --input-file support for cross-platform
shell-escaping safety.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

from .ast_engine import extract_smart_skeleton, fast_scan_batch, read_text_safe
from .config import estimate_tokens
from .patcher_and_verifier import run_silent_verify, run_silent_verify_batch
from .telemetry_db import record_stage_event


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
            try:
                out.append((int(a.strip()), int(b.strip())))
            except ValueError:
                pass
        else:
            try:
                n = int(part)
                out.append((n, n))
            except ValueError:
                pass
    return out


def build_cli_brief(cwd: str | None = None, python_exe: str | None = None) -> str:
    """Return a compact (<800-byte) CLI cheat sheet for native subagent prompts."""
    py = python_exe or sys.executable
    work = str(Path(cwd).expanduser().resolve()) if cwd else "."
    return (
        "### Local Orchestrator CLI Tools\n"
        f'Base: `"{py}" -m orchestrator.cli <cmd> --cwd "{work}"`\n'
        "- `skeleton --files <f1> <f2>` (AST outline)\n"
        '- `scout --queries "<q1>" "<q2>" --git "status --short"` (batch search + RO git)\n'
        '- `verify --cmds "<c1>" "<c2>" --concurrency 2` (batch silent verify)\n'
        "- Complex regex/quotes: pass JSON via `--json-stdin` or `--input-file <path>`."
    )


def _load_structured_input(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "json_stdin", False):
        raw = sys.stdin.read()
        if not raw.strip():
            raise ValueError("Empty --json-stdin payload")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("--json-stdin payload must be a JSON object")
        return data
    input_file = getattr(args, "input_file", None)
    if input_file:
        p = Path(input_file).expanduser().resolve()
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("--input-file payload must be a JSON object")
        return data
    return {}


def _format_skeleton_text(payload: dict[str, Any]) -> str:
    blocks: list[str] = []
    for f in payload.get("files", []):
        if not f.get("exists"):
            blocks.append(f"FILE: {f.get('path')} (missing: {f.get('error', 'not found')})")
            continue
        blocks.append(f"=== {f['path']} ({f.get('line_count', 0)} lines, {f.get('mode', 'ast')}) ===")
        blocks.append(f.get("skeleton", ""))
    return "\n".join(blocks)


def _format_scout_text(payload: dict[str, Any]) -> str:
    if payload.get("error"):
        return f"ERROR: {payload['error']}"
    lines: list[str] = [
        f"[SCOUT] root={payload.get('root')} queries={payload.get('queries_count', 0)} git_ops={payload.get('git_ops_count', 0)}"
    ]
    for qr in payload.get("query_results", []):
        if qr.get("error"):
            lines.append(f'[query: "{qr["query"]}"] ERROR: {qr["error"]}')
            continue
        omitted = qr.get("omitted_by_file") or {}
        omitted_str = ""
        if qr.get("truncated") and omitted:
            top_om = ", ".join(f"{k}:{v}" for k, v in list(omitted.items())[:6])
            omitted_str = f" (omitted: {top_om})"
        lines.append(
            f'[query: "{qr["query"]}"] showing {qr.get("showing", 0)}/{qr.get("total_matches", 0)} matches{omitted_str}'
        )
        for m in qr.get("matches", []):
            lines.append(f"  - {m['path']} hits={m.get('hit_lines', [])[:8]}")
            if m.get("snippet"):
                lines.append(m["snippet"])
    for gr in payload.get("git_results", []):
        status = "OK" if gr.get("ok") else "FAIL"
        lines.append(f'[git: "{gr["git_op"]}"] {status}')
        if gr.get("output"):
            lines.append(gr["output"])
        elif gr.get("error"):
            lines.append(f"  ERROR: {gr['error']}")
    return "\n".join(lines)


def _format_verify_text(payload: dict[str, Any]) -> str:
    lines: list[str] = [payload.get("summary", "")]
    for r in payload.get("results", []):
        if r.get("skipped"):
            tag = "SKIP"
        elif r.get("passed"):
            tag = "PASS"
        else:
            tag = "FAIL"
        lines.append(f"- {tag} ({r.get('exit_code')}, {r.get('elapsed_sec')}s): {r.get('command')}")
        if not r.get("passed") and not r.get("skipped") and r.get("error_excerpt"):
            lines.append("  --- diagnostics ---")
            for eln in str(r["error_excerpt"]).splitlines():
                lines.append(f"  {eln}")
    return "\n".join(lines)


def _cmd_skeleton(args: argparse.Namespace) -> int:
    t0 = time.perf_counter()
    data = _load_structured_input(args)
    cwd = data.get("cwd", args.cwd)
    files = data.get("files") or data.get("file_paths") or args.files or []
    if not files:
        print("Error: --files (or JSON 'files') is required", file=sys.stderr)
        return 2
    focus_symbols = data.get("focus_symbols", args.focus_symbols)
    focus_lines = data.get("focus_lines", args.focus_lines)
    max_lines = int(data.get("max_lines_per_file", args.max_lines))
    ranges = _parse_line_ranges(focus_lines)

    raw_texts: list[str] = []
    results: list[dict[str, Any]] = []
    for fp in files[:12]:
        raw_info = read_text_safe(fp, cwd=cwd)
        if raw_info.exists and raw_info.text:
            raw_texts.append(raw_info.text)
        results.append(
            extract_smart_skeleton(
                fp,
                focus_symbols=focus_symbols,
                focus_lines=ranges,
                max_lines=max_lines,
                cwd=cwd,
            )
        )
    payload = {"files": results}
    out = json.dumps(payload, ensure_ascii=False, indent=2) if args.format == "json" else _format_skeleton_text(payload)
    print(out)
    record_stage_event(
        stage="cli_bridge",
        tool_name="cli:skeleton",
        model="tree-sitter-ast (cli)",
        raw_tokens_avoided=estimate_tokens("\n".join(raw_texts)),
        returned_tokens=estimate_tokens(out),
        duration_ms=int((time.perf_counter() - t0) * 1000),
        status="ok",
        detail=f"files={len(results)}",
    )
    return 0


def _cmd_scout(args: argparse.Namespace) -> int:
    t0 = time.perf_counter()
    data = _load_structured_input(args)
    cwd = data.get("cwd", args.cwd) or "."
    queries = list(data.get("queries") or args.queries or [])
    if data.get("query"):
        queries.insert(0, str(data["query"]))
    git_ops = list(data.get("git_ops") or args.git or [])
    glob_pattern = data.get("glob_pattern", args.glob)
    max_results = int(data.get("max_results_per_query", args.max_results))

    if not queries and not git_ops:
        print("Error: provide at least one --queries or --git argument", file=sys.stderr)
        return 2

    payload = fast_scan_batch(
        root_path=cwd,
        queries=queries,
        git_ops=git_ops,
        glob_pattern=glob_pattern,
        max_results_per_query=max_results,
    )
    if payload.get("error"):
        if args.format == "json":
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"ERROR: {payload['error']}", file=sys.stderr)
        return 2

    out = json.dumps(payload, ensure_ascii=False, indent=2) if args.format == "json" else _format_scout_text(payload)
    print(out)
    record_stage_event(
        stage="cli_bridge",
        tool_name="cli:scout",
        model="ripgrep-ast (cli)",
        returned_tokens=estimate_tokens(out),
        duration_ms=int((time.perf_counter() - t0) * 1000),
        status="ok",
        detail=f"queries={len(queries)}, git_ops={len(git_ops)}",
    )
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    t0 = time.perf_counter()
    data = _load_structured_input(args)
    cwd = data.get("cwd", args.cwd)
    cmds = list(data.get("commands") or data.get("cmds") or args.cmds or [])
    if data.get("command"):
        cmds.insert(0, str(data["command"]))
    if not cmds:
        print("Error: provide at least one command via --cmds or JSON 'commands'", file=sys.stderr)
        return 2
    concurrency = int(data.get("concurrency", args.concurrency))
    fail_fast = bool(data.get("fail_fast", args.fail_fast))
    timeout_sec = float(data.get("timeout_sec", args.timeout))
    ci_env = bool(data.get("ci_env", not args.no_ci_env))

    if len(cmds) == 1 and concurrency == 1 and not fail_fast and args.format == "json" and data.get("single_compat"):
        res = asyncio.run(run_silent_verify(cmds[0], cwd=cwd, timeout_sec=timeout_sec, ci_env=ci_env))
        out = json.dumps(res, ensure_ascii=False, indent=2)
        passed = bool(res.get("passed"))
        raw_chars = int(res.get("raw_chars", 0))
    else:
        res = asyncio.run(
            run_silent_verify_batch(
                commands=cmds,
                cwd=cwd,
                concurrency=concurrency,
                fail_fast=fail_fast,
                timeout_sec=timeout_sec,
                ci_env=ci_env,
            )
        )
        out = json.dumps(res, ensure_ascii=False, indent=2) if args.format == "json" else _format_verify_text(res)
        passed = bool(res.get("passed"))
        raw_chars = int(res.get("raw_chars", 0))

    print(out)
    record_stage_event(
        stage="cli_bridge",
        tool_name="cli:verify",
        model="local-shell (cli)",
        raw_tokens_avoided=max(1, raw_chars // 4),
        returned_tokens=estimate_tokens(out),
        duration_ms=int((time.perf_counter() - t0) * 1000),
        status="ok" if passed else "fail",
        detail=f"cmds={len(cmds)}, conc={concurrency}",
    )
    return 0 if passed else 1


def _cmd_brief(args: argparse.Namespace) -> int:
    print(build_cli_brief(cwd=args.cwd))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orchestrator.cli", description="Smart Orchestrator Subagent CLI Bridge")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--cwd", default=None, help="Working directory (resolved identically to MCP server)")
        p.add_argument("--format", choices=("text", "json"), default="text", help="Output format")
        p.add_argument("--json-stdin", action="store_true", help="Read structured JSON payload from stdin")
        p.add_argument("--input-file", default=None, help="Read structured JSON payload from file")

    p_skel = sub.add_parser("skeleton", help="Extract AST skeletons for one or more files")
    _add_common(p_skel)
    p_skel.add_argument("--files", nargs="+", default=None, help="Target file paths")
    p_skel.add_argument("--focus-symbols", nargs="*", default=None, help="Symbols to expand")
    p_skel.add_argument("--focus-lines", default=None, help="Line ranges e.g. 40-90,120-145")
    p_skel.add_argument("--max-lines", type=int, default=220, help="Max skeleton lines per file")
    p_skel.set_defaults(func=_cmd_skeleton)

    p_scout = sub.add_parser("scout", help="Batch symbol/regex search and read-only git inspection")
    _add_common(p_scout)
    p_scout.add_argument("--queries", nargs="+", default=None, help="Up to 15 search queries")
    p_scout.add_argument("--git", nargs="+", default=None, help="Up to 5 read-only git ops")
    p_scout.add_argument("--glob", default=None, help="Optional filename glob filter")
    p_scout.add_argument("--max-results", type=int, default=8, help="Max matches per query")
    p_scout.set_defaults(func=_cmd_scout)

    p_ver = sub.add_parser("verify", help="Run 1..12 verification commands silently with race-safe concurrency")
    _add_common(p_ver)
    p_ver.add_argument("--cmds", nargs="+", default=None, help="Commands to execute")
    p_ver.add_argument("--concurrency", type=int, default=1, help="Parallelism for read-only checks (1..4)")
    p_ver.add_argument("--fail-fast", action="store_true", help="Stop remaining commands after first failure")
    p_ver.add_argument("--timeout", type=float, default=60.0, help="Per-command timeout in seconds")
    p_ver.add_argument("--no-ci-env", action="store_true", help="Disable CI=1 and NO_COLOR=1 injection")
    p_ver.set_defaults(func=_cmd_verify)

    p_brief = sub.add_parser("brief", help="Print compact <800-byte CLI cheat sheet for subagent prompts")
    p_brief.add_argument("--cwd", default=None, help="Working directory to embed in cheat sheet")
    p_brief.set_defaults(func=_cmd_brief)

    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        return int(args.func(args))
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"Invalid input: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"CLI error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
