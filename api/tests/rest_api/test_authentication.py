import time
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, RequestFactory, override_settings
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIClient

from api.rest_api.authentication import (
    FAILED_ATTEMPT_WINDOW_SECONDS,
    MAX_FAILED_ATTEMPTS,
    APIKeyAuthentication,
    APIKeyUser,
    parse_read_keys,
)

FULL_KEY = "full-access-key"
READ_KEY = "a" * 32
OTHER_READ_KEY = "b" * 32


@override_settings(LEDGER_API_KEY="test-secret-key")
class APIKeyAuthenticationTest(TestCase):
    def setUp(self):
        cache.clear()
        self.auth = APIKeyAuthentication()
        self.factory = RequestFactory()

    def test_valid_api_key_authenticates(self):
        request = self.factory.get("/", HTTP_AUTHORIZATION="Api-Key test-secret-key")
        user, _ = self.auth.authenticate(request)
        self.assertIsInstance(user, APIKeyUser)
        self.assertTrue(user.is_authenticated)

    def test_invalid_api_key_raises(self):
        request = self.factory.get("/", HTTP_AUTHORIZATION="Api-Key wrong-key")
        with self.assertRaises(AuthenticationFailed):
            self.auth.authenticate(request)

    def test_missing_header_returns_none(self):
        request = self.factory.get("/")
        result = self.auth.authenticate(request)
        self.assertIsNone(result)

    def test_wrong_auth_scheme_returns_none(self):
        request = self.factory.get("/", HTTP_AUTHORIZATION="Bearer some-token")
        result = self.auth.authenticate(request)
        self.assertIsNone(result)

    @override_settings(LEDGER_API_KEY=None)
    def test_unconfigured_key_raises(self):
        request = self.factory.get("/", HTTP_AUTHORIZATION="Api-Key any-key")
        with self.assertRaises(AuthenticationFailed):
            self.auth.authenticate(request)

    def test_api_key_user_str(self):
        user = APIKeyUser()
        self.assertEqual(str(user), "APIKeyUser")


class APIKeyTestCase(TestCase):
    """Requests go through a real endpoint, so permissions apply too."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = APIClient()

    def _get(self, key, **extra):
        return self.client.get(
            "/api/v1/entities/", HTTP_AUTHORIZATION=f"Api-Key {key}", **extra
        ).status_code

    def _post(self, key):
        return self.client.post(
            "/api/v1/journal-entries/",
            {},
            format="json",
            HTTP_AUTHORIZATION=f"Api-Key {key}",
        ).status_code


@override_settings(
    LEDGER_API_KEY=FULL_KEY,
    LEDGER_READ_API_KEYS=f"laptop:{READ_KEY}, desktop:{OTHER_READ_KEY}",
)
class ReadKeyTest(APIKeyTestCase):
    def test_read_key_can_read(self):
        self.assertEqual(self._get(READ_KEY), 200)
        self.assertEqual(self._get(OTHER_READ_KEY), 200)

    def test_read_key_cannot_create_journal_entries(self):
        self.assertEqual(self._post(READ_KEY), 403)

    def test_full_key_still_reads_and_writes(self):
        self.assertEqual(self._get(FULL_KEY), 200)
        # 400 is the serializer rejecting an empty body: the write was allowed.
        self.assertEqual(self._post(FULL_KEY), 400)

    def test_revoking_one_key_leaves_the_others(self):
        with override_settings(LEDGER_READ_API_KEYS=f"desktop:{OTHER_READ_KEY}"):
            self.assertEqual(self._get(READ_KEY), 403)
            self.assertEqual(self._get(OTHER_READ_KEY), 200)

    def test_read_keys_work_without_a_full_key(self):
        with override_settings(LEDGER_API_KEY=None):
            self.assertEqual(self._get(READ_KEY), 200)

    def test_non_ascii_key_is_rejected(self):
        self.assertEqual(self._get("\xff\xfe"), 403)


class ReadKeyParsingTest(APIKeyTestCase):
    def setUp(self):
        super().setUp()
        parse_read_keys.cache_clear()

    def test_short_key_is_refused_and_never_logged(self):
        short = "s3cr3t" * 5  # 30 characters
        with override_settings(
            LEDGER_API_KEY=FULL_KEY,
            LEDGER_READ_API_KEYS=f"laptop:{short},desktop:{READ_KEY}",
        ):
            with self.assertLogs("api.rest_api.authentication", "ERROR") as logs:
                self.assertEqual(self._get(short), 403)
            self.assertEqual(self._get(READ_KEY), 200)
        self.assertIn("entry 1", "".join(logs.output))
        self.assertNotIn(short, "".join(logs.output))

    def test_reversed_entry_is_refused_and_never_logged(self):
        with self.assertLogs("api.rest_api.authentication", "ERROR") as logs:
            self.assertEqual(parse_read_keys(f"{READ_KEY}:laptop"), ())
        self.assertNotIn(READ_KEY, "".join(logs.output))

    def test_entry_without_a_name_is_refused_and_never_logged(self):
        with self.assertLogs("api.rest_api.authentication", "ERROR") as logs:
            self.assertEqual(parse_read_keys(f"{READ_KEY},:{READ_KEY}"), ())
        self.assertNotIn(READ_KEY, "".join(logs.output))


@override_settings(LEDGER_API_KEY=FULL_KEY, LEDGER_READ_API_KEYS=f"laptop:{READ_KEY}")
class FailedAttemptLimitTest(APIKeyTestCase):
    def _fail(self, times, forwarded="1.1.1.1"):
        for _ in range(times):
            self.assertEqual(
                self._get("wrong", HTTP_X_FORWARDED_FOR=forwarded), 403
            )

    def test_address_is_blocked_after_the_limit(self):
        self._fail(MAX_FAILED_ATTEMPTS)
        for key in ("wrong", READ_KEY, FULL_KEY):
            self.assertEqual(self._get(key, HTTP_X_FORWARDED_FOR="1.1.1.1"), 429)

    def test_other_addresses_are_unaffected(self):
        self._fail(MAX_FAILED_ATTEMPTS)
        self.assertEqual(self._get(READ_KEY, HTTP_X_FORWARDED_FOR="2.2.2.2"), 200)

    def test_valid_key_works_below_the_limit(self):
        self._fail(MAX_FAILED_ATTEMPTS - 1)
        self.assertEqual(self._get(READ_KEY, HTTP_X_FORWARDED_FOR="1.1.1.1"), 200)

    def test_faked_forwarded_address_does_not_avoid_the_limit(self):
        for attempt in range(MAX_FAILED_ATTEMPTS):
            self._fail(1, forwarded=f"9.9.9.{attempt}, 1.1.1.1")
        self.assertEqual(
            self._get("wrong", HTTP_X_FORWARDED_FOR="8.8.8.8, 1.1.1.1"), 429
        )

    def test_access_returns_after_the_window(self):
        self._fail(MAX_FAILED_ATTEMPTS)
        later = time.time() + FAILED_ATTEMPT_WINDOW_SECONDS + 1
        with mock.patch("django.core.cache.backends.locmem.time.time", return_value=later):
            self.assertEqual(self._get(READ_KEY, HTTP_X_FORWARDED_FOR="1.1.1.1"), 200)
