from collections.abc import Mapping
from decimal import Decimal

from rest_framework import serializers

from api.models import Account, Entity, Transaction
from api.services.recharacterize_services import SWAP_BLOCKED_SUB_TYPES
from api.services.reviewed_changes import MAX_CHANGES_PER_REQUEST
from api.services.rule_change_services import RULE_KINDS


class TransactionSerializer(serializers.ModelSerializer):
    account = serializers.CharField(source="account.name")
    suggested_account = serializers.SerializerMethodField()
    suggested_entity = serializers.SerializerMethodField()
    journal_entry_id = serializers.SerializerMethodField()

    class Meta:
        model = Transaction
        fields = [
            "id",
            "date",
            "account",
            "amount",
            "description",
            "category",
            "is_closed",
            "date_closed",
            "type",
            "suggested_account",
            "suggested_entity",
            "journal_entry_id",
        ]

    def get_suggested_account(self, obj) -> str | None:
        return obj.suggested_account.name if obj.suggested_account else None

    def get_suggested_entity(self, obj) -> str | None:
        return obj.suggested_entity.name if obj.suggested_entity else None

    def get_journal_entry_id(self, obj) -> int | None:
        journal_entry = getattr(obj, "journal_entry", None)
        return journal_entry.id if journal_entry else None


class AccountSerializer(serializers.ModelSerializer):
    entity = serializers.SerializerMethodField()

    class Meta:
        model = Account
        fields = ["id", "name", "type", "sub_type", "is_closed", "entity"]

    def get_entity(self, obj) -> str | None:
        return obj.entity.name if obj.entity else None


class EntitySerializer(serializers.ModelSerializer):
    class Meta:
        model = Entity
        fields = ["id", "name", "is_closed"]


class JournalEntryItemInputSerializer(serializers.Serializer):
    account = serializers.CharField(max_length=200)
    amount = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0.01")
    )
    entity = serializers.CharField(max_length=200, required=False, allow_blank=True)


class JournalEntryInputSerializer(serializers.Serializer):
    transaction_id = serializers.IntegerField()
    debits = JournalEntryItemInputSerializer(many=True, min_length=1)
    credits = JournalEntryItemInputSerializer(many=True, min_length=1)
    created_by = serializers.CharField(max_length=100, default="user")


class BulkJournalEntryInputSerializer(serializers.Serializer):
    journal_entries = JournalEntryInputSerializer(many=True, min_length=1)


class StrictSerializer(serializers.Serializer):
    """Rejects unknown fields, so a misspelled or unsupported one isn't ignored."""

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            unknown = sorted(set(data) - set(self.fields))
            if unknown:
                raise serializers.ValidationError(
                    {name: ["This field isn't accepted."] for name in unknown}
                )
        return super().to_internal_value(data)


class IdField(serializers.IntegerField):
    def __init__(self, **kwargs):
        # The upper limit is the largest value the database can compare.
        super().__init__(min_value=1, max_value=2**63 - 1, **kwargs)


class AccountCreateSerializer(StrictSerializer):
    name = serializers.CharField(max_length=200)
    sub_type = serializers.ChoiceField(choices=Account.SubType.choices)
    entity = IdField(required=False, allow_null=True)

    def validate_name(self, value: str) -> str:
        # Stricter than the model's unique=True, which allows a change of case.
        if Account.objects.filter(name__iexact=value).exists():
            raise serializers.ValidationError("An account with this name exists.")
        return value

    def validate_sub_type(self, value: str) -> str:
        if value in SWAP_BLOCKED_SUB_TYPES:
            raise serializers.ValidationError(
                "Accounts of this sub-type are system-managed."
            )
        return value


class RetagPreviewSerializer(StrictSerializer):
    item_ids = serializers.ListField(
        child=IdField(), min_length=1, max_length=MAX_CHANGES_PER_REQUEST
    )
    from_account = IdField()
    to_account = IdField()


class RetagApplySerializer(RetagPreviewSerializer):
    fingerprint = serializers.CharField(max_length=64)


class RuleRefSerializer(StrictSerializer):
    kind = serializers.ChoiceField(choices=RULE_KINDS)
    id = IdField()


class RuleChangePreviewSerializer(StrictSerializer):
    rules = RuleRefSerializer(
        many=True, min_length=1, max_length=MAX_CHANGES_PER_REQUEST
    )
    from_account = IdField()
    to_account = IdField()


class RuleChangeApplySerializer(RuleChangePreviewSerializer):
    fingerprint = serializers.CharField(max_length=64)
