# Ledger MCP Server

A read-only [MCP](https://modelcontextprotocol.io) server that gives an agent
(Claude Cowork / Claude Code) native tools for querying your Ledger accounting
data — answering spending questions, building dashboards, and writing summaries.

It runs on your own computer and is a thin HTTP client over the deployed Ledger
API (`/api/v1/`). It only sends GET requests, never touches the database, and
needs no database credentials: just the API's address and a read-only key.

## Tools

| Tool | What it returns |
| --- | --- |
| `get_income_statement(from_date, to_date, group_by)` | Revenue/expense/net income for a range; `group_by="entity"` for a payee breakdown |
| `get_balance_sheet(to_date)` | Assets/liabilities/equity + ratios at a point in time |
| `get_cash_flow(from_date, to_date)` | Operations / financing / investing cash flows |
| `spending_by_entity(from_date, to_date)` | Income & expense by entity, largest first |
| `get_trend(from_date, to_date)` | Month-by-month balances (time series for charts) |
| `account_detail(account_id, from_date, to_date)` | Signed line items for one account |
| `entity_detail(sub_type, entity_id, from_date, to_date)` | Signed line items for one entity section |
| `list_transactions(account, type, is_closed, from_date, to_date, description, limit, offset)` | Raw transactions, newest first |
| `list_accounts(type, is_closed)` | Chart of accounts (with ids) |
| `list_entities(is_closed)` | Entities/payees (with ids) |
| `describe_data()` | Every readable table, with its fields, types and relations |
| `query_data(resource, filters, fields, order_by, limit, offset)` | Rows from any table |
| `aggregate_data(resource, metrics, group_by, filters, ...)` | Counts, sums and averages for any table |

Dates are `YYYY-MM-DD`. The report tools default to the last full calendar month.

Some fields are never returned: document links, utility account numbers, and
bill email subjects, text and error messages. The list is in
`api/rest_api/data_registry.py`, along with everything that is readable.

## Set up a computer

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and
   clone this repo.

2. Create a key for this computer. The server ignores read keys shorter than 32
   characters; this makes a 43-character one:

   ```bash
   python3 -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

3. Add the key to `LEDGER_READ_API_KEYS` on the server, as `name:key` pairs
   separated by commas. Setting it replaces the whole value, so keep the pairs
   already there. On Heroku, edit it under **Settings → Config Vars**, which also
   keeps the key out of your shell history:

   ```
   laptop:<key>,desktop:<another key>
   ```

4. Create `~/.config/ledger/mcp.env` on this computer. It lives outside the repo,
   so it can't be committed, and works for every checkout and worktree:

   ```
   LEDGER_API_BASE_URL=https://<your-app-host>/api/v1
   LEDGER_API_KEY=<key>
   ```

   Then make it readable only by you:

   ```bash
   chmod 600 ~/.config/ledger/mcp.env
   ```

5. Download the packages, so Claude Code's first start doesn't time out:

   ```bash
   uv sync --script mcp_server/server.py
   ```

6. Open the repo in Claude Code and approve the `ledger` server from
   `.mcp.json`.

Environment variables or `mcp_server/.env` also work, and take priority in that
order. The address and key must both come from the same place.

## Keys and access

- **The repo is public; the key is what grants access.** Anyone holding a key can
  read all the financial data these tools return.
- **To revoke a key**, remove its `name:key` pair from `LEDGER_READ_API_KEYS`.
  The other keys keep working.
- Read keys can't write. `LEDGER_API_KEY` on the server can create journal
  entries, so don't put that one on your computers.
- After 10 invalid keys in 15 minutes, an address is refused (HTTP 429) until the
  window ends. Counts are kept per server process.

## Example prompts

Once connected, ask Cowork things like:

- "What did I spend the most on last quarter? Build a dashboard."
- "Summarize last quarter's cash flow and flag anything unusual."
- "Chart my monthly expenses for 2025 and write a one-paragraph summary."
- "How did my net income trend month over month this year?"

Cowork calls these tools, then writes standalone artifacts (e.g.
`dashboard.html`, `summary.md`) from the returned JSON — no changes to the
Ledger app are needed.

## Development

Check that the server starts and lists its tools (CI runs this too; it needs no
key):

```bash
uv run --script mcp_server/check_server.py
```

To use a local dev server, set `LEDGER_API_BASE_URL=http://127.0.0.1:8000/api/v1`
and give both sides the same key. Plain `http://` is only accepted for local
addresses.

After changing the dependencies at the top of either script, refresh its lockfile:

```bash
uv lock --script mcp_server/server.py
```
