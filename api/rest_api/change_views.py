"""
Reviewed changes: moving journal entry items and repointing posting rules.

Each change is previewed, then applied with the preview's fingerprint. None of
these can alter an amount, a debit/credit type, or an item's journal entry, so
they accept the limited keys that ``journal-entries/`` refuses.
"""

from typing import Any, Dict, List

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from api.rest_api.serializers import (
    RetagApplySerializer,
    RetagPreviewSerializer,
    RuleChangeApplySerializer,
    RuleChangePreviewSerializer,
)
from api.services.retag_services import apply_retag, preview_retag, revert_retag
from api.services.reviewed_changes import ChangeResult, RefusalReason
from api.services.rule_change_services import (
    RuleRef,
    apply_rule_changes,
    preview_rule_changes,
)

_REFUSAL_STATUS = {
    RefusalReason.INVALID: status.HTTP_400_BAD_REQUEST,
    RefusalReason.NOT_FOUND: status.HTTP_404_NOT_FOUND,
    RefusalReason.CONFLICT: status.HTTP_409_CONFLICT,
}


class ReviewedChangeView(APIView):
    limited_keys_can_write = True

    @staticmethod
    def validated(serializer_class, request) -> Dict[str, Any]:
        serializer = serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    @staticmethod
    def to_response(result: ChangeResult) -> Response:
        if not result.success:
            return Response(
                {"error": result.error}, status=_REFUSAL_STATUS[result.reason]
            )
        return Response(result.data)


class RetagPreviewView(ReviewedChangeView):
    """POST /api/v1/retags/preview/ — what a retag would do; writes nothing."""

    def post(self, request):
        data = self.validated(RetagPreviewSerializer, request)
        return self.to_response(
            preview_retag(data["item_ids"], data["from_account"], data["to_account"])
        )


class RetagApplyView(ReviewedChangeView):
    """POST /api/v1/retags/ — apply a previewed retag."""

    def post(self, request):
        data = self.validated(RetagApplySerializer, request)
        return self.to_response(
            apply_retag(
                data["item_ids"],
                data["from_account"],
                data["to_account"],
                data["fingerprint"],
            )
        )


class RetagRevertView(ReviewedChangeView):
    """POST /api/v1/retags/<change_id>/revert/ — undo a retag."""

    def post(self, request, change_id: int):
        return self.to_response(revert_retag(change_id))


def _rule_refs(data: Dict[str, Any]) -> List[RuleRef]:
    return [RuleRef(kind=rule["kind"], id=rule["id"]) for rule in data["rules"]]


class RuleChangePreviewView(ReviewedChangeView):
    """POST /api/v1/rule-changes/preview/ — rules to repoint; writes nothing."""

    def post(self, request):
        data = self.validated(RuleChangePreviewSerializer, request)
        return self.to_response(
            preview_rule_changes(
                _rule_refs(data), data["from_account"], data["to_account"]
            )
        )


class RuleChangeApplyView(ReviewedChangeView):
    """POST /api/v1/rule-changes/ — apply previewed rule changes."""

    def post(self, request):
        data = self.validated(RuleChangeApplySerializer, request)
        return self.to_response(
            apply_rule_changes(
                _rule_refs(data),
                data["from_account"],
                data["to_account"],
                data["fingerprint"],
            )
        )
