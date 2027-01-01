"""
Moves chosen journal entry items between accounts for the REST API.

The change itself is the recharacterize engine's: this selects items by ID, adds
checks the web tool doesn't make, and confirms afterwards that nothing but the
account changed. A retag never alters an amount, a debit/credit type, or the
journal entry an item belongs to, so it can't unbalance an entry.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, Iterable, List, NamedTuple, Optional

from api.models import Account, JournalEntryItem, RecharacterizeChange
from api.services.recharacterize_services import (
    ACTION_CHANGE_ACCOUNT,
    apply_operation,
    preview_plan,
    revert_change,
)
from api.services.reviewed_changes import (
    ChangeRefused,
    ChangeResult,
    RefusalReason,
    check_fingerprint,
    describe_account,
    format_ids,
    load_account_pair,
    make_fingerprint,
    run_change,
)

DEBIT = JournalEntryItem.JournalEntryType.DEBIT
CREDIT = JournalEntryItem.JournalEntryType.CREDIT


class _ItemState(NamedTuple):
    journal_entry_id: int
    type: str
    amount: Decimal
    account_id: int
    entity_id: Optional[int]


@dataclass
class _RetagPlan:
    items: List[JournalEntryItem]
    from_account: Account
    to_account: Account
    operation: Dict[str, Any]
    # Every line of every affected entry, not only the lines being moved.
    before: Dict[int, _ItemState]
    fingerprint: str


def preview_retag(
    item_ids: List[int], from_account_id: int, to_account_id: int
) -> ChangeResult:
    """Describes a retag without writing anything."""

    def preview() -> Dict[str, Any]:
        plan = _plan_retag(item_ids, from_account_id, to_account_id, lock=False)
        return {
            "fingerprint": plan.fingerprint,
            "from_account": describe_account(plan.from_account),
            "to_account": describe_account(plan.to_account),
            "item_count": len(plan.items),
            "journal_entry_count": len({i.journal_entry_id for i in plan.items}),
            "debit_total": _total(plan.items, DEBIT),
            "credit_total": _total(plan.items, CREDIT),
            "items": [_describe_item(item) for item in plan.items],
        }

    return run_change(preview)


def apply_retag(
    item_ids: List[int], from_account_id: int, to_account_id: int, fingerprint: str
) -> ChangeResult:
    """Applies a previewed retag to all of the items, or to none of them."""

    def apply() -> Dict[str, Any]:
        plan = _plan_retag(item_ids, from_account_id, to_account_id, lock=True)
        check_fingerprint(fingerprint, plan.fingerprint)

        result = apply_operation([plan.operation], 0)
        if not result.success:
            raise ChangeRefused(result.error)

        _verify_only_accounts_changed(
            before=plan.before,
            new_accounts={item.pk: plan.to_account.pk for item in plan.items},
            updated_count=result.updated_count,
        )
        return {
            "change_id": result.change_id,
            "updated_count": result.updated_count,
            "from_account": describe_account(plan.from_account),
            "to_account": describe_account(plan.to_account),
        }

    return run_change(apply)


def revert_retag(change_id: int) -> ChangeResult:
    """Returns every item of a retag to its earlier account, or none of them.

    The web tool restores what it can and skips items changed since. Here a
    partial undo is refused instead. Items deleted since can't be restored, so
    those are only counted.
    """

    def revert() -> Dict[str, Any]:
        change = (
            RecharacterizeChange.objects.select_for_update()
            .filter(pk=change_id)
            .first()
        )
        if change is None:
            raise ChangeRefused(
                f"Change {change_id} was not found. Only the most recent changes "
                "are kept.",
                RefusalReason.NOT_FOUND,
            )
        if change.action_kind != ACTION_CHANGE_ACCOUNT:
            raise ChangeRefused(f"Change {change_id} did not move accounts.")

        prior_accounts = dict(
            change.items.filter(journal_entry_item__isnull=False).values_list(
                "journal_entry_item_id", "prior_account_id"
            )
        )
        _check_prior_accounts(change, set(prior_accounts.values()))

        items = JournalEntryItem.objects.filter(pk__in=prior_accounts)
        entry_ids = {
            item.journal_entry_id
            for item in items.order_by("pk").select_for_update()
        }
        before = _read_entries(entry_ids)
        _check_balanced(before)

        result = revert_change(change_id)
        if not result.success:
            raise ChangeRefused(result.error, RefusalReason.CONFLICT)
        if result.conflict_count:
            raise ChangeRefused(
                f"{result.conflict_count} of these items were changed again "
                "later, so nothing was reverted.",
                RefusalReason.CONFLICT,
            )

        _verify_only_accounts_changed(before, prior_accounts, result.reverted_count)
        return {
            "change_id": change_id,
            "reverted_count": result.reverted_count,
            "missing_count": result.missing_count,
        }

    return run_change(revert)


def _plan_retag(
    item_ids: List[int], from_account_id: int, to_account_id: int, *, lock: bool
) -> _RetagPlan:
    """Runs every check and describes the retag. Preview and apply share it."""
    repeated = [pk for pk, count in Counter(item_ids).items() if count > 1]
    if repeated:
        raise ChangeRefused(f"Items listed more than once: {format_ids(repeated)}.")

    from_account, to_account = load_account_pair(
        from_account_id, to_account_id, lock=lock
    )

    queryset = (
        JournalEntryItem.objects.filter(pk__in=item_ids)
        .select_related("entity", "journal_entry__transaction")
        .order_by("pk")
    )
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    items = list(queryset)

    _check_items(item_ids, items, from_account, to_account)
    before = _read_entries({item.journal_entry_id for item in items})
    _check_balanced(before)

    operation = {
        "filter": {"account": from_account.name, "item_ids": item_ids},
        "action": {"type": ACTION_CHANGE_ACCOUNT, "to_account": to_account.name},
    }
    # The engine silently ignores IDs its filter doesn't match, so make sure it
    # would act on exactly the requested items.
    engine_preview = preview_plan([operation]).operations[0]
    if engine_preview.blocked:
        raise ChangeRefused(engine_preview.error)
    if engine_preview.affected_count != len(item_ids):
        raise ChangeRefused("The selection doesn't match the requested items.")

    return _RetagPlan(
        items=items,
        from_account=from_account,
        to_account=to_account,
        operation=operation,
        before=before,
        fingerprint=make_fingerprint(
            {
                "to_account": to_account.pk,
                "items": [
                    [
                        item.pk,
                        item.journal_entry_id,
                        item.account_id,
                        item.type,
                        f"{item.amount:.2f}",
                    ]
                    for item in items
                ],
            }
        ),
    )


def _check_items(
    item_ids: List[int],
    items: List[JournalEntryItem],
    from_account: Account,
    to_account: Account,
) -> None:
    missing = set(item_ids) - {item.pk for item in items}
    if missing:
        raise ChangeRefused(f"Items not found: {format_ids(missing)}.")

    elsewhere = [i.pk for i in items if i.account_id != from_account.pk]
    if elsewhere:
        raise ChangeRefused(
            f'Items not in "{from_account.name}": {format_ids(elsewhere)}.'
        )

    # An entry must keep exactly one line matching its transaction's own
    # account; see validate_journal_entry_balance.
    source_side = [
        item.pk
        for item in items
        if item.journal_entry.transaction.account_id
        in (from_account.pk, to_account.pk)
    ]
    if source_side:
        raise ChangeRefused(
            "These items' transactions belong to the FROM or TO account, so "
            f"moving them would break the entry: {format_ids(source_side)}."
        )


def _check_prior_accounts(
    change: RecharacterizeChange, prior_account_ids: Iterable[Optional[int]]
) -> None:
    """Refuses an undo whose original accounts are gone or were reclassified."""
    accounts = Account.objects.in_bulk([pk for pk in prior_account_ids if pk])
    if None in prior_account_ids:
        raise ChangeRefused(
            "An original account has been deleted, so this can't be reverted."
        )
    new_account = change.new_account
    if new_account and any(
        account.sub_type != new_account.sub_type for account in accounts.values()
    ):
        raise ChangeRefused(
            "The accounts no longer have the same type and sub-type, so "
            "reverting would change the statements."
        )


def _read_entries(journal_entry_ids: Iterable[int]) -> Dict[int, _ItemState]:
    """Reads every line of the given entries, keyed by item ID."""
    rows = JournalEntryItem.objects.filter(
        journal_entry_id__in=journal_entry_ids
    ).values_list("pk", *_ItemState._fields)
    return {pk: _ItemState(*state) for pk, *state in rows}


def _check_balanced(entries: Dict[int, _ItemState]) -> None:
    net: Dict[int, Decimal] = defaultdict(Decimal)
    for item in entries.values():
        net[item.journal_entry_id] += (
            item.amount if item.type == DEBIT else -item.amount
        )
    unbalanced = [entry_id for entry_id, total in net.items() if total != 0]
    if unbalanced:
        raise ChangeRefused(
            f"Journal entries are unbalanced: {format_ids(unbalanced)}. "
            "Fix them first."
        )


def _verify_only_accounts_changed(
    before: Dict[int, _ItemState], new_accounts: Dict[int, int], updated_count: int
) -> None:
    """Re-reads the affected entries after the write; raising undoes it."""
    expected = {
        pk: state._replace(account_id=new_accounts.get(pk, state.account_id))
        for pk, state in before.items()
    }
    after = _read_entries({state.journal_entry_id for state in before.values()})
    if after != expected or updated_count != len(new_accounts):
        raise ChangeRefused(
            "The result wasn't exactly the requested account changes, so "
            "everything was rolled back.",
            RefusalReason.CONFLICT,
        )
    _check_balanced(after)


def _total(items: List[JournalEntryItem], entry_type: str) -> Decimal:
    return sum(
        (item.amount for item in items if item.type == entry_type), Decimal("0.00")
    )


def _describe_item(item: JournalEntryItem) -> Dict[str, Any]:
    entry = item.journal_entry
    return {
        "id": item.pk,
        "journal_entry_id": entry.pk,
        "date": entry.date,
        "description": entry.transaction.description or entry.description,
        "type": item.type,
        "amount": item.amount,
        "entity": item.entity.name if item.entity else None,
    }
