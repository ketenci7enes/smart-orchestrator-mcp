"""Full live verification of Hybrid 4-Tier Orchestrator (Jev + ERNIE Vanguard + DeepSeek Core + Dashboard)."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from orchestrator.telemetry_db import reset_telemetry_db
from server import mcp


async def run_tests() -> None:
    reset_telemetry_db()

    st = await mcp.call_tool("orchestrator_status", {})
    st_json = json.loads(st.content[0].text)
    assert st_json["jev_openrouter_configured"] is True
    assert st_json["ernie_fast_tier_enabled"] is True
    assert st_json["evren_deepseek_configured"] is True
    print("1. Status OK: Jev + ERNIE (free) + EVREN DeepSeek all active", flush=True)

    # 2. Fast read-only discovery summary via ERNIE
    t0 = time.perf_counter()
    sc = await mcp.call_tool(
        "scout_symbols",
        {
            "root_path": str(ROOT / "orchestrator"),
            "query": "AtomicPatchTransaction",
            "summarize_with_deepseek": True,
        },
    )
    sc_json = json.loads(sc.content[0].text)
    assert sc_json.get("deepseek_architecture_map")
    print(f"2. scout_symbols fast summary OK in {round(time.perf_counter() - t0, 2)}s", flush=True)

    with tempfile.TemporaryDirectory() as tmp:
        # 3. Trivial mechanical task -> ERNIE fast vanguard (with strict 0.75 Jev gate + DeepSeek safety net)
        f_trivial = Path(tmp) / "constants.py"
        f_trivial.write_text(
            "APP_NAME = 'Orchestrator'\nMAX_RETRIES = 2\n",
            encoding="utf-8",
        )
        t1 = time.perf_counter()
        rt_ernie = await mcp.call_tool(
            "route_and_execute",
            {
                "goal": "Add a docstring at the top of constants.py and set DEFAULT_TIMEOUT = 30.",
                "target_files": [str(f_trivial)],
                "verify_cmd": f"python -c \"import sys; sys.path.insert(0, r'{tmp}'); import constants; assert constants.DEFAULT_TIMEOUT == 30\"",
            },
        )
        rt_ernie_json = json.loads(rt_ernie.content[0].text)
        assert rt_ernie_json["status"] in ("COMPLETED_BY_ERNIE", "COMPLETED_BY_DEEPSEEK"), rt_ernie_json
        print(
            f"3. Trivial task OK in {round(time.perf_counter() - t1, 2)}s -> "
            f"status={rt_ernie_json['status']}, model={rt_ernie_json['worker_model']}, gate={rt_ernie_json['jev_quality_gate']}",
            flush=True,
        )

        # 4. Real bugfix / logic task -> Jev trust-bias routes to DeepSeek v4.1 Flash
        f_logic = Path(tmp) / "discount.py"
        f_logic.write_text(
            "def apply_tiered_discount(subtotal: float, coupon_pct: float, max_cap: float) -> float:\n"
            "    raw_discount = subtotal * (coupon_pct / 100.0)\n"
            "    return subtotal - raw_discount\n",
            encoding="utf-8",
        )
        t2 = time.perf_counter()
        rt_ds = await mcp.call_tool(
            "route_and_execute",
            {
                "goal": (
                    "Fix validation & cap bug in apply_tiered_discount: raise ValueError if subtotal < 0 or "
                    "coupon_pct < 0 or coupon_pct > 100, clamp raw_discount to at most max_cap, and never return below 0.0."
                ),
                "target_files": [str(f_logic)],
                "verify_cmd": (
                    f"python -c \"import sys; sys.path.insert(0, r'{tmp}'); import discount; "
                    f"assert discount.apply_tiered_discount(200.0, 50.0, 40.0) == 160.0\""
                ),
            },
        )
        rt_ds_json = json.loads(rt_ds.content[0].text)
        assert rt_ds_json["status"] in ("COMPLETED_BY_DEEPSEEK", "COMPLETED_BY_ERNIE"), rt_ds_json
        print(
            f"4. Logic bugfix task OK in {round(time.perf_counter() - t2, 2)}s -> "
            f"status={rt_ds_json['status']}, model={rt_ds_json['worker_model']}, gate={rt_ds_json['jev_quality_gate']}",
            flush=True,
        )

    # 5. Dashboard check
    dash = await mcp.call_tool("open_dashboard", {})
    sc_data = dash.structured_content
    assert sc_data is not None
    print("5. Dashboard Summary:", dash.content[0].text, flush=True)
    for s in sc_data["by_stage"]:
        print(
            f"   - {s['label']}: calls={s['calls']}, models={s['models']}, "
            f"in={s['input_tokens']}, out={s['output_tokens']}, avg={s['avg_ms']}ms",
            flush=True,
        )


if __name__ == "__main__":
    asyncio.run(run_tests())
