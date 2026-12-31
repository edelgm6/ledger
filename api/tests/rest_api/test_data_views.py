import datetime
from decimal import Decimal

from django.db import InternalError, connection
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from api.models import Account, JournalEntryItem, UtilityBill, UtilityBillRule
from api.rest_api.data_registry import RESOURCES
from api.services.data_query_services import _read_only_transaction
from api.tests.testing_factories import (
    AccountFactory,
    EntityFactory,
    JournalEntryFactory,
    JournalEntryItemFactory,
    TransactionFactory,
)

READ_KEY = "r" * 32
SECRET = "SECRET-998877"


@override_settings(LEDGER_API_KEY=None, LEDGER_READ_API_KEYS=f"laptop:{READ_KEY}")
class DataViewTest(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Api-Key {READ_KEY}")
        self.cash = AccountFactory(
            name="Checking", type=Account.Type.ASSET, sub_type=Account.SubType.CASH
        )
        self.food = AccountFactory(
            name="Food, Etc", type=Account.Type.EXPENSE,
            sub_type=Account.SubType.OPERATING,
        )
        self.shop = EntityFactory(name="Shop")
        for month, amount in ((1, "10.00"), (1, "15.50"), (2, "20.00")):
            self._entry(datetime.date(2025, month, 5), Decimal(amount))

    def _entry(self, date, amount):
        entry = JournalEntryFactory(
            date=date, transaction=TransactionFactory(account=self.cash, date=date)
        )
        for account, side, entity in (
            (self.food, JournalEntryItem.JournalEntryType.DEBIT, self.shop),
            (self.cash, JournalEntryItem.JournalEntryType.CREDIT, None),
        ):
            JournalEntryItemFactory(
                journal_entry=entry, account=account, type=side, amount=amount,
                entity=entity,
            )

    def _get(self, path, expected=200, **params):
        response = self.client.get(f"/api/v1/data/{path}", params)
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    def _count(self, **params):
        return self._get("journal_entry_items/", **params)["count"]

    # --- describe and access

    def test_describe_lists_every_resource(self):
        resources = {r["name"]: r for r in self._get("")["resources"]}
        self.assertEqual(set(resources), set(RESOURCES))
        fields = {f["name"]: f for f in resources["journal_entry_items"]["fields"]}
        self.assertEqual(fields["type"]["choices"], ["debit", "credit"])
        self.assertEqual(fields["account"]["resource"], "accounts")
        self.assertEqual(fields["amount"]["type"], "decimal")

    def test_every_resource_can_be_read(self):
        for name in RESOURCES:
            with self.subTest(resource=name):
                self._get(f"{name}/")
                self._get(f"{name}/aggregate/")

    def test_requires_a_key(self):
        for path in ("", "accounts/", "accounts/aggregate/"):
            response = APIClient().get(f"/api/v1/data/{path}")
            self.assertEqual(response.status_code, 403)

    def test_writes_are_refused(self):
        for method in ("post", "put", "patch", "delete"):
            response = getattr(self.client, method)("/api/v1/data/accounts/")
            self.assertEqual(response.status_code, 403)

    def test_auth_tables_are_not_available(self):
        for name in ("user", "users", "auth_user", "session", "logentry"):
            self.assertIn("Unknown resource", self._get(f"{name}/", 400)["error"])

    # --- rows

    def test_default_fields_label_relations(self):
        row = self._get("journal_entry_items/", account=self.food.pk)["rows"][0]
        self.assertEqual(row["account_id"], self.food.pk)
        self.assertEqual(row["account__name"], "Food, Etc")
        self.assertEqual(row["entity__name"], "Shop")
        self.assertEqual(row["amount"], 10)

    def test_selected_fields_follow_relations(self):
        rows = self._get(
            "journal_entry_items/",
            fields="amount,journal_entry__transaction__account__name",
            type="debit",
            order_by="-amount",
        )["rows"]
        self.assertEqual(
            rows[0],
            {
                "amount": 20,
                "journal_entry__transaction__account__name": "Checking",
            },
        )

    def test_filters(self):
        cases = (
            ({"type": "debit"}, 3),
            ({"type__in": "debit,credit"}, 6),
            ({"amount__gt": "15.50"}, 2),
            ({"amount__gte": "15.50"}, 4),
            ({"amount__lt": "15.50"}, 2),
            ({"amount__lte": "15.50"}, 4),
            ({"entity__isnull": "true"}, 3),
            ({"entity__isnull": "false"}, 3),
            ({"account__name__icontains": "food"}, 3),
            ({"account__name": "Food, Etc"}, 3),
            ({"account__name__in": ["Food, Etc", "Checking"]}, 6),
            ({"account_id": self.food.pk}, 3),
            ({"account__in": f"{self.food.pk},{self.cash.pk}"}, 6),
            ({"journal_entry__date__gte": "2025-02-01"}, 2),
            ({"journal_entry__date__gte": "2025-01-01",
              "journal_entry__date__lt": "2025-02-01", "type": "debit"}, 2),
        )
        for params, expected in cases:
            with self.subTest(params=params):
                self.assertEqual(self._count(**params), expected)

    def test_paging_covers_every_row_once(self):
        seen = []
        for offset in (0, 4):
            page = self._get(
                "journal_entry_items/", limit=4, offset=offset, order_by="type"
            )
            self.assertEqual(page["count"], 6)
            self.assertEqual(page["has_more"], offset == 0)
            seen += [row["id"] for row in page["rows"]]
        self.assertEqual(len(set(seen)), 6)

    def test_query_count_does_not_grow_with_rows(self):
        # savepoint, rows, count, release; Postgres adds two SET statements.
        expected = 6 if connection.vendor == "postgresql" else 4
        with self.assertNumQueries(expected):
            self._get("journal_entry_items/")

    # --- totals

    def test_aggregate_by_month(self):
        rows = self._get(
            "journal_entry_items/aggregate/",
            metrics="count,sum:amount,min:amount,max:amount",
            group_by="account__name,journal_entry__date:month",
            type="debit",
            order_by="-sum:amount",
        )["rows"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["journal_entry__date:month"], "2025-01-01")
        self.assertEqual(Decimal(rows[0]["sum:amount"]), Decimal("25.50"))
        self.assertEqual(rows[0]["count"], 2)
        self.assertEqual(Decimal(rows[1]["max:amount"]), Decimal("20.00"))

    def test_aggregate_by_year_and_without_groups(self):
        by_year = self._get(
            "journal_entry_items/aggregate/", group_by="journal_entry__date:year"
        )
        self.assertEqual(
            by_year["rows"], [{"journal_entry__date:year": "2025-01-01", "count": 6}]
        )
        total = self._get(
            "journal_entry_items/aggregate/", metrics="avg:amount", type="debit"
        )
        self.assertAlmostEqual(
            Decimal(total["rows"][0]["avg:amount"]), Decimal("15.1667"), places=3
        )

    def test_aggregate_datetime_by_month(self):
        UtilityBill.objects.create(source_message_id="m1")
        rows = self._get(
            "utility_bills/aggregate/", group_by="created_at:month",
            metrics="count,max:created_at",
        )["rows"]
        self.assertEqual(rows[0]["count"], 1)

    def test_aggregate_ignores_default_model_ordering(self):
        """LoanPayment.Meta.ordering would otherwise split the groups."""
        self.assertEqual(
            self._get("loan_payments/aggregate/", group_by="kind")["rows"], []
        )

    def test_aggregate_pages_groups(self):
        page = self._get(
            "journal_entry_items/aggregate/", group_by="account__name", limit=1
        )
        self.assertEqual((page["count"], page["has_more"]), (2, True))

    # --- invalid input

    def test_invalid_input_returns_400(self):
        cases = (
            ("nope/", {}),
            ("accounts/", {"nope": "1"}),
            ("accounts/", {"fields": "nope"}),
            ("accounts/", {"order_by": "nope"}),
            ("accounts/", {"name__regex": "a"}),
            ("accounts/", {"name__name": "a"}),
            ("accounts/", {"name_id": "a"}),
            ("accounts/", {"is_closed": "maybe"}),
            ("accounts/", {"is_closed__gt": "true"}),
            ("accounts/", {"entity__gt": "1"}),
            ("accounts/", {"entity__icontains": "1"}),
            ("accounts/", {"id": "abc"}),
            ("accounts/", {"id__in": "1,"}),
            ("accounts/", {"name": "a\x00b"}),
            ("accounts/", {"type": ["asset", "income"]}),
            ("accounts/", {"limit": "0"}),
            ("accounts/", {"limit": "1001"}),
            ("accounts/", {"limit": "many"}),
            ("accounts/", {"offset": "-1"}),
            ("accounts/", {"group_by": "type"}),
            ("transactions/", {"date": "01/02/2025"}),
            ("transactions/", {"date": "2025-02-31"}),
            ("transactions/", {"amount__gt": "NaN"}),
            ("transactions/", {"journal_entry__date": "2025-01-01"}),
            ("transactions/aggregate/", {"metrics": "median:amount"}),
            ("transactions/aggregate/", {"metrics": "sum"}),
            ("transactions/aggregate/", {"metrics": "count:amount"}),
            ("transactions/aggregate/", {"metrics": "sum:description"}),
            ("transactions/aggregate/", {"metrics": "sum:account"}),
            ("transactions/aggregate/", {"group_by": "date:week"}),
            ("transactions/aggregate/", {"group_by": "type:month"}),
            ("transactions/aggregate/", {"order_by": "amount"}),
            ("transactions/aggregate/", {"fields": "amount"}),
        )
        for path, params in cases:
            with self.subTest(path=path, params=params):
                self.assertTrue(self._get(path, 400, **params)["error"])

    def test_out_of_range_numbers_do_not_crash(self):
        for params in ({"id": "9" * 30}, {"id__gt": "9" * 30}):
            response = self.client.get("/api/v1/data/accounts/", params)
            self.assertIn(response.status_code, (200, 400))

    # --- hidden fields

    def test_hidden_values_never_appear(self):
        rule = UtilityBillRule.objects.create(
            from_address="a@example.com", subject="Bill", account_number=SECRET,
            transaction_description_match="x", account=self.food,
        )
        UtilityBill.objects.create(
            source_message_id="m1", rule=rule, vendor="Power", subject=SECRET,
            raw_text=SECRET, account_number=SECRET, error_message=SECRET,
        )
        for path in ("utility_bills/", "utility_bill_rules/"):
            body = self._get(path)
            self.assertEqual(body["count"], 1)
            self.assertNotIn(SECRET, str(body))

    def test_hidden_fields_cannot_be_named_anywhere(self):
        """Filtering or sorting on a hidden field would reveal its value."""
        for resource in RESOURCES.values():
            for field in resource.hidden_fields:
                for path, params in (
                    ("", {"fields": field}),
                    ("", {"order_by": field}),
                    ("", {field: "x"}),
                    ("", {f"{field}__icontains": "x"}),
                    ("aggregate/", {"group_by": field}),
                    ("aggregate/", {"metrics": f"max:{field}"}),
                ):
                    with self.subTest(resource=resource.name, params=params):
                        error = self._get(f"{resource.name}/{path}", 400, **params)
                        self.assertIn("Unknown field", error["error"])

    def test_hidden_fields_cannot_be_reached_through_relations(self):
        for params in (
            {"rule__account_number__icontains": "9"},
            {"fields": "rule__account_number"},
            {"order_by": "rule__account_number"},
        ):
            error = self._get("utility_bills/", 400, **params)["error"]
            self.assertIn("Unknown field", error)
        self._get("paystubs/", 400, document__url__icontains="s3")

    def test_postgres_refuses_writes_inside_a_query(self):
        if connection.vendor != "postgresql":
            self.skipTest("Postgres only")
        with self.assertRaises(InternalError):
            with _read_only_transaction():
                EntityFactory(name="Should not save")
