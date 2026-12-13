"""End-to-end verification for A1 (Callers), A2 (Auto Typecheck), A3 (Project Card Cache), B4 (smart_git_ship), B6 (smart_debug_trace)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from orchestrator.patcher_and_verifier import run_auto_typecheck
from orchestrator.repo_intelligence import find_symbol_callers, get_project_architecture_card
from server import mcp


async def main() -> None:
    tools = [t.name for t in await mcp.list_tools()]
    assert "smart_git_ship" in tools and "smart_debug_trace" in tools, tools
    print("1. All MCP tools registered OK:", len(tools), "tools", flush=True)

    # A3: Project architecture card + mtime cache
    card1 = get_project_architecture_card(cwd=str(ROOT))
    card2 = get_project_architecture_card(cwd=str(ROOT))
    assert card1 == card2 and "Project Root:" in card1
    print("2. A3 Project Architecture Card + SQLite mtime cache OK:", card1.splitlines()[0], flush=True)

    # A1: Zero-token Caller / Blast Radius
    callers = find_symbol_callers(
        target_files=[str(ROOT / "orchestrator" / "ast_engine.py")],
        focus_symbols=["extract_smart_skeleton"],
        cwd=str(ROOT),
    )
    assert "extract_smart_skeleton" in callers and "server.py" in callers, callers
    print(f"3. A1 Caller / Blast Radius OK ({len(callers.splitlines())} call sites found, 0 tokens)", flush=True)

    # A2: Auto typecheck
    tc = await run_auto_typecheck([ROOT / "orchestrator" / "config.py"], cwd=str(ROOT))
    assert tc["passed"] is True, tc
    print("4. A2 Auto Typecheck OK:", tc["summary"], flush=True)

    # B4: smart_git_ship (Secret Shield + Auto Commit Message + Commit)
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp)
        subprocess.run(["git", "init"], cwd=repo, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@local.dev"], cwd=repo, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, capture_output=True, check=True)
        app_py = repo / "app.py"
        app_py.write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=repo, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "chore: init"], cwd=repo, capture_output=True, check=True)

        # Test secret block first!
        app_py.write_text("API_KEY = 'sk-or-v1-1234567890abcdef1234567890abcdef'\n", encoding="utf-8")
        blocked = json.loads((await mcp.call_tool("smart_git_ship", {"repo_path": str(repo), "action": "commit"})).content[0].text)
        assert blocked["status"] == "BLOCKED_SECRET_DETECTED", blocked
        print("5a. B4 smart_git_ship Secret Shield OK:", blocked["blocked_reasons"][0], flush=True)

        # Now clean code edit -> auto Conventional Commit via ERNIE/v4-flash
        app_py.write_text("def greet(name: str = 'world') -> str:\n    return f'hello {name}'\n", encoding="utf-8")
        shipped = json.loads((await mcp.call_tool("smart_git_ship", {"repo_path": str(repo), "action": "commit"})).content[0].text)
        assert shipped["status"] == "SHIPPED" and shipped["committed"] is True, shipped
        print(
            f"5b. B4 smart_git_ship Commit OK: hash={shipped['commit']}, msg='{shipped['commit_message']}', gen={shipped['message_generator']}",
            flush=True,
        )

    # B6: smart_debug_trace
    fake_trace = (
        "Traceback (most recent call last):\n"
        f'  File "{ROOT / "orchestrator" / "config.py"}", line 106, in estimate_tokens\n'
        "    return max(1, int((char_est + piece_est) / 2))\n"
        "TypeError: object of type 'NoneType' has no len()\n"
    )
    dbg = json.loads((await mcp.call_tool("smart_debug_trace", {"error_log": fake_trace, "cwd": str(ROOT)})).content[0].text)
    assert dbg["status"] == "OK" and dbg["frames_extracted"] >= 1 and dbg["root_cause_diagnosis"], dbg
    print(
        f"6. B6 smart_debug_trace OK: frames={dbg['frames_extracted']}, diag_model={dbg['diag_model']}, saved={dbg['architect_tokens_saved_est']}",
        flush=True,
    )

    # Dashboard verify
    dash = await mcp.call_tool("open_dashboard", {})
    stages = {s["stage"] for s in dash.structured_content["by_stage"]}
    assert {"git_ship", "debug_trace"}.issubset(stages), stages
    print("7. Dashboard telemetry OK:", dash.content[0].text, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
