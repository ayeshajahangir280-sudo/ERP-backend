from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.accounts.serializers import default_modules_for_role


def make_user(email, code, role):
    return User.objects.create_user(
        email, "password123", full_name=code, employee_code=code, role=role,
        allowed_modules=default_modules_for_role(role),
    )


class DriverOpsTests(TestCase):
    def setUp(self):
        self.d1 = make_user("d1@test.local", "DRV-1", "DRIVER")
        self.d2 = make_user("d2@test.local", "DRV-2", "DRIVER")
        self.admin = make_user("admin@test.local", "ADM-1", "ADMINISTRATOR")
        self.c1, self.c2, self.ca = APIClient(), APIClient(), APIClient()
        self.c1.force_authenticate(self.d1)
        self.c2.force_authenticate(self.d2)
        self.ca.force_authenticate(self.admin)

    def sale(self, client, kind, amount, day="2026-12-22", **extra):
        return client.post("/api/driver/sales/", {"sale_date": day, "payment_type": kind, "amount": amount,
                                                  "invoice_number": "INV", **extra}, format="json")

    def test_petrol_is_subtracted_from_driver_cash(self):
        self.assertEqual(self.sale(self.c1, "CASH", "300").status_code, 201)
        self.assertEqual(self.sale(self.c1, "CASH", "200").status_code, 201)
        self.assertEqual(self.sale(self.c1, "CARD", "100").status_code, 400)  # cash only
        self.assertEqual(self.sale(self.c1, "CREDIT", "50").status_code, 400)
        r = self.c1.post("/api/expenses/", {"expense_date": "2026-12-22", "category": "PETROL", "amount": "80"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        rows = self.c1.get("/api/driver/sales/daily-summary/").json()["data"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(Decimal(row["cash_sales"]), Decimal("500"))
        self.assertEqual(Decimal(row["petrol"]), Decimal("80"))
        self.assertEqual(Decimal(row["net_cash"]), Decimal("420"))
        self.assertEqual(Decimal(row["total_sales"]), Decimal("500"))
        self.assertEqual(Decimal(row["average_invoice"]), Decimal("250.00"))

    def test_cash_in_from_any_source_counts_toward_cash(self):
        self.assertEqual(self.sale(self.c1, "CASH", "100", source="OLD_INVOICE").status_code, 201)
        self.assertEqual(self.sale(self.c1, "CASH", "50", source="SHOP_CASH").status_code, 201)
        self.assertEqual(self.sale(self.c1, "CASH", "10", source="BOGUS").status_code, 400)
        row = self.c1.get("/api/driver/sales/daily-summary/").json()["data"][0]
        self.assertEqual(Decimal(row["net_cash"]), Decimal("150"))

    def test_drivers_are_isolated_and_admin_sees_all(self):
        self.sale(self.c1, "CASH", "10")
        self.sale(self.c2, "CASH", "20")
        self.assertEqual(len(self.c1.get("/api/driver/sales/").json()["results"]), 1)
        self.assertEqual(len(self.ca.get("/api/driver/sales/").json()["results"]), 2)
        self.assertEqual(len(self.ca.get(f"/api/driver/sales/?driver={self.d2.pk}").json()["results"]), 1)

    def test_driver_cannot_use_other_modules_or_spoof_driver(self):
        self.assertEqual(self.c1.get("/api/suppliers/").status_code, 403)
        r = self.c1.post("/api/driver/sales/", {"sale_date": "2026-12-22", "payment_type": "CASH", "amount": "5",
                                                "driver": str(self.d2.pk)}, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["driver"], str(self.d1.pk))

    def test_admin_must_choose_driver_and_general_expense_has_none(self):
        self.assertEqual(self.sale(self.ca, "CASH", "5").status_code, 400)
        self.assertEqual(self.sale(self.ca, "CASH", "5", driver=str(self.d1.pk)).status_code, 201)
        r = self.ca.post("/api/expenses/", {"expense_date": "2026-12-22", "category": "RENT", "amount": "1000"}, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertIsNone(r.json()["driver"])
        self.assertEqual(self.c1.get("/api/expenses/").json()["results"], [])  # driver can't see business expenses

    def test_supermarket_search_and_ownership(self):
        r = self.c1.post("/api/driver/supermarkets/", {"name": "Lulu Hyper", "purchaser_name": "Ali", "purchaser_phone": "050",
                                                       "visit_date": "2026-12-22", "notes": "n"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        sm = r.json()["id"]
        self.assertEqual(len(self.c1.get("/api/driver/supermarkets/?search=lulu").json()["results"]), 1)
        self.assertEqual(len(self.c1.get("/api/driver/supermarkets/?search=zzz").json()["results"]), 0)
        self.assertEqual(self.c2.get("/api/driver/supermarkets/").json()["results"], [])
        self.assertEqual(self.sale(self.c2, "CASH", "5", supermarket=sm).status_code, 400)
        self.assertEqual(self.sale(self.c1, "CASH", "5", supermarket=sm).status_code, 201)


class DriverAndSalesRoleTests(TestCase):
    """One person holding both the driver and the salesperson work."""

    def setUp(self):
        from apps.locations.models import Location
        self.both = make_user("both@test.local", "BOTH-1", "DRIVER_SALES")
        self.admin = make_user("adm@test.local", "ADM-2", "ADMINISTRATOR")
        self.cb, self.ca = APIClient(), APIClient()
        self.cb.force_authenticate(self.both)
        self.ca.force_authenticate(self.admin)
        self.branch = Location.objects.create(code="B9", name="Van", location_type="DELIVERY_VAN")

    def test_gets_both_modules_and_is_scoped_as_a_driver(self):
        self.assertEqual(set(self.both.allowed_modules), {"driver_panel", "sales_portal"})
        self.assertEqual(self.cb.post("/api/driver/sales/", {"sale_date": "2026-12-22", "payment_type": "CASH", "amount": "10"}, format="json").status_code, 201)
        self.assertEqual(self.cb.get("/api/suppliers/").status_code, 403)
        self.assertIn(str(self.both.pk), [d["id"] for d in self.ca.get("/api/driver/sales/drivers/").json()["data"]])

    def test_can_be_allocated_invoice_numbers_and_submit(self):
        r = self.ca.post("/api/sales-portal/allocations/", {"salesperson": str(self.both.pk), "branch": str(self.branch.pk),
                         "range_start": 100, "range_end": 105}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.cb.get("/api/sales-portal/submissions/summary/").json()["data"]["next_number"], 100)
