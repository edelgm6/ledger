from rest_framework import permissions


class ReadOnlyKeyPermission(permissions.BasePermission):
    """Limits keys from ``LEDGER_READ_API_KEYS`` to requests that can't write."""

    message = "This API key is read-only."

    def has_permission(self, request, view) -> bool:
        if getattr(request.user, "read_only", False):
            return request.method in permissions.SAFE_METHODS
        return True
