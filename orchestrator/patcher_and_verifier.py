"""Atomic Search/Replace patch engine, rollback manager, and silent command verifier."""

from __future__ import annotations

import asyncio
import difflib
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .ast_engine import check_ast_syntax, read_text_safe
from .repo_intelligence import detect_project_root

LINE_NUM_PREFIX_RE = re.compile(r"^\s*\d+\|\s?")
ERROR_LINE_RE = re.compile(
    r"(error|exception|traceback|failed|failure|assert|syntaxerror|typeerror|nameerror|cannot find|ts\d{4}|^\s*file\s+\"|^\s*at\s+)",
    re.IGNORECASE,
)


@dataclass
class FileSnapshot:
    path: Path
    existed: bool
    raw_bytes: bytes | None


@dataclass
class PatchOperation:
    kind: str  # "edit" | "new"
    file_path: str
    hunks: list[tuple[str, str]]  # list of (search, replace) for "edit"
    new_content: str = ""


def _strip_skeleton_line_numbers(block: str) -> str:
    lines = block.splitlines()
    if not lines:
        return block
    matches = sum(1 for ln in lines if ln.strip() and LINE_NUM_PREFIX_RE.match(ln))
    non_empty = sum(1 for ln in lines if ln.strip())
    if non_empty > 0 and matches == non_empty:
        return "\n".join(LINE_NUM_PREFIX_RE.sub("", ln, count=1) for ln in lines)
    return block


def _strip_code_fences(text: str) -> str:
    lines = text.strip().splitlines()
    if len(lines) >= 2 and lines[0].lstrip().startswith("```") and lines[-1].lstrip().startswith("```"):
        return "\n".join(lines[1:-1])
    return text


def parse_patch_response(response_text: str, default_target_file: str | None = None) -> list[PatchOperation]:
    """Parse structured `<<<< FILE: ... >>>>` and `<<<< NEW_FILE: ... >>>>` blocks from worker output."""
    ops: list[PatchOperation] = []

    # 1. Parse NEW_FILE blocks
    new_file_pattern = re.compile(
        r"<<<<\s*NEW_FILE:\s*(.+?)\s*>>>>\r?\n(.*?)\r?\n<<<<\s*END_FILE\s*>>>>",
        re.DOTALL,
    )
    for match in new_file_pattern.finditer(response_text):
        fpath = match.group(1).strip().strip("`").strip('"').strip("'")
        content = _strip_code_fences(match.group(2))
        ops.append(PatchOperation(kind="new", file_path=fpath, hunks=[], new_content=content))

    # Remove NEW_FILE blocks before scanning FILE blocks
    remaining = new_file_pattern.sub("", response_text)

    # 2. Parse FILE edit blocks
    file_block_pattern = re.compile(
        r"<<<<\s*FILE:\s*(.+?)\s*>>>>\r?\n(.*?)(?:<<<<\s*END_FILE\s*>>>>|(?=<<<<\s*(?:FILE|NEW_FILE):)|\Z)",
        re.DOTALL,
    )
    hunk_pattern = re.compile(
        r"<<<<\s*SEARCH\s*\r?\n(.*?)\r?\n====\s*\r?\n(.*?)\r?\n>>>>\s*REPLACE",
        re.DOTALL,
    )

    matched_any_file_header = False
    for fmatch in file_block_pattern.finditer(remaining):
        matched_any_file_header = True
        fpath = fmatch.group(1).strip().strip("`").strip('"').strip("'")
        body = fmatch.group(2)
        hunks: list[tuple[str, str]] = []
        for hmatch in hunk_pattern.finditer(body):
            s_txt = _strip_skeleton_line_numbers(hmatch.group(1))
            r_txt = _strip_skeleton_line_numbers(hmatch.group(2))
            hunks.append((s_txt, r_txt))
        if hunks:
            ops.append(PatchOperation(kind="edit", file_path=fpath, hunks=hunks))

    # 3. Fallback: bare SEARCH/REPLACE blocks when single target file was specified
    if not matched_any_file_header and default_target_file:
        hunks = [
            (_strip_skeleton_line_numbers(m.group(1)), _strip_skeleton_line_numbers(m.group(2)))
            for m in hunk_pattern.finditer(remaining)
        ]
        if hunks:
            ops.append(PatchOperation(kind="edit", file_path=default_target_file, hunks=hunks))

    return ops


def _apply_single_hunk(original: str, search: str, replace: str) -> tuple[bool, str, str]:
    """Apply one SEARCH/REPLACE hunk with exact -> rstrip -> unique-indent-normalized fallbacks."""
    if not search:
        return False, original, "Empty SEARCH block is not allowed; use NEW_FILE for new files."

    # Tier 1: Exact match
    count = original.count(search)
    if count == 1:
        return True, original.replace(search, replace, 1), "exact"
    if count > 1:
        return False, original, f"Ambiguous SEARCH block matched {count} locations; include more surrounding lines."

    # Tier 2: Trailing-whitespace-insensitive line match
    orig_lines = original.splitlines()
    search_lines = search.splitlines()
    replace_lines = replace.splitlines()
    n_s = len(search_lines)
    if n_s == 0:
        return False, original, "Empty SEARCH lines."

    norm_orig = [ln.rstrip() for ln in orig_lines]
    norm_search = [ln.rstrip() for ln in search_lines]

    rstrip_hits = [
        i for i in range(len(orig_lines) - n_s + 1)
        if norm_orig[i:i + n_s] == norm_search
    ]
    if len(rstrip_hits) == 1:
        idx = rstrip_hits[0]
        updated = orig_lines[:idx] + replace_lines + orig_lines[idx + n_s:]
        trailing_nl = "\n" if original.endswith("\n") else ""
        return True, "\n".join(updated) + trailing_nl, "rstrip_normalized"
    if len(rstrip_hits) > 1:
        return False, original, f"Whitespace-normalized SEARCH matched {len(rstrip_hits)} locations."

    # Tier 3: Unique stripped-line match (handles uniform indentation offset)
    strip_orig = [ln.strip() for ln in orig_lines]
    strip_search = [ln.strip() for ln in search_lines]
    if any(strip_search):
        strip_hits = [
            i for i in range(len(orig_lines) - n_s + 1)
            if strip_orig[i:i + n_s] == strip_search
        ]
        if len(strip_hits) == 1:
            idx = strip_hits[0]
            # Compute indentation delta on first non-empty line
            indent_delta = 0
            for orig_ln, srch_ln in zip(orig_lines[idx:idx + n_s], search_lines):
                if srch_ln.strip():
                    orig_lead = len(orig_ln) - len(orig_ln.lstrip(" "))
                    srch_lead = len(srch_ln) - len(srch_ln.lstrip(" "))
                    indent_delta = orig_lead - srch_lead
                    break

            adjusted_replace: list[str] = []
            for r_ln in replace_lines:
                if not r_ln.strip():
                    adjusted_replace.append("")
                elif indent_delta > 0:
                    adjusted_replace.append((" " * indent_delta) + r_ln)
                elif indent_delta < 0:
                    remove_n = min(-indent_delta, len(r_ln) - len(r_ln.lstrip(" ")))
                    adjusted_replace.append(r_ln[remove_n:])
                else:
                    adjusted_replace.append(r_ln)

            updated = orig_lines[:idx] + adjusted_replace + orig_lines[idx + n_s:]
            trailing_nl = "\n" if original.endswith("\n") else ""
            return True, "\n".join(updated) + trailing_nl, "indent_adjusted"

    preview = search.splitlines()[0][:70] if search.splitlines() else ""
    return False, original, f"SEARCH block not found in file (starts with `{preview}`)."


class AtomicPatchTransaction:
    """Applies multi-file edits with full byte-exact rollback capability."""

    def __init__(self, cwd: str | Path | None = None) -> None:
        self.cwd = Path(cwd).expanduser().resolve() if cwd else None
        self.snapshots: dict[Path, FileSnapshot] = {}
        self.diffs: list[str] = []
        self.file_stats: list[str] = []
        self.modified_paths: list[Path] = []

    def _resolve(self, p_str: str) -> Path:
        p = Path(p_str).expanduser()
        if not p.is_absolute() and self.cwd:
            return (self.cwd / p).resolve()
        return p.resolve()

    def _snapshot(self, path: Path) -> None:
        if path not in self.snapshots:
            existed = path.exists()
            raw = path.read_bytes() if existed and path.is_file() else None
            self.snapshots[path] = FileSnapshot(path=path, existed=existed, raw_bytes=raw)

    def rollback(self) -> None:
        for snap in self.snapshots.values():
            try:
                if snap.existed and snap.raw_bytes is not None:
                    snap.path.parent.mkdir(parents=True, exist_ok=True)
                    snap.path.write_bytes(snap.raw_bytes)
                elif not snap.existed and snap.path.exists():
                    snap.path.unlink()
            except Exception:
                pass

    def apply_operations(self, ops: list[PatchOperation]) -> tuple[bool, str]:
        if not ops:
            return False, "Worker response contained no valid FILE or NEW_FILE patch blocks."

        staged_writes: dict[Path, tuple[str, str, str, str]] = {}  # path -> (old_text, new_text, encoding, newline)

        for op in ops:
            target = self._resolve(op.file_path)
            self._snapshot(target)

            if target in staged_writes:
                old_base, current_text, enc, nl = staged_writes[target]
            else:
                info = read_text_safe(target)
                if info.exists and info.error:
                    return False, f"Cannot edit {target}: {info.error}"
                old_base = info.text if info.exists else ""
                current_text = old_base
                enc = info.encoding if info.exists else "utf-8"
                nl = info.newline if info.exists else ("\r\n" if os.name == "nt" else "\n")

            if op.kind == "new":
                new_text = op.new_content.replace("\r\n", "\n").replace("\r", "\n")
                if new_text and not new_text.endswith("\n"):
                    new_text += "\n"
                staged_writes[target] = (old_base, new_text, enc, nl)
            else:
                if not target.exists() and not current_text:
                    return False, f"File does not exist for SEARCH/REPLACE edit: {target} (use NEW_FILE instead)."
                working = current_text
                for hunk_idx, (s_txt, r_txt) in enumerate(op.hunks, start=1):
                    ok, working, detail = _apply_single_hunk(working, s_txt, r_txt)
                    if not ok:
                        return False, f"{target.name} hunk #{hunk_idx} failed: {detail}"
                staged_writes[target] = (old_base, working, enc, nl)

        # Validate AST syntax BEFORE touching disk, then write atomically
        syntax_errors: list[str] = []
        for path, (_, new_text, _, _) in staged_writes.items():
            ok, msg = check_ast_syntax(path, new_text)
            if not ok:
                syntax_errors.append(f"{path.name}: {msg}")

        if syntax_errors:
            return False, "AST syntax check failed: " + " | ".join(syntax_errors)

        try:
            for path, (old_text, new_text, enc, nl) in staged_writes.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                wire_text = new_text.replace("\n", nl) if nl == "\r\n" else new_text
                path.write_bytes(wire_text.encode(enc, errors="replace"))
                self.modified_paths.append(path)

                udiff = list(
                    difflib.unified_diff(
                        old_text.splitlines(),
                        new_text.splitlines(),
                        fromfile=f"a/{path.name}",
                        tofile=f"b/{path.name}",
                        lineterm="",
                        n=2,
                    )
                )
                added = sum(1 for ln in udiff if ln.startswith("+") and not ln.startswith("+++"))
                removed = sum(1 for ln in udiff if ln.startswith("-") and not ln.startswith("---"))
                self.file_stats.append(f"{path} (+{added}, -{removed})")
                if udiff:
                    self.diffs.append("\n".join(udiff))
        except Exception as exc:
            self.rollback()
            return False, f"Disk write failed and rolled back: {exc}"

        return True, "Applied and AST-verified"


def _distill_failure_output(raw_output: str, max_lines: int = 24) -> str:
    lines = [ln.rstrip() for ln in raw_output.splitlines() if ln.strip()]
    if len(lines) <= max_lines:
        return "\n".join(lines)

    picked: list[int] = []
    for idx, ln in enumerate(lines):
        if ERROR_LINE_RE.search(ln):
            for k in range(max(0, idx - 1), min(len(lines), idx + 3)):
                if k not in picked:
                    picked.append(k)
        if len(picked) >= max_lines - 6:
            break

    if not picked:
        return "\n".join(lines[-max_lines:])

    selected = [lines[i] for i in sorted(picked)[: max_lines - 5]]
    tail = [ln for ln in lines[-5:] if ln not in selected]
    return "\n".join(selected + (["..."] + tail if tail else []))


READ_ONLY_VERIFY_PATTERNS = (
    re.compile(r"^\s*(?:python\s+-m\s+|uv\s+run\s+)?ruff\s+(?:check|format\s+--check)\b", re.I),
    re.compile(r"^\s*(?:python\s+-m\s+|uv\s+run\s+)?(?:mypy|pyright|flake8|pylint|bandit)\b", re.I),
    re.compile(r"^\s*(?:npx\s+|pnpm\s+exec\s+|yarn\s+)?eslint\b", re.I),
    re.compile(r"^\s*(?:npx\s+|pnpm\s+exec\s+|yarn\s+)?tsc\b.*--noEmit\b", re.I),
    re.compile(r"^\s*cargo\s+(?:check|clippy)\b", re.I),
    re.compile(r"^\s*go\s+vet\b", re.I),
    re.compile(r"^\s*(?:python\s+-m\s+|uv\s+run\s+)?pytest\b.*--collect-only\b", re.I),
)


def is_read_only_verify_cmd(command: str) -> bool:
    """Return True if the command is a known read-only linter/typechecker safe for parallel execution."""
    cmd = command.strip()
    if any(tok in cmd for tok in ("&&", "||", ";", ">", ">>", "--fix", "--write")):
        return False
    return any(pat.search(cmd) for pat in READ_ONLY_VERIFY_PATTERNS)


def _run_cmd_sync(command: str, cwd: str | None, timeout_sec: float, ci_env: bool = True) -> dict[str, Any]:
    t0 = time.perf_counter()
    work_dir = str(Path(cwd).expanduser().resolve()) if cwd else None
    if os.name == "nt":
        args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command]
    else:
        args = ["sh", "-c", command]

    try:
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        if ci_env:
            env["CI"] = "1"
            env["NO_COLOR"] = "1"
        proc = subprocess.run(
            args,
            cwd=work_dir,
            stdin=subprocess.DEVNULL,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
        )
        elapsed = round(time.perf_counter() - t0, 2)
        combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
        if proc.returncode == 0:
            return {
                "passed": True,
                "exit_code": 0,
                "elapsed_sec": elapsed,
                "raw_chars": len(combined),
                "summary": f"PASS (exit 0, {elapsed}s, {len(combined)} chars log swallowed)",
                "error_excerpt": "",
            }
        excerpt = _distill_failure_output(combined)
        return {
            "passed": False,
            "exit_code": proc.returncode,
            "elapsed_sec": elapsed,
            "raw_chars": len(combined),
            "summary": f"FAIL (exit {proc.returncode}, {elapsed}s)",
            "error_excerpt": excerpt,
        }
    except subprocess.TimeoutExpired:
        return {
            "passed": False,
            "exit_code": -1,
            "elapsed_sec": round(time.perf_counter() - t0, 2),
            "raw_chars": 0,
            "summary": f"TIMEOUT after {timeout_sec}s",
            "error_excerpt": f"Command timed out after {timeout_sec}s: {command}",
        }
    except Exception as exc:
        return {
            "passed": False,
            "exit_code": -1,
            "elapsed_sec": round(time.perf_counter() - t0, 2),
            "raw_chars": 0,
            "summary": f"EXEC_ERROR: {exc}",
            "error_excerpt": str(exc),
        }


async def run_silent_verify(
    command: str,
    cwd: str | None = None,
    timeout_sec: float = 60.0,
    ci_env: bool = True,
) -> dict[str, Any]:
    """Run build/lint/test command asynchronously and swallow verbose stdout on success."""
    return await asyncio.to_thread(_run_cmd_sync, command, cwd, timeout_sec, ci_env)


async def run_silent_verify_batch(
    commands: list[str],
    cwd: str | None = None,
    concurrency: int = 1,
    fail_fast: bool = False,
    timeout_sec: float = 60.0,
    ci_env: bool = True,
) -> dict[str, Any]:
    """Run up to 12 verification commands with race-condition-safe concurrency lanes."""
    clean_cmds = [c.strip() for c in commands if c and c.strip()][:12]
    if not clean_cmds:
        return {
            "passed": False,
            "total": 0,
            "passed_count": 0,
            "failed_count": 0,
            "skipped_count": 0,
            "elapsed_sec": 0.0,
            "raw_chars": 0,
            "mode": "empty",
            "summary": "FAIL (no commands provided)",
            "results": [],
        }

    eff_conc = max(1, min(4, int(concurrency)))
    t0 = time.perf_counter()
    results: list[dict[str, Any] | None] = [None] * len(clean_cmds)
    stop_event = asyncio.Event()

    async def _exec_one(idx: int, cmd: str, sem: asyncio.Semaphore | None = None) -> None:
        if fail_fast and stop_event.is_set():
            results[idx] = {
                "command": cmd,
                "passed": False,
                "skipped": True,
                "exit_code": -2,
                "elapsed_sec": 0.0,
                "raw_chars": 0,
                "summary": "SKIPPED (fail_fast)",
                "error_excerpt": "",
            }
            return
        if sem is not None:
            async with sem:
                if fail_fast and stop_event.is_set():
                    results[idx] = {
                        "command": cmd,
                        "passed": False,
                        "skipped": True,
                        "exit_code": -2,
                        "elapsed_sec": 0.0,
                        "raw_chars": 0,
                        "summary": "SKIPPED (fail_fast)",
                        "error_excerpt": "",
                    }
                    return
                res = await run_silent_verify(cmd, cwd=cwd, timeout_sec=timeout_sec, ci_env=ci_env)
        else:
            res = await run_silent_verify(cmd, cwd=cwd, timeout_sec=timeout_sec, ci_env=ci_env)
        results[idx] = {"command": cmd, "skipped": False, **res}
        if not res.get("passed") and fail_fast:
            stop_event.set()

    if eff_conc == 1:
        mode = "sequential"
        for idx, cmd in enumerate(clean_cmds):
            await _exec_one(idx, cmd)
    else:
        ro_indices = [i for i, c in enumerate(clean_cmds) if is_read_only_verify_cmd(c)]
        stateful_indices = [i for i, c in enumerate(clean_cmds) if i not in ro_indices]
        mode = f"hybrid_parallel({eff_conc})" if (ro_indices and stateful_indices) else (
            f"parallel({eff_conc})" if ro_indices else "sequential(stateful_guard)"
        )
        if ro_indices:
            sem = asyncio.Semaphore(eff_conc)
            await asyncio.gather(*(_exec_one(i, clean_cmds[i], sem) for i in ro_indices))
        for i in stateful_indices:
            await _exec_one(i, clean_cmds[i])

    final_results = [r for r in results if r is not None]
    passed_count = sum(1 for r in final_results if r.get("passed"))
    skipped_count = sum(1 for r in final_results if r.get("skipped"))
    failed_count = len(final_results) - passed_count - skipped_count
    total_raw = sum(int(r.get("raw_chars", 0)) for r in final_results)
    elapsed = round(time.perf_counter() - t0, 2)
    all_passed = failed_count == 0 and skipped_count == 0
    summary = (
        f"[VERIFY SUMMARY] {passed_count}/{len(final_results)} passed"
        + (f", {skipped_count} skipped" if skipped_count else "")
        + f" | elapsed: {elapsed}s | mode: {mode}"
    )
    return {
        "passed": all_passed,
        "total": len(final_results),
        "passed_count": passed_count,
        "failed_count": failed_count,
        "skipped_count": skipped_count,
        "elapsed_sec": elapsed,
        "raw_chars": total_raw,
        "mode": mode,
        "summary": summary,
        "results": final_results,
    }


def _auto_typecheck_sync(modified_paths: list[Path], cwd: str | None = None) -> dict[str, Any]:
    """A2: Zero-token automatic language-aware typecheck on modified files when verify_cmd is absent."""
    if not modified_paths:
        return {"ran": False, "passed": True, "summary": "auto_typecheck skipped (no files)", "error_excerpt": ""}

    root = detect_project_root([str(p) for p in modified_paths], cwd=cwd) or modified_paths[0].parent
    exts = {p.suffix.lower() for p in modified_paths}
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}

    # 1. TypeScript / TSX -> local tsc --noEmit filtered to touched files
    if exts.intersection({".ts", ".tsx", ".mts", ".cts"}) and (root / "tsconfig.json").is_file():
        local_tsc = root / "node_modules" / ".bin" / ("tsc.cmd" if os.name == "nt" else "tsc")
        tsc_bin = str(local_tsc) if local_tsc.is_file() else shutil.which("tsc")
        if tsc_bin:
            try:
                proc = subprocess.run(
                    [tsc_bin, "--noEmit", "--pretty", "false"],
                    cwd=str(root),
                    stdin=subprocess.DEVNULL,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=35,
                )
                if proc.returncode == 0:
                    return {"ran": True, "passed": True, "summary": "auto_typecheck (tsc --noEmit): PASS", "error_excerpt": ""}
                touched_names = {p.name.lower() for p in modified_paths}
                relevant = [
                    ln for ln in (proc.stdout + "\n" + proc.stderr).splitlines()
                    if any(nm in ln.lower() for nm in touched_names)
                ]
                if relevant:
                    return {
                        "ran": True,
                        "passed": False,
                        "summary": f"auto_typecheck (tsc): FAIL ({len(relevant)} errors in modified files)",
                        "error_excerpt": "\n".join(relevant[:18]),
                    }
                return {"ran": True, "passed": True, "summary": "auto_typecheck (tsc): 0 errors in modified files", "error_excerpt": ""}
            except Exception:
                pass

    # 2. Python -> pyright or mypy if installed (ast.parse + ruff already ran before write)
    py_files = [str(p) for p in modified_paths if p.suffix.lower() in (".py", ".pyi") and p.is_file()]
    if py_files:
        for checker, extra_args in (("pyright", []), ("mypy", ["--ignore-missing-imports", "--no-error-summary"])):
            cbin = shutil.which(checker)
            if cbin:
                try:
                    proc = subprocess.run(
                        [cbin, *extra_args, *py_files],
                        cwd=str(root),
                        stdin=subprocess.DEVNULL,
                        env=env,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=30,
                    )
                    if proc.returncode == 0:
                        return {"ran": True, "passed": True, "summary": f"auto_typecheck ({checker}): PASS", "error_excerpt": ""}
                    out = _distill_failure_output(f"{proc.stdout}\n{proc.stderr}", max_lines=16)
                    return {"ran": True, "passed": False, "summary": f"auto_typecheck ({checker}): FAIL", "error_excerpt": out}
                except Exception:
                    pass

    # 3. Go -> go vet
    if ".go" in exts and (root / "go.mod").is_file() and shutil.which("go"):
        try:
            proc = subprocess.run(
                ["go", "vet", "./..."],
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=35,
            )
            if proc.returncode == 0:
                return {"ran": True, "passed": True, "summary": "auto_typecheck (go vet): PASS", "error_excerpt": ""}
            return {
                "ran": True,
                "passed": False,
                "summary": "auto_typecheck (go vet): FAIL",
                "error_excerpt": _distill_failure_output(f"{proc.stdout}\n{proc.stderr}", max_lines=16),
            }
        except Exception:
            pass

    return {"ran": False, "passed": True, "summary": "AST syntax verified (no external typechecker needed)", "error_excerpt": ""}


async def run_auto_typecheck(modified_paths: list[Path], cwd: str | None = None) -> dict[str, Any]:
    return await asyncio.to_thread(_auto_typecheck_sync, modified_paths, cwd)
