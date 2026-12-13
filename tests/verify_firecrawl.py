"""Verify Firecrawl integration in smart-orchestrator MCP."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from orchestrator.config import load_config
from orchestrator.firecrawl_client import run_smart_web_research
from server import mcp


async def main() -> None:
    tools = [t.name for t in await mcp.list_tools()]
    assert "smart_web_research" in tools, tools
    print("1. smart_web_research registered OK:", tools)

    st = json.loads((await mcp.call_tool("orchestrator_status", {})).content[0].text)
    print("2. orchestrator_status OK, firecrawl_configured =", st["firecrawl_configured"])

    res_no_key = json.loads((await mcp.call_tool("smart_web_research", {"query": "firecrawl v2"})).content[0].text)
    print("3. Missing-key guard OK:", res_no_key["status"])

    cfg = load_config()
    cfg.firecrawl_api_key = "fc-test-mock"
    fake_fc = {
        "success": True,
        "data": [
            {
                "title": "Firecrawl Search v2 Docs",
                "url": "https://docs.firecrawl.dev/features/search",
                "markdown": (
                    "# Search v2\nEndpoint: POST https://api.firecrawl.dev/v2/search\n"
                    'Body: {"query": "...", "limit": 5, "scrapeOptions": {"formats": ["markdown"]}}\n'
                    + ("Navigation filler text. " * 250)
                ),
            }
        ],
    }
    with patch("orchestrator.firecrawl_client._firecrawl_post_sync", return_value=(200, fake_fc)):
        distilled = await run_smart_web_research(cfg, query="Firecrawl v2 search API")
    assert distilled["status"] == "OK", distilled
    assert distilled["architect_tokens_saved_est"] > 0, distilled
    print(
        "4. Firecrawl -> ERNIE Distiller OK:",
        "distiller =",
        distilled["distiller_model"],
        "saved_tokens =",
        distilled["architect_tokens_saved_est"],
    )

    dash = await mcp.call_tool("open_dashboard", {})
    stages = {s["stage"] for s in dash.structured_content["by_stage"]}
    assert "web_research" in stages, stages
    print("5. Dashboard web_research telemetry OK:", dash.content[0].text)


if __name__ == "__main__":
    asyncio.run(main())
