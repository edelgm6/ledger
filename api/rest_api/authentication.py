import logging
from functools import lru_cache
from hmac import compare_digest
from typing import Optional, Tuple

from django.conf import settings
from django.core.cache import cache
from rest_framework import authentication, exceptions

logger = logging.getLogger(__name__)

MIN_READ_KEY_LENGTH = 32

# After this many invalid keys from one address, refuse it until the window ends.
MAX_FAILED_ATTEMPTS = 10
FAILED_ATTEMPT_WINDOW_SECONDS = 15 * 60


class APIKeyUser:
    """Lightweight non-DB user object for API key authentication."""

    is_authenticated = True
    is_active = True

    def __init__(self, name: str = "", limited: bool = False):
        self.name = name
        self.limited = limited

    def __str__(self):
        return f"APIKeyUser({self.name})" if self.name else "APIKeyUser"


@lru_cache(maxsize=8)
def parse_read_keys(raw: str) -> Tuple[Tuple[str, str], ...]:
    """Parse ``LEDGER_READ_API_KEYS`` ("name:key,name:key") into (name, key) pairs.

    Unusable entries are skipped rather than raised, so a typo in the setting
    disables one key instead of taking the app down. Log messages never include
    any part of an entry, not even the name: if someone writes the pair backwards,
    the "name" is the key. Cached so each problem is logged once per process, not per request.
    """
    keys = []
    for position, entry in enumerate(raw.split(","), start=1):
        if not entry.strip():
            continue
        name, separator, key = entry.partition(":")
        name, key = name.strip(), key.strip()
        if not separator or not name:
            logger.error(
                "LEDGER_READ_API_KEYS entry %d ignored: expected name:key.", position
            )
        elif len(key) < MIN_READ_KEY_LENGTH:
            logger.error(
                "LEDGER_READ_API_KEYS entry %d ignored: key shorter than %d characters.",
                position,
                MIN_READ_KEY_LENGTH,
            )
        else:
            keys.append((name, key))
    return tuple(keys)


def _client_address(request) -> str:
    """The caller's address as reported by the nearest proxy.

    Heroku's router appends the real peer to X-Forwarded-For, so only the last
    entry is trustworthy; anything before it was supplied by the caller.
    """
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return forwarded.split(",")[-1].strip() or request.META.get("REMOTE_ADDR", "")


def _keys_match(candidate: str, configured: str) -> bool:
    return compare_digest(candidate.encode("utf-8"), configured.encode("utf-8"))


class APIKeyAuthentication(authentication.BaseAuthentication):
    """
    Authenticates requests with an `Authorization: Api-Key <key>` header.

    ``LEDGER_API_KEY`` grants full access. Keys in ``LEDGER_READ_API_KEYS`` are
    marked limited: they read everything, and ``LimitedKeyPermission`` lets them
    write only to views that opt in.

    Returns None when the header is absent (allows composing with other auth classes).
    Raises AuthenticationFailed when the header is present but the key is invalid,
    and Throttled once an address has sent too many invalid keys. The limit lives
    here because DRF's throttles only run after authentication succeeds.
    """

    keyword = "Api-Key"

    def authenticate(self, request):
        # latin-1 is how the header was encoded, so this can't fail on odd bytes.
        auth_header = authentication.get_authorization_header(request).decode("latin-1")

        if not auth_header:
            return None

        parts = auth_header.split(" ", 1)
        if len(parts) != 2 or parts[0] != self.keyword:
            return None

        full_key = getattr(settings, "LEDGER_API_KEY", None)
        read_keys = parse_read_keys(getattr(settings, "LEDGER_READ_API_KEYS", None) or "")
        if not full_key and not read_keys:
            raise exceptions.AuthenticationFailed("API key not configured on server.")

        # Checked before the key, so a blocked address can't keep guessing.
        failures_key = f"api-key-failures:{_client_address(request)}"
        if cache.get(failures_key, 0) >= MAX_FAILED_ATTEMPTS:
            raise exceptions.Throttled(detail="Too many invalid API keys. Try later.")

        user = self._match_key(parts[1].strip(), full_key, read_keys)
        if user is None:
            self._record_failure(failures_key)
            raise exceptions.AuthenticationFailed("Invalid API key.")

        return (user, None)

    @staticmethod
    def _match_key(candidate: str, full_key, read_keys) -> Optional[APIKeyUser]:
        if full_key and _keys_match(candidate, full_key):
            return APIKeyUser()
        for name, key in read_keys:
            if _keys_match(candidate, key):
                return APIKeyUser(name=name, limited=True)
        return None

    @staticmethod
    def _record_failure(failures_key: str) -> None:
        # add() starts the window; incr() keeps its original expiry.
        if cache.add(failures_key, 1, FAILED_ATTEMPT_WINDOW_SECONDS):
            return
        try:
            cache.incr(failures_key)
        except ValueError:  # expired between the two calls
            cache.set(failures_key, 1, FAILED_ATTEMPT_WINDOW_SECONDS)
