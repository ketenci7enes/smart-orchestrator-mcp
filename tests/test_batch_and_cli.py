"""Verification tests for Batch silent_verify/scout_symbols and Subagent CLI Bridge."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import server
from orchestrator.ast_engine import fast_scan_batch, validate_ro_git_op
from orchestrator.cli import build_cli_brief
from orchestrator.deepseek_worker import build_native_subagent_pack
from orchestrator.patcher_and_verifier import (
    is_read_only_verify_cmd,
    run_silent_verify,
    run_silent_verify_batch,
)


class TestBatchAndCliBridge(unittest.TestCase):
    def test_1_backward_compat_single_verify_and_scout(self) -> None:
        res_v = asyncio.run(run_silent_verify('python -c "print(123)"', cwd=str(REPO_ROOT)))
        self.assertTrue(res_v["passed"])
        self.assertEqual(res_v["exit_code"], 0)

        out_v = json.loads(asyncio.run(server.silent_verify(command='python -c "print(456)"', cwd=str(REPO_ROOT))))
        self.assertTrue(out_v["passed"])

        out_s = json.loads(asyncio.run(server.scout_symbols(root_path=str(REPO_ROOT), query="run_silent_verify_batch")))
        self.assertGreaterEqual(out_s["total_matches"], 1)

    def test_2_batch_verify_and_fail_fast(self) -> None:
        cmds = [
            'python -c "import os; assert os.environ.get(\'CI\') == \'1\'"',
            'python -c "import sys; sys.exit(1)"',
            'python -c "print(\'should_be_skipped\')"',
        ]
        res = asyncio.run(
            run_silent_verify_batch(cmds, cwd=str(REPO_ROOT), concurrency=1, fail_fast=True)
        )
        self.assertFalse(res["passed"])
        self.assertEqual(res["total"], 3)
        self.assertEqual(res["passed_count"], 1)
        self.assertEqual(res["failed_count"], 1)
        self.assertEqual(res["skipped_count"], 1)
        self.assertTrue(res["results"][2]["skipped"])
        self.assertEqual(res["results"][2]["exit_code"], -2)

    def test_3_race_condition_read_only_classification(self) -> None:
        self.assertTrue(is_read_only_verify_cmd("ruff check orchestrator/"))
        self.assertTrue(is_read_only_verify_cmd("mypy server.py"))
        self.assertTrue(is_read_only_verify_cmd("npx tsc --noEmit"))
        self.assertTrue(is_read_only_verify_cmd("pytest --collect-only"))
        # Mutating / chained commands MUST NOT be classified read-only
        self.assertFalse(is_read_only_verify_cmd("ruff check --fix ."))
        self.assertFalse(is_read_only_verify_cmd("pytest tests/"))
        self.assertFalse(is_read_only_verify_cmd("npm run build"))
        self.assertFalse(is_read_only_verify_cmd("ruff check . && pytest"))

        res = asyncio.run(
            run_silent_verify_batch(
                ['python -c "print(1)"', 'python -c "print(2)"'],
                cwd=str(REPO_ROOT),
                concurrency=4,
            )
        )
        self.assertTrue(res["passed"])
        self.assertEqual(res["mode"], "sequential(stateful_guard)")

    def test_4_git_allowlist_security(self) -> None:
        self.assertTrue(validate_ro_git_op("status --short")[0])
        self.assertTrue(validate_ro_git_op("diff --stat")[0])
        self.assertTrue(validate_ro_git_op("log -n 5 --oneline")[0])
        self.assertTrue(validate_ro_git_op("branch --show-current")[0])

        for bad in (
            "reset --hard",
            "checkout .",
            "clean -fd",
            "commit -m x",
            "push origin main",
            "status && rm -rf /",
            "log --exec=whoami",
            "branch -D main",
        ):
            ok, _ = validate_ro_git_op(bad)
            self.assertFalse(ok, f"Expected rejection for: {bad}")

        batch = fast_scan_batch(REPO_ROOT, queries=["server"], git_ops=["reset --hard"])
        self.assertIn("error", batch)

    def test_5_no_silent_truncation(self) -> None:
        batch = fast_scan_batch(REPO_ROOT, queries=["def "], max_results_per_query=2)
        self.assertEqual(batch["queries_count"], 1)
        qr = batch["query_results"][0]
        self.assertEqual(qr["showing"], 2)
        self.assertGreater(qr["total_matches"], 2)
        self.assertTrue(qr["truncated"])
        self.assertTrue(len(qr["omitted_by_file"]) > 0)

    def test_6_cli_bridge_parity_and_exit_codes(self) -> None:
        # brief
        p_brief = subprocess.run(
            [sys.executable, "-m", "orchestrator.cli", "brief", "--cwd", str(REPO_ROOT)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(p_brief.returncode, 0)
        self.assertIn("orchestrator.cli <cmd>", p_brief.stdout)

        # skeleton json
        p_skel = subprocess.run(
            [sys.executable, "-m", "orchestrator.cli", "skeleton", "--cwd", str(REPO_ROOT), "--files", "orchestrator/cli.py", "--format", "json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(p_skel.returncode, 0, p_skel.stderr)
        skel_data = json.loads(p_skel.stdout)
        self.assertEqual(len(skel_data["files"]), 1)
        self.assertTrue(skel_data["files"][0]["exists"])

        # verify pass (exit 0) & fail (exit 1)
        p_ok = subprocess.run(
            [sys.executable, "-m", "orchestrator.cli", "verify", "--cwd", str(REPO_ROOT), "--cmds", 'python -c "print(1)"', "--format", "json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
        self.assertTrue(json.loads(p_ok.stdout)["passed"])

        p_fail = subprocess.run(
            [sys.executable, "-m", "orchestrator.cli", "verify", "--cwd", str(REPO_ROOT), "--cmds", 'python -c "import sys; sys.exit(1)"'],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(p_fail.returncode, 1)

        # rejected git op -> exit 2
        p_bad = subprocess.run(
            [sys.executable, "-m", "orchestrator.cli", "scout", "--cwd", str(REPO_ROOT), "--git", "reset --hard"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(p_bad.returncode, 2)

    def test_7_json_stdin_shell_escaping_safety(self) -> None:
        payload = json.dumps({"queries": [r"\bdef\s+run_silent_verify_batch\b"]})
        proc = subprocess.run(
            [sys.executable, "-m", "orchestrator.cli", "scout", "--cwd", str(REPO_ROOT), "--json-stdin", "--format", "json"],
            input=payload,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertGreaterEqual(data["query_results"][0]["total_matches"], 1)

    def test_8_subagent_handoff_cli_brief_injection(self) -> None:
        pack = build_native_subagent_pack(
            goal="Test goal",
            target_files=["orchestrator/cli.py"],
            reference_files=None,
            focus_symbols=None,
            constraints=None,
            verify_cmd=None,
            cwd=str(REPO_ROOT),
            recommended_model="flash",
            escalation_reason="unit test",
        )
        self.assertEqual(pack["status"], "DELEGATE_NATIVE_SUBAGENT")
        prompt = pack["recommended_subagent_call"]["Prompt"]
        self.assertIn("Local Orchestrator CLI Tools", prompt)
        self.assertIn("-m orchestrator.cli <cmd>", prompt)
        self.assertIn(str(REPO_ROOT), prompt)
        self.assertLess(len(build_cli_brief(cwd=str(REPO_ROOT)).encode("utf-8")), 800)


if __name__ == "__main__":
    unittest.main()
