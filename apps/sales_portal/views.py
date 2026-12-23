import mimetypes
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.http import FileResponse
from django.utils import timezone
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import HasModulePermission
from apps.audit.models import AuditLog
from apps.master_data.models import Customer
from apps.sales.models import SalesInvoice
from .models import InvoiceAllocation, InvoiceSubmission
from .serializers import AllocationSerializer, SubmissionSerializer

MAX_FILE_BYTES = 10 * 1024 * 1024
# extension -> required leading bytes
SIGNATURES = {"pdf": (b"%PDF",), "png": (b"\x89PNG\r\n\x1a\n",), "jpg": (b"\xff\xd8\xff",), "jpeg": (b"\xff\xd8\xff",)}


def audit(user, action_name, record, description, **new_values):
    AuditLog.objects.create(user=user, action=action_name, module="sales_portal", record_type=type(record).__name__,
                            record_id=record.pk, record_number=str(getattr(record, "number", "") or ""),
                            description=description, new_values={k: str(v) for k, v in new_values.items()})


def validate_upload(upload):
    if upload is None:
        raise ValidationError({"file": "Upload the invoice file."})
    ext = upload.name.rsplit(".", 1)[-1].lower() if "." in upload.name else ""
    if ext not in SIGNATURES:
        raise ValidationError({"file": "Only PDF, PNG or JPEG files are allowed."})
    if upload.size > MAX_FILE_BYTES:
        raise ValidationError({"file": "The file must be 10 MB or smaller."})
    head = upload.read(8)
    upload.seek(0)
    if not any(head.startswith(sig) for sig in SIGNATURES[ext]):
        raise ValidationError({"file": "The file content does not match its type."})


def parse_amount(value):
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError({"amount": "Enter a valid amount."})
    if amount <= 0:
        raise ValidationError({"amount": "Amount must be greater than zero."})
    return amount


def next_free(allocations):
    """Lowest unused number across a salesperson's ranges; None when all are used."""
    for alloc in allocations:
        taken = set(alloc.submissions.values_list("number", flat=True))
        for n in range(alloc.range_start, alloc.range_end + 1):
            if n not in taken:
                return alloc, n
    return None, None


def my_allocations(user, lock=False):
    qs = InvoiceAllocation.objects.filter(salesperson=user).select_related("branch").order_by("range_start")
    return qs.select_for_update() if lock else qs


class AllocationViewSet(mixins.ListModelMixin, mixins.CreateModelMixin, mixins.UpdateModelMixin,
                        mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    queryset = InvoiceAllocation.objects.select_related("salesperson", "branch").all()
    serializer_class = AllocationSerializer
    permission_classes = [HasModulePermission]
    module_name = "invoice_allocations"
    http_method_names = ["get", "post", "patch", "head", "options"]

    def perform_create(self, serializer):
        obj = serializer.save(created_by=self.request.user, updated_by=self.request.user)
        audit(self.request.user, "Allocate", obj, f"Allocated invoice numbers {obj} to {obj.salesperson.full_name}")

    def perform_update(self, serializer):
        obj = serializer.save(updated_by=self.request.user)
        audit(self.request.user, "Extend allocation", obj, f"Allocation for {obj.salesperson.full_name} is now {obj}")


class SubmissionViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    serializer_class = SubmissionSerializer
    permission_classes = [HasModulePermission]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    @property
    def module_name(self):
        user = getattr(getattr(self, "request", None), "user", None)
        return "sales_submissions" if user is not None and user.has_module("sales_submissions") else "sales_portal"

    def is_reviewer(self):
        return self.request.user.has_module("sales_submissions")

    def get_queryset(self):
        qs = InvoiceSubmission.objects.select_related("salesperson", "customer", "allocation__branch", "sales_invoice")
        user = self.request.user
        if getattr(self, "swagger_fake_view", False) or not getattr(user, "is_authenticated", False):
            return qs.none()
        if not self.is_reviewer():
            return qs.filter(salesperson=user)
        p = self.request.query_params
        for key, field in (("salesperson", "salesperson_id"), ("customer", "customer_id"), ("status", "status"), ("number", "number")):
            if p.get(key):
                qs = qs.filter(**{field: p[key]})
        return qs

    def require_owner(self, sub):
        if sub.salesperson_id != self.request.user.pk:
            raise PermissionDenied("This is not your submission.")

    def require_reviewer(self):
        if not self.is_reviewer():
            raise PermissionDenied("Reviewer permission required.")

    # ---- salesperson actions -------------------------------------------------
    @action(detail=False, methods=["get"])
    def summary(self, request):
        allocations = list(my_allocations(request.user))
        alloc, number = next_free(allocations)
        subs = InvoiceSubmission.objects.filter(salesperson=request.user)
        live = subs.exclude(status="CANCELLED")
        total_numbers = sum(a.range_end - a.range_start + 1 for a in allocations)
        used = subs.count()
        from django.db.models import Sum
        return Response({"success": True, "data": {
            "next_number": number,
            "branch": str(alloc.branch_id) if alloc else None,
            "branch_name": alloc.branch.name if alloc else "",
            "ranges": [{"start": a.range_start, "end": a.range_end, "branch_name": a.branch.name} for a in allocations],
            "range_total": total_numbers, "used": live.count(), "cancelled": subs.filter(status="CANCELLED").count(),
            "remaining": total_numbers - used,
            "submitted_count": live.count(), "submitted_total": live.aggregate(t=Sum("amount"))["t"] or 0,
            "processed_total": live.filter(status="PROCESSED").aggregate(t=Sum("amount"))["t"] or 0,
        }})

    @action(detail=False, methods=["get"])
    def customers(self, request):
        """Names only: sales users never see customer details."""
        rows = Customer.objects.filter(status="ACTIVE").order_by("name").values("id", "name")
        return Response({"success": True, "data": [{"id": str(r["id"]), "name": r["name"]} for r in rows]})

    @action(detail=False, methods=["post"])
    def submit(self, request):
        customer = Customer.objects.filter(pk=request.data.get("customer"), status="ACTIVE").first()
        if not customer:
            raise ValidationError({"customer": "Select a customer."})
        amount = parse_amount(request.data.get("amount"))
        upload = request.FILES.get("file")
        validate_upload(upload)
        for _ in range(3):
            try:
                with transaction.atomic():
                    allocations = list(my_allocations(request.user, lock=True))
                    alloc, number = next_free(allocations)
                    if alloc is None:
                        raise ValidationError("No invoice numbers left. Ask an administrator to extend your range.")
                    sub = InvoiceSubmission.objects.create(
                        number=number, allocation=alloc, salesperson=request.user, customer=customer, amount=amount,
                        file=upload, original_filename=upload.name[:255], created_by=request.user, updated_by=request.user)
                    audit(request.user, "Submit", sub, f"Invoice {number} submitted for {customer.name}", amount=amount)
                break
            except IntegrityError:
                upload.seek(0)  # another request took the number; claim the next one
        else:
            raise ValidationError("Could not claim an invoice number. Please try again.")
        return Response({"success": True, "data": self.get_serializer(sub).data}, status=201)

    @action(detail=False, methods=["post"], url_path="cancel-number")
    def cancel_number(self, request):
        """Spoil the next number: it is recorded permanently and never reused."""
        reason = str(request.data.get("reason", "")).strip()
        if not reason:
            raise ValidationError({"reason": "A reason is required."})
        with transaction.atomic():
            alloc, number = next_free(list(my_allocations(request.user, lock=True)))
            if alloc is None:
                raise ValidationError("No invoice numbers left to cancel.")
            sub = InvoiceSubmission.objects.create(
                number=number, allocation=alloc, salesperson=request.user, status="CANCELLED", cancel_reason=reason,
                created_by=request.user, updated_by=request.user)
            audit(request.user, "Cancel number", sub, f"Invoice number {number} cancelled: {reason}")
        return Response({"success": True, "data": self.get_serializer(sub).data}, status=201)

    @action(detail=True, methods=["post"])
    def resubmit(self, request, pk=None):
        with transaction.atomic():
            sub = InvoiceSubmission.objects.select_for_update().get(pk=self.get_object().pk)
            self.require_owner(sub)
            if sub.status != "REJECTED":
                raise ValidationError("Only a rejected submission can be sent again.")
            if sub.resubmit_count >= 1:
                raise ValidationError("A rejected submission can only be sent again once.")
            if request.data.get("customer"):
                customer = Customer.objects.filter(pk=request.data["customer"], status="ACTIVE").first()
                if not customer:
                    raise ValidationError({"customer": "Select a valid customer."})
                sub.customer = customer
            if request.data.get("amount"):
                sub.amount = parse_amount(request.data["amount"])
            upload = request.FILES.get("file")
            if upload:
                validate_upload(upload)
                sub.file, sub.original_filename = upload, upload.name[:255]
            sub.status, sub.resubmit_count, sub.updated_by = "PENDING", sub.resubmit_count + 1, request.user
            sub.save()
            audit(request.user, "Resubmit", sub, f"Invoice {sub.number} sent again after rejection")
        return Response({"success": True, "data": self.get_serializer(sub).data})

    # ---- file ---------------------------------------------------------------
    @action(detail=True, methods=["get"])
    def file(self, request, pk=None):
        sub = self.get_object()  # queryset already limits a salesperson to their own rows
        if not sub.file:
            raise ValidationError("This submission has no file.")
        ext = sub.file.name.rsplit(".", 1)[-1].lower()
        response = FileResponse(sub.file.open("rb"), content_type=mimetypes.types_map.get(f".{ext}", "application/octet-stream"))
        response["Content-Disposition"] = f'inline; filename="invoice-{sub.number}.{ext}"'
        response["X-Content-Type-Options"] = "nosniff"
        return response

    # ---- reviewer actions ----------------------------------------------------
    def _locked(self, pk):
        return InvoiceSubmission.objects.select_for_update().get(pk=self.get_object().pk)

    @action(detail=True, methods=["post"], url_path="start-review")
    def start_review(self, request, pk=None):
        self.require_reviewer()
        with transaction.atomic():
            sub = self._locked(pk)
            if sub.status != "PENDING":
                raise ValidationError("Only a pending submission can be taken into review.")
            sub.status, sub.reviewed_by, sub.updated_by = "IN_REVIEW", request.user, request.user
            sub.save()
            audit(request.user, "Review", sub, f"Invoice {sub.number} taken into review")
        return Response({"success": True, "data": self.get_serializer(sub).data})

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        self.require_reviewer()
        feedback = str(request.data.get("feedback", "")).strip()
        if not feedback:
            raise ValidationError({"feedback": "Feedback is required to reject."})
        with transaction.atomic():
            sub = self._locked(pk)
            if sub.status not in ("PENDING", "IN_REVIEW"):
                raise ValidationError("Only a pending or in-review submission can be rejected.")
            sub.status, sub.feedback = "REJECTED", feedback
            sub.reviewed_by, sub.reviewed_at, sub.updated_by = request.user, timezone.now(), request.user
            sub.save()
            audit(request.user, "Reject", sub, f"Invoice {sub.number} rejected: {feedback}")
        return Response({"success": True, "data": self.get_serializer(sub).data})

    @action(detail=True, methods=["post"], url_path="link-invoice")
    def link_invoice(self, request, pk=None):
        """Mark processed and link the real posted sales invoice, in one step."""
        self.require_reviewer()
        with transaction.atomic():
            sub = self._locked(pk)
            if sub.status not in ("PENDING", "IN_REVIEW"):
                raise ValidationError("This submission has already been processed, rejected or cancelled.")
            invoice = SalesInvoice.objects.select_for_update().filter(pk=request.data.get("sales_invoice")).first()
            if not invoice:
                raise ValidationError({"sales_invoice": "Sales invoice not found."})
            if invoice.status in ("DRAFT", "CANCELLED"):
                raise ValidationError("The sales invoice must be posted first.")
            if hasattr(invoice, "submission"):
                raise ValidationError("This sales invoice is already linked to another submission.")
            if invoice.customer_id != sub.customer_id:
                raise ValidationError("The invoice customer must match the submission customer.")
            if invoice.grand_total != sub.amount:
                raise ValidationError(f"The invoice total ({invoice.grand_total}) must equal the submitted amount ({sub.amount}).")
            sub.sales_invoice, sub.status = invoice, "PROCESSED"
            sub.reviewed_by, sub.reviewed_at, sub.updated_by = request.user, timezone.now(), request.user
            sub.save()
            audit(request.user, "Process", sub, f"Invoice {sub.number} processed as {invoice.invoice_number}", sales_invoice=invoice.invoice_number)
        return Response({"success": True, "data": self.get_serializer(sub).data})

    @action(detail=True, methods=["post"], url_path="override-amount")
    def override_amount(self, request, pk=None):
        """Administrator-only: correct a wrong submitted amount. The original is kept and the change audited."""
        if request.user.role != "ADMINISTRATOR":
            raise PermissionDenied("Only an administrator can override the invoice amount.")
        amount = parse_amount(request.data.get("amount"))
        reason = str(request.data.get("reason", "")).strip()
        if not reason:
            raise ValidationError({"reason": "A reason is required to override the amount."})
        with transaction.atomic():
            sub = self._locked(pk)
            if sub.status not in ("PENDING", "IN_REVIEW", "REJECTED"):
                raise ValidationError("The amount can only be corrected before the submission is processed.")
            if amount == sub.amount:
                raise ValidationError({"amount": "The new amount is the same as the current amount."})
            old = sub.amount
            if sub.original_amount is None:
                sub.original_amount = old  # keep the salesperson's first figure through later corrections
            sub.amount, sub.amount_override_reason, sub.amount_overridden_by = amount, reason, request.user
            sub.updated_by = request.user
            sub.save()
            audit(request.user, "Override amount", sub, f"Invoice {sub.number} amount changed from {old} to {amount}: {reason}",
                  previous_amount=old, new_amount=amount)
        return Response({"success": True, "data": self.get_serializer(sub).data})

    @action(detail=True, methods=["post"], url_path="mark-processed")
    def mark_processed(self, request, pk=None):
        if request.user.role != "ADMINISTRATOR":
            raise PermissionDenied("Only an administrator can mark a submission processed without an invoice.")
        with transaction.atomic():
            sub = self._locked(pk)
            if sub.status not in ("PENDING", "IN_REVIEW"):
                raise ValidationError("This submission has already been processed, rejected or cancelled.")
            sub.status, sub.processed_without_invoice = "PROCESSED", True
            sub.reviewed_by, sub.reviewed_at, sub.updated_by = request.user, timezone.now(), request.user
            sub.save()
            audit(request.user, "Process", sub, f"Invoice {sub.number} marked processed without a system invoice")
        return Response({"success": True, "data": self.get_serializer(sub).data})
