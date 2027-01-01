"""
Shared pieces for API changes that are previewed first and applied afterwards.

A preview returns a fingerprint of exactly what it showed. Applying recomputes
it from live, locked rows and refuses a mismatch, so what gets written is what
was reviewed. Every refusal is an exception, never a returned error: returning
normally from an atomic block commits whatever was already written.
"""

import hashlib
import json
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from django.db import transaction as db_transaction

from api.models import Account
from api.services.recharacterize_services import account_swap_errors

MAX_CHANGES_PER_REQUEST = 1000
# Enough to investigate with, without burying the message in IDs.
MAX_IDS_IN_ERROR = 20


class RefusalReason(Enum):
    INVALID = "invalid"
    NOT_FOUND = "not_found"
    # The data moved on since it was previewed or applied.
    CONFLICT = "conflict"


class ChangeRefused(Exception):
    """Stops a change; raised inside the transaction so that it rolls back."""

    def __init__(
        self, message: str, reason: RefusalReason = RefusalReason.INVALID
    ) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass
class ChangeResult:
    success: bool
    data: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    reason: Optional[RefusalReason] = None


def run_change(change: Callable[[], Dict[str, Any]]) -> ChangeResult:
    """Runs ``change`` in a transaction, rolling it all back if it is refused."""
    try:
        with db_transaction.atomic():
            data = change()
    except ChangeRefused as refusal:
        return ChangeResult(
            success=False, error=str(refusal), reason=refusal.reason
        )
    return ChangeResult(success=True, data=data)


def format_ids(ids: Iterable[Any]) -> str:
    """Lists IDs for an error message, shortened when there are many."""
    ordered = sorted(ids)
    shown = ", ".join(str(i) for i in ordered[:MAX_IDS_IN_ERROR])
    extra = len(ordered) - MAX_IDS_IN_ERROR
    return f"{shown} and {extra} more" if extra > 0 else shown


def make_fingerprint(payload: Any) -> str:
    """Hashes JSON-compatible data, so equal data always hashes the same."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def check_fingerprint(reviewed: str, current: str) -> None:
    if reviewed != current:
        raise ChangeRefused(
            "The fingerprint doesn't match the current data, so nothing was "
            "changed. Preview again and review the new result.",
            RefusalReason.CONFLICT,
        )


def load_account_pair(
    from_account_id: int, to_account_id: int, *, lock: bool
) -> Tuple[Account, Account]:
    """Returns both accounts, or refuses if postings can't move between them.

    The closed check is here rather than in the recharacterize guardrails so
    that the web tool keeps accepting closed accounts.
    """
    queryset = Account.objects.filter(pk__in={from_account_id, to_account_id})
    if lock:
        # no_key still allows new postings to reference these accounts.
        queryset = queryset.order_by("pk").select_for_update(no_key=True)
    accounts = {account.pk: account for account in queryset}

    missing = {from_account_id, to_account_id} - accounts.keys()
    if missing:
        raise ChangeRefused(f"Account not found: {format_ids(missing)}.")

    from_account, to_account = accounts[from_account_id], accounts[to_account_id]
    errors = account_swap_errors(from_account, to_account)
    if to_account.is_closed:
        errors.append(f'"{to_account.name}" is closed.')
    if errors:
        raise ChangeRefused(" ".join(errors))
    return from_account, to_account


def describe_account(account: Account) -> Dict[str, Any]:
    return {"id": account.pk, "name": account.name}
