from rest_framework import serializers
from .cash import validate_document
from .models import DriverSale, Expense, Supermarket


class _DriverNameMixin(serializers.ModelSerializer):
    driver_name = serializers.CharField(source="driver.full_name", read_only=True, default="")


class SupermarketSerializer(_DriverNameMixin):
    class Meta:
        model = Supermarket
        fields = ("id", "driver", "driver_name", "name", "purchaser_name",
                  "purchaser_phone", "visit_date", "notes", "created_at")
        read_only_fields = ("id", "driver", "created_at")


class DriverSaleSerializer(_DriverNameMixin):
    supermarket_name = serializers.CharField(source="supermarket.name", read_only=True, default="")

    class Meta:
        model = DriverSale
        fields = ("id", "driver", "driver_name", "source", "sale_date", "invoice_number", "supermarket",
                  "supermarket_name", "customer_name", "payment_type", "amount", "notes", "created_at")
        read_only_fields = ("id", "driver", "created_at")

    def validate_payment_type(self, value):
        # The driver panel only tracks cash. Older card/credit rows stay readable but can't be added.
        if value != DriverSale.PaymentType.CASH and not (self.instance and self.instance.payment_type == value):
            raise serializers.ValidationError("Only cash invoices are tracked in the driver panel.")
        return value

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError("Amount must be greater than zero.")
        return value


class ExpenseSerializer(_DriverNameMixin):
    has_document = serializers.SerializerMethodField()
    document = serializers.FileField(write_only=True, required=False, allow_empty_file=False)

    class Meta:
        model = Expense
        fields = ("id", "expense_date", "category", "amount", "description", "driver", "driver_name",
                  "notes", "document", "has_document", "document_name", "created_at")
        read_only_fields = ("id", "created_at", "document_name")

    def get_has_document(self, obj):
        return bool(obj.document)

    def validate_document(self, value):
        validate_document(value)
        return value

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError("Amount must be greater than zero.")
        return value
