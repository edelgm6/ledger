# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "mcp>=2.4,<3",
#     "httpx>=0.27",
# ]
# ///
"""
Ledger MCP server — read-only agent access to production accounting data.

A thin HTTP client over the deployed Django API (`/api/v1/`). It only sends GET
requests and never touches the database, so it needs no database credentials:
just the API's base URL and a key. Use a read-only key (LEDGER_READ_API_KEYS on
the server), which the API itself stops from writing.

Settings, taken from the first of these that has both:
  1. environment variables
  2. mcp_server/.env
  3. ~/.config/ledger/mcp.env   (shared by every checkout and worktree)

  LEDGER_API_BASE_URL  your deployed API root, e.g. https://<your-app-host>/api/v1
  LEDGER_API_KEY       your key

Run:  uv run --script mcp_server/server.py
"""

import os
from pathlib import Path
from typing import Any, Literal, Optional, Union
from urllib.parse import quote, urlsplit

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

URL_NAME = "LEDGER_API_BASE_URL"
KEY_NAME = "LEDGER_API_KEY"
ENV_FILES = (
    Path(__file__).resolve().parent / ".env",
    Path.home() / ".config" / "ledger" / "mcp.env",
)
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

mcp = MCPServer(
    "ledger",
    instructions=(
        "Read-only access to a double-entry personal ledger. For income, "
        "spending, balances and cash flow, prefer the report tools: they apply "
        "debit/credit signs. For anything else, call describe_data, then "
        "query_data or aggregate_data."
    ),
)
read_only_tool = mcp.tool(annotations=ToolAnnotations(read_only_hint=True))

# One pooled client, reused across every tool call so an agent's many sequential
# requests share keep-alive connections instead of re-doing the TLS handshake.
_client = httpx.Client(timeout=30.0)


def _read_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip().removeprefix("export ")
        if line and not line.startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            values[name.strip()] = value.strip().strip("\"'")
    return values


def _load_settings() -> tuple[str, str]:
    """The API's base URL and key, read on each call so edits apply at once.

    Both must come from one source: mixing them could send a production key to
    whatever host another file names.
    """
    for source in (os.environ, *map(_read_env_file, ENV_FILES)):
        url, key = source.get(URL_NAME), source.get(KEY_NAME)
        if url and key:
            parts = urlsplit(url)
            if parts.scheme != "https" and parts.hostname not in LOCAL_HOSTS:
                raise ToolError(f"{URL_NAME} must start with https://.")
            return url.rstrip("/"), key
    raise ToolError(
        f"Ledger isn't set up on this computer. Put {URL_NAME} and {KEY_NAME} in "
        f"{ENV_FILES[-1]}; see mcp_server/README.md."
    )


def _get(path: str, params: Optional[dict] = None) -> Any:
    """GET an API endpoint and return parsed JSON, or raise a ToolError."""
    base_url, api_key = _load_settings()
    # Drop unset optional filters so the API applies its own defaults.
    clean = {k: v for k, v in (params or {}).items() if v is not None}
    try:
        response = _client.get(
            f"{base_url}/{path}",
            params=clean,
            headers={"Authorization": f"Api-Key {api_key}"},
        )
    except httpx.HTTPError as exc:
        raise ToolError(f"Couldn't reach Ledger: {type(exc).__name__}") from exc

    if response.status_code != 200:
        raise ToolError(f"Ledger returned {response.status_code}: {response.text[:500]}")
    return response.json()


# --- Reporting tools (aggregations wrapping the statement engine) -----------


@read_only_tool
def get_income_statement(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    group_by: Literal["account", "entity"] = "account",
) -> Any:
    """Income statement (revenue, expenses, net income) for a date range.

    Dates are YYYY-MM-DD; omit them to default to the last full month.
    group_by="entity" breaks income/expense out by payee/counterparty instead
    of by account.
    """
    return _get(
        "reports/income/",
        {"from_date": from_date, "to_date": to_date, "group_by": group_by},
    )


@read_only_tool
def get_balance_sheet(to_date: Optional[str] = None) -> Any:
    """Point-in-time balance sheet (assets, liabilities, equity) plus ratios.

    to_date is YYYY-MM-DD; omit to default to the end of last month.
    """
    return _get("reports/balance-sheet/", {"to_date": to_date})


@read_only_tool
def get_cash_flow(
    from_date: Optional[str] = None, to_date: Optional[str] = None
) -> Any:
    """Cash flow statement (operations / financing / investing) for a range."""
    return _get("reports/cash-flow/", {"from_date": from_date, "to_date": to_date})


@read_only_tool
def spending_by_entity(
    from_date: Optional[str] = None, to_date: Optional[str] = None
) -> Any:
    """Income and expense broken out by entity (who you paid / got paid by),
    largest first — the 'what did I spend the most on' view."""
    return _get(
        "reports/spending-by-entity/",
        {"from_date": from_date, "to_date": to_date},
    )


@read_only_tool
def get_trend(
    from_date: Optional[str] = None, to_date: Optional[str] = None
) -> Any:
    """Month-by-month balances across a range — the time series for dashboards.

    Returns one row per account per month, each tagged with its month-end date
    and a ``statement`` origin ("income_statement", "balance_sheet", or
    "cash_flow"). Filter by ``statement`` to reconstruct a single statement: the
    cash-flow rows re-emit non-cash expenses (e.g. depreciation) as add-backs, so
    summing all flow rows would otherwise double-count them.
    """
    return _get("reports/trend/", {"from_date": from_date, "to_date": to_date})


@read_only_tool
def account_detail(
    account_id: int,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
) -> Any:
    """Signed journal-entry line items for one account over a range (drill-down).

    Get account_id from list_accounts.
    """
    return _get(
        "reports/account-detail/",
        {"account_id": account_id, "from_date": from_date, "to_date": to_date},
    )


@read_only_tool
def entity_detail(
    sub_type: str,
    entity_id: Optional[int] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
) -> Any:
    """Signed line items for one entity within a statement section (sub_type).

    Pass entity_id=None for the Unassigned bucket. sub_type is an account
    sub_type such as "operating", "salary", or "tax".
    """
    return _get(
        "reports/entity-detail/",
        {
            "sub_type": sub_type,
            "entity_id": entity_id,
            "from_date": from_date,
            "to_date": to_date,
        },
    )


# --- Raw listings (for lookups / joins) -------------------------------------


@read_only_tool
def list_transactions(
    account: Optional[str] = None,
    type: Optional[str] = None,
    is_closed: Optional[bool] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    description: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> Any:
    """List raw transactions, newest first.

    Optional filters: exact account name, type (income/purchase/payment/
    transfer), is_closed, a YYYY-MM-DD date range, and text the description
    contains. Returns up to 1,000 rows; when has_more is true, raise offset.
    """
    return _get(
        "transactions/",
        {
            "account": account,
            "type": type,
            "is_closed": is_closed,
            "from_date": from_date,
            "to_date": to_date,
            "description": description,
            "limit": limit,
            "offset": offset,
        },
    )


@read_only_tool
def list_accounts(
    type: Optional[str] = None, is_closed: Optional[bool] = None
) -> Any:
    """List the chart of accounts (id, name, type, sub_type). Filter by type
    (asset/liability/income/expense/equity) or is_closed."""
    return _get("accounts/", {"type": type, "is_closed": is_closed})


@read_only_tool
def list_entities(is_closed: Optional[bool] = None) -> Any:
    """List entities (payees/counterparties): id, name, is_closed."""
    return _get("entities/", {"is_closed": is_closed})


# --- Any other data ---------------------------------------------------------

Scalar = Union[bool, int, float, str]
Filters = dict[str, Union[Scalar, list[Scalar]]]


def _data_params(filters: Optional[Filters], **reserved: Any) -> dict:
    """Merge filters with paging and output options, refusing any overlap."""
    params: dict[str, Any] = {}
    for name, value in (filters or {}).items():
        if name in reserved or name in ("fields", "metrics", "group_by"):
            raise ToolError(f"'{name}' is a separate argument, not a filter.")
        if value == []:
            raise ToolError(f"{name}: the list is empty.")
        # A one-item list would be split on commas by the API, so send it as an
        # exact match, which is the same thing.
        if isinstance(value, list) and len(value) == 1:
            name, value = name.removesuffix("__in"), value[0]
        params[name] = value
    for name, value in reserved.items():
        params[name] = ",".join(value) if isinstance(value, list) else value
    return params


@read_only_tool
def describe_data() -> Any:
    """List every readable resource with its fields, types, choices and relations.

    Call this before query_data or aggregate_data. Covers journal entries, loans,
    taxes, bills, paystubs, reconciliations, amortizations, import settings and
    more. hidden_fields exist in Ledger but can't be read here.
    """
    return _get("data/")


@read_only_tool
def query_data(
    resource: str,
    filters: Optional[Filters] = None,
    fields: Optional[list[str]] = None,
    order_by: Optional[list[str]] = None,
    limit: int = 100,
    offset: int = 0,
) -> Any:
    """Read rows of any resource from describe_data.

    Fields can follow relations with a double underscore, such as
    account__name or journal_entry__date. Filters map a field, plus an optional
    operator, to a value:
      {"account__name": "Checking", "journal_entry__date__gte": "2025-01-01",
       "type__in": ["debit", "credit"], "entity__isnull": true}
    Operators: exact (default), in, gt, gte, lt, lte, icontains, isnull.

    order_by takes field names; prefix "-" for descending. Returns up to 1,000
    rows; when has_more is true, raise offset.

    Journal entry item amounts are unsigned; type says debit or credit.
    """
    return _get(
        f"data/{quote(resource, safe='')}/",
        _data_params(
            filters, fields=fields, order_by=order_by, limit=limit, offset=offset
        ),
    )


@read_only_tool
def aggregate_data(
    resource: str,
    metrics: list[str] = ["count"],
    group_by: Optional[list[str]] = None,
    filters: Optional[Filters] = None,
    order_by: Optional[list[str]] = None,
    limit: int = 100,
    offset: int = 0,
) -> Any:
    """Total any resource without fetching its rows.

    metrics: "count", or sum/avg/min/max with a field, such as "sum:amount".
    group_by: fields, with ":month" or ":year" on dates, such as
    ["account__name", "journal_entry__date:month"]. filters work as in
    query_data. order_by takes a requested metric or group, such as
    ["-sum:amount"].

    Journal entry item amounts are unsigned, so summing them mixes debits and
    credits: group by or filter on type, or use the report tools for net figures.
    """
    return _get(
        f"data/{quote(resource, safe='')}/aggregate/",
        _data_params(
            filters,
            metrics=metrics,
            group_by=group_by,
            order_by=order_by,
            limit=limit,
            offset=offset,
        ),
    )


if __name__ == "__main__":
    mcp.run()
