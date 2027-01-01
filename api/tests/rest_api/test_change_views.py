from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from api.models import Account, AutoTag, JournalEntryItem
from api.tests.services.test_retag_services import (
    CREDIT,
    DEBIT,
    expense_account,
    make_entry,
)
from api.tests.testing_factories import AccountFactory, AutoTagFactory, EntityFactory

LIMITED_KEY = "a" * 32


@override_settings(
    LEDGER_API_KEY="full-access-key", LEDGER_READ_API_KEYS=f"laptop:{LIMITED_KEY}"
)
class ChangeViewTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Api-Key {LIMITED_KEY}")

    def post(self, path, body=None):
        return self.client.post(f"/api/v1/{path}", body or {}, format="json")


class AccountCreateTest(ChangeViewTestCase):
    def assertRejected(self, field, **body):
        count = Account.objects.count()
        response = self.post(
            "accounts/", {"name": "Books", "sub_type": "operating", **body}
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn(field, response.data)
        self.assertEqual(Account.objects.count(), count)

    def test_creates_an_account(self):
        entity = EntityFactory(name="Shop")
        response = self.post(
            "accounts/",
            {"name": " Books ", "sub_type": "operating", "entity": entity.pk},
        )
        self.assertEqual(response.status_code, 201, response.data)
        account = Account.objects.get(pk=response.data["id"])
        self.assertEqual(account.name, "Books")
        self.assertEqual(account.type, Account.Type.EXPENSE)
        self.assertEqual(account.entity, entity)
        self.assertFalse(account.is_closed)
        self.assertEqual(response.data["entity"], "Shop")

    def test_duplicate_name_rejected_whatever_its_case(self):
        AccountFactory(name="Books")
        self.assertRejected("name")
        self.assertRejected("name", name="books")

    def test_invalid_and_blocked_sub_types_rejected(self):
        for sub_type in ("nope", "retained_earnings", "unrealized_investment_gains"):
            with self.subTest(sub_type):
                self.assertRejected("sub_type", sub_type=sub_type)

    def test_unknown_entity_rejected(self):
        self.assertRejected("entity", entity=999999)

    def test_other_fields_rejected(self):
        for field in ("system_role", "tax_kind", "tax_rate", "type", "is_closed"):
            with self.subTest(field):
                self.assertRejected(field, **{field: "x"})


class RetagViewTest(ChangeViewTestCase):
    def setUp(self):
        super().setUp()
        checking = AccountFactory(
            type=Account.Type.ASSET, sub_type=Account.SubType.CASH
        )
        self.old = expense_account("Old Expense")
        self.new = expense_account("New Expense")
        self.item = make_entry(
            checking, [(self.old, DEBIT, "12.50"), (checking, CREDIT, "12.50")]
        )[0]
        self.body = {
            "item_ids": [self.item.pk],
            "from_account": self.old.pk,
            "to_account": self.new.pk,
        }

    def account_of_item(self):
        return JournalEntryItem.objects.get(pk=self.item.pk).account

    def test_preview_apply_and_revert(self):
        preview = self.post("retags/preview/", self.body)
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.json()["debit_total"], 12.5)
        self.assertEqual(self.account_of_item(), self.old)

        fingerprint = preview.data["fingerprint"]
        applied = self.post("retags/", {**self.body, "fingerprint": fingerprint})
        self.assertEqual(applied.status_code, 200, applied.data)
        self.assertEqual(self.account_of_item(), self.new)

        path = f"retags/{applied.data['change_id']}/revert/"
        self.assertEqual(self.post(path).status_code, 200)
        self.assertEqual(self.account_of_item(), self.old)
        self.assertEqual(self.post(path).status_code, 409)

    def test_refusal_statuses(self):
        self.assertEqual(self.post("retags/", self.body).status_code, 400)
        stale = self.post("retags/", {**self.body, "fingerprint": "stale"})
        self.assertEqual(stale.status_code, 409)
        blocked = self.post("retags/preview/", {**self.body, "item_ids": [999999]})
        self.assertEqual(blocked.status_code, 400)
        self.assertIn("999999", blocked.data["error"])
        self.assertEqual(self.post("retags/999999/revert/").status_code, 404)
        self.assertEqual(self.account_of_item(), self.old)

    def test_batch_size_limits(self):
        for ids in ([], list(range(1, 1002)), [0], [2**63], ["x"]):
            with self.subTest(count=len(ids)):
                response = self.post("retags/preview/", {**self.body, "item_ids": ids})
                self.assertEqual(response.status_code, 400)
                self.assertIn("item_ids", response.data)

    def test_full_batch_works(self):
        items = JournalEntryItem.objects.bulk_create(
            JournalEntryItem(
                journal_entry=self.item.journal_entry,
                account=self.old,
                type=kind,
                amount=1,
            )
            for kind in (DEBIT, CREDIT)
            for _ in range(500)
        )
        body = {**self.body, "item_ids": [item.pk for item in items]}
        preview = self.post("retags/preview/", body)
        applied = self.post(
            "retags/", {**body, "fingerprint": preview.data["fingerprint"]}
        )
        self.assertEqual(applied.data["updated_count"], 1000)

    def test_unknown_field_rejected(self):
        response = self.post("retags/preview/", {**self.body, "amount": 5})
        self.assertEqual(response.status_code, 400)
        self.assertIn("amount", response.data)


class RuleChangeViewTest(ChangeViewTestCase):
    def setUp(self):
        super().setUp()
        self.old = expense_account("Old Expense")
        self.new = expense_account("New Expense")
        self.tag = AutoTagFactory(account=self.old)
        self.body = {
            "rules": [{"kind": "auto_tag", "id": self.tag.pk}],
            "from_account": self.old.pk,
            "to_account": self.new.pk,
        }

    def test_preview_and_apply(self):
        preview = self.post("rule-changes/preview/", self.body)
        self.assertEqual(preview.status_code, 200, preview.data)
        applied = self.post(
            "rule-changes/",
            {**self.body, "fingerprint": preview.data["fingerprint"]},
        )
        self.assertEqual(applied.status_code, 200, applied.data)
        self.assertEqual(applied.data["rules"], self.body["rules"])
        self.assertEqual(AutoTag.objects.get(pk=self.tag.pk).account, self.new)

    def test_bad_requests(self):
        for rules in ([], [{"kind": "loan", "id": 1}], [{"kind": "auto_tag"}], ["x"]):
            with self.subTest(rules):
                response = self.post(
                    "rule-changes/preview/", {**self.body, "rules": rules}
                )
                self.assertEqual(response.status_code, 400)


class WriteAccessTest(ChangeViewTestCase):
    ALLOWED = (
        "accounts/",
        "retags/preview/",
        "retags/",
        "retags/1/revert/",
        "rule-changes/preview/",
        "rule-changes/",
    )

    def test_limited_key_reaches_only_opted_in_writes(self):
        for path in self.ALLOWED:
            with self.subTest(path):
                # Rejected for its content, so the key itself was accepted.
                self.assertIn(self.post(path).status_code, (400, 404))
        for path in ("journal-entries/", "entities/", "transactions/", "data/"):
            with self.subTest(path):
                self.assertEqual(self.post(path).status_code, 403)

    def test_no_key_and_wrong_key_refused(self):
        for credentials in ({}, {"HTTP_AUTHORIZATION": "Api-Key wrong"}):
            self.client.credentials(**credentials)
            for path in self.ALLOWED:
                with self.subTest(path, credentials=credentials):
                    self.assertEqual(self.post(path).status_code, 403)

    def test_only_reviewed_views_opt_in(self):
        """Opting in another endpoint should be a deliberate decision."""
        from api.rest_api.urls import urlpatterns

        opted_in = {
            pattern.name
            for pattern in urlpatterns
            if getattr(pattern.callback.view_class, "limited_keys_can_write", False)
        }
        self.assertEqual(
            opted_in,
            {
                "accounts",
                "retags-preview",
                "retags",
                "retags-revert",
                "rule-changes-preview",
                "rule-changes",
            },
        )
