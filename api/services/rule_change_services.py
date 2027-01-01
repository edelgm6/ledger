"""
Repoints the rules that choose an account for future entries.

Covers auto-tags, paystub import rules (``DocSearch``) and open amortizations.
Only the account field of each rule changes, and existing journal entries are
never touched. Undo is the same request with the two accounts swapped.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Set, Tuple, Type

from django.db.models import Model

from api.models import (
    Account,
    Amortization,
    AutoTag,
    DocSearch,
    PaystubValue,
    Transaction,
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


@dataclass(frozen=True)
class RuleRef:
    kind: str
    id: int


@dataclass(frozen=True)
class _RuleKind:
    model: Type[Model]
    account_field: str
    related: Tuple[str, ...]
    describe: Callable[[Any], Dict[str, Any]]


def _entity_name(rule: Any) -> Any:
    return rule.entity.name if rule.entity else None


def _describe_auto_tag(tag: AutoTag) -> Dict[str, Any]:
    return {
        "search_string": tag.search_string,
        "transaction_type": tag.transaction_type,
        "entity": _entity_name(tag),
    }


def _describe_paystub_rule(rule: DocSearch) -> Dict[str, Any]:
    return {
        "template": rule.prefill.name,
        "keyword": rule.keyword,
        "table_name": rule.table_name,
        "row": rule.row,
        "column": rule.column,
        "type": rule.journal_entry_item_type,
        "entity": _entity_name(rule),
    }


def _describe_amortization(amortization: Amortization) -> Dict[str, Any]:
    return {
        "description": amortization.description,
        "amount": amortization.amount,
        "periods": amortization.periods,
        "entity": _entity_name(amortization),
    }


_KINDS: Dict[str, _RuleKind] = {
    "auto_tag": _RuleKind(AutoTag, "account", ("entity",), _describe_auto_tag),
    "paystub_rule": _RuleKind(
        DocSearch, "account", ("entity", "prefill"), _describe_paystub_rule
    ),
    "amortization": _RuleKind(
        Amortization, "suggested_account", ("entity",), _describe_amortization
    ),
}
RULE_KINDS = tuple(_KINDS)


@dataclass
class _RuleChangePlan:
    from_account: Account
    to_account: Account
    rules: Dict[RuleRef, Model]
    # Every stored field of each rule, as text.
    before: Dict[RuleRef, Dict[str, str]]
    fingerprint: str


def preview_rule_changes(
    rules: List[RuleRef], from_account_id: int, to_account_id: int
) -> ChangeResult:
    """Describes which rules would be repointed, without writing anything."""

    def preview() -> Dict[str, Any]:
        plan = _plan(rules, from_account_id, to_account_id, lock=False)
        return {
            "fingerprint": plan.fingerprint,
            "from_account": describe_account(plan.from_account),
            "to_account": describe_account(plan.to_account),
            "rule_count": len(plan.rules),
            "rules": [
                {"kind": ref.kind, "id": ref.id, **_KINDS[ref.kind].describe(rule)}
                for ref, rule in plan.rules.items()
            ],
            # These already hold the old account, and a rule change won't
            # update them.
            "not_updated": {
                "open_transactions": Transaction.objects.filter(
                    is_closed=False, suggested_account=plan.from_account
                ).count(),
                "unposted_paystub_values": PaystubValue.objects.filter(
                    account=plan.from_account, paystub__journal_entry__isnull=True
                ).count(),
            },
        }

    return run_change(preview)


def apply_rule_changes(
    rules: List[RuleRef], from_account_id: int, to_account_id: int, fingerprint: str
) -> ChangeResult:
    """Repoints all of the previewed rules, or none of them."""

    def apply() -> Dict[str, Any]:
        plan = _plan(rules, from_account_id, to_account_id, lock=True)
        check_fingerprint(fingerprint, plan.fingerprint)

        updated_count = 0
        for kind, ids in _ids_by_kind(rules).items():
            spec = _KINDS[kind]
            updated_count += spec.model.objects.filter(pk__in=ids).update(
                **{spec.account_field: plan.to_account}
            )

        _verify_only_accounts_changed(plan, updated_count)
        return {
            "updated_count": updated_count,
            "from_account": describe_account(plan.from_account),
            "to_account": describe_account(plan.to_account),
            "rules": [{"kind": ref.kind, "id": ref.id} for ref in plan.rules],
        }

    return run_change(apply)


def _plan(
    refs: List[RuleRef], from_account_id: int, to_account_id: int, *, lock: bool
) -> _RuleChangePlan:
    """Runs every check and describes the change. Preview and apply share it."""
    repeated = [ref for ref, count in Counter(refs).items() if count > 1]
    if repeated:
        raise ChangeRefused(f"Rules listed more than once: {_format_refs(repeated)}.")

    from_account, to_account = load_account_pair(
        from_account_id, to_account_id, lock=lock
    )
    rules = _load_rules(refs, lock=lock)

    missing = [ref for ref in refs if ref not in rules]
    if missing:
        raise ChangeRefused(f"Rules not found: {_format_refs(missing)}.")

    elsewhere = [
        ref
        for ref, rule in rules.items()
        if getattr(rule, f"{_KINDS[ref.kind].account_field}_id") != from_account.pk
    ]
    if elsewhere:
        raise ChangeRefused(
            f'Rules not pointing to "{from_account.name}": {_format_refs(elsewhere)}.'
        )

    closed = [
        ref
        for ref, rule in rules.items()
        if ref.kind == "amortization" and rule.is_closed
    ]
    if closed:
        raise ChangeRefused(f"Already closed: {_format_refs(closed)}.")

    _check_paystub_rules_agree(
        [rule for ref, rule in rules.items() if ref.kind == "paystub_rule"],
        to_account,
    )

    before = {ref: _field_values(rule) for ref, rule in rules.items()}
    return _RuleChangePlan(
        from_account=from_account,
        to_account=to_account,
        rules=rules,
        before=before,
        fingerprint=make_fingerprint(
            {
                "to_account": to_account.pk,
                "rules": [[ref.kind, ref.id, before[ref]] for ref in rules],
            }
        ),
    )


def _check_paystub_rules_agree(moving: List[DocSearch], to_account: Account) -> None:
    """Refuses a template whose rules for one account would disagree.

    Paystub parsing totals a template's rules by account name, then posts the
    total with the type and entity of just one of them. Rules sharing an account
    must therefore match, or amounts could land on the wrong side.
    """
    postings: Dict[int, Set[Tuple[Any, Any]]] = defaultdict(set)
    existing = DocSearch.objects.filter(
        prefill_id__in={rule.prefill_id for rule in moving}, account=to_account
    )
    for rule in [*moving, *existing]:
        postings[rule.prefill_id].add((rule.journal_entry_item_type, rule.entity_id))

    conflicting = {pk for pk, distinct in postings.items() if len(distinct) > 1}
    if conflicting:
        rule_ids = [rule.pk for rule in moving if rule.prefill_id in conflicting]
        raise ChangeRefused(
            f'Paystub rules would share "{to_account.name}" with rules in the '
            "same template that have a different debit/credit type or entity: "
            f"{format_ids(rule_ids)}."
        )


def _verify_only_accounts_changed(plan: _RuleChangePlan, updated_count: int) -> None:
    """Re-reads the rules after the write; raising undoes it."""
    expected = {
        ref: {
            **fields,
            f"{_KINDS[ref.kind].account_field}_id": str(plan.to_account.pk),
        }
        for ref, fields in plan.before.items()
    }
    after = {
        ref: _field_values(rule)
        for ref, rule in _load_rules(list(plan.rules), lock=False).items()
    }
    if after != expected or updated_count != len(plan.rules):
        raise ChangeRefused(
            "The result wasn't exactly the requested account changes, so "
            "everything was rolled back.",
            RefusalReason.CONFLICT,
        )


def _load_rules(refs: List[RuleRef], *, lock: bool) -> Dict[RuleRef, Model]:
    """Loads the rules that exist, in a fixed order by kind and ID."""
    rules: Dict[RuleRef, Model] = {}
    for kind, ids in sorted(_ids_by_kind(refs).items()):
        spec = _KINDS[kind]
        queryset = (
            spec.model.objects.filter(pk__in=ids)
            .select_related(*spec.related)
            .order_by("pk")
        )
        if lock:
            queryset = queryset.select_for_update(of=("self",))
        rules.update({RuleRef(kind, rule.pk): rule for rule in queryset})
    return rules


def _ids_by_kind(refs: List[RuleRef]) -> Dict[str, List[int]]:
    ids: Dict[str, List[int]] = defaultdict(list)
    for ref in refs:
        ids[ref.kind].append(ref.id)
    return ids


def _field_values(rule: Model) -> Dict[str, str]:
    return {
        field.attname: str(getattr(rule, field.attname))
        for field in rule._meta.concrete_fields
    }


def _format_refs(refs: List[RuleRef]) -> str:
    return format_ids(f"{ref.kind} {ref.id}" for ref in refs)
