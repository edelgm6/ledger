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
READ_TOOLS = {
    "get_income_statement", "get_balance_sheet", "get_cash_flow",
    "spending_by_entity", "get_trend", "account_detail", "entity_detail",
    "list_transactions", "list_accounts", "list_entities",
    "describe_data", "query_data", "aggregate_data",
    "preview_retag", "preview_rule_changes",
}
# Tools that write, and whether each is marked destructive.
WRITE_TOOLS = {
    "create_account": False,
    "apply_retag": True,
    "revert_retag": True,
    "apply_rule_changes": True,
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
            expected = READ_TOOLS | WRITE_TOOLS.keys()
            assert names == expected, names ^ expected
            for tool in tools:
                hints = tool.annotations
                assert hints, tool.name
                assert hints.read_only_hint is (tool.name in READ_TOOLS), tool.name
                if tool.name in WRITE_TOOLS:
                    assert hints.destructive_hint is WRITE_TOOLS[tool.name], tool.name

            result = await session.call_tool("describe_data", {})
            assert result.is_error, "a failed call must be reported as an error"
            assert "https://" in result.content[0].text, result.content
    print(f"OK: {len(READ_TOOLS)} read-only and {len(WRITE_TOOLS)} write tools")


asyncio.run(main())
