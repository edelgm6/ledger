from django.urls import path

from api.rest_api.change_views import (
    RetagApplyView,
    RetagPreviewView,
    RetagRevertView,
    RuleChangeApplyView,
    RuleChangePreviewView,
)
from api.rest_api.data_views import (
    DataAggregateView,
    DataDescribeView,
    DataQueryView,
)
from api.rest_api.report_views import (
    AccountDetailReportView,
    BalanceSheetReportView,
    CashFlowReportView,
    EntityDetailReportView,
    IncomeReportView,
    SpendingByEntityReportView,
    TrendReportView,
)
from api.rest_api.views import (
    AccountListView,
    EntityListView,
    JournalEntryCreateView,
    TransactionListView,
)

app_name = "rest_api"

urlpatterns = [
    path("transactions/", TransactionListView.as_view(), name="transactions"),
    path("accounts/", AccountListView.as_view(), name="accounts"),
    path("entities/", EntityListView.as_view(), name="entities"),
    path("journal-entries/", JournalEntryCreateView.as_view(), name="journal-entries"),
    # Reviewed changes: preview, then apply with the preview's fingerprint.
    path("retags/preview/", RetagPreviewView.as_view(), name="retags-preview"),
    path("retags/", RetagApplyView.as_view(), name="retags"),
    path(
        "retags/<int:change_id>/revert/",
        RetagRevertView.as_view(),
        name="retags-revert",
    ),
    path(
        "rule-changes/preview/",
        RuleChangePreviewView.as_view(),
        name="rule-changes-preview",
    ),
    path("rule-changes/", RuleChangeApplyView.as_view(), name="rule-changes"),
    # Read-only reporting endpoints (wrap the statement engine).
    path("reports/income/", IncomeReportView.as_view(), name="reports-income"),
    path(
        "reports/balance-sheet/",
        BalanceSheetReportView.as_view(),
        name="reports-balance-sheet",
    ),
    path("reports/cash-flow/", CashFlowReportView.as_view(), name="reports-cash-flow"),
    path(
        "reports/spending-by-entity/",
        SpendingByEntityReportView.as_view(),
        name="reports-spending-by-entity",
    ),
    path("reports/trend/", TrendReportView.as_view(), name="reports-trend"),
    path(
        "reports/account-detail/",
        AccountDetailReportView.as_view(),
        name="reports-account-detail",
    ),
    path(
        "reports/entity-detail/",
        EntityDetailReportView.as_view(),
        name="reports-entity-detail",
    ),
    # Read-only access to every allowlisted table.
    path("data/", DataDescribeView.as_view(), name="data-describe"),
    path("data/<str:resource>/", DataQueryView.as_view(), name="data-query"),
    path(
        "data/<str:resource>/aggregate/",
        DataAggregateView.as_view(),
        name="data-aggregate",
    ),
]
