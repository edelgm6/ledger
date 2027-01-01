# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=2.4,<3"]
# ///
"""Start the MCP server the way Claude Code does and check that it responds.

Needs no credentials or network access to Ledger. Run by CI:
    uv run --script mcp_server/check_server.py
"""

import asyncio
import json
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

REPO_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_TOOLS = {
    "get_income_statement", "get_balance_sheet", "get_cash_flow",
    "spending_by_entity", "get_trend", "account_detail", "entity_detail",
    "list_transactions", "list_accounts", "list_entities",
    "describe_data", "query_data", "aggregate_data",
}


async def main() -> None:
    config = json.loads((REPO_ROOT / ".mcp.json").read_text())["mcpServers"]["ledger"]
    # The server refuses a non-HTTPS address, so calls fail before any request.
    env = {
        **get_default_environment(),
        "LEDGER_API_BASE_URL": "http://ledger.invalid/api/v1",
        "LEDGER_API_KEY": "not-a-key",
    }
    server = StdioServerParameters(
        command=config["command"], args=config["args"], env=env, cwd=REPO_ROOT
    )
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            names = {tool.name for tool in tools}
            assert names == EXPECTED_TOOLS, names ^ EXPECTED_TOOLS
            for tool in tools:
                assert tool.annotations and tool.annotations.read_only_hint, tool.name

            result = await session.call_tool("describe_data", {})
            assert result.is_error, "a failed call must be reported as an error"
            assert "https://" in result.content[0].text, result.content
    print(f"OK: {len(names)} read-only tools")


asyncio.run(main())
