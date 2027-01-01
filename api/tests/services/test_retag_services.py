import datetime
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase

from api.models import (
    Account,
    JournalEntryItem,
    RecharacterizeChange,
    RecharacterizeChangeItem,
)
from api.services import retag_services
from api.services.recharacterize_services import apply_operation, revert_change
from api.services.retag_services import apply_retag, preview_retag, revert_retag
from api.services.reviewed_changes import RefusalReason
from api.tests.testing_factories import (
    AccountFactory,
    EntityFactory,
    JournalEntryFactory,
    JournalEntryItemFactory,
    TransactionFactory,
)

DEBIT = JournalEntryItem.JournalEntryType.DEBIT
CREDIT = JournalEntryItem.JournalEntryType.CREDIT
START = datetime.date(2025, 1, 1)
END = datetime.date(2025, 12, 31)


def expense_account(name, **kwargs):
    return AccountFactory(
        name=name,
        **{
            "type": Account.Type.EXPENSE,
            "sub_type": Account.SubType.OPERATING,
            "is_closed": False,
            **kwargs,
        },
    )


def make_entry(source, lines):
    """An entry for a transaction on ``source``. lines: (account, type, amount)."""
    transaction = TransactionFactory(
        account=source, date=datetime.date(2025, 5, 1), description="Synthetic"
    )
    entry = JournalEntryFactory(
        transaction=transaction, date=datetime.date(2025, 5, 1)
    )
    return [
        JournalEntryItemFactory(
            journal_entry=entry, account=account, type=kind, amount=Decimal(amount)
        )
        for account, kind, amount in lines
    ]


class RetagTestCase(TestCase):
    def setUp(self):
        self.checking = AccountFactory(
            name="Checking",
            type=Account.Type.ASSET,
            sub_type=Account.SubType.CASH,
            is_closed=False,
        )
        self.old = expense_account("Old Expense")
        self.new = expense_account("New Expense")
        self.salary = AccountFactory(
            name="Salary",
            type=Account.Type.INCOME,
            sub_type=Account.SubType.SALARY,
            is_closed=False,
        )
        self.item, self.cash_item = self.simple_entry("50.00")
        self.refund = make_entry(
            self.checking,
            [(self.old, CREDIT, "20.00"), (self.checking, DEBIT, "20.00")],
        )[0]
        self.paycheck = make_entry(
            self.checking,
            [
                (self.salary, CREDIT, "1000.00"),
                (self.old, DEBIT, "75.25"),
                (self.old, DEBIT, "24.75"),
                (self.checking, DEBIT, "900.00"),
            ],
        )

    def simple_entry(self, amount):
        return make_entry(
            self.checking,
            [(self.old, DEBIT, amount), (self.checking, CREDIT, amount)],
        )

    def state(self):
        """Everything a retag could write."""
        return (
            list(JournalEntryItem.objects.order_by("pk").values()),
            list(RecharacterizeChange.objects.order_by("pk").values()),
            list(RecharacterizeChangeItem.objects.order_by("pk").values()),
        )

    def preview(self, items, from_account=None, to_account=None):
        return preview_retag(
            [getattr(item, "pk", item) for item in items],
            (from_account or self.old).pk,
            (to_account or self.new).pk,
        )

    def retag(self, items, from_account=None, to_account=None, fingerprint=None):
        if fingerprint is None:
            preview = self.preview(items, from_account, to_account)
            fingerprint = preview.data["fingerprint"] if preview.success else "x"
        return apply_retag(
            [getattr(item, "pk", item) for item in items],
            (from_account or self.old).pk,
            (to_account or self.new).pk,
            fingerprint,
        )

    def assertBlocked(self, items, message, **accounts):
        """Both preview and apply refuse, and neither writes anything."""
        before = self.state()
        for result in (self.preview(items, **accounts), self.retag(items, **accounts)):
            self.assertFalse(result.success)
            self.assertIn(message, result.error)
        self.assertEqual(self.state(), before)


class RetagTest(RetagTestCase):
    def test_preview_describes_the_change_and_writes_nothing(self):
        before = self.state()
        result = self.preview([self.item, self.refund])
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.data["item_count"], 2)
        self.assertEqual(result.data["journal_entry_count"], 2)
        self.assertEqual(result.data["debit_total"], Decimal("50.00"))
        self.assertEqual(result.data["credit_total"], Decimal("20.00"))
        self.assertEqual(
            [row["id"] for row in result.data["items"]], [self.item.pk, self.refund.pk]
        )
        self.assertEqual(self.state(), before)

    def test_only_the_account_changes(self):
        items_before = self.state()[0]
        combined = self.old.get_balance(END, START) + self.new.get_balance(END, START)

        result = self.retag([self.item, self.refund])

        self.assertTrue(result.success, result.error)
        self.assertEqual(result.data["updated_count"], 2)
        moved = {self.item.pk, self.refund.pk}
        expected = [
            {**row, "account_id": self.new.pk} if row["id"] in moved else row
            for row in items_before
        ]
        self.assertEqual(self.state()[0], expected)
        self.assertEqual(self.new.get_balance(END, START), Decimal("30.00"))
        self.assertEqual(
            self.old.get_balance(END, START) + self.new.get_balance(END, START),
            combined,
        )

    def test_only_the_selected_line_of_an_entry_moves(self):
        _, first, second, _ = self.paycheck
        self.assertTrue(self.retag([first]).success)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.account, self.new)
        self.assertEqual(second.account, self.old)

    def test_zero_amount_item_can_move(self):
        item = self.simple_entry("0.00")[0]
        self.assertTrue(self.retag([item]).success)

    def test_entity_is_kept(self):
        self.item.entity = EntityFactory()
        self.item.save()
        self.assertTrue(self.retag([self.item]).success)
        entity = self.item.entity
        self.item.refresh_from_db()
        self.assertEqual(self.item.entity, entity)

    # --- fingerprint --------------------------------------------------------

    def test_stale_fingerprint_is_refused(self):
        fingerprint = self.preview([self.item]).data["fingerprint"]
        for line in (self.item, self.cash_item):  # still balanced afterwards
            line.amount = Decimal("60.00")
            line.save()
        before = self.state()
        result = self.retag([self.item], fingerprint=fingerprint)
        self.assertEqual(result.reason, RefusalReason.CONFLICT)
        self.assertEqual(self.state(), before)

    def test_fingerprint_covers_the_items_and_destination(self):
        other = expense_account("Other Expense")
        fingerprint = self.preview([self.item]).data["fingerprint"]
        for items, destination in (
            ([self.item], other),
            ([self.item, self.refund], self.new),
        ):
            result = self.retag(items, to_account=destination, fingerprint=fingerprint)
            self.assertEqual(result.reason, RefusalReason.CONFLICT)

    def test_item_order_does_not_matter(self):
        fingerprint = self.preview([self.item, self.refund]).data["fingerprint"]
        result = self.retag([self.refund, self.item], fingerprint=fingerprint)
        self.assertTrue(result.success, result.error)

    # --- blocking rules -----------------------------------------------------

    def test_one_missing_item_blocks_the_batch(self):
        self.assertBlocked([self.item, 999999], "Items not found: 999999")

    def test_repeated_item_blocked(self):
        self.assertBlocked([self.item, self.item], "listed more than once")

    def test_one_item_in_another_account_blocks_the_batch(self):
        elsewhere = make_entry(
            self.checking,
            [(self.new, DEBIT, "5.00"), (self.checking, CREDIT, "5.00")],
        )[0]
        self.assertBlocked([self.item, elsewhere], f": {elsewhere.pk}.")

    def test_missing_account_blocked(self):
        result = preview_retag([self.item.pk], self.old.pk, 999999)
        self.assertEqual(result.error, "Account not found: 999999.")

    def test_closed_destination_blocked(self):
        self.new.is_closed = True
        self.new.save()
        self.assertBlocked([self.item], "is closed")

    def test_closed_source_allowed(self):
        self.old.is_closed = True
        self.old.save()
        self.assertTrue(self.retag([self.item]).success)

    def test_same_account_blocked(self):
        self.assertBlocked([self.item], "are the same", to_account=self.old)

    def test_different_sub_type_blocked(self):
        interest = expense_account("Interest", sub_type=Account.SubType.INTEREST)
        self.assertBlocked([self.item], "type/sub-type", to_account=interest)

    def test_system_managed_accounts_blocked(self):
        retained = [
            AccountFactory(
                name=name, type=Account.Type.EQUITY, is_closed=False, system_role=role
            )
            for name, role in (
                ("Retained", None),
                ("Starting", Account.SystemRole.STARTING_EQUITY),
            )
        ]
        item = make_entry(
            self.checking,
            [(retained[0], CREDIT, "5.00"), (self.checking, DEBIT, "5.00")],
        )[0]
        self.assertBlocked(
            [item], "system-managed", from_account=retained[0], to_account=retained[1]
        )

    def test_source_side_item_blocked(self):
        savings = AccountFactory(
            name="Savings",
            type=Account.Type.ASSET,
            sub_type=Account.SubType.CASH,
            is_closed=False,
        )
        self.assertBlocked(
            [self.cash_item],
            "transactions belong to",
            from_account=self.checking,
            to_account=savings,
        )

    def test_destination_on_the_source_side_blocked(self):
        item = make_entry(
            self.new, [(self.old, DEBIT, "5.00"), (self.new, CREDIT, "5.00")]
        )[0]
        self.assertBlocked([self.item, item], f": {item.pk}.")

    def test_already_unbalanced_entry_blocked(self):
        JournalEntryItem.objects.filter(pk=self.cash_item.pk).update(amount=49)
        self.assertBlocked(
            [self.item, self.refund],
            f"unbalanced: {self.item.journal_entry_id}.",
        )

    # --- checks after the write ---------------------------------------------

    def test_any_unexpected_write_rolls_everything_back(self):
        other_entry = self.paycheck[0].journal_entry
        for field, value in (
            ("amount", Decimal("49.00")),
            ("type", CREDIT),
            ("journal_entry", other_entry),
            ("account", self.salary),
        ):

            def tampered(operations, index):
                result = apply_operation(operations, index)
                JournalEntryItem.objects.filter(pk=self.item.pk).update(
                    **{field: value}
                )
                return result

            with self.subTest(field=field):
                fingerprint = self.preview([self.item]).data["fingerprint"]
                before = self.state()
                with patch.object(retag_services, "apply_operation", tampered):
                    result = self.retag([self.item], fingerprint=fingerprint)
                self.assertFalse(result.success)
                self.assertIn("rolled back", result.error)
                self.assertEqual(self.state(), before)

    def test_wrong_updated_count_rolls_everything_back(self):
        def miscounted(operations, index):
            result = apply_operation(operations, index)
            result.updated_count += 1
            return result

        fingerprint = self.preview([self.item]).data["fingerprint"]
        before = self.state()
        with patch.object(retag_services, "apply_operation", miscounted):
            result = self.retag([self.item], fingerprint=fingerprint)
        self.assertFalse(result.success)
        self.assertEqual(self.state(), before)


class RevertRetagTest(RetagTestCase):
    def setUp(self):
        super().setUp()
        self.items_before = self.state()[0]
        self.change_id = self.retag([self.item, self.refund]).data["change_id"]

    def assertRefused(self, result, reason):
        self.assertFalse(result.success)
        self.assertEqual(result.reason, reason)

    def test_revert_restores_the_original_accounts(self):
        result = revert_retag(self.change_id)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.data["reverted_count"], 2)
        self.assertEqual(self.state()[0], self.items_before)

    def test_second_revert_refused(self):
        revert_retag(self.change_id)
        self.assertRefused(revert_retag(self.change_id), RefusalReason.CONFLICT)

    def test_unknown_change(self):
        self.assertRefused(revert_retag(999999), RefusalReason.NOT_FOUND)

    def test_partial_revert_refused(self):
        third = expense_account("Third Expense")
        later = self.retag([self.item], from_account=self.new, to_account=third)
        before = self.state()
        self.assertRefused(revert_retag(self.change_id), RefusalReason.CONFLICT)
        self.assertEqual(self.state(), before)
        # Undoing the later change first makes this one revertible again.
        self.assertTrue(revert_retag(later.data["change_id"]).success)
        self.assertTrue(revert_retag(self.change_id).success)
        self.assertEqual(self.state()[0], self.items_before)

    def test_deleted_item_is_reported(self):
        self.item.journal_entry.delete()
        result = revert_retag(self.change_id)
        self.assertEqual(result.data["reverted_count"], 1)
        self.assertEqual(result.data["missing_count"], 1)

    def test_deleted_original_account_refused(self):
        rest = self.paycheck[1:3]
        self.assertTrue(self.retag(rest).success)
        self.old.delete()
        before = self.state()
        self.assertRefused(revert_retag(self.change_id), RefusalReason.INVALID)
        self.assertEqual(self.state(), before)

    def test_reclassified_account_refused(self):
        self.old.sub_type = Account.SubType.INTEREST
        self.old.save()
        before = self.state()
        self.assertRefused(revert_retag(self.change_id), RefusalReason.INVALID)
        self.assertEqual(self.state(), before)

    def test_entity_change_refused(self):
        EntityFactory(name="Payee")
        change = apply_operation(
            [
                {
                    "filter": {"account": self.new.name},
                    "action": {"type": "set_entity", "entity": "Payee"},
                }
            ],
            0,
        )
        before = self.state()
        self.assertRefused(revert_retag(change.change_id), RefusalReason.INVALID)
        self.assertEqual(self.state(), before)

    def test_unexpected_write_rolls_the_revert_back(self):
        def tampered(change_id):
            result = revert_change(change_id)
            JournalEntryItem.objects.filter(pk=self.item.pk).update(amount=49)
            return result

        before = self.state()
        with patch.object(retag_services, "revert_change", tampered):
            self.assertRefused(revert_retag(self.change_id), RefusalReason.CONFLICT)
        self.assertEqual(self.state(), before)


class WebToolUnchangedTest(RetagTestCase):
    def test_web_tool_still_allows_what_the_api_blocks(self):
        """The closed-account and source-side checks belong to the API only."""
        savings = AccountFactory(
            name="Savings",
            type=Account.Type.ASSET,
            sub_type=Account.SubType.CASH,
            is_closed=True,
        )
        result = apply_operation(
            [
                {
                    "filter": {"account": self.checking.name},
                    "action": {"type": "change_account", "to_account": savings.name},
                }
            ],
            0,
        )
        self.assertTrue(result.success, result.error)

    def test_empty_id_list_matches_nothing(self):
        operation = {
            "filter": {"account": self.old.name, "item_ids": []},
            "action": {"type": "change_account", "to_account": self.new.name},
        }
        self.assertEqual(apply_operation([operation], 0).updated_count, 0)
