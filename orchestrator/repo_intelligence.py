"""A1 (Caller / Blast Radius Analyzer) & A3 (Project Architecture Card + mtime Symbol Cache)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .ast_engine import (
    BINARY_EXTENSIONS,
    SKIP_DIRS,
    _iter_candidate_files,
    extract_smart_skeleton,
    is_secret_file,
    read_text_safe,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CACHE_DB_PATH = PROJECT_ROOT / "data" / "repo_cache.db"
_CACHE_LOCK = threading.Lock()

ROOT_MARKERS = (".git", "package.json", "pyproject.toml", "requirements.txt", "Cargo.toml", "go.mod", "pom.xml", ".venv")
MANIFEST_FILES = ("package.json", "pyproject.toml", "requirements.txt", "tsconfig.json", "Cargo.toml", "go.mod")


def _get_cache_conn() -> sqlite3.Connection:
    CACHE_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(CACHE_DB_PATH), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS project_cards (
            root_path TEXT PRIMARY KEY,
            manifest_sig TEXT NOT NULL,
            card_text TEXT NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS file_symbol_cache (
            file_path TEXT PRIMARY KEY,
            mtime REAL NOT NULL,
            size INTEGER NOT NULL,
            symbols_json TEXT NOT NULL
        )
        """
    )
    return conn


def detect_project_root(target_files: list[str] | None = None, cwd: str | None = None) -> Path | None:
    """Walk upward from cwd or first target file to find the nearest project/repo root."""
    start: Path | None = None
    if cwd:
        p = Path(cwd).expanduser().resolve()
        start = p if p.is_dir() else p.parent
    elif target_files:
        p = Path(target_files[0]).expanduser().resolve()
        start = p if p.is_dir() else p.parent

    if start is None or not start.exists():
        return None

    curr = start
    for _ in range(8):
        for marker in ROOT_MARKERS:
            if (curr / marker).exists():
                return curr
        if curr.parent == curr:
            break
        curr = curr.parent
    return start


def _manifest_signature(root: Path) -> str:
    parts: list[str] = []
    for name in MANIFEST_FILES:
        fp = root / name
        if fp.is_file():
            try:
                st = fp.stat()
                parts.append(f"{name}:{int(st.st_mtime)}:{st.st_size}")
            except OSError:
                pass
    return "|".join(parts) or f"dir:{root.name}"


def _build_project_card_fresh(root: Path) -> str:
    """Build a compact ~120-180 token project architecture & dependency card."""
    lines: list[str] = [f"Project Root: {root.name}"]
    stack: list[str] = []
    deps: list[str] = []

    pkg_json = root / "package.json"
    if pkg_json.is_file():
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8", errors="ignore"))
            all_deps = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
            stack.append("Node/JS")
            if "typescript" in all_deps or (root / "tsconfig.json").is_file():
                stack.append("TypeScript")
            for fw in ("next", "react", "vue", "svelte", "express", "fastify", "hono", "nestjs", "vite", "tailwindcss"):
                if any(fw in k.lower() for k in all_deps):
                    stack.append(fw)
            deps.extend([f"{k}@{v}" for k, v in list(all_deps.items())[:18]])
            scripts = list((data.get("scripts") or {}).keys())[:8]
            if scripts:
                lines.append(f"NPM Scripts: {', '.join(scripts)}")
        except Exception:
            pass

    pyproj = root / "pyproject.toml"
    if pyproj.is_file():
        stack.append("Python")
        try:
            import tomllib
            pdata = tomllib.loads(pyproj.read_text(encoding="utf-8", errors="ignore"))
            proj_deps = pdata.get("project", {}).get("dependencies", [])
            if isinstance(proj_deps, list):
                deps.extend([str(d)[:40] for d in proj_deps[:16]])
        except Exception:
            pass

    reqs = root / "requirements.txt"
    if reqs.is_file() and not deps:
        stack.append("Python")
        try:
            req_lines = [
                ln.strip() for ln in reqs.read_text(encoding="utf-8", errors="ignore").splitlines()
                if ln.strip() and not ln.strip().startswith("#")
            ]
            deps.extend(req_lines[:16])
        except Exception:
            pass

    if (root / "Cargo.toml").is_file():
        stack.append("Rust")
    if (root / "go.mod").is_file():
        stack.append("Go")

    # Top-level directory structure (1 level deep, excluding junk)
    top_dirs: list[str] = []
    top_files: list[str] = []
    try:
        for entry in sorted(root.iterdir(), key=lambda x: x.name.lower()):
            if entry.name in SKIP_DIRS or entry.name.startswith(".") or is_secret_file(entry):
                continue
            if entry.is_dir():
                top_dirs.append(entry.name + "/")
            else:
                top_files.append(entry.name)
    except OSError:
        pass

    if stack:
        lines.append(f"Stack: {', '.join(dict.fromkeys(stack))}")
    if deps:
        lines.append(f"Key Dependencies: {', '.join(deps[:18])}")
    if top_dirs:
        lines.append(f"Top Dirs: {', '.join(top_dirs[:14])}")
    if top_files:
        lines.append(f"Root Files: {', '.join(top_files[:12])}")
    return "\n".join(lines)


def get_project_architecture_card(target_files: list[str] | None = None, cwd: str | None = None) -> str:
    """Return mtime-cached project architecture card (0 LLM tokens)."""
    root = detect_project_root(target_files=target_files, cwd=cwd)
    if root is None:
        return ""
    sig = _manifest_signature(root)
    key = str(root).lower()
    with _CACHE_LOCK:
        try:
            with _get_cache_conn() as conn:
                row = conn.execute(
                    "SELECT manifest_sig, card_text FROM project_cards WHERE root_path = ?",
                    (key,),
                ).fetchone()
                if row and row["manifest_sig"] == sig:
                    return str(row["card_text"])
                card = _build_project_card_fresh(root)
                conn.execute(
                    """
                    INSERT INTO project_cards (root_path, manifest_sig, card_text, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(root_path) DO UPDATE SET
                        manifest_sig = excluded.manifest_sig,
                        card_text = excluded.card_text,
                        updated_at = excluded.updated_at
                    """,
                    (key, sig, card, time.time()),
                )
                return card
        except Exception:
            return _build_project_card_fresh(root)


def get_cached_file_symbols(file_path: Path) -> list[dict[str, Any]]:
    """Return mtime-cached AST symbol list for a file."""
    if not file_path.is_file() or is_secret_file(file_path):
        return []
    try:
        st = file_path.stat()
    except OSError:
        return []
    key = str(file_path.resolve()).lower()
    with _CACHE_LOCK:
        try:
            with _get_cache_conn() as conn:
                row = conn.execute(
                    "SELECT mtime, size, symbols_json FROM file_symbol_cache WHERE file_path = ?",
                    (key,),
                ).fetchone()
                if row and abs(float(row["mtime"]) - st.st_mtime) < 0.001 and int(row["size"]) == st.st_size:
                    return json.loads(row["symbols_json"])
        except Exception:
            pass

    sk = extract_smart_skeleton(file_path, max_lines=60)
    syms = sk.get("symbols") or []
    with _CACHE_LOCK:
        try:
            with _get_cache_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO file_symbol_cache (file_path, mtime, size, symbols_json)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(file_path) DO UPDATE SET
                        mtime = excluded.mtime,
                        size = excluded.size,
                        symbols_json = excluded.symbols_json
                    """,
                    (key, st.st_mtime, st.st_size, json.dumps(syms, ensure_ascii=False)),
                )
        except Exception:
            pass
    return syms


def find_symbol_callers(
    target_files: list[str],
    focus_symbols: list[str] | None = None,
    cwd: str | None = None,
    max_callers: int = 12,
    max_scan_files: int = 350,
) -> str:
    """
    A1: Zero-token Blast Radius / Caller Graph analyzer.
    Finds where functions/classes defined in `target_files` are called in sibling project files
    so DeepSeek/ERNIE never breaks callers or public contracts.
    """
    root = detect_project_root(target_files=target_files, cwd=cwd)
    if root is None or not target_files:
        return ""

    resolved_targets: set[Path] = set()
    symbol_names: list[str] = []

    for tf in target_files:
        p = Path(tf).expanduser()
        if not p.is_absolute() and cwd:
            p = (Path(cwd).expanduser() / p).resolve()
        else:
            p = p.resolve()
        resolved_targets.add(p)
        if p.is_file():
            for sym in get_cached_file_symbols(p):
                raw_name = str(sym.get("name", ""))
                short = raw_name.split(".")[-1].strip()
                if len(short) >= 3 and not short.startswith("__") and short not in symbol_names:
                    symbol_names.append(short)

    # Prioritize explicit focus_symbols first
    if focus_symbols:
        ordered: list[str] = []
        focus_low = {s.lower() for s in focus_symbols}
        for nm in symbol_names:
            if nm.lower() in focus_low:
                ordered.append(nm)
        for nm in symbol_names:
            if nm not in ordered:
                ordered.append(nm)
        symbol_names = ordered

    symbol_names = symbol_names[:10]
    if not symbol_names:
        return ""

    sym_pattern = re.compile(r"\b(" + "|".join(re.escape(s) for s in symbol_names) + r")\b")
    candidates = _iter_candidate_files(root, max_files=max_scan_files)

    call_hits: list[str] = []
    t_start = time.perf_counter()
    for fp in candidates:
        if time.perf_counter() - t_start > 1.5:  # Hard 1.5s latency budget
            break
        if fp.resolve() in resolved_targets or is_secret_file(fp):
            continue
        if fp.suffix.lower() in BINARY_EXTENSIONS:
            continue
        info = read_text_safe(fp)
        if not info.exists or info.error or not info.text:
            continue
        if not sym_pattern.search(info.text):
            continue

        rel = fp.relative_to(root).as_posix() if fp.is_relative_to(root) else str(fp)
        for idx, line in enumerate(info.text.splitlines(), start=1):
            m = sym_pattern.search(line)
            if m:
                call_hits.append(f"- `{rel}:{idx}` ({m.group(1)}): {line.strip()[:120]}")
                if len(call_hits) >= max_callers:
                    return "\n".join(call_hits)

    return "\n".join(call_hits)
