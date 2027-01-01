# Ledger MCP Server

An [MCP](https://modelcontextprotocol.io) server that gives an agent (Claude
Cowork / Claude Code) native tools for your Ledger accounting data: answering
spending questions, building dashboards, writing summaries, and reorganizing
accounts.

It runs on your own computer and is a thin HTTP client over the deployed Ledger
API (`/api/v1/`). It never touches the database and needs no database
credentials: just the API's address and a key. The API enforces every rule.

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

These tools make changes, or preview them:

| Tool | What it does |
| --- | --- |
| `create_account(name, sub_type, entity_id)` | Creates an account; its type follows from `sub_type` |
| `preview_retag(item_ids, from_account_id, to_account_id)` | Shows what moving journal entry items would do; writes nothing |
| `apply_retag(..., fingerprint)` | Moves the previewed items |
| `revert_retag(change_id)` | Undoes a retag |
| `preview_rule_changes(rules, from_account_id, to_account_id)` | Shows which posting rules would be repointed; writes nothing |
| `apply_rule_changes(..., fingerprint)` | Repoints the previewed auto-tags, paystub import rules and open amortizations |

Dates are `YYYY-MM-DD`. The report tools default to the last full calendar month.

Some fields are never returned: document links, utility account numbers, and
bill email subjects, text and error messages. The list is in
`api/rest_api/data_registry.py`, along with everything that is readable.

## Making changes

Moving entries or repointing rules takes two steps. The preview returns a
fingerprint of exactly what it showed, and applying requires that fingerprint. If
the data has changed in between, nothing is written and you preview again.

- No tool can change an amount, switch a debit to a credit, or move a line to
  another journal entry, so none can unbalance the books. The API checks this
  again after writing and rolls back if anything else changed.
- Each call takes up to 1,000 items and applies to all of them or none.
- Both accounts must have the same type and sub-type, and the destination must be
  open.
- A retag can be undone with its `change_id`. Ledger keeps the last 50 changes,
  including those made in the web app. To undo a rule change, repeat it with the
  two accounts swapped.
- Changing a rule affects future entries only. The preview counts open
  transactions and unposted paystub values that already hold the old account;
  those aren't updated.

## Set up a computer

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and
   clone this repo.

2. Create a key for this computer. The server ignores these keys if shorter than 32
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
  read all the financial data these tools return, and make the changes above.
- **The same key reads and makes changes.** Every key in `LEDGER_READ_API_KEYS`
  can do both, despite the setting's name. There is no separate write key to
  create or install.
- **To revoke a key**, remove its `name:key` pair from `LEDGER_READ_API_KEYS`.
  The other keys keep working. This removes its reading and writing together.
- These keys can write only to endpoints that opt in with
  `limited_keys_can_write`, and get HTTP 403 from any other, including
  `POST /journal-entries/`. `LEDGER_API_KEY` on the server can create journal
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
