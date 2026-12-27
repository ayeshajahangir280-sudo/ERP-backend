"""Rules that keep a driver's cash in hand from ever going below zero, and proof for every expense."""
import mimetypes
from collections import defaultdict
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.http import FileResponse
from rest_framework.exceptions import ValidationError

from .models import DriverSale, Expense

MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
# extension -> required leading bytes (same rule as the sales portal's invoice files)
SIGNATURES = {"pdf": (b"%PDF",), "png": (b"\x89PNG\r\n\x1a\n",), "jpg": (b"\xff\xd8\xff",), "jpeg": (b"\xff\xd8\xff",)}


def validate_document(upload):
    """Receipt / bill / petrol slip: PDF, PNG or JPEG up to 10 MB whose bytes match its extension."""
    if upload is None:
        raise ValidationError({"document": "Upload the receipt or supporting document for this expense."})
    name = upload.name or ""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in SIGNATURES:
        raise ValidationError({"document": "Only PDF, PNG or JPEG files are allowed."})
    if upload.size > MAX_DOCUMENT_BYTES:
        raise ValidationError({"document": "The document must be 10 MB or smaller."})
    head = upload.read(8)
    upload.seek(0)
    if not any(head.startswith(sig) for sig in SIGNATURES[ext]):
        raise ValidationError({"document": "The file content does not match its type."})


def document_response(expense):
    if not expense.document:
        raise ValidationError("This expense has no document.")
    ext = expense.document.name.rsplit(".", 1)[-1].lower()
    response = FileResponse(expense.document.open("rb"), content_type=mimetypes.types_map.get(f".{ext}", "application/octet-stream"))
    response["Content-Disposition"] = f'inline; filename="expense-{str(expense.pk)[:8]}.{ext}"'
    response["X-Content-Type-Options"] = "nosniff"
    return response


def lock_driver(driver):
    """Serialise cash changes for one driver so two requests can't both spend the same cash."""
    get_user_model().objects.select_for_update().get(pk=driver.pk)


def ensure_cash_never_negative(driver, *, exclude_sale=None, exclude_expense=None, add_sale=None, add_expense=None):
    """Replay the driver's cash day by day with the proposed change; refuse if any day ends below zero.

    add_sale / add_expense are (date, amount). Cash in = CASH rows only; every driver expense is cash out.
    """
    flow = defaultdict(lambda: Decimal("0"))
    sales = DriverSale.objects.filter(driver=driver, payment_type=DriverSale.PaymentType.CASH)
    if exclude_sale is not None:
        sales = sales.exclude(pk=exclude_sale.pk)
    for day, amount in sales.values_list("sale_date", "amount"):
        flow[day] += amount
    expenses = Expense.objects.filter(driver=driver)
    if exclude_expense is not None:
        expenses = expenses.exclude(pk=exclude_expense.pk)
    for day, amount in expenses.values_list("expense_date", "amount"):
        flow[day] -= amount
    if add_sale:
        flow[add_sale[0]] += add_sale[1]
    if add_expense:
        flow[add_expense[0]] -= add_expense[1]
    balance = Decimal("0")
    for day in sorted(flow):
        balance += flow[day]
        if balance < 0:
            raise ValidationError({
                "amount": f"Not enough cash in hand. This would leave AED {balance:,.2f} on {day.strftime('%d %b %Y')}. "
                          "Cash can't go below zero; record the cash received first."
            })
