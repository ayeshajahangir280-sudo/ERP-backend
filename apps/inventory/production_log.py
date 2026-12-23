"""Raw materials consumed / finished goods produced.

Two independent entries: consuming a raw material takes it out of raw-material stock, and
producing finished goods puts them into finished-goods stock. Neither entry creates the other.
"""
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from apps.accounts.permissions import HasModulePermission
from apps.locations.models import Location
from apps.master_data.models import FinishedProduct, RawMaterial
from common.idempotency import idempotent_action
from .models import StockTransaction
from .posting import post_movement

CONSUMED = "RawMaterialConsumed"
PRODUCED = "FinishedGoodsProduced"


def parse_quantity(value):
    try:
        quantity = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError({"quantity": "Enter a valid quantity."})
    if quantity <= 0:
        raise ValidationError({"quantity": "Quantity must be greater than zero."})
    return quantity


def parse_when(value):
    if not value:
        return timezone.now()
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise ValidationError({"occurred_at": "Enter a valid date and time."})
    if timezone.is_naive(when):
        when = timezone.make_aware(when)
    if when > timezone.now() + timezone.timedelta(days=1):
        raise ValidationError({"occurred_at": "The date cannot be in the future."})
    return when


def row(t):
    item = t.raw_material or t.finished_product
    consumed = t.reference_type == CONSUMED
    location = t.source_location if consumed else t.destination_location
    return {
        "id": str(t.id), "kind": "CONSUMED" if consumed else "PRODUCED",
        "item_id": str(item.id), "item_name": item.name, "item_code": getattr(item, "material_code", None) or item.product_code,
        "location_id": str(location.id), "location_name": location.name, "unit": t.unit.code,
        "quantity": t.quantity_out if consumed else t.quantity_in, "unit_cost": t.unit_cost, "total_value": t.total_value,
        "occurred_at": t.transaction_date, "notes": t.remarks, "entered_by": t.created_by.full_name if t.created_by else "",
        "reversed": hasattr(t, "reversal"),
    }


class ProductionLogViewSet(ViewSet):
    permission_classes = [HasModulePermission]
    module_name = "material_transfers"

    def list(self, request):
        qs = (StockTransaction.objects.filter(reference_type__in=(CONSUMED, PRODUCED), is_reversal=False)
              .select_related("raw_material", "finished_product", "source_location", "destination_location", "unit", "created_by")
              .order_by("-transaction_date", "-created_at"))
        if request.query_params.get("kind") == "CONSUMED":
            qs = qs.filter(reference_type=CONSUMED)
        elif request.query_params.get("kind") == "PRODUCED":
            qs = qs.filter(reference_type=PRODUCED)
        return Response({"success": True, "data": [row(t) for t in qs[:500]]})

    @action(detail=False, methods=["post"])
    @idempotent_action
    def consume(self, request):
        """Raw material used: reduces raw-material stock at the chosen location."""
        material = RawMaterial.objects.filter(pk=request.data.get("raw_material"), status="ACTIVE").first()
        location = Location.objects.filter(pk=request.data.get("location"), is_active=True,
                                           location_type__in=("RAW_MATERIAL_WAREHOUSE", "PRODUCTION")).first()
        if not material:
            raise ValidationError({"raw_material": "Select a raw material."})
        if not location:
            raise ValidationError({"location": "Select the raw-material warehouse or production location it was taken from."})
        quantity, when = parse_quantity(request.data.get("quantity")), parse_when(request.data.get("occurred_at"))
        ref = uuid.uuid4()
        with transaction.atomic():
            ledger, _ = post_movement(
                item=material, location=location, quantity=quantity, direction="OUT", transaction_number=f"CONS-{ref}",
                transaction_type="PRODUCTION_CONSUMPTION", reference_type=CONSUMED, reference_id=ref, unit=material.base_unit,
                user=request.user, remarks=str(request.data.get("notes", "")).strip(), audit_action="Consume",
                audit_module="material_transfers", transaction_date=when)
        return Response({"success": True, "data": row(ledger)}, status=201)

    @action(detail=False, methods=["post"])
    @idempotent_action
    def produce(self, request):
        """Finished goods made: adds them to finished-goods stock at the chosen location."""
        product = FinishedProduct.objects.filter(pk=request.data.get("finished_product"), status="ACTIVE").first()
        location = Location.objects.filter(pk=request.data.get("location"), is_active=True,
                                           location_type="FINISHED_GOODS_WAREHOUSE").first()
        if not product:
            raise ValidationError({"finished_product": "Select a finished product."})
        if not location:
            raise ValidationError({"location": "Select a finished-goods location."})
        quantity, when = parse_quantity(request.data.get("quantity")), parse_when(request.data.get("occurred_at"))
        try:
            cost = Decimal(str(request.data.get("unit_cost", product.standard_cost)))
            if cost < 0:
                raise ValueError
        except (InvalidOperation, ValueError):
            raise ValidationError({"unit_cost": "Enter a valid unit cost."})
        ref = uuid.uuid4()
        with transaction.atomic():
            ledger, _ = post_movement(
                item=product, location=location, quantity=quantity, direction="IN", transaction_number=f"PROD-{ref}",
                transaction_type="PRODUCTION_OUTPUT", reference_type=PRODUCED, reference_id=ref, unit=product.sales_unit,
                user=request.user, incoming_unit_cost=cost, remarks=str(request.data.get("notes", "")).strip(),
                audit_action="Produce", audit_module="material_transfers", transaction_date=when)
        return Response({"success": True, "data": row(ledger)}, status=201)

    @action(detail=True, methods=["post"])
    @idempotent_action
    def reverse(self, request, pk=None):
        """Undo a wrong entry with an equal and opposite ledger movement."""
        reason = str(request.data.get("reason", "")).strip()
        if not reason:
            raise ValidationError({"reason": "A reason is required."})
        with transaction.atomic():
            original = StockTransaction.objects.select_for_update().filter(
                pk=pk, reference_type__in=(CONSUMED, PRODUCED), is_reversal=False).first()
            if not original:
                raise ValidationError("Entry not found.")
            if hasattr(original, "reversal"):
                raise ValidationError("This entry has already been reversed.")
            consumed = original.reference_type == CONSUMED
            item = original.raw_material or original.finished_product
            post_movement(
                item=item, location=original.source_location if consumed else original.destination_location,
                quantity=original.quantity_out if consumed else original.quantity_in, direction="IN" if consumed else "OUT",
                transaction_number=f"REV-{original.transaction_number}",
                transaction_type="STOCK_ADJUSTMENT_IN" if consumed else "STOCK_ADJUSTMENT_OUT",
                reference_type=original.reference_type, reference_id=original.reference_id, unit=original.unit, user=request.user,
                incoming_unit_cost=original.unit_cost if consumed else None,
                outgoing_unit_cost=None if consumed else original.unit_cost,
                remarks=f"Reversed: {reason}", reversal_of=original, is_reversal=True,
                audit_action="Reverse", audit_module="material_transfers")
        return Response({"success": True})
