import uuid
from django.conf import settings
from django.db import models
from common.models import AuditedModel


def submission_path(instance, filename):
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "bin"
    return f"sales_submissions/{instance.number}-{uuid.uuid4().hex}.{ext}"


class InvoiceAllocation(AuditedModel):
    """A range of manual invoice numbers handed to one salesperson for one branch."""
    salesperson = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="invoice_allocations")
    branch = models.ForeignKey("locations.Location", on_delete=models.PROTECT, related_name="invoice_allocations")
    range_start = models.PositiveIntegerField()
    range_end = models.PositiveIntegerField()

    class Meta:
        ordering = ["range_start"]
        constraints = [models.CheckConstraint(condition=models.Q(range_end__gte=models.F("range_start")), name="allocation_end_gte_start")]

    def __str__(self):
        return f"{self.range_start}-{self.range_end}"


class InvoiceSubmission(AuditedModel):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        IN_REVIEW = "IN_REVIEW", "In review"
        PROCESSED = "PROCESSED", "Processed"
        REJECTED = "REJECTED", "Rejected"
        CANCELLED = "CANCELLED", "Cancelled"

    # Unique across all allocations (ranges never overlap), so a number can never be reused.
    number = models.PositiveIntegerField(unique=True)
    allocation = models.ForeignKey(InvoiceAllocation, on_delete=models.PROTECT, related_name="submissions")
    salesperson = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="invoice_submissions")
    customer = models.ForeignKey("master_data.Customer", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    # Set when an administrator corrects a wrong amount: the salesperson's figure is kept here.
    original_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    amount_override_reason = models.TextField(blank=True)
    amount_overridden_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    file = models.FileField(upload_to=submission_path, blank=True)
    original_filename = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    cancel_reason = models.TextField(blank=True)
    feedback = models.TextField(blank=True)
    resubmit_count = models.PositiveSmallIntegerField(default=0)
    sales_invoice = models.OneToOneField("sales.SalesInvoice", null=True, blank=True, on_delete=models.PROTECT, related_name="submission")
    processed_without_invoice = models.BooleanField(default=False)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-number"]
