"""
Read-only access to every resource in ``data_registry``, under /api/v1/data/.

Reserved query parameters control the output; any other parameter is a filter
such as ``amount__gte=100`` or ``journal_entry__date__lt=2025-01-01``.
"""

from typing import List

from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from api.services import data_query_services
from api.services.data_query_services import DataQuery, DataQueryResult

RESERVED_PARAMS = {"fields", "order_by", "limit", "offset", "metrics", "group_by"}


def _list_param(request, name: str) -> List[str]:
    raw = request.query_params.get(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def int_param(request, name: str, default: int) -> int:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ValidationError({"error": f"{name} must be a whole number."})


def _parse_query(request, unsupported: List[str]) -> DataQuery:
    for name in unsupported:
        if name in request.query_params:
            raise ValidationError({"error": f"{name} isn't supported here."})
    return DataQuery(
        filters={
            name: values
            for name, values in request.query_params.lists()
            if name not in RESERVED_PARAMS
        },
        order_by=_list_param(request, "order_by"),
        limit=int_param(request, "limit", data_query_services.DEFAULT_LIMIT),
        offset=int_param(request, "offset", 0),
    )


def _to_response(resource: str, result: DataQueryResult) -> Response:
    if not result.success:
        return Response(
            {"error": result.error},
            status=(
                status.HTTP_503_SERVICE_UNAVAILABLE
                if result.timed_out
                else status.HTTP_400_BAD_REQUEST
            ),
        )
    page = result.data
    return Response(
        {
            "resource": resource,
            "count": page.count,
            "limit": page.limit,
            "offset": page.offset,
            "has_more": page.has_more,
            "rows": page.rows,
        }
    )


class DataDescribeView(APIView):
    """GET /api/v1/data/ — resources, fields, types and choices."""

    def get(self, request):
        return Response({"resources": data_query_services.describe_data()})


class DataQueryView(APIView):
    """GET /api/v1/data/<resource>/ — rows, with ``fields`` and ``order_by``."""

    def get(self, request, resource: str):
        query = _parse_query(request, unsupported=["metrics", "group_by"])
        result = data_query_services.query_data(
            resource, query, fields=_list_param(request, "fields")
        )
        return _to_response(resource, result)


class DataAggregateView(APIView):
    """GET /api/v1/data/<resource>/aggregate/ — totals by ``group_by``."""

    def get(self, request, resource: str):
        query = _parse_query(request, unsupported=["fields"])
        result = data_query_services.aggregate_data(
            resource,
            query,
            metrics=_list_param(request, "metrics") or ["count"],
            group_by=_list_param(request, "group_by"),
        )
        return _to_response(resource, result)
