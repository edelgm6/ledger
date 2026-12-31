"""
Allowlist of the data readable through ``/api/v1/data/``.

Every model in the ``api`` app is listed with the fields callers may see, plus
the ones deliberately withheld. Nothing is exposed by default:
``test_data_registry`` fails when a model or field is in neither list, so each
new column needs a decision. Django's user, session and admin tables are not
registered and so cannot be reached, directly or through a relation.
"""

from dataclasses import dataclass
from typing import Dict, Optional, Tuple, Type

from django.db.models import Model

from api import models


@dataclass(frozen=True)
class Resource:
    name: str
    model: Type[Model]
    description: str
    fields: Tuple[str, ...]
    # Withheld: email text, utility account numbers, and document links, along
    # with free text that can repeat them.
    hidden_fields: Tuple[str, ...] = ()
    # Shown beside the id when another resource points here. Never use
    # str(obj): UtilityBillRule.__str__ contains the account number.
    label_field: Optional[str] = None


_RESOURCES = (
    Resource(
        name="entities",
        model=models.Entity,
        description="Payees and counterparties.",
        fields=("id", "name", "is_closed"),
        label_field="name",
    ),
    Resource(
        name="accounts",
        model=models.Account,
        description="Chart of accounts.",
        fields=(
            "id", "name", "type", "sub_type", "csv_profile", "system_role",
            "tax_kind", "is_closed", "is_depreciation", "entity",
            "tax_payable_account", "tax_rate", "tax_amount",
        ),
        label_field="name",
    ),
    Resource(
        name="transactions",
        model=models.Transaction,
        description=(
            "Imported or generated transactions. account is the source account; "
            "the full double entry is in journal_entry_items."
        ),
        fields=(
            "id", "date", "account", "amount", "description", "category",
            "is_closed", "date_closed", "suggested_account", "suggested_entity",
            "type", "linked_transaction", "prefill", "amortization",
        ),
    ),
    Resource(
        name="journal_entries",
        model=models.JournalEntry,
        description="One balanced entry per transaction.",
        fields=("id", "date", "description", "transaction", "created_by"),
    ),
    Resource(
        name="journal_entry_items",
        model=models.JournalEntryItem,
        description=(
            "Debit and credit lines. amount is unsigned: group by type, or use "
            "the reports for net figures."
        ),
        fields=("id", "journal_entry", "type", "amount", "account", "entity"),
    ),
    Resource(
        name="tax_charges",
        model=models.TaxCharge,
        description="Tax liabilities by account and date.",
        fields=("id", "account", "transaction", "date", "amount"),
    ),
    Resource(
        name="amortizations",
        model=models.Amortization,
        description="Expenses spread over several periods.",
        fields=(
            "id", "accrued_journal_entry_item", "amount", "salvage_value",
            "periods", "is_closed", "description", "suggested_account", "entity",
        ),
    ),
    Resource(
        name="reconciliations",
        model=models.Reconciliation,
        description="Statement balances recorded to verify an account.",
        fields=("id", "account", "date", "amount", "transaction"),
    ),
    Resource(
        name="loans",
        model=models.Loan,
        description="Loan terms and the accounts they post to.",
        fields=(
            "id", "name", "original_amount", "annual_interest_rate",
            "term_months", "start_date", "payment_amount", "principal_account",
            "interest_account", "payment_account", "description_match",
            "date_window_days", "entity", "is_closed",
        ),
        label_field="name",
    ),
    Resource(
        name="loan_payments",
        model=models.LoanPayment,
        description="Loan schedule rows and off-schedule payments.",
        fields=(
            "id", "loan", "sequence", "date", "payment_amount",
            "principal_amount", "interest_amount", "balance_override", "kind",
            "transaction",
        ),
    ),
    Resource(
        name="utility_bills",
        model=models.UtilityBill,
        description="Utility bills parsed from email, and their matches.",
        fields=(
            "id", "source_message_id", "from_address", "received_at", "vendor",
            "amount", "service_address", "bill_date", "due_date", "payment_date",
            "rule", "account", "entity", "matched_transaction", "status",
            "created_at",
        ),
        hidden_fields=("subject", "raw_text", "account_number", "error_message"),
    ),
    Resource(
        name="utility_bill_rules",
        model=models.UtilityBillRule,
        description="How bill emails map to accounts and transactions.",
        fields=(
            "id", "from_address", "subject", "address_hint",
            "transaction_description_match", "account", "entity",
            "transaction_type",
        ),
        hidden_fields=("account_number",),
    ),
    Resource(
        name="paystubs",
        model=models.Paystub,
        description="Paystubs parsed from uploaded documents.",
        fields=("id", "document", "page_id", "title", "journal_entry"),
    ),
    Resource(
        name="paystub_values",
        model=models.PaystubValue,
        description="Amounts read from a paystub. amount is unsigned.",
        fields=(
            "id", "paystub", "account", "amount", "journal_entry_item_type",
            "entity",
        ),
    ),
    Resource(
        name="documents",
        model=models.S3File,
        description="Uploaded documents and their processing status.",
        fields=(
            "id", "prefill", "user_filename", "s3_filename", "status",
            "error_message",
        ),
        hidden_fields=("url",),
    ),
    Resource(
        name="prefills",
        model=models.Prefill,
        description="Named templates for filling in journal entries.",
        fields=("id", "name", "is_closed"),
        label_field="name",
    ),
    Resource(
        name="doc_searches",
        model=models.DocSearch,
        description="How a prefill finds values in a document.",
        fields=(
            "id", "prefill", "keyword", "table_name", "row", "column", "account",
            "journal_entry_item_type", "entity", "selection",
        ),
    ),
    Resource(
        name="auto_tags",
        model=models.AutoTag,
        description="Rules that suggest an account from a description.",
        fields=(
            "id", "search_string", "account", "transaction_type", "prefill",
            "entity",
        ),
    ),
    Resource(
        name="csv_profiles",
        model=models.CSVProfile,
        description="Column mappings for bank CSV imports.",
        fields=(
            "id", "name", "date", "description", "category",
            "clear_prepended_until_value", "inflow", "outflow", "date_format",
            "positive_outflows",
        ),
        label_field="name",
    ),
    Resource(
        name="csv_column_value_pairs",
        model=models.CSVColumnValuePair,
        description="CSV rows an import profile skips.",
        fields=("id", "column", "value", "csv_profile"),
    ),
    Resource(
        name="recharacterize_changes",
        model=models.RecharacterizeChange,
        description="Recent bulk account or entity changes.",
        fields=(
            "id", "created_at", "action_kind", "action_summary",
            "criteria_summary", "updated_count", "new_account", "new_entity",
            "is_reverted", "reverted_at",
        ),
    ),
    Resource(
        name="recharacterize_change_items",
        model=models.RecharacterizeChangeItem,
        description="Each item's account and entity before a bulk change.",
        fields=(
            "id", "change", "journal_entry_item", "prior_account", "prior_entity",
        ),
    ),
)

RESOURCES: Dict[str, Resource] = {r.name: r for r in _RESOURCES}
RESOURCES_BY_MODEL: Dict[Type[Model], Resource] = {r.model: r for r in _RESOURCES}
