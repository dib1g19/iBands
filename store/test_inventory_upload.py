from datetime import date, timedelta
from io import BytesIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.worksheet.table import Table

from store.inventory_admin import CATALOG_VIEW_PERMISSIONS, SNAPSHOT_PERMISSIONS
from store.inventory_import import HEADERS
from store.models import BundleComponent, InventoryShortcut, InventorySnapshot, InventoryItem, Product, ProductVariant


def inventory_file(rows, *, sheet_name="Inventory List", table_name="InventoryList"):
    book = Workbook()
    sheet = book.active
    sheet.title = sheet_name
    sheet.append(["", "400 - iPhone"])
    sheet.append(["", "453 - Leather"])
    sheet.append([None, *HEADERS])
    for row in rows:
        sheet.append([None, *row])
    sheet.append([None, "Total", None, None, None, None, None, 100])
    sheet.add_table(Table(displayName=table_name, ref=f"B3:H{sheet.max_row}", totalsRowCount=1))
    book.create_sheet("Sales Report").append(["Other report"])
    output = BytesIO()
    book.save(output)
    book.close()
    return SimpleUploadedFile("Inventory Main.xlsx", output.getvalue())


class SnapshotUploadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_superuser(username="inventory", email="inventory@example.com")
        cls.url = reverse("admin:store_inventory_snapshots")
        cls.list_url = reverse("admin:store_inventory_list")
        cls.first = date(2025, 6, 1)
        cls.row = ["45303", "ILB17P", "iPhone", "Leather", "Black", "17 Pro", 4]

    def setUp(self):
        self.client.force_login(self.staff)

    def upload(self, file, snapshot_date=None):
        return self.client.post(self.url, {"workbook": file, "snapshot_date": snapshot_date or self.first}, follow=True)

    def test_real_table_with_totals_repeat_upload_and_history(self):
        old = InventoryItem.objects.create(group_no="45303", item_no="ILB17P", description="Staff description",
                                          quantity=7, active=True)
        absent = InventoryItem.objects.create(item_no="OLDER", group_no="90901", snapshot_date=self.first)
        original = Product.objects.create(product_no="P", name="Case", inventory_item=old, stock=11)
        bundle = Product.objects.create(product_no="B", name="Bundle")
        BundleComponent.objects.create(product=bundle, item=old, quantity=2)
        product = Product.objects.create(product_no="90919", name="Adapter")
        product.former_codes.create(code="ADAPTER", was_item_no=True)
        adapter = ["90919", "ADAPTER", "Adapter", "Adapter", "", "", 0]
        self.assertContains(self.client.get(self.list_url), "Upload Inventory Main")
        self.assertContains(self.client.get(self.url), "Earlier imports recorded a snapshot date")
        for day in [self.first, self.first, self.first + timedelta(days=1)]:
            response = self.upload(inventory_file([self.row, adapter]), day)
            self.assertContains(response, "Snapshot refreshed.")
            self.assertContains(response, "Inventory Main.xlsx")
        history = list(InventorySnapshot.objects.order_by("pk"))
        self.assertEqual([(h.item_count, h.added, h.updated, h.links) for h in history], [(2, 1, 1, 1), (2, 0, 0, 0), (2, 0, 0, 0)])
        self.assertTrue(all(h.imported_by == self.staff.get_username() and h.imported_at for h in history))
        self.assertEqual(history[-1].snapshot_date, self.first + timedelta(days=1))
        old.refresh_from_db()
        product.refresh_from_db()
        self.assertEqual((old.quantity, old.excel_balance, old.description), (7, 4, "Staff description"))
        self.assertEqual(product.inventory_item.item_no, "ADAPTER")
        self.assertEqual(original.inventory_item, old)
        self.assertTrue(old.active)
        self.assertEqual(bundle.bundle_components.get().quantity, 2)
        self.assertEqual(InventoryItem.objects.get(pk=absent.pk).snapshot_date, self.first)
        self.assertEqual(InventoryItem.objects.count(), 3)
        self.assertEqual((Product.objects.count(), ProductVariant.objects.count()), (3, 0))
        self.assertEqual(InventoryShortcut.objects.get(pk="453").label, "Leather")

    def test_invalid_uploads_do_not_change_snapshot_or_history(self):
        self.upload(inventory_file([self.row]))
        changed = [*self.row[:-1], 9]
        cases = [
            (inventory_file([changed, changed]), self.first, "repeats Item No."),
            (inventory_file([changed], sheet_name="Sheet1"), self.first, "worksheet named Inventory List"),
            (inventory_file([changed], table_name="OtherTable"), self.first, "table named InventoryList"),
            (inventory_file([[*self.row[:-1], None]]), self.first, "Recalculate and save"),
            (inventory_file([changed]), self.first - timedelta(days=1), "newer snapshot"),
            (inventory_file([changed]), timezone.localdate() + timedelta(days=1), "today or an earlier date"),
            (SimpleUploadedFile("Invalid.xlsx", b"not a workbook"), self.first, "Could not read the Excel workbook"),
            (SimpleUploadedFile("Invalid.xls", b"invalid"), self.first, "saved as .xlsx"),
        ]
        for file, day, error in cases:
            with self.subTest(error=error):
                self.assertContains(self.upload(file, day), error)
                self.assertEqual(InventoryItem.objects.get().excel_balance, 4)
                self.assertEqual(InventorySnapshot.objects.count(), 1)

    def test_read_only_staff_can_view_history_but_cannot_upload(self):
        self.staff.is_superuser = False
        self.staff.save()
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.staff.user_permissions.set(Permission.objects.filter(content_type__app_label="store", codename__in=[
            p.split(".")[1] for p in CATALOG_VIEW_PERMISSIONS
        ]))
        self.assertContains(self.client.get(self.list_url), "Snapshot history")
        self.assertNotContains(self.client.get(self.url), 'type="file"')
        self.assertEqual(self.upload(inventory_file([self.row])).status_code, 403)
        self.staff.user_permissions.add(*Permission.objects.filter(content_type__app_label="store", codename__in=[
            p.split(".")[1] for p in SNAPSHOT_PERMISSIONS
        ]))
        self.assertContains(self.upload(inventory_file([self.row])), "Snapshot refreshed.")
