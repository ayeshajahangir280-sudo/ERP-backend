import tempfile
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.accounts.serializers import default_modules_for_role
from apps.audit.models import AuditLog
from apps.locations.models import Location
from apps.master_data.models import Customer
from apps.sales.models import SalesInvoice

PDF = b"%PDF-1.4 test"


def user(email, code, role, modules=None):
    return User.objects.create_user(email, "password123", full_name=code, employee_code=code, role=role,
                                    allowed_modules=modules or default_modules_for_role(role))


def pdf(name="a.pdf", data=PDF):
    return SimpleUploadedFile(name, data, content_type="application/pdf")


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class SalesPortalTests(TestCase):
    def setUp(self):
        self.admin = user("a@t.local", "ADM", "ADMINISTRATOR")
        # Portal-only salespeople: the admin trims the Sales role down to the portal module.
        self.s1 = user("s1@t.local", "S1", "SALES", ["sales_portal"])
        self.s2 = user("s2@t.local", "S2", "SALES", ["sales_portal"])
        self.acc = user("acc@t.local", "ACC", "ACCOUNTS")
        self.branch = Location.objects.create(code="B1", name="Branch 1", location_type="SHOP")
        self.cust = Customer.objects.create(customer_code="C1", name="Lulu")
        self.ca, self.c1, self.c2, self.cacc = APIClient(), APIClient(), APIClient(), APIClient()
        for c, u in ((self.ca, self.admin), (self.c1, self.s1), (self.c2, self.s2), (self.cacc, self.acc)):
            c.force_authenticate(u)

    def allocate(self, sp, start, end):
        return self.ca.post("/api/sales-portal/allocations/", {"salesperson": str(sp.pk), "branch": str(self.branch.pk),
                                                              "range_start": start, "range_end": end}, format="json")

    def submit(self, client=None, amount="100.00", f=None):
        return (client or self.c1).post("/api/sales-portal/submissions/submit/",
                                        {"customer": str(self.cust.pk), "amount": amount, "file": f or pdf()}, format="multipart")

    def test_allocation_rules(self):
        self.assertEqual(self.allocate(self.s1, 1500, 1502).status_code, 201)
        self.assertEqual(self.allocate(self.s2, 1501, 1510).status_code, 400)  # overlap
        self.assertEqual(self.allocate(self.s2, 1503, 1510).status_code, 201)
        self.assertEqual(self.allocate(self.acc, 2000, 2010).status_code, 400)  # not a sales user
        rm = Location.objects.create(code="RMW", name="RM", location_type="RAW_MATERIAL_WAREHOUSE")
        r = self.ca.post("/api/sales-portal/allocations/", {"salesperson": str(self.s2.pk), "branch": str(rm.pk),
                         "range_start": 3000, "range_end": 3005}, format="json")
        self.assertEqual(r.status_code, 400)  # branch must be able to sell
        self.assertEqual(self.cacc.post("/api/sales-portal/allocations/", {}, format="json").status_code, 403)
        a = self.ca.get("/api/sales-portal/allocations/").json()["results"][0]
        self.assertEqual(self.ca.patch(f"/api/sales-portal/allocations/{a['id']}/", {"range_end": 1501}, format="json").status_code, 400)
        self.assertEqual(self.ca.patch(f"/api/sales-portal/allocations/{a['id']}/", {"range_end": 1502}, format="json").status_code, 200)

    def test_numbers_advance_cancel_never_reuses_and_resubmit_once(self):
        self.allocate(self.s1, 1500, 1503)
        s = lambda: self.c1.get("/api/sales-portal/submissions/summary/").json()["data"]
        self.assertEqual(s()["next_number"], 1500)
        self.assertEqual(s()["next_number"], 1500)  # opening/reading reserves nothing
        r = self.submit()
        self.assertEqual((r.status_code, r.json()["data"]["number"]), (201, 1500))
        self.assertEqual(self.c1.post("/api/sales-portal/submissions/cancel-number/", {"reason": ""}, format="json").status_code, 400)
        self.assertEqual(self.c1.post("/api/sales-portal/submissions/cancel-number/", {"reason": "spoiled"}, format="json").json()["data"]["number"], 1501)
        self.assertEqual(self.submit().json()["data"]["number"], 1502)
        d = s()
        self.assertEqual((d["next_number"], d["used"], d["cancelled"], d["remaining"]), (1503, 2, 1, 1))
        self.assertEqual(self.submit().json()["data"]["number"], 1503)
        self.assertEqual(self.submit().status_code, 400)  # range exhausted
        # reject -> resubmit once
        sid = self.c1.get("/api/sales-portal/submissions/?status=PENDING").json()["results"][0]["id"]
        self.assertEqual(self.cacc.post(f"/api/sales-portal/submissions/{sid}/reject/", {}, format="json").status_code, 400)
        self.assertEqual(self.cacc.post(f"/api/sales-portal/submissions/{sid}/reject/", {"feedback": "blurry"}, format="json").status_code, 200)
        self.assertEqual(self.c1.post(f"/api/sales-portal/submissions/{sid}/resubmit/", {"amount": "120"}, format="multipart").status_code, 200)
        self.cacc.post(f"/api/sales-portal/submissions/{sid}/reject/", {"feedback": "again"}, format="json")
        self.assertEqual(self.c1.post(f"/api/sales-portal/submissions/{sid}/resubmit/", {}, format="multipart").status_code, 400)

    def test_file_validation(self):
        self.allocate(self.s1, 1, 5)
        self.assertEqual(self.submit(f=pdf("a.exe")).status_code, 400)
        self.assertEqual(self.submit(f=pdf("a.pdf", b"not a pdf")).status_code, 400)
        self.assertEqual(self.submit(f=pdf("a.pdf", PDF + b"0" * (10 * 1024 * 1024))).status_code, 400)
        self.assertEqual(self.submit(amount="0").status_code, 400)
        self.assertEqual(self.submit().status_code, 201)

    def test_visibility_and_permissions(self):
        self.allocate(self.s1, 1, 5)
        self.allocate(self.s2, 6, 9)
        self.submit(self.c1)
        self.submit(self.c2)
        self.assertEqual(len(self.c1.get("/api/sales-portal/submissions/").json()["results"]), 1)
        self.assertEqual(len(self.cacc.get("/api/sales-portal/submissions/").json()["results"]), 2)
        mine = self.c1.get("/api/sales-portal/submissions/").json()["results"][0]
        other = self.c2.get("/api/sales-portal/submissions/").json()["results"][0]
        self.assertEqual(self.c1.get(f"/api/sales-portal/submissions/{other['id']}/file/").status_code, 404)
        self.assertEqual(self.c1.get(f"/api/sales-portal/submissions/{mine['id']}/file/").status_code, 200)
        self.assertEqual(self.cacc.get(f"/api/sales-portal/submissions/{mine['id']}/file/").status_code, 200)
        self.assertEqual(self.c1.post(f"/api/sales-portal/submissions/{mine['id']}/reject/", {"feedback": "x"}, format="json").status_code, 403)
        self.assertEqual(self.c1.get("/api/sales-portal/allocations/").status_code, 403)
        self.assertEqual(self.c1.get("/api/customers/").status_code, 403)  # no customer details
        names = self.c1.get("/api/sales-portal/submissions/customers/").json()["data"]
        self.assertEqual(set(names[0]), {"id", "name"})
        self.assertEqual(self.cacc.post(f"/api/sales-portal/submissions/{mine['id']}/mark-processed/", {}, format="json").status_code, 403)
        self.assertEqual(self.ca.post(f"/api/sales-portal/submissions/{mine['id']}/mark-processed/", {}, format="json").status_code, 200)
        self.assertEqual(self.ca.post(f"/api/sales-portal/submissions/{mine['id']}/mark-processed/", {}, format="json").status_code, 400)

    def test_admin_can_override_wrong_amount(self):
        self.allocate(self.s1, 1, 5)
        sid = self.submit(amount="100.00").json()["data"]["id"]
        url = f"/api/sales-portal/submissions/{sid}/override-amount/"
        self.assertEqual(self.cacc.post(url, {"amount": "105", "reason": "typo"}, format="json").status_code, 403)
        self.assertEqual(self.c1.post(url, {"amount": "105", "reason": "typo"}, format="json").status_code, 403)
        self.assertEqual(self.ca.post(url, {"amount": "105"}, format="json").status_code, 400)  # reason required
        self.assertEqual(self.ca.post(url, {"amount": "100", "reason": "same"}, format="json").status_code, 400)
        r = self.ca.post(url, {"amount": "105", "reason": "typo on invoice"}, format="json")
        self.assertEqual(r.status_code, 200)
        d = r.json()["data"]
        self.assertEqual((d["amount"], d["original_amount"]), ("105.00", "100.00"))
        self.ca.post(url, {"amount": "110", "reason": "again"}, format="json")
        self.assertEqual(self.ca.get(f"/api/sales-portal/submissions/{sid}/").json()["original_amount"], "100.00")
        inv = SalesInvoice.objects.create(invoice_number="SI-9", customer=self.cust, invoice_date="2026-12-22",
                                          sales_location=self.branch, status="POSTED", grand_total=Decimal("110.00"))
        link = self.cacc.post(f"/api/sales-portal/submissions/{sid}/link-invoice/", {"sales_invoice": str(inv.pk)}, format="json")
        self.assertEqual(link.status_code, 200)  # the corrected amount now matches the invoice
        self.assertEqual(self.ca.post(url, {"amount": "1", "reason": "x"}, format="json").status_code, 400)  # processed: locked
        self.assertTrue(AuditLog.objects.filter(action="Override amount").exists())

    def test_link_invoice_checks(self):
        self.allocate(self.s1, 1, 5)
        sid = self.submit(amount="105.00").json()["data"]["id"]
        mk = lambda status, total, n, cust=None: SalesInvoice.objects.create(
            invoice_number=n, customer=cust or self.cust, invoice_date="2026-12-22", sales_location=self.branch,
            status=status, grand_total=Decimal(total))
        url = f"/api/sales-portal/submissions/{sid}/link-invoice/"
        link = lambda inv: self.cacc.post(url, {"sales_invoice": str(inv.pk)}, format="json")
        self.assertEqual(link(mk("DRAFT", "105.00", "SI-1")).status_code, 400)
        self.assertEqual(link(mk("POSTED", "99.00", "SI-2")).status_code, 400)
        other = Customer.objects.create(customer_code="C2", name="Other")
        self.assertEqual(link(mk("POSTED", "105.00", "SI-3", other)).status_code, 400)
        good = mk("POSTED", "105.00", "SI-4")
        self.assertEqual(link(good).status_code, 200)
        self.assertEqual(link(good).status_code, 400)  # cannot process twice
        self.assertTrue(AuditLog.objects.filter(module="sales_portal", action="Process").exists())
        self.assertTrue(AuditLog.objects.filter(module="sales_portal", action="Submit").exists())
