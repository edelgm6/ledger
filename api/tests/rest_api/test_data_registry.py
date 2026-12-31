from django.apps import apps
from django.test import SimpleTestCase

from api.rest_api.data_registry import RESOURCES, RESOURCES_BY_MODEL
from api.rest_api.data_views import RESERVED_PARAMS
from api.services.data_query_services import OPERATORS


class DataRegistryTest(SimpleTestCase):
    def test_every_model_is_registered(self):
        self.assertEqual(
            set(apps.get_app_config("api").get_models()), set(RESOURCES_BY_MODEL)
        )

    def test_every_field_is_exposed_or_hidden(self):
        """A new column fails here until someone decides whether to expose it."""
        for resource in RESOURCES.values():
            with self.subTest(resource=resource.name):
                actual = sorted(f.name for f in resource.model._meta.fields)
                declared = sorted(resource.fields + resource.hidden_fields)
                self.assertEqual(actual, declared)

    def test_sensitive_fields_are_hidden(self):
        hidden = {
            (r.name, field) for r in RESOURCES.values() for field in r.hidden_fields
        }
        self.assertEqual(
            hidden,
            {
                ("documents", "url"),
                ("utility_bills", "raw_text"),
                ("utility_bills", "account_number"),
                ("utility_bills", "subject"),
                ("utility_bills", "error_message"),
                ("utility_bill_rules", "account_number"),
            },
        )

    def test_labels_are_visible_fields(self):
        for resource in RESOURCES.values():
            if resource.label_field:
                self.assertIn(resource.label_field, resource.fields)

    def test_no_field_clashes_with_query_syntax(self):
        for resource in RESOURCES.values():
            self.assertFalse(
                set(resource.fields) & (RESERVED_PARAMS | set(OPERATORS)),
                resource.name,
            )
