from rest_framework import permissions


class LimitedKeyPermission(permissions.BasePermission):
    """Limits keys from ``LEDGER_READ_API_KEYS`` to reads and opted-in writes.

    Denies by default: a view accepts writes from these keys only if it sets
    ``limited_keys_can_write = True``. Opt in only views whose service can't
    unbalance the books.
    """

    message = "This API key can't make this change."

    def has_permission(self, request, view) -> bool:
        if request.method in permissions.SAFE_METHODS:
            return True
        if getattr(request.user, "limited", False):
            return getattr(view, "limited_keys_can_write", False) is True
        return True
