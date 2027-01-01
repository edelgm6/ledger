import datetime
import json
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase

from api.models import (
    Account,
    Amortization,
    AutoTag,
    DocSearch,
    JournalEntryItem,
    Paystub,
    PaystubValue,
    S3File,
)
from api.services import rule_change_services
from api.services.gemini_services import build_gemini_prompt, parse_gemini_response
from api.services.reviewed_changes import RefusalReason
from api.services.rule_change_services import (
    RuleRef,
    apply_rule_changes,
    preview_rule_changes,
)
from api.tests.services.test_retag_services import expense_account, make_entry
from api.tests.testing_factories import (
    AccountFactory,
    AutoTagFactory,
    EntityFactory,
    PrefillFactory,
    TransactionFactory,
)

DEBIT = JournalEntryItem.JournalEntryType.DEBIT
CREDIT = JournalEntryItem.JournalEntryType.CREDIT


class RuleChangeTest(TestCase):
    def setUp(self):
        self.old = expense_account("Old Expense")
        self.new = expense_account("New Expense")
        self.entity = EntityFactory()
        self.template = PrefillFactory(name="Employer")
        self.tag = AutoTagFactory(
            search_string="acme", account=self.old, entity=self.entity
        )
        self.paystub_rule = self.make_paystub_rule("Plan A")
        self.other_paystub_rule = self.make_paystub_rule("Plan B")
        self.amortization = self.make_amortization()
        self.refs = [
            RuleRef("auto_tag", self.tag.pk),
            RuleRef("paystub_rule", self.paystub_rule.pk),
            RuleRef("amortization", self.amortization.pk),
        ]

    def make_paystub_rule(self, keyword, **kwargs):
        return DocSearch.objects.create(
            **{
                "prefill": self.template,
                "keyword": keyword,
                "account": self.old,
                "journal_entry_item_type": DEBIT,
                "entity": self.entity,
                **kwargs,
            }
        )

    def make_amortization(self, **kwargs):
        prepaid = AccountFactory(
            type=Account.Type.ASSET, sub_type=Account.SubType.PREPAID_EXPENSES
        )
        cash = AccountFactory(type=Account.Type.ASSET)
        item = make_entry(cash, [(prepaid, DEBIT, "120"), (cash, CREDIT, "120")])[0]
        return Amortization.objects.create(
            accrued_journal_entry_item=item,
            amount=Decimal("120.00"),
            periods=12,
            description="Annual policy",
            suggested_account=self.old,
            entity=self.entity,
            **kwargs,
        )

    def state(self):
        return [
            list(model.objects.order_by("pk").values())
            for model in (AutoTag, DocSearch, Amortization, JournalEntryItem)
        ]

    def change(self, refs, from_account=None, to_account=None, fingerprint=None):
        accounts = (from_account or self.old).pk, (to_account or self.new).pk
        if fingerprint is None:
            preview = preview_rule_changes(refs, *accounts)
            fingerprint = preview.data["fingerprint"] if preview.success else "x"
        return apply_rule_changes(refs, *accounts, fingerprint)

    def assertBlocked(self, refs, message, **accounts):
        before = self.state()
        pair = (
            accounts.get("from_account", self.old).pk,
            accounts.get("to_account", self.new).pk,
        )
        for result in (
            preview_rule_changes(refs, *pair),
            self.change(refs, **accounts),
        ):
            self.assertFalse(result.success)
            self.assertIn(message, result.error)
        self.assertEqual(self.state(), before)

    def test_preview_writes_nothing(self):
        before = self.state()
        result = preview_rule_changes(self.refs, self.old.pk, self.new.pk)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.data["rule_count"], 3)
        self.assertEqual(
            {(rule["kind"], rule["id"]) for rule in result.data["rules"]},
            {(ref.kind, ref.id) for ref in self.refs},
        )
        self.assertEqual(self.state(), before)

    def test_each_kind_changes_only_its_account_and_swaps_back(self):
        fields = {
            "auto_tag": (0, "account_id"),
            "paystub_rule": (1, "account_id"),
            "amortization": (2, "suggested_account_id"),
        }
        for ref in self.refs:
            with self.subTest(kind=ref.kind):
                before = self.state()
                result = self.change([ref])
                self.assertTrue(result.success, result.error)
                self.assertEqual(
                    result.data["rules"], [{"kind": ref.kind, "id": ref.id}]
                )

                index, field = fields[ref.kind]
                expected = self.state()
                expected[index] = [
                    {**row, field: self.new.pk} if row["id"] == ref.id else row
                    for row in before[index]
                ]
                self.assertNotEqual(self.state(), before)
                self.assertEqual(self.state()[index], expected[index])
                for other in {0, 1, 2, 3} - {index}:
                    self.assertEqual(self.state()[other], before[other])

                undo = self.change([ref], from_account=self.new, to_account=self.old)
                self.assertTrue(undo.success, undo.error)
                self.assertEqual(self.state(), before)

    def test_kinds_change_together(self):
        result = self.change(self.refs)
        self.assertEqual(result.data["updated_count"], 3)

    def test_counts_records_that_keep_the_old_account(self):
        TransactionFactory(suggested_account=self.old, is_closed=False)
        TransactionFactory(suggested_account=self.old, is_closed=True)
        document = S3File.objects.create(
            prefill=self.template, url="https://example.com/a"
        )
        posted_entry = make_entry(
            self.new, [(self.old, DEBIT, "1"), (self.new, CREDIT, "1")]
        )[0].journal_entry
        for entry in (None, posted_entry):
            PaystubValue.objects.create(
                paystub=Paystub.objects.create(document=document, journal_entry=entry),
                account=self.old,
                amount=1,
                journal_entry_item_type=DEBIT,
            )
        result = preview_rule_changes(self.refs, self.old.pk, self.new.pk)
        self.assertEqual(
            result.data["not_updated"],
            {"open_transactions": 1, "unposted_paystub_values": 1},
        )

    # --- effect on future entries -------------------------------------------

    def test_paystub_accounts_become_separate_amounts(self):
        self.assertTrue(self.change([self.refs[1]]).success)
        prompt = build_gemini_prompt(self.template)
        self.assertIn('- "New Expense": look for the key-value pair labeled "Plan A"', prompt)
        self.assertIn('- "Old Expense": look for the key-value pair labeled "Plan B"', prompt)

        response = {"pages": [{"line_items": {"New Expense": 10, "Old Expense": 5}}]}
        page = parse_gemini_response(json.dumps(response), self.template)["0"]
        self.assertEqual(
            {value.account: value.amount for value in page.values},
            {self.new: Decimal("10.00"), self.old: Decimal("5.00")},
        )

    def test_next_installment_suggests_the_new_account(self):
        self.assertTrue(self.change([self.refs[2]]).success)
        self.amortization.refresh_from_db()
        installment = self.amortization.amortize(datetime.date(2025, 6, 1))
        self.assertEqual(installment.suggested_account, self.new)

    # --- blocking rules -----------------------------------------------------

    def test_stale_fingerprint_refused(self):
        fingerprint = preview_rule_changes(
            self.refs, self.old.pk, self.new.pk
        ).data["fingerprint"]
        self.tag.search_string = "other"
        self.tag.save()
        before = self.state()
        result = self.change(self.refs, fingerprint=fingerprint)
        self.assertEqual(result.reason, RefusalReason.CONFLICT)
        self.assertEqual(self.state(), before)

    def test_one_missing_rule_blocks_the_batch(self):
        self.assertBlocked(
            [*self.refs, RuleRef("auto_tag", 999999)], "not found: auto_tag 999999"
        )

    def test_repeated_rule_blocked(self):
        self.assertBlocked([self.refs[0], self.refs[0]], "listed more than once")

    def test_rule_pointing_elsewhere_blocks_the_batch(self):
        tag = AutoTagFactory(account=self.new)
        self.assertBlocked(
            [*self.refs, RuleRef("auto_tag", tag.pk)], f"auto_tag {tag.pk}"
        )

    def test_account_guardrails(self):
        interest = expense_account("Interest", sub_type=Account.SubType.INTEREST)
        self.assertBlocked(self.refs, "type/sub-type", to_account=interest)
        closed = expense_account("Closed", is_closed=True)
        self.assertBlocked(self.refs, "is closed", to_account=closed)

    def test_system_managed_account_blocked(self):
        retained = AccountFactory(type=Account.Type.EQUITY, is_closed=False)
        other = AccountFactory(type=Account.Type.EQUITY, is_closed=False)
        tag = AutoTagFactory(account=retained)
        self.assertBlocked(
            [RuleRef("auto_tag", tag.pk)],
            "system-managed",
            from_account=retained,
            to_account=other,
        )

    def test_closed_amortization_blocked(self):
        closed = self.make_amortization(is_closed=True)
        self.assertBlocked(
            [*self.refs, RuleRef("amortization", closed.pk)],
            f"Already closed: amortization {closed.pk}",
        )

    def test_paystub_rules_that_would_disagree_blocked(self):
        for difference in (
            {"journal_entry_item_type": CREDIT},
            {"entity": None},
        ):
            with self.subTest(difference):
                existing = self.make_paystub_rule("C", account=self.new, **difference)
                self.assertBlocked([self.refs[1]], "same template")
                existing.delete()

    def test_paystub_rules_disagreeing_within_the_request_blocked(self):
        credit = self.make_paystub_rule("C", journal_entry_item_type=CREDIT)
        self.assertBlocked(
            [self.refs[1], RuleRef("paystub_rule", credit.pk)], "same template"
        )

    def test_matching_or_unrelated_paystub_rules_allowed(self):
        self.make_paystub_rule("C", account=self.new)
        self.make_paystub_rule(
            "D",
            account=self.new,
            journal_entry_item_type=CREDIT,
            prefill=PrefillFactory(name="Another employer"),
        )
        self.assertTrue(self.change([self.refs[1]]).success)

    def test_failed_check_after_the_write_rolls_back(self):
        before = self.state()
        fingerprint = preview_rule_changes(
            self.refs, self.old.pk, self.new.pk
        ).data["fingerprint"]
        real_verify = rule_change_services._verify_only_accounts_changed

        def tampered(plan, updated_count):
            AutoTag.objects.filter(pk=self.tag.pk).update(search_string="changed")
            real_verify(plan, updated_count)

        with patch.object(
            rule_change_services, "_verify_only_accounts_changed", tampered
        ):
            result = self.change(self.refs, fingerprint=fingerprint)
        self.assertFalse(result.success)
        self.assertEqual(self.state(), before)
