from rest_framework import serializers
from .models import InvoiceAllocation, InvoiceSubmission


class AllocationSerializer(serializers.ModelSerializer):
    salesperson_name = serializers.CharField(source="salesperson.full_name", read_only=True)
    branch_name = serializers.CharField(source="branch.name", read_only=True)
    used = serializers.SerializerMethodField()

    class Meta:
        model = InvoiceAllocation
        fields = ("id", "salesperson", "salesperson_name", "branch", "branch_name", "range_start", "range_end", "used", "created_at")
        read_only_fields = ("id", "created_at")

    def get_used(self, obj):
        return obj.submissions.count()

    def validate(self, attrs):
        inst = self.instance
        start = attrs.get("range_start", inst.range_start if inst else None)
        end = attrs.get("range_end", inst.range_end if inst else None)
        if start is None or end is None or start < 1 or end < start:
            raise serializers.ValidationError("Enter a valid range (start must be 1 or more and not above the end).")
        branch = attrs.get("branch")
        if branch and branch.location_type not in ("SHOP", "DELIVERY_VAN", "FINISHED_GOODS_WAREHOUSE"):
            raise serializers.ValidationError({"branch": "Choose a shop, van or finished-goods location that can sell."})
        if inst:
            # An existing range may only be extended, never shrunk or moved.
            if start != inst.range_start or end < inst.range_end:
                raise serializers.ValidationError("An allocation can only be extended: keep its start and do not lower its end.")
            if attrs.get("salesperson") and attrs["salesperson"].pk != inst.salesperson_id:
                raise serializers.ValidationError("The salesperson of an allocation cannot be changed.")
        else:
            sp = attrs.get("salesperson")
            if not sp or sp.role not in ("SALES", "DRIVER_SALES"):
                raise serializers.ValidationError({"salesperson": "Select a user with the Sales or Driver & Sales role."})
        clash = InvoiceAllocation.objects.filter(range_start__lte=end, range_end__gte=start)
        if inst:
            clash = clash.exclude(pk=inst.pk)
        if clash.exists():
            c = clash.first()
            raise serializers.ValidationError(f"This range overlaps the existing allocation {c.range_start}-{c.range_end}.")
        return attrs


class SubmissionSerializer(serializers.ModelSerializer):
    salesperson_name = serializers.CharField(source="salesperson.full_name", read_only=True)
    customer_name = serializers.CharField(source="customer.name", read_only=True, default="")
    branch = serializers.UUIDField(source="allocation.branch_id", read_only=True)
    branch_name = serializers.CharField(source="allocation.branch.name", read_only=True)
    sales_invoice_number = serializers.CharField(source="sales_invoice.invoice_number", read_only=True, default="")
    has_file = serializers.SerializerMethodField()

    class Meta:
        model = InvoiceSubmission
        fields = ("id", "number", "salesperson", "salesperson_name", "customer", "customer_name", "branch", "branch_name",
                  "amount", "original_amount", "amount_override_reason", "status", "has_file", "original_filename", "cancel_reason", "feedback", "resubmit_count",
                  "sales_invoice", "sales_invoice_number", "processed_without_invoice", "reviewed_at", "created_at")
        read_only_fields = fields

    def get_has_file(self, obj):
        return bool(obj.file)
