"""B4: Single-call `smart_git_ship` (Secret Shield + Noise-Filtered Diff + Free Commit/PR Gen + Push/PR)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .ast_engine import is_secret_file
from .config import TELEMETRY, OrchestratorConfig, estimate_tokens
from .deepseek_worker import call_evren_deepseek
from .telemetry_db import record_stage_event

NOISE_EXCLUDES = [
    ":(exclude)package-lock.json",
    ":(exclude)yarn.lock",
    ":(exclude)pnpm-lock.yaml",
    ":(exclude)uv.lock",
    ":(exclude)Cargo.lock",
    ":(exclude)poetry.lock",
    ":(exclude)*.min.js",
    ":(exclude)*.min.css",
    ":(exclude)dist/**",
    ":(exclude)build/**",
]

SECRET_CONTENT_PATTERNS = [
    ("OpenRouter API Key", re.compile(r"sk-or-v1-[A-Za-z0-9]{20,}")),
    ("OpenAI/DeepSeek API Key", re.compile(r"\bsk-[A-Za-z0-9]{24,}")),
    ("Firecrawl API Key", re.compile(r"\bfc-[A-Za-z0-9]{20,}")),
    ("NVIDIA API Key", re.compile(r"\bnvapi-[A-Za-z0-9_\-]{20,}")),
    ("EVREN API Key", re.compile(r"\bevren_[A-Za-z0-9_\-]{20,}")),
    ("GitHub Token", re.compile(r"\b(ghp_|github_pat_|gho_|ghu_)[A-Za-z0-9_]{20,}")),
    ("Google API Key", re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}")),
    ("AWS Access Key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Private Key Block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]

COMMIT_SYS_PROMPT = (
    "You are a concise Git commit & PR writer. Output strictly valid JSON with keys "
    '{"commit_message": "type(scope): concise imperative summary <= 72 chars", '
    '"pr_title": "concise PR title", "pr_body": "3-5 bullet markdown summary of changes"}. '
    "No markdown code fences, JSON only."
)


def _git_run(repo_dir: Path, args: list[str], timeout: float = 30.0) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _scan_secrets_in_git(repo_dir: Path, changed_files: list[str], diff_text: str) -> list[str]:
    findings: list[str] = []
    for f in changed_files:
        if is_secret_file(f):
            findings.append(f"Secret filename blocked: `{f}`")

    curr_file = "unknown"
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            curr_file = line[6:].strip()
            continue
        if line.startswith("+") and not line.startswith("+++"):
            added = line[1:]
            for label, pat in SECRET_CONTENT_PATTERNS:
                if pat.search(added):
                    findings.append(f"{label} detected in added line of `{curr_file}`")
                    if len(findings) >= 8:
                        return findings
    return findings


def _parse_porcelain_files(porcelain: str) -> list[str]:
    files: list[str] = []
    for ln in porcelain.splitlines():
        if len(ln) < 4:
            continue
        path_part = ln[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        path_part = path_part.strip('"')
        if path_part:
            files.append(path_part)
    return files


async def _generate_commit_and_pr_text(
    cfg: OrchestratorConfig,
    stat_text: str,
    filtered_diff: str,
) -> tuple[dict[str, str], str, dict[str, int]]:
    prompt = f"DIFF STAT:\n{stat_text[:1500]}\n\nFILTERED DIFF:\n{filtered_diff[:10000]}"
    msgs = [
        {"role": "system", "content": COMMIT_SYS_PROMPT},
        {"role": "user", "content": prompt},
    ]

    used_model = "heuristic-fallback"
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    raw_reply = ""

    if cfg.evren_api_key:
        ok, txt, m, u = await call_evren_deepseek(cfg, msgs, max_tokens=1200, prefer_fast=True)
        if ok and txt.strip():
            raw_reply, used_model, usage = txt.strip(), m, u

    if raw_reply:
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_reply.strip(), flags=re.DOTALL)
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict) and parsed.get("commit_message"):
                return (
                    {
                        "commit_message": str(parsed["commit_message"])[:100],
                        "pr_title": str(parsed.get("pr_title") or parsed["commit_message"])[:100],
                        "pr_body": str(parsed.get("pr_body") or stat_text[:600]),
                    },
                    used_model,
                    usage,
                )
        except Exception:
            pass

    first_stat = stat_text.splitlines()[0] if stat_text.splitlines() else "update project files"
    fallback_msg = f"chore: update changes ({first_stat[:48]})"
    return (
        {"commit_message": fallback_msg, "pr_title": fallback_msg, "pr_body": stat_text[:600]},
        used_model,
        usage,
    )


async def run_smart_git_ship(
    cfg: OrchestratorConfig,
    repo_path: str,
    action: str = "inspect",
    files: list[str] | None = None,
    message: str | None = None,
    branch: str | None = None,
    base_branch: str | None = None,
) -> dict[str, Any]:
    """
    Token-saving Git/GitHub workflow:
    - action='inspect': secret check + filtered stat + suggested commit message (no mutation)
    - action='commit': selective add + commit
    - action='push': selective add + commit (if dirty) + push
    - action='pr': selective add + commit (if dirty) + push + `gh pr create`
    """
    t0 = time.perf_counter()
    repo = Path(repo_path).expanduser().resolve()
    if not repo.exists():
        return {"status": "ERROR", "error": f"Repository path not found: {repo}"}

    rc, _, err = await asyncio.to_thread(_git_run, repo, ["rev-parse", "--is-inside-work-tree"])
    if rc != 0:
        return {"status": "NOT_A_GIT_REPO", "error": err.strip() or f"{repo} is not a git repository"}

    _, curr_branch_out, _ = await asyncio.to_thread(_git_run, repo, ["rev-parse", "--abbrev-ref", "HEAD"])
    curr_branch = curr_branch_out.strip() or "main"

    if branch and branch != curr_branch and action in ("commit", "push", "pr"):
        brc, _, berr = await asyncio.to_thread(_git_run, repo, ["checkout", "-B", branch])
        if brc != 0:
            return {"status": "BRANCH_ERROR", "error": berr.strip()}
        curr_branch = branch

    _, porcelain, _ = await asyncio.to_thread(_git_run, repo, ["status", "--porcelain"])
    all_changed = _parse_porcelain_files(porcelain)
    target_files = [f.strip() for f in (files or []) if f.strip()] or all_changed

    # Compute full raw diff size for token-savings telemetry, and filtered diff for LLM/security check
    _, full_diff_raw, _ = await asyncio.to_thread(_git_run, repo, ["diff", "HEAD"])
    _, stat_out, _ = await asyncio.to_thread(_git_run, repo, ["diff", "HEAD", "--stat", "--", *NOISE_EXCLUDES])
    _, filtered_diff, _ = await asyncio.to_thread(_git_run, repo, ["diff", "HEAD", "--", *NOISE_EXCLUDES])

    # Include untracked non-secret target previews if filtered_diff is empty
    if not filtered_diff.strip() and target_files:
        previews = []
        for tf in target_files[:8]:
            fp = repo / tf
            if fp.is_file() and not is_secret_file(fp):
                try:
                    previews.append(f"+++ b/{tf}\n" + "\n".join("+" + ln for ln in fp.read_text(encoding="utf-8", errors="ignore").splitlines()[:80]))
                except Exception:
                    pass
        filtered_diff = "\n".join(previews)

    # Secret shield BEFORE staging or sending to any LLM
    secret_hits = _scan_secrets_in_git(repo, target_files, filtered_diff)
    if secret_hits:
        return {
            "status": "BLOCKED_SECRET_DETECTED",
            "branch": curr_branch,
            "blocked_reasons": secret_hits,
            "message": "Aborted Git operation to prevent secret/credential leakage.",
        }

    raw_tokens_avoided = estimate_tokens(porcelain + "\n" + full_diff_raw + "\n" + stat_out)

    if action == "inspect":
        gen, gen_model, gen_usage = await _generate_commit_and_pr_text(cfg, stat_out, filtered_diff) if all_changed else (
            {"commit_message": "", "pr_title": "", "pr_body": ""}, "none", {"prompt_tokens": 0, "completion_tokens": 0}
        )
        res = {
            "status": "INSPECT_OK",
            "branch": curr_branch,
            "changed_files_count": len(all_changed),
            "changed_files": all_changed[:25],
            "diff_stat": stat_out.strip()[:1200],
            "suggested_commit_message": gen["commit_message"],
            "message_generator": gen_model,
        }
        ret_tok = estimate_tokens(json.dumps(res, ensure_ascii=False))
        res["architect_tokens_saved_est"] = max(0, raw_tokens_avoided - ret_tok)
        record_stage_event(
            stage="git_ship",
            tool_name="smart_git_ship",
            model=f"git+{gen_model}",
            input_tokens=gen_usage.get("prompt_tokens", 0),
            output_tokens=gen_usage.get("completion_tokens", 0),
            raw_tokens_avoided=raw_tokens_avoided,
            returned_tokens=ret_tok,
            duration_ms=int((time.perf_counter() - t0) * 1000),
            status="ok",
            detail=f"inspect ({len(all_changed)} files)",
        )
        return res

    # Mutating actions: commit / push / pr
    gen_model = "user-provided"
    gen_usage = {"prompt_tokens": 0, "completion_tokens": 0}
    pr_title = message or ""
    pr_body = stat_out.strip()[:800]
    commit_hash = ""
    committed = False

    if target_files:
        commit_msg = (message or "").strip()
        if not commit_msg or action == "pr":
            gen, gen_model, gen_usage = await _generate_commit_and_pr_text(cfg, stat_out, filtered_diff)
            if not commit_msg:
                commit_msg = gen["commit_message"]
            pr_title = gen["pr_title"]
            pr_body = gen["pr_body"]

        # Selective stage (only non-secret target files)
        safe_stage = [f for f in target_files if not is_secret_file(f)]
        arc, _, aerr = await asyncio.to_thread(_git_run, repo, ["add", "--", *safe_stage])
        if arc != 0:
            return {"status": "GIT_ADD_FAILED", "error": aerr.strip()}

        crc, cout, cerr = await asyncio.to_thread(_git_run, repo, ["commit", "-m", commit_msg])
        if crc != 0:
            if "nothing to commit" not in (cout + cerr).lower():
                return {"status": "GIT_COMMIT_FAILED", "error": (cerr or cout).strip()[:400]}
        else:
            committed = True
            _, hash_out, _ = await asyncio.to_thread(_git_run, repo, ["rev-parse", "--short", "HEAD"])
            commit_hash = hash_out.strip()
    else:
        commit_msg = message or "(working tree clean)"

    pushed = False
    push_detail = ""
    if action in ("push", "pr"):
        prc, pout, perr = await asyncio.to_thread(_git_run, repo, ["push", "-u", "origin", curr_branch], 60.0)
        if prc != 0:
            return {
                "status": "GIT_PUSH_FAILED",
                "branch": curr_branch,
                "committed": committed,
                "commit": commit_hash,
                "error": (perr or pout).strip()[:400],
            }
        pushed = True
        push_detail = (perr or pout).strip().splitlines()[-1] if (perr or pout).strip() else "pushed"

    pr_url = ""
    if action == "pr":
        gh_bin = shutil.which("gh")
        if not gh_bin:
            return {
                "status": "PUSHED_NO_GH_CLI",
                "branch": curr_branch,
                "commit": commit_hash,
                "message": commit_msg,
                "pushed": pushed,
                "error": "`gh` CLI is not installed in PATH; branch was pushed so you can open PR on GitHub.",
            }
        gh_cmd = [gh_bin, "pr", "create", "--title", pr_title or commit_msg, "--body", pr_body]
        if base_branch:
            gh_cmd.extend(["--base", base_branch])
        proc = await asyncio.to_thread(
            subprocess.run,
            gh_cmd,
            cwd=str(repo),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=45,
        )
        if proc.returncode != 0:
            return {
                "status": "PR_CREATE_FAILED",
                "branch": curr_branch,
                "commit": commit_hash,
                "pushed": pushed,
                "error": (proc.stderr or proc.stdout).strip()[:400],
            }
        pr_url = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""

    res = {
        "status": "SHIPPED",
        "action": action,
        "branch": curr_branch,
        "committed": committed,
        "commit": commit_hash,
        "commit_message": commit_msg,
        "files_staged": len(target_files),
        "pushed": pushed,
        "push_info": push_detail,
        "pr_url": pr_url,
        "message_generator": gen_model,
    }
    ret_tok = estimate_tokens(json.dumps(res, ensure_ascii=False))
    TELEMETRY.record_architect_saving(porcelain + "\n" + full_diff_raw, json.dumps(res, ensure_ascii=False))
    res["architect_tokens_saved_est"] = max(0, raw_tokens_avoided - ret_tok)
    record_stage_event(
        stage="git_ship",
        tool_name="smart_git_ship",
        model=f"git+{gen_model}",
        input_tokens=gen_usage.get("prompt_tokens", 0),
        output_tokens=gen_usage.get("completion_tokens", 0),
        raw_tokens_avoided=raw_tokens_avoided,
        returned_tokens=ret_tok,
        duration_ms=int((time.perf_counter() - t0) * 1000),
        status="ok",
        detail=f"{action} {curr_branch} ({len(target_files)} files)",
    )
    return res
