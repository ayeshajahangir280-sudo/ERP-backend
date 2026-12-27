from collections import defaultdict
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from apps.accounts.permissions import HasModulePermission
from common.viewsets import AuditedModelViewSet
from .cash import document_response, ensure_cash_never_negative, lock_driver, validate_document
from .models import DriverSale, Expense, Supermarket
from .serializers import DriverSaleSerializer, ExpenseSerializer, SupermarketSerializer

User = get_user_model()
# A combined "Driver & Sales" user works as a driver here and as a salesperson in the sales portal.
DRIVER_ROLES = ("DRIVER", "DRIVER_SALES")


def is_driver(user):
    return getattr(user, "role", "") in DRIVER_ROLES


class DriverScopedViewSet(AuditedModelViewSet):
    """Drivers only ever see and write their own rows; admins/managers see all drivers."""
    permission_classes = [HasModulePermission]
    module_name = "driver_panel"
    model = None

    def get_queryset(self):
        qs = self.model.objects.select_related("driver").all()
        user = self.request.user
        if getattr(self, "swagger_fake_view", False) or not getattr(user, "is_authenticated", False):
            return qs.none()
        if is_driver(user):
            qs = qs.filter(driver=user)
        driver = self.request.query_params.get("driver")
        if driver and not is_driver(user):
            qs = qs.filter(driver_id=driver)
        return qs

    def resolve_driver(self, serializer):
        user = self.request.user
        if is_driver(user):
            return user
        driver_id = self.request.data.get("driver")
        if not driver_id:
            raise ValidationError({"driver": "Select a driver."})
        driver = User.objects.filter(pk=driver_id, role__in=DRIVER_ROLES).first()
        if not driver:
            raise ValidationError({"driver": "Select a valid driver."})
        return driver

    def perform_create(self, serializer):
        serializer.save(driver=self.resolve_driver(serializer), created_by=self.request.user, updated_by=self.request.user)


class SupermarketViewSet(DriverScopedViewSet):
    model = Supermarket
    serializer_class = SupermarketSerializer
    search_fields = ["name", "purchaser_name", "purchaser_phone"]

    def get_queryset(self):
        qs = super().get_queryset()
        term = (self.request.query_params.get("search") or "").strip()
        if term:
            from django.db.models import Q
            qs = qs.filter(Q(name__icontains=term) | Q(purchaser_name__icontains=term) | Q(purchaser_phone__icontains=term))
        return qs


class DriverSaleViewSet(DriverScopedViewSet):
    model = DriverSale
    serializer_class = DriverSaleSerializer

    def get_queryset(self):
        qs = super().get_queryset().select_related("supermarket")
        p = self.request.query_params
        if p.get("date"):
            qs = qs.filter(sale_date=p["date"])
        if p.get("date_from"):
            qs = qs.filter(sale_date__gte=p["date_from"])
        if p.get("date_to"):
            qs = qs.filter(sale_date__lte=p["date_to"])
        return qs

    def _check_supermarket(self, serializer):
        sm = serializer.validated_data.get("supermarket")
        driver = self.resolve_driver(serializer)
        if sm and sm.driver_id != driver.id:
            raise ValidationError({"supermarket": "This supermarket belongs to another driver."})

    def perform_create(self, serializer):
        self._check_supermarket(serializer)
        super().perform_create(serializer)

    @transaction.atomic
    def perform_update(self, serializer):
        # Editing a cash-in must not leave the driver's cash below zero on any day.
        instance = serializer.instance
        lock_driver(instance.driver)
        data = serializer.validated_data
        if instance.payment_type == DriverSale.PaymentType.CASH:
            ensure_cash_never_negative(instance.driver, exclude_sale=instance,
                                       add_sale=(data.get("sale_date", instance.sale_date), data.get("amount", instance.amount)))
        serializer.save(updated_by=self.request.user)

    @transaction.atomic
    def perform_destroy(self, instance):
        # Removing cash that has already been spent would push the balance negative.
        lock_driver(instance.driver)
        if instance.payment_type == DriverSale.PaymentType.CASH:
            ensure_cash_never_negative(instance.driver, exclude_sale=instance)
        super().perform_destroy(instance)

    @action(detail=False, methods=["get"], url_path="drivers")
    def drivers(self, request):
        """Active drivers, for admin/manager pickers. A driver only gets themselves."""
        qs = User.objects.filter(role__in=DRIVER_ROLES, is_active=True).order_by("full_name")
        if is_driver(request.user):
            qs = qs.filter(pk=request.user.pk)
        return Response({"success": True, "data": [{"id": str(u.pk), "name": u.full_name} for u in qs]})

    @action(detail=False, methods=["get"], url_path="daily-summary")
    def daily_summary(self, request):
        """Per driver, per day: cash/card/credit sales, petrol & other expenses, net cash and average invoice."""
        p = request.query_params
        sales = self.get_queryset()
        expenses = Expense.objects.filter(driver__isnull=False)
        if is_driver(request.user):
            expenses = expenses.filter(driver=request.user)
        elif p.get("driver"):
            expenses = expenses.filter(driver_id=p["driver"])
        for key, field in (("date", "exact"), ("date_from", "gte"), ("date_to", "lte")):
            if p.get(key):
                sales = sales.filter(**{f"sale_date__{field}" if field != "exact" else "sale_date": p[key]})
                expenses = expenses.filter(**{f"expense_date__{field}" if field != "exact" else "expense_date": p[key]})
        zero = Decimal("0")
        rows = defaultdict(lambda: {"cash": zero, "card": zero, "credit": zero, "petrol": zero,
                                    "other_expenses": zero, "invoices": 0, "driver_name": ""})
        for s in sales:
            r = rows[(str(s.driver_id), s.sale_date.isoformat())]
            r["driver_name"] = s.driver.full_name
            r[s.payment_type.lower()] += s.amount
            r["invoices"] += 1
        for e in expenses.select_related("driver"):
            r = rows[(str(e.driver_id), e.expense_date.isoformat())]
            r["driver_name"] = e.driver.full_name
            r["petrol" if e.category == "PETROL" else "other_expenses"] += e.amount
        out = []
        for (driver_id, day), r in sorted(rows.items(), key=lambda kv: kv[0][1], reverse=True):
            total = r["cash"] + r["card"] + r["credit"]
            out.append({
                "driver": driver_id, "driver_name": r["driver_name"], "date": day,
                "cash_sales": r["cash"], "card_sales": r["card"], "credit_sales": r["credit"],
                "total_sales": total, "petrol": r["petrol"], "other_expenses": r["other_expenses"],
                # Driver cash on hand: cash collected minus petrol and any other cash expenses.
                "net_cash": r["cash"] - r["petrol"] - r["other_expenses"],
                "invoice_count": r["invoices"],
                "average_invoice": (total / r["invoices"]).quantize(Decimal("0.01")) if r["invoices"] else zero,
            })
        return Response({"success": True, "data": out})


class ExpenseViewSet(DriverScopedViewSet):
    model = Expense
    serializer_class = ExpenseSerializer
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    @property
    def module_name(self):
        user = getattr(getattr(self, "request", None), "user", None)
        return "driver_panel" if is_driver(user) else "expenses"

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        if p.get("category"):
            qs = qs.filter(category=p["category"])
        if p.get("date_from"):
            qs = qs.filter(expense_date__gte=p["date_from"])
        if p.get("date_to"):
            qs = qs.filter(expense_date__lte=p["date_to"])
        return qs

    def resolve_driver(self, serializer):
        user = self.request.user
        if is_driver(user):
            return user
        driver_id = self.request.data.get("driver")
        if not driver_id:
            return None  # general business expense
        driver = User.objects.filter(pk=driver_id, role__in=DRIVER_ROLES).first()
        if not driver:
            raise ValidationError({"driver": "Select a valid driver."})
        return driver

    @transaction.atomic
    def perform_create(self, serializer):
        driver = self.resolve_driver(serializer)
        upload = self.request.FILES.get("document")
        extra = {"created_by": self.request.user, "updated_by": self.request.user, "driver": driver}
        if driver is not None:
            # Every driver expense needs proof, and may only spend cash the driver actually holds.
            validate_document(upload)
            lock_driver(driver)
            data = serializer.validated_data
            ensure_cash_never_negative(driver, add_expense=(data["expense_date"], data["amount"]))
        if upload:
            extra["document_name"] = upload.name[:255]
        serializer.save(**extra)

    @transaction.atomic
    def perform_update(self, serializer):
        if is_driver(self.request.user) and self.request.data.get("driver") not in (None, "", str(self.request.user.pk)):
            raise PermissionDenied("Drivers can only edit their own expenses.")
        instance = serializer.instance
        extra = {"updated_by": self.request.user}
        upload = self.request.FILES.get("document")
        if upload:
            extra["document_name"] = upload.name[:255]
        if instance.driver_id:
            lock_driver(instance.driver)
            data = serializer.validated_data
            ensure_cash_never_negative(instance.driver, exclude_expense=instance,
                                       add_expense=(data.get("expense_date", instance.expense_date), data.get("amount", instance.amount)))
            extra["driver"] = instance.driver  # an expense can't be moved to another driver's cash
        old_name = instance.document.name if upload and instance.document else None
        serializer.save(**extra)
        if old_name and old_name != instance.document.name:
            instance.document.storage.delete(old_name)

    def perform_destroy(self, instance):
        name = instance.document.name if instance.document else None
        storage = instance.document.storage
        super().perform_destroy(instance)
        if name:
            storage.delete(name)

    @action(detail=True, methods=["get"])
    def document(self, request, pk=None):
        """Protected download: only people who can see this expense get the file."""
        return document_response(self.get_object())
