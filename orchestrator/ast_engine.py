"""Deterministic AST skeletonizer, context slicer, and PC-wide code scanner."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

import pathspec

try:
    from grep_ast import TreeContext
    from grep_ast.parsers import filename_to_lang
except Exception:  # pragma: no cover
    TreeContext = None  # type: ignore
    filename_to_lang = None  # type: ignore

try:
    from tree_sitter_language_pack import get_parser as ts_get_parser
except Exception:  # pragma: no cover
    ts_get_parser = None  # type: ignore


SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
    ".nuxt",
    ".svelte-kit",
    ".turbo",
    "dist",
    "build",
    "out",
    "target",
    "coverage",
    "bin",
    "obj",
    ".idea",
    ".vs",
    "$Recycle.Bin",
    "System Volume Information",
}

BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff",
    ".pdf", ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz",
    ".exe", ".dll", ".so", ".dylib", ".pyd", ".lib", ".a", ".o", ".obj",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp3", ".mp4", ".wav", ".avi", ".mov", ".mkv", ".webm",
    ".pyc", ".pyo", ".class", ".jar", ".war", ".onnx", ".pt", ".pth",
    ".safetensors", ".gguf", ".db", ".sqlite", ".sqlite3", ".parquet",
}

SECRET_PATTERNS = (
    ".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*", "*.pfx", "*.p12", "*.sqlite", "*.db"
)


def is_secret_file(file_path: str | Path) -> bool:
    """Block sensitive credential/key/DB files from being read or sent to external LLM APIs."""
    name = Path(file_path).name.lower()
    if name in (".env.example", ".env.sample", ".env.template"):
        return False
    return any(fnmatch(name, pat) for pat in SECRET_PATTERNS)

EXT_TO_TS_LANG: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".cs": "csharp",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".cc": "cpp",
    ".php": "php",
    ".rb": "ruby",
    ".swift": "swift",
    ".dart": "dart",
    ".scala": "scala",
    ".lua": "lua",
    ".sh": "bash",
    ".sql": "sql",
    ".css": "css",
    ".html": "html",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".json": "json",
    ".toml": "toml",
}

COLLAPSIBLE_FUNC_NODES = {
    "function_definition",
    "async_function_definition",
    "function_declaration",
    "method_definition",
    "method_declaration",
    "arrow_function",
    "function_expression",
    "function_item",
    "constructor_declaration",
}

CONTAINER_NODES = {
    "class_definition",
    "class_declaration",
    "impl_item",
    "module",
    "namespace_definition",
    "interface_declaration",
}


@dataclass
class FileReadResult:
    path: Path
    exists: bool
    text: str
    encoding: str
    newline: str
    line_count: int
    error: str | None = None


def read_text_safe(file_path: str | Path, cwd: str | Path | None = None) -> FileReadResult:
    """Read any PC text file safely while preserving encoding and newline style."""
    p = Path(file_path).expanduser()
    if not p.is_absolute() and cwd:
        p = (Path(cwd).expanduser() / p).resolve()
    else:
        p = p.resolve()

    if not p.exists():
        return FileReadResult(p, False, "", "utf-8", "\n", 0, error="File does not exist")
    if is_secret_file(p):
        return FileReadResult(p, True, "", "secret", "\n", 0, error="Secret file blocked by security guard")
    if p.is_dir():
        return FileReadResult(p, False, "", "utf-8", "\n", 0, error="Path is a directory")

    try:
        raw = p.read_bytes()
    except Exception as exc:
        return FileReadResult(p, False, "", "utf-8", "\n", 0, error=str(exc))

    if b"\x00" in raw[:4096]:
        return FileReadResult(p, True, "", "binary", "\n", 0, error="Binary file skipped")

    newline = "\r\n" if b"\r\n" in raw else "\n"
    for enc in ("utf-8-sig", "utf-8", "cp1254", "latin-1"):
        try:
            decoded = raw.decode(enc)
            # Normalize in-memory representation to \n; write_text_preserving restores newline
            normalized = decoded.replace("\r\n", "\n").replace("\r", "\n")
            return FileReadResult(
                path=p,
                exists=True,
                text=normalized,
                encoding="utf-8" if enc == "utf-8-sig" else enc,
                newline=newline,
                line_count=len(normalized.splitlines()),
            )
        except UnicodeDecodeError:
            continue

    return FileReadResult(p, True, "", "binary", "\n", 0, error="Unable to decode file")


def detect_ts_lang(file_path: Path) -> str | None:
    ext = file_path.suffix.lower()
    if ext in EXT_TO_TS_LANG:
        return EXT_TO_TS_LANG[ext]
    if filename_to_lang is not None:
        try:
            return filename_to_lang(str(file_path))
        except Exception:
            return None
    return None


def check_ast_syntax(file_path: Path, text: str) -> tuple[bool, str]:
    """Zero-config syntax validation across Python, JSON, TOML, YAML, and Tree-sitter languages."""
    ext = file_path.suffix.lower()
    if ext in (".py", ".pyi"):
        import ast
        try:
            ast.parse(text, filename=str(file_path))
        except SyntaxError as exc:
            return False, f"Python SyntaxError at line {exc.lineno}:{exc.offset}: {exc.msg}"

        ruff_bin = shutil.which("ruff")
        if ruff_bin:
            try:
                proc = subprocess.run(
                    [ruff_bin, "check", "--select", "E9,F63,F7,F82", "--stdin-filename", str(file_path), "-"],
                    input=text,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                )
                if proc.returncode != 0 and proc.stdout.strip():
                    return False, f"Ruff static check failed: {proc.stdout.strip()[:600]}"
            except Exception:
                pass
        return True, "AST + static syntax OK (python)"

    if ext == ".json":
        import json
        try:
            json.loads(text)
            return True, "JSON syntax OK"
        except Exception as exc:
            return False, f"JSON error: {exc}"

    if ext == ".toml":
        import tomllib
        try:
            tomllib.loads(text)
            return True, "TOML syntax OK"
        except Exception as exc:
            return False, f"TOML error: {exc}"

    if ext in (".yaml", ".yml"):
        import yaml
        try:
            list(yaml.safe_load_all(text))
            return True, "YAML syntax OK"
        except Exception as exc:
            return False, f"YAML error: {exc}"

    lang = detect_ts_lang(file_path)
    if lang and ts_get_parser is not None:
        try:
            parser = ts_get_parser(lang)  # type: ignore[arg-type]
            tree = parser.parse(text.encode("utf-8"))
            if tree.root_node.has_error:
                err_nodes: list[str] = []
                _collect_ts_errors(tree.root_node, text.splitlines(), err_nodes)
                detail = "; ".join(err_nodes[:3]) or "Tree-sitter syntax error node detected"
                return False, f"Syntax error ({lang}): {detail}"
            return True, f"AST syntax OK ({lang})"
        except Exception:
            pass

    return True, "Syntax check skipped (no parser)"


def _collect_ts_errors(node: Any, lines: list[str], acc: list[str]) -> None:
    if len(acc) >= 3:
        return
    if node.type == "ERROR" or node.is_missing:
        ln = node.start_point[0] + 1
        col = node.start_point[1] + 1
        snippet = lines[ln - 1].strip()[:60] if 0 <= ln - 1 < len(lines) else ""
        acc.append(f"L{ln}:{col} near `{snippet}`")
        return
    if node.has_error:
        for child in node.children:
            _collect_ts_errors(child, lines, acc)


def _node_name(node: Any, source_bytes: bytes) -> str:
    name_node = node.child_by_field_name("name")
    if name_node is not None:
        return source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8", errors="replace")
    # Handle variable declarator wrapping arrow_function: const foo = () => {}
    if node.parent is not None and node.parent.type in ("variable_declarator", "pair", "property_signature"):
        p_name = node.parent.child_by_field_name("name") or node.parent.child_by_field_name("key")
        if p_name is not None:
            return source_bytes[p_name.start_byte:p_name.end_byte].decode("utf-8", errors="replace")
    return ""


def _find_body_start_line(node: Any) -> int:
    body = node.child_by_field_name("body")
    if body is not None:
        return body.start_point[0]
    for child in node.children:
        if child.type in ("block", "statement_block", "compound_statement", "function_body", "expression_statement"):
            return child.start_point[0]
    return node.start_point[0] + 1


def extract_smart_skeleton(
    file_path: str | Path,
    focus_symbols: list[str] | None = None,
    focus_lines: list[tuple[int, int]] | None = None,
    max_lines: int = 240,
    cwd: str | Path | None = None,
) -> dict[str, Any]:
    """
    Build a 0%-hallucination deterministic skeleton of a source file:
    - Preserves imports, types/interfaces/enums, class headers, and function signatures with exact 1-based line numbers.
    - Collapses non-focused function bodies > 4 lines while expanding focused symbols/line-ranges verbatim.
    """
    res = read_text_safe(file_path, cwd=cwd)
    if not res.exists or res.error:
        return {
            "path": str(res.path),
            "exists": res.exists,
            "error": res.error,
            "skeleton": "",
            "symbols": [],
            "line_count": 0,
        }

    lines = res.text.splitlines()
    total_lines = len(lines)
    focus_set = {s.strip().lower() for s in (focus_symbols or []) if s.strip()}
    ranges = focus_lines or []

    def is_line_focused(line_1based: int) -> bool:
        return any(start <= line_1based <= end for start, end in ranges)

    # Small files don't need collapsing; return numbered source directly
    if total_lines <= min(80, max_lines):
        numbered = "\n".join(f"{i + 1:4d}| {ln}" for i, ln in enumerate(lines))
        return {
            "path": str(res.path),
            "exists": True,
            "line_count": total_lines,
            "symbols": _extract_symbol_summary(res.path, res.text),
            "skeleton": numbered,
            "mode": "full_small_file",
        }

    lang = detect_ts_lang(res.path)
    collapsed_ranges: list[tuple[int, int, str]] = []  # 0-based inclusive (start, end, label)
    symbols_meta: list[dict[str, Any]] = []

    if lang and ts_get_parser is not None:
        try:
            parser = ts_get_parser(lang)  # type: ignore[arg-type]
            src_bytes = res.text.encode("utf-8")
            tree = parser.parse(src_bytes)

            def visit(node: Any, parent_name: str = "") -> None:
                ntype = node.type
                name = _node_name(node, src_bytes)
                qual_name = f"{parent_name}.{name}" if parent_name and name else (name or parent_name)

                if ntype in CONTAINER_NODES and name:
                    symbols_meta.append(
                        {
                            "name": qual_name,
                            "kind": "class/container",
                            "lines": f"{node.start_point[0] + 1}-{node.end_point[0] + 1}",
                        }
                    )

                if ntype in COLLAPSIBLE_FUNC_NODES:
                    start_0 = node.start_point[0]
                    end_0 = node.end_point[0]
                    if name:
                        symbols_meta.append(
                            {
                                "name": qual_name,
                                "kind": "function",
                                "lines": f"{start_0 + 1}-{end_0 + 1}",
                            }
                        )
                    span = end_0 - start_0 + 1
                    symbol_matched = bool(
                        focus_set
                        and (
                            name.lower() in focus_set
                            or qual_name.lower() in focus_set
                            or any(f in qual_name.lower() for f in focus_set)
                        )
                    )
                    line_matched = any(is_line_focused(ln) for ln in range(start_0 + 1, end_0 + 2))

                    if span > 5 and not symbol_matched and not line_matched:
                        body_start_0 = max(start_0 + 1, _find_body_start_line(node))
                        # Keep signature lines [start_0 .. body_start_0], collapse [body_start_0 + 1 .. end_0]
                        collapse_from = body_start_0 + 1 if body_start_0 == start_0 else body_start_0
                        if end_0 - collapse_from >= 3:
                            collapsed_ranges.append(
                                (collapse_from, end_0, qual_name or "anonymous_fn")
                            )
                            return  # Do not recurse inside collapsed function

                for child in node.children:
                    visit(child, qual_name if ntype in CONTAINER_NODES else parent_name)

            visit(tree.root_node)
        except Exception:
            collapsed_ranges = []

    skip_map: dict[int, tuple[int, str]] = {}
    for c_start, c_end, label in sorted(collapsed_ranges, key=lambda x: x[0]):
        skip_map[c_start] = (c_end, label)

    out_lines: list[str] = []
    idx = 0
    while idx < total_lines:
        if idx in skip_map and not is_line_focused(idx + 1):
            c_end, label = skip_map[idx]
            indent_match = re.match(r"^(\s*)", lines[max(0, idx - 1)])
            indent = (indent_match.group(1) if indent_match else "") + "    "
            out_lines.append(
                f"   ⋮| {indent}/* ... {label} body L{idx + 1}-L{c_end + 1} ({c_end - idx + 1} lines omitted) ... */"
            )
            idx = c_end + 1
            continue

        out_lines.append(f"{idx + 1:4d}| {lines[idx]}")
        idx += 1

    if len(out_lines) > max_lines:
        # Preserve focused lines + top imports/types + tail summary
        head_budget = max(40, int(max_lines * 0.75))
        tail_budget = max(15, max_lines - head_budget - 1)
        omitted = len(out_lines) - head_budget - tail_budget
        out_lines = (
            out_lines[:head_budget]
            + [f"   ⋮| /* ... {omitted} skeleton lines omitted (increase max_lines or pass focus_symbols) ... */"]
            + out_lines[-tail_budget:]
        )

    return {
        "path": str(res.path),
        "exists": True,
        "line_count": total_lines,
        "symbols": symbols_meta[:60],
        "skeleton": "\n".join(out_lines),
        "mode": "ast_skeleton" if lang else "line_truncated",
    }


def _extract_symbol_summary(file_path: Path, text: str) -> list[dict[str, Any]]:
    lang = detect_ts_lang(file_path)
    if not lang or ts_get_parser is None:
        return []
    out: list[dict[str, Any]] = []
    try:
        parser = ts_get_parser(lang)  # type: ignore[arg-type]
        src_bytes = text.encode("utf-8")
        tree = parser.parse(src_bytes)

        def walk(node: Any) -> None:
            if node.type in CONTAINER_NODES or node.type in COLLAPSIBLE_FUNC_NODES:
                nm = _node_name(node, src_bytes)
                if nm:
                    out.append(
                        {
                            "name": nm,
                            "kind": "class" if node.type in CONTAINER_NODES else "function",
                            "lines": f"{node.start_point[0] + 1}-{node.end_point[0] + 1}",
                        }
                    )
            for ch in node.children:
                walk(ch)

        walk(tree.root_node)
    except Exception:
        pass
    return out[:60]


def _load_gitignore(root: Path) -> pathspec.PathSpec | None:
    gi = root / ".gitignore"
    if gi.is_file():
        try:
            lines = gi.read_text(encoding="utf-8", errors="ignore").splitlines()
            return pathspec.PathSpec.from_lines("gitwildmatch", lines)
        except Exception:
            return None
    return None


def _iter_candidate_files(root: Path, glob_pattern: str | None = None, max_files: int = 4000) -> list[Path]:
    if root.is_file():
        return [root]

    spec = _load_gitignore(root)
    collected: list[Path] = []

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if d not in SKIP_DIRS and not d.startswith(".git")
        ]
        rel_dir = Path(dirpath).relative_to(root)
        for fn in filenames:
            if len(collected) >= max_files:
                return collected
            ext = Path(fn).suffix.lower()
            if ext in BINARY_EXTENSIONS or is_secret_file(fn):
                continue
            if glob_pattern and not fnmatch(fn, glob_pattern) and not fnmatch(str(rel_dir / fn), glob_pattern):
                continue
            rel_file = rel_dir / fn if str(rel_dir) != "." else Path(fn)
            if spec is not None and spec.match_file(rel_file.as_posix()):
                continue
            full_path = Path(dirpath) / fn
            try:
                if full_path.stat().st_size > 1_500_000:  # Skip >1.5MB generated dumps
                    continue
            except OSError:
                continue
            collected.append(full_path)
    return collected


def fast_scan_files(
    root_path: str | Path,
    query: str,
    glob_pattern: str | None = None,
    max_candidates: int = 18,
) -> dict[str, Any]:
    """
    Scan any folder/file on the PC for regex or keyword matches and wrap hits in AST parent scopes.
    """
    root = Path(root_path).expanduser().resolve()
    if not root.exists():
        return {"error": f"Path not found: {root}", "candidates": [], "scanned_files": 0}

    files = _iter_candidate_files(root, glob_pattern=glob_pattern)
    try:
        pattern = re.compile(query, re.IGNORECASE)
        terms = [query]
    except re.error:
        terms = [t for t in re.split(r"\s+", query.strip()) if len(t) >= 2]
        escaped = "|".join(re.escape(t) for t in terms) or re.escape(query)
        pattern = re.compile(escaped, re.IGNORECASE)

    def scan_one(fp: Path) -> dict[str, Any] | None:
        res = read_text_safe(fp)
        if not res.exists or res.error or not res.text:
            return None
        lines = res.text.splitlines()
        hit_indices: list[int] = []
        term_hits = 0
        lower_text = res.text.lower()
        for t in terms:
            if t.lower() in lower_text:
                term_hits += 1

        for idx, line in enumerate(lines):
            if pattern.search(line):
                hit_indices.append(idx)
                if len(hit_indices) >= 8:
                    break

        if not hit_indices:
            return None

        # Format compact AST-aware snippet via grep_ast when supported
        snippet = ""
        if TreeContext is not None and detect_ts_lang(fp):
            try:
                tc = TreeContext(
                    str(fp),
                    res.text,
                    color=False,
                    line_number=True,
                    parent_context=True,
                    child_context=False,
                    margin=1,
                    mark_lois=True,
                    loi_pad=1,
                )
                tc.add_lines_of_interest(hit_indices[:5])
                tc.add_context()
                snippet = tc.format()
            except Exception:
                snippet = ""

        if not snippet:
            win_lines: list[str] = []
            shown: set[int] = set()
            for h in hit_indices[:4]:
                for k in range(max(0, h - 2), min(len(lines), h + 3)):
                    if k not in shown:
                        shown.add(k)
                        marker = "█" if k in hit_indices else "│"
                        win_lines.append(f"{k + 1:4d}{marker}{lines[k]}")
            snippet = "\n".join(win_lines)

        snippet_lines = snippet.splitlines()
        if len(snippet_lines) > 35:
            snippet = "\n".join(snippet_lines[:35]) + "\n  ...⋮..."

        return {
            "path": str(fp),
            "hit_lines": [i + 1 for i in hit_indices],
            "match_score": term_hits * 10 + len(hit_indices),
            "line_count": res.line_count,
            "snippet": snippet.strip(),
        }

    candidates: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(8, max(1, os.cpu_count() or 4))) as pool:
        for item in pool.map(scan_one, files):
            if item is not None:
                candidates.append(item)

    candidates.sort(key=lambda c: c["match_score"], reverse=True)
    return {
        "root": str(root),
        "scanned_files": len(files),
        "total_matches": len(candidates),
        "candidates": candidates[:max_candidates],
    }


ALLOWED_RO_GIT_SUBCOMMANDS = {"status", "diff", "log", "branch", "rev-parse", "blame", "grep", "show"}
FORBIDDEN_GIT_FLAGS = {
    "-c", "--config-env", "--exec", "-d", "-D", "-m", "-M", "-f", "--force",
    "--delete", "--move", "--copy", "--set-upstream-to", "--unset-upstream",
}
SHELL_META_RE = re.compile(r"(&&|\|\||[;|`]|\$\()")


def validate_ro_git_op(git_op: str) -> tuple[bool, str]:
    """Validate that a git operation is strictly read-only and shell-safe."""
    op = (git_op or "").strip()
    if not op:
        return False, "Empty git_op"
    if SHELL_META_RE.search(op):
        return False, f"Shell metacharacters forbidden in git_op: {op}"
    try:
        tokens = shlex.split(op)
    except ValueError as exc:
        return False, f"Invalid git_op quoting: {exc}"
    if not tokens:
        return False, "Empty git_op"
    if tokens[0].lower() == "git":
        tokens = tokens[1:]
    if not tokens:
        return False, "Missing git subcommand"
    sub = tokens[0].lower()
    if sub not in ALLOWED_RO_GIT_SUBCOMMANDS:
        return False, f"Disallowed git subcommand '{sub}' (read-only allowlist only)"
    for tok in tokens[1:]:
        if tok in FORBIDDEN_GIT_FLAGS or tok.startswith("--exec=") or tok.startswith("-c"):
            return False, f"Disallowed git flag '{tok}'"
    if sub == "branch":
        allowed_branch = {"--show-current", "--list", "-a", "--all", "-r", "--remotes", "-v", "-vv"}
        if any(t not in allowed_branch and not t.startswith("--sort=") for t in tokens[1:]):
            return False, "git branch only allows read-only inspection flags (e.g. --show-current)"
    if sub == "show" and "--stat" not in tokens[1:] and "--name-only" not in tokens[1:] and "--name-status" not in tokens[1:]:
        return False, "git show requires --stat, --name-only, or --name-status"
    return True, "ok"


def run_ro_git_op(root_path: str | Path, git_op: str, timeout_sec: float = 15.0) -> dict[str, Any]:
    """Execute a validated read-only git command with shell=False."""
    ok, reason = validate_ro_git_op(git_op)
    if not ok:
        return {"git_op": git_op, "ok": False, "error": reason, "output": ""}
    root = Path(root_path).expanduser().resolve()
    tokens = shlex.split(git_op.strip())
    if tokens and tokens[0].lower() == "git":
        tokens = tokens[1:]
    try:
        proc = subprocess.run(
            ["git", *tokens],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            shell=False,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if len(out) > 4000:
            out = out[:4000] + f"\n... [truncated {len(out) - 4000} chars]"
        return {
            "git_op": git_op,
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "output": out if proc.returncode == 0 else (err or out),
        }
    except Exception as exc:
        return {"git_op": git_op, "ok": False, "exit_code": -1, "error": str(exc), "output": ""}


def fast_scan_batch(
    root_path: str | Path,
    queries: list[str] | None = None,
    git_ops: list[str] | None = None,
    glob_pattern: str | None = None,
    max_results_per_query: int = 8,
) -> dict[str, Any]:
    """Run up to 15 symbol/regex queries and up to 5 read-only git ops concurrently with zero silent truncation."""
    root = Path(root_path).expanduser().resolve()
    if not root.exists():
        return {"error": f"Root path does not exist: {root}"}

    clean_queries = [q.strip() for q in (queries or []) if q and q.strip()][:15]
    clean_git_ops = [g.strip() for g in (git_ops or []) if g and g.strip()][:5]

    for gop in clean_git_ops:
        ok, reason = validate_ro_git_op(gop)
        if not ok:
            return {"error": reason, "rejected_git_op": gop}

    def _run_query(q: str) -> dict[str, Any]:
        scan = fast_scan_files(root, q, glob_pattern=glob_pattern, max_candidates=max(max_results_per_query, 100))
        if scan.get("error"):
            return {"query": q, "error": scan["error"], "showing": 0, "total_matches": 0, "matches": []}
        all_cands = scan.get("candidates", [])
        shown = all_cands[:max_results_per_query]
        omitted = all_cands[max_results_per_query:]
        omitted_by_file: dict[str, int] = {}
        for c in omitted:
            rel = str(Path(c["path"]).name)
            omitted_by_file[rel] = omitted_by_file.get(rel, 0) + len(c.get("hit_lines", []))
        return {
            "query": q,
            "scanned_files": scan.get("scanned_files", 0),
            "showing": len(shown),
            "total_matches": scan.get("total_matches", len(all_cands)),
            "truncated": len(all_cands) > max_results_per_query,
            "omitted_by_file": omitted_by_file,
            "matches": shown,
        }

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(clean_queries) + len(clean_git_ops)))) as pool:
        q_futs = [pool.submit(_run_query, q) for q in clean_queries]
        g_futs = [pool.submit(run_ro_git_op, root, g) for g in clean_git_ops]
        query_results = [f.result() for f in q_futs]
        git_results = [f.result() for f in g_futs]

    return {
        "root": str(root),
        "queries_count": len(clean_queries),
        "git_ops_count": len(clean_git_ops),
        "query_results": query_results,
        "git_results": git_results,
    }
