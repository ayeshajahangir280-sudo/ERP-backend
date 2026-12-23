from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.accounts.serializers import default_modules_for_role
from apps.inventory.models import InventoryBalance
from apps.inventory.posting import post_movement
from apps.locations.models import Location
from apps.master_data.models import FinishedProduct, ItemCategory, RawMaterial, UnitOfMeasurement


class ProductionLogTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("p@t.local", "pw123456", full_name="P", employee_code="P1", role="PRODUCTION",
                                             allowed_modules=default_modules_for_role("PRODUCTION"))
        self.admin = User.objects.create_user("a@t.local", "pw123456", full_name="A", employee_code="A1", role="ADMINISTRATOR")
        self.c = APIClient(); self.c.force_authenticate(self.user)
        kg = UnitOfMeasurement.objects.create(code="KG", name="Kg")
        rc, fc = ItemCategory.objects.create(name="R", kind="RM"), ItemCategory.objects.create(name="F", kind="FG")
        self.rm = RawMaterial.objects.create(material_code="RM1", name="Flour", category=rc, base_unit=kg, purchase_unit=kg, consumption_unit=kg)
        self.fg = FinishedProduct.objects.create(product_code="FG1", name="Curry", category=fc, sales_unit=kg, standard_cost=Decimal("4"))
        self.rmw = Location.objects.create(code="RMW", name="RM WH", location_type="RAW_MATERIAL_WAREHOUSE")
        self.fgw = Location.objects.create(code="FGW", name="FG WH", location_type="FINISHED_GOODS_WAREHOUSE")
        import uuid
        post_movement(item=self.rm, location=self.rmw, quantity=100, direction="IN", transaction_number="OPEN-T", transaction_type="OPENING_STOCK",
                      reference_type="OpeningStock", reference_id=uuid.uuid4(), unit=kg, user=self.admin, incoming_unit_cost=2)

    def stock(self, item, loc):
        b = InventoryBalance.objects.filter(location=loc, **({"raw_material": item} if item is self.rm else {"finished_product": item})).first()
        return b.current_quantity if b else Decimal("0")

    def test_consumed_reduces_raw_materials_and_produced_adds_finished_goods_independently(self):
        r = self.c.post("/api/inventory/production-log/consume/", {"raw_material": str(self.rm.pk), "location": str(self.rmw.pk),
                        "quantity": "30", "occurred_at": "2026-12-20T09:30"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.stock(self.rm, self.rmw), Decimal("70"))
        self.assertEqual(self.stock(self.fg, self.fgw), Decimal("0"))  # consuming made no finished goods
        r = self.c.post("/api/inventory/production-log/produce/", {"finished_product": str(self.fg.pk), "location": str(self.fgw.pk),
                        "quantity": "12", "occurred_at": "2026-12-20T14:00"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.stock(self.fg, self.fgw), Decimal("12"))
        self.assertEqual(self.stock(self.rm, self.rmw), Decimal("70"))  # producing used no raw materials
        rows = self.c.get("/api/inventory/production-log/").json()["data"]
        self.assertEqual({x["kind"] for x in rows}, {"CONSUMED", "PRODUCED"})

    def test_cannot_consume_more_than_in_stock_or_bad_input(self):
        base = {"raw_material": str(self.rm.pk), "location": str(self.rmw.pk)}
        self.assertEqual(self.c.post("/api/inventory/production-log/consume/", {**base, "quantity": "101"}, format="json").status_code, 400)
        self.assertEqual(self.c.post("/api/inventory/production-log/consume/", {**base, "quantity": "0"}, format="json").status_code, 400)
        self.assertEqual(self.c.post("/api/inventory/production-log/consume/", {**base, "quantity": "1", "occurred_at": "2999-01-01T00:00"}, format="json").status_code, 400)
        self.assertEqual(self.stock(self.rm, self.rmw), Decimal("100"))

    def test_reverse_restores_stock_once(self):
        r = self.c.post("/api/inventory/production-log/consume/", {"raw_material": str(self.rm.pk), "location": str(self.rmw.pk), "quantity": "40"}, format="json")
        eid = r.json()["data"]["id"]
        self.assertEqual(self.c.post(f"/api/inventory/production-log/{eid}/reverse/", {}, format="json").status_code, 400)
        self.assertEqual(self.c.post(f"/api/inventory/production-log/{eid}/reverse/", {"reason": "typo"}, format="json").status_code, 200)
        self.assertEqual(self.stock(self.rm, self.rmw), Decimal("100"))
        self.assertEqual(self.c.post(f"/api/inventory/production-log/{eid}/reverse/", {"reason": "again"}, format="json").status_code, 400)
        self.assertEqual(self.c.get("/api/inventory/production-log/").json()["data"][0]["reversed"], True)

    def test_permission(self):
        other = User.objects.create_user("o@t.local", "pw123456", full_name="O", employee_code="O1", role="SALES", allowed_modules=["sales_portal"])
        c = APIClient(); c.force_authenticate(other)
        self.assertEqual(c.get("/api/inventory/production-log/").status_code, 403)
