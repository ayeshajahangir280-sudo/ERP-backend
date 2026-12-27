from django.conf import settings
from django.db import models
from common.models import AuditedModel


def expense_document_path(instance, filename):
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "bin"
    return f"expense_documents/{instance.expense_date:%Y/%m}/{instance.pk}.{ext}"


class Supermarket(AuditedModel):
    """A supermarket / account covered by a driver, with the purchaser's details."""
    driver = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="supermarkets")
    name = models.CharField(max_length=160)
    purchaser_name = models.CharField(max_length=120, blank=True)
    purchaser_phone = models.CharField(max_length=40, blank=True)
    visit_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["name"]


class DriverSale(AuditedModel):
    """One invoice / sale entered by a driver for a day."""
    class PaymentType(models.TextChoices):
        CASH = "CASH", "Cash"
        CARD = "CARD", "Card"
        CREDIT = "CREDIT", "Credit"

    class Source(models.TextChoices):
        SALE = "SALE", "Today's sale"
        OLD_INVOICE = "OLD_INVOICE", "Payment against an old invoice"
        SHOP_CASH = "SHOP_CASH", "Cash given from the shop / office"
        OTHER = "OTHER", "Other"

    driver = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="driver_sales")
    source = models.CharField(max_length=20, choices=Source.choices, default=Source.SALE)
    sale_date = models.DateField()
    invoice_number = models.CharField(max_length=60, blank=True)
    supermarket = models.ForeignKey(Supermarket, null=True, blank=True, on_delete=models.SET_NULL, related_name="sales")
    customer_name = models.CharField(max_length=160, blank=True)
    payment_type = models.CharField(max_length=10, choices=PaymentType.choices)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-sale_date", "-created_at"]


class Expense(AuditedModel):
    """A business expense. Driver petrol / daily expenses carry a driver and reduce that driver's cash."""
    class Category(models.TextChoices):
        PETROL = "PETROL", "Petrol"
        VEHICLE = "VEHICLE", "Vehicle maintenance"
        SALARY = "SALARY", "Salary / wages"
        RENT = "RENT", "Rent"
        UTILITIES = "UTILITIES", "Utilities"
        PACKAGING = "PACKAGING", "Packaging"
        OTHER = "OTHER", "Other"

    expense_date = models.DateField()
    category = models.CharField(max_length=20, choices=Category.choices)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    description = models.CharField(max_length=240, blank=True)
    driver = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="driver_expenses")
    # Receipt / bill / petrol slip. Mandatory for every driver expense (enforced in the API, not the column,
    # so older rows and general business expenses can stay without one).
    document = models.FileField(upload_to=expense_document_path, blank=True)
    document_name = models.CharField(max_length=255, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-expense_date", "-created_at"]
