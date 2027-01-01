"""
Read-only queries over the resources allowlisted in ``data_registry``.

Callers name fields with Django-style paths ("journal_entry__date"). Every step
of a path is checked against the registry, in filters, sorts and groups as well
as output: otherwise a hidden value could be recovered by filtering on it.
Paths only follow forward relations, so joins never repeat a row and totals
can't be inflated.
"""

from contextlib import contextmanager
from dataclasses import dataclass, field as dataclass_field
from datetime import datetime
from decimal import Decimal
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from django.core.exceptions import ValidationError
from django.db import DataError, OperationalError, connection, models
from django.db import transaction as db_transaction
from django.db.models.functions import TruncMonth, TruncYear
from django.utils import timezone

from api.rest_api.data_registry import RESOURCES, RESOURCES_BY_MODEL, Resource

DEFAULT_LIMIT = 100
MAX_LIMIT = 1000
STATEMENT_TIMEOUT_MS = 15_000

COMPARISONS = ("gt", "gte", "lt", "lte")
OPERATORS = ("exact", "in", *COMPARISONS, "icontains", "isnull")
PERIODS = {"month": TruncMonth, "year": TruncYear}
METRICS = {
    "count": models.Count,
    "sum": models.Sum,
    "avg": models.Avg,
    "min": models.Min,
    "max": models.Max,
}


class DataQueryError(ValueError):
    """The request is invalid; the message tells the caller how to fix it."""


@dataclass
class DataPage:
    """One page of rows."""

    rows: List[Dict[str, Any]]
    count: int
    limit: int
    offset: int

    @property
    def has_more(self) -> bool:
        return self.offset + len(self.rows) < self.count


@dataclass
class DataQueryResult:
    """Outcome of a query. ``timed_out`` separates slow from invalid."""

    success: bool
    data: Optional[DataPage] = None
    error: Optional[str] = None
    timed_out: bool = False


@dataclass
class DataQuery:
    """What to read. ``filters`` maps "path" or "path__operator" to raw values."""

    filters: Mapping[str, Sequence[str]] = dataclass_field(default_factory=dict)
    order_by: Sequence[str] = ()
    limit: int = DEFAULT_LIMIT
    offset: int = 0


# --- Paths ------------------------------------------------------------------


def _resolve_path(resource: Resource, path: str) -> Tuple[str, models.Field]:
    """Check a path against the registry; return its ORM lookup and final field."""
    parts = path.split("__")
    current = resource
    for index, part in enumerate(parts):
        is_last = index == len(parts) - 1
        name = part
        if is_last and part.endswith("_id") and part not in current.fields:
            name = part.removesuffix("_id")
        if name not in current.fields:
            raise DataQueryError(
                f"Unknown field '{part}' on {current.name}. "
                f"Available: {', '.join(current.fields)}."
            )

        model_field = current.model._meta.get_field(name)
        if name != part and not model_field.is_relation:
            raise DataQueryError(f"Unknown field '{part}' on {current.name}.")
        if is_last:
            break
        if not model_field.is_relation:
            raise DataQueryError(
                f"'{part}' on {current.name} is not a relation, so "
                f"'{path}' can't go further."
            )
        current = RESOURCES_BY_MODEL[model_field.related_model]

    if model_field.is_relation:
        parts[-1] = model_field.attname
    return "__".join(parts), model_field


def _default_paths(resource: Resource) -> List[str]:
    """Every visible field; relations become an id plus the target's name."""
    paths = []
    for name in resource.fields:
        model_field = resource.model._meta.get_field(name)
        if not model_field.is_relation:
            paths.append(name)
            continue
        paths.append(model_field.attname)
        label_field = RESOURCES_BY_MODEL[model_field.related_model].label_field
        if label_field:
            paths.append(f"{name}__{label_field}")
    return paths


# --- Filters ----------------------------------------------------------------


def _parse_bool(value: str, label: str) -> bool:
    normalized = value.strip().lower()
    if normalized in ("true", "1"):
        return True
    if normalized in ("false", "0"):
        return False
    raise DataQueryError(f"{label}: expected true or false, got '{value}'.")


def _parse_value(model_field: models.Field, value: str, label: str) -> Any:
    if model_field.is_relation:
        model_field = model_field.target_field
    if isinstance(model_field, models.BooleanField):
        return _parse_bool(value, label)
    if "\x00" in value:
        raise DataQueryError(f"{label}: invalid character.")
    try:
        parsed = model_field.to_python(value)
    except (ValidationError, ValueError, TypeError):
        parsed = None
    if parsed is None or (isinstance(parsed, Decimal) and not parsed.is_finite()):
        raise DataQueryError(
            f"{label}: '{value}' is not a valid {_type_name(model_field)}."
        )
    if isinstance(parsed, datetime) and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed


def _check_operator(model_field: models.Field, operator: str, label: str) -> None:
    is_text = isinstance(model_field, (models.CharField, models.TextField))
    is_ordered = not model_field.is_relation and not isinstance(
        model_field, models.BooleanField
    )
    if operator == "icontains" and not is_text:
        raise DataQueryError(f"{label}: icontains only works on text fields.")
    if operator in COMPARISONS and not is_ordered:
        raise DataQueryError(f"{label}: {operator} doesn't work on this field.")


def _build_filter(
    resource: Resource, label: str, values: Sequence[str]
) -> Tuple[str, Any]:
    path, _, last = label.rpartition("__")
    if path and last in OPERATORS:
        operator = last
    else:
        path, operator = label, "exact"

    lookup, model_field = _resolve_path(resource, path)
    _check_operator(model_field, operator, label)

    if operator == "in":
        # Repeat the parameter when values contain commas.
        items = list(values) if len(values) > 1 else values[0].split(",")
        parsed: Any = [_parse_value(model_field, item, label) for item in items]
    elif len(values) != 1:
        raise DataQueryError(f"{label}: given more than once; use __in for a list.")
    elif operator == "isnull":
        parsed = _parse_bool(values[0], label)
    else:
        parsed = _parse_value(model_field, values[0], label)
    return f"{lookup}__{operator}", parsed


def _filtered(resource: Resource, filters: Mapping[str, Sequence[str]]):
    queryset = resource.model._default_manager.order_by()
    for label, values in filters.items():
        lookup, value = _build_filter(resource, label, values)
        queryset = queryset.filter(**{lookup: value})
    return queryset


# --- Execution --------------------------------------------------------------


def _get_resource(name: str) -> Resource:
    try:
        return RESOURCES[name]
    except KeyError:
        raise DataQueryError(
            f"Unknown resource '{name}'. Available: {', '.join(RESOURCES)}."
        ) from None


def _check_page(query: DataQuery) -> None:
    if not 1 <= query.limit <= MAX_LIMIT:
        raise DataQueryError(f"limit must be between 1 and {MAX_LIMIT}.")
    if query.offset < 0:
        raise DataQueryError("offset can't be negative.")


@contextmanager
def _read_only_transaction():
    """On Postgres, have the database itself refuse writes and slow queries."""
    with db_transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute(
                    f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"
                )
        yield


def _run(build: Callable[[], DataPage]) -> DataQueryResult:
    try:
        with _read_only_transaction():
            return DataQueryResult(success=True, data=build())
    except DataQueryError as exc:
        return DataQueryResult(success=False, error=str(exc))
    except (DataError, OverflowError):
        return DataQueryResult(success=False, error="A filter value is out of range.")
    except OperationalError as exc:
        # 57014 is Postgres's query_canceled, raised by statement_timeout.
        if getattr(exc.__cause__, "pgcode", None) != "57014":
            raise
        return DataQueryResult(
            success=False,
            error="The query took too long. Narrow it with filters.",
            timed_out=True,
        )


def query_data(
    resource_name: str, query: DataQuery, fields: Sequence[str] = ()
) -> DataQueryResult:
    """Rows of one resource. Omit ``fields`` for every visible field."""

    def build() -> DataPage:
        resource = _get_resource(resource_name)
        _check_page(query)
        paths = list(dict.fromkeys(fields)) or _default_paths(resource)
        lookups = {path: _resolve_path(resource, path)[0] for path in paths}

        ordering = []
        for spec in query.order_by:
            lookup, _ = _resolve_path(resource, spec.removeprefix("-"))
            ordering.append(f"-{lookup}" if spec.startswith("-") else lookup)

        queryset = _filtered(resource, query.filters)
        page = queryset.order_by(*ordering, "pk").values(*set(lookups.values()))[
            query.offset : query.offset + query.limit
        ]
        return DataPage(
            rows=[
                {path: row[lookup] for path, lookup in lookups.items()}
                for row in page
            ],
            count=queryset.count(),
            limit=query.limit,
            offset=query.offset,
        )

    return _run(build)


def _build_group(resource: Resource, spec: str):
    path, _, period = spec.partition(":")
    lookup, model_field = _resolve_path(resource, path)
    if not period:
        return models.F(lookup)
    if period not in PERIODS:
        raise DataQueryError(f"{spec}: group dates by month or year.")
    if not isinstance(model_field, models.DateField):
        raise DataQueryError(f"{spec}: only dates can be grouped by {period}.")
    return PERIODS[period](lookup, output_field=models.DateField())


def _build_metric(resource: Resource, spec: str):
    name, _, path = spec.partition(":")
    if name not in METRICS:
        raise DataQueryError(
            f"Unknown metric '{spec}'. Use count, or one of sum, avg, min, max "
            "followed by a field, such as sum:amount."
        )
    if name == "count":
        if path:
            raise DataQueryError("count takes no field.")
        return models.Count("pk")
    if not path:
        raise DataQueryError(f"{name} needs a field, such as {name}:amount.")

    lookup, model_field = _resolve_path(resource, path)
    is_number = not model_field.is_relation and isinstance(
        model_field, (models.DecimalField, models.IntegerField)
    )
    is_date = isinstance(model_field, models.DateField)
    if not is_number and not (is_date and name in ("min", "max")):
        raise DataQueryError(f"{spec}: {name} doesn't work on this field.")
    return METRICS[name](lookup)


def aggregate_data(
    resource_name: str,
    query: DataQuery,
    metrics: Sequence[str] = ("count",),
    group_by: Sequence[str] = (),
) -> DataQueryResult:
    """Totals for one resource. Row keys are the specs exactly as requested.

    ``metrics`` are "count" or "sum:amount"; ``group_by`` are paths, with an
    optional ":month" or ":year" on dates.
    """

    def build() -> DataPage:
        resource = _get_resource(resource_name)
        _check_page(query)
        # Specs aren't valid ORM aliases, so use generated ones and rename.
        groups = {
            f"group_{i}": spec for i, spec in enumerate(dict.fromkeys(group_by))
        }
        totals = {
            f"metric_{i}": spec for i, spec in enumerate(dict.fromkeys(metrics))
        }
        if not totals:
            raise DataQueryError("Give at least one metric, such as count.")
        aliases = {spec: alias for alias, spec in {**groups, **totals}.items()}

        ordering = []
        for spec in query.order_by:
            alias = aliases.get(spec.removeprefix("-"))
            if alias is None:
                raise DataQueryError(
                    f"order_by '{spec}' must be one of the requested metrics or groups."
                )
            ordering.append(f"-{alias}" if spec.startswith("-") else alias)

        queryset = _filtered(resource, query.filters)
        metric_expressions = {
            alias: _build_metric(resource, spec) for alias, spec in totals.items()
        }
        if groups:
            grouped = (
                queryset.annotate(
                    **{a: _build_group(resource, spec) for a, spec in groups.items()}
                )
                .values(*groups)
                .annotate(**metric_expressions)
                .order_by(*ordering, *groups)
            )
            count = grouped.count()
            rows = list(grouped[query.offset : query.offset + query.limit])
        else:
            count = 1
            rows = [queryset.aggregate(**metric_expressions)][query.offset :]

        return DataPage(
            rows=[{spec: row[alias] for spec, alias in aliases.items()} for row in rows],
            count=count,
            limit=query.limit,
            offset=query.offset,
        )

    return _run(build)


# --- Description ------------------------------------------------------------


def _type_name(model_field: models.Field) -> str:
    for field_class, name in (
        (models.BooleanField, "boolean"),
        (models.DateTimeField, "datetime"),
        (models.DateField, "date"),
        (models.DecimalField, "decimal"),
        (models.IntegerField, "integer"),
    ):
        if isinstance(model_field, field_class):
            return name
    return "text"


def _describe_field(resource: Resource, name: str) -> Dict[str, Any]:
    model_field = resource.model._meta.get_field(name)
    described: Dict[str, Any] = {"name": name, "nullable": model_field.null}
    if model_field.is_relation:
        described["type"] = "relation"
        described["resource"] = RESOURCES_BY_MODEL[model_field.related_model].name
    else:
        described["type"] = _type_name(model_field)
    if model_field.choices:
        described["choices"] = [value for value, _ in model_field.choices]
    return described


def describe_data() -> List[Dict[str, Any]]:
    """Every readable resource with its fields, types, choices and relations."""
    return [
        {
            "name": resource.name,
            "description": resource.description,
            "fields": [_describe_field(resource, name) for name in resource.fields],
            "hidden_fields": list(resource.hidden_fields),
        }
        for resource in RESOURCES.values()
    ]
