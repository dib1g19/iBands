from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from io import BytesIO
from threading import Barrier
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import connections
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from openpyxl import Workbook
from openpyxl.worksheet.table import Table

from store.bought import (
    allocated_costs,
    order_costs,
    receive,
    received_quantities,
    reverse_receipt,
)
from store.bought_import import (
    HEADERS,
    history_plan,
    post_preview,
    reconciliation,
    refresh_preview,
)
from store.models import (
    BoughtHistoryRow,
    InventoryItem,
    PurchaseOrder,
    PurchaseReceipt,
    StockMovement,
    Supplier,
)

DAY = date(2025, 6, 1)
LATER = date(2025, 6, 3)


def workbook(rows, inventory):
    book = Workbook()
    sheet = book.active
    sheet.title = "Bought Report"
    sheet.append(HEADERS)
    for received, label, code, cost, qty, factor, total in rows:
        sheet.append(
            [
                DAY,
                received,
                label,
                code,
                None,
                None,
                None,
                None,
                cost,
                qty,
                cost * qty if cost is not None else None,
                factor,
                total,
                "",
            ]
        )
        sheet.cell(sheet.max_row, 9).number_format = "[$$-409]#,##0.00"
    sheet.add_table(Table(displayName="BoughtReport", ref=f"A1:N{sheet.max_row}"))
    sheet = book.create_sheet("Inventory List")
    sheet.append(["NO", "ITEM NO", "MAKE", "TYPE", "COLOR", "SIZE", "STOCK", "BOUGHT"])
    for code, bought in inventory.items():
        sheet.append(["100", code, "", "", "", "", 10, bought])
    sheet.add_table(Table(displayName="InventoryList", ref=f"A1:H{sheet.max_row}"))
    out = BytesIO()
    book.save(out)
    out.seek(0)
    out.name, out.size = "Test.xlsx", len(out.getvalue())
    return out


class BoughtTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_superuser(
            username="staff", email="staff@example.invalid", password="test"
        )
        cls.item = InventoryItem.objects.create(item_no="WTB", quantity=12)
        cls.supplier = Supplier.objects.create(name="Supplier")
        cls.order = PurchaseOrder.objects.create(
            reference="Test order", supplier=cls.supplier, order_date=DAY, currency="USD", total_paid_eur=10
        )
        cls.line = cls.order.lines.create(inventory_item=cls.item, quantity=10, unit_cost=1)

    def setUp(self):
        self.client.force_login(self.staff)

    def test_partial_delivery_retry_overreceipt_and_reversal(self):
        pk = self.line.pk
        token = uuid4()
        first = receive(self.order.pk, DAY, self.staff, "First", token, {pk: 6})
        self.assertEqual(receive(self.order.pk, DAY, self.staff, "First", token, {pk: 6}), first)
        with self.assertRaises(ValidationError):
            receive(self.order.pk, DAY, self.staff, "First", token, {pk: 5})
        with self.assertRaises(ValidationError):
            receive(self.order.pk, DAY, self.staff, "", uuid4(), {pk: 5})
        receive(self.order.pk, LATER, self.staff, "", uuid4(), {pk: 4})
        self.assertEqual(received_quantities(self.order), {pk: 10})
        for _ in range(2):
            reverse_receipt(self.order.pk, first.pk, self.staff, "Count corrected", LATER)
        self.assertEqual(received_quantities(self.order), {pk: 4})
        self.assertEqual(list(StockMovement.objects.order_by("pk").values_list("delta", flat=True)), [6, 4, -6])
        self.assertEqual(StockMovement.objects.get(delta=-6).reversal_of.delta, 6)
        self.item.refresh_from_db()
        self.assertEqual((self.item.quantity, self.item.temporary_stock), (12, 10))

    def test_cost_allocation_free_items_and_rounding(self):
        self.line.quantity = 1
        lines = [self.line] + [
            self.order.lines.create(inventory_item=self.item, quantity=1, unit_cost=x) for x in (1, 1, 0)
        ]
        values = allocated_costs(lines, Decimal("10.00"))
        self.assertEqual(list(values.values()), [Decimal("3.34"), Decimal("3.33"), Decimal("3.33"), 0])
        with self.assertRaises(ValidationError):
            allocated_costs(lines[-1:], Decimal("1"))
        lines[0].unit_cost = None
        self.assertEqual(allocated_costs(lines, Decimal("10")), {})

    def test_import_history_replacement_reconciliation_and_unknowns(self):
        rows = [
            (DAY, "Ali Baba 1", "WTB", 2, 3, 1.1, 6.6),
            (LATER, "Ali Baba 1", "WTB", 0, 2, 1.1, 0),
            (DAY, "Ali Express", "OLD", None, 4, None, None),
        ]
        p = refresh_preview(workbook(rows, {"WTB": 5}))
        self.assertFalse(StockMovement.objects.exists())
        for _ in range(2):
            post_preview(p.revision, self.staff)
        self.assertEqual(PurchaseReceipt.objects.count(), 2)
        self.assertEqual(StockMovement.objects.count(), 2)
        imported = PurchaseOrder.objects.get(history_group="Ali Baba 1")
        self.assertEqual(imported.supplier.name, "Coolyep")
        self.assertEqual(imported.total_paid_eur, Decimal("6.60"))
        self.assertEqual(
            sum(order_costs(list(imported.lines.select_related("history_row")), imported).values()),
            Decimal("6.60"),
        )
        entries, _ = history_plan()
        self.assertTrue(entries[-1]["issues"])
        self.assertIn(("WTB", 5, 5, 0, 0), reconciliation(p, entries))
        self.assertIn(("OLD", 4, 0, 0, 4), reconciliation(p, entries))
        p2 = refresh_preview(workbook(list(reversed(rows)), {"WTB": 5}))
        with self.assertRaises(ValidationError):
            post_preview(p.revision, self.staff)
        post_preview(p2.revision, self.staff)
        self.assertEqual(StockMovement.objects.count(), 2)
        changed = [(DAY, "Ali Baba 1", "WTB", 2, 4, 1.1, 8.8), rows[1], rows[-1]]
        p3 = refresh_preview(workbook(changed, {"WTB": 6}))
        post_preview(p3.revision, self.staff)
        imported.refresh_from_db()
        self.assertTrue(imported.superseded)
        self.assertEqual(StockMovement.objects.exclude(reversal_of=None).count(), 2)
        self.assertIn(("WTB", 6, 6, 0, 0), reconciliation(p3, history_plan()[0]))
        self.assertEqual(sum(StockMovement.objects.values_list("delta", flat=True)), 6)

    def test_legacy_correction_upload_preserves_preview_and_outgoing_movements(self):
        rows = [(DAY, "Ali Baba 1", "WTB", 1, 2, 1, 2)]
        preview = refresh_preview(workbook(rows, {"WTB": 2}))
        StockMovement.objects.create(
            item=self.item, kind="correction", delta=3, effective_date=DAY,
            reference=uuid4(), reason="Free Sample Report", staff=self.staff,
        )
        with self.assertRaisesMessage(ValidationError, "Free Sample Report"):
            refresh_preview(workbook(rows + [(DAY, "Connectors", "WTB", 0, 3, None, 0)], {"WTB": 5}))
        post_preview(preview.revision, self.staff)
        self.assertIn(("WTB", 2, 2, 0, 0), reconciliation(preview, history_plan()[0]))
        self.assertEqual(list(StockMovement.objects.filter(kind="correction").values_list("delta", flat=True)), [3])

    def test_corrected_cost_keeps_confirmed_order_and_receipt_and_requires_posting(self):
        source = [(DAY, "Ali Express", "WTB", 5.52, 5, None, 0)]
        p = refresh_preview(workbook(source, {"WTB": 5}))
        row = BoughtHistoryRow.objects.get()
        review_url = reverse("admin:bought_review", args=[row.pk])
        self.assertContains(self.client.get(review_url), "Unknown")
        self.client.post(review_url, {"reference": "Invoice A", "revision": p.revision})
        p.refresh_from_db()
        post_preview(p.revision, self.staff)
        order = PurchaseOrder.objects.get(reference="Invoice A")
        line = order.lines.get()
        receipt = order.receipts.get()
        movement = StockMovement.objects.get()
        corrected = [(DAY, "Ali Express", "WTB", 5.52, 5, 1.008211828163582, 27.826646457314858)]
        p = refresh_preview(workbook(corrected, {"WTB": 5}))
        staged = BoughtHistoryRow.objects.get(present=True)
        self.assertEqual(staged.review["reference"], "Invoice A")
        self.assertIsNone(order.total_paid_eur)
        page = self.client.get(reverse("admin:bought_review", args=[staged.pk]))
        for value in ("27.83 EUR", "27.60 USD", "1.008212", "5.52 USD", "Inventory item"):
            self.assertContains(page, value)
        self.assertNotContains(page, "27.826646457314858")
        preview = self.client.get(reverse("admin:bought_preview"))
        self.assertContains(preview, "1 ready")
        for _ in range(2):
            post_preview(p.revision, self.staff)
        order.refresh_from_db()
        self.assertFalse(order.superseded)
        self.assertEqual(order.total_paid_eur, Decimal("27.83"))
        self.assertEqual(order.lines.get().pk, line.pk)
        self.assertEqual(order.lines.get().history_row_id, staged.pk)
        self.assertEqual(order.receipts.get().pk, receipt.pk)
        self.assertEqual(StockMovement.objects.get().pk, movement.pk)
        self.assertEqual(order.receipts.get().lines.get().order_line_id, line.pk)
        self.assertContains(self.client.get(reverse("admin:store_purchaseorder_change", args=[order.pk])), "27.83")

    def test_pending_added_line_preserves_old_order_when_an_independent_order_posts(self):
        first = (DAY, "Ali Baba 1", "WTB", 1, 5, 1, 5)
        p = refresh_preview(workbook([first], {"WTB": 5}))
        post_preview(p.revision, self.staff)
        movement = StockMovement.objects.get()
        p = refresh_preview(workbook([first, (DAY, "Ali Baba 1", "UNKNOWN", 1, 3, 1, 3),
                                      (DAY, "Ali Baba 2", "WTB", 1, 1, 1, 1)], {"WTB": 6}))
        post_preview(p.revision, self.staff)
        self.assertTrue(PurchaseOrder.objects.filter(reference="Ali Baba 1", superseded=False).exists())
        self.assertTrue(PurchaseOrder.objects.filter(reference="Ali Baba 2", superseded=False).exists())
        self.assertEqual(list(StockMovement.objects.order_by("pk").values_list("delta", flat=True)), [5, 1])
        self.assertFalse(StockMovement.objects.filter(reversal_of=movement).exists())

    def test_same_reference_from_different_suppliers_stays_in_review(self):
        p = refresh_preview(workbook([(DAY, "Ali Baba 1", "WTB", 1, 1, 1, 1),
                                      (DAY, "Ali Baba Abel 2", "WTB", 2, 1, 1, 2)], {"WTB": 2}))
        for row in BoughtHistoryRow.objects.all():
            row.review = {"reference": "Invoice 100"}
            row.save(update_fields=["review"])
        self.assertEqual(post_preview(p.revision, self.staff), 0)
        self.assertEqual(StockMovement.objects.count(), 0)
        self.assertContains(self.client.get(reverse("admin:bought_preview")), "Different suppliers")

    def test_ambiguous_cost_edit_waits_for_review_without_duplicating_receipts(self):
        a = (DAY, "Ali Express", "WTB", 2, 1, 1, 2)
        b = (DAY, "Ali Express", "WTB", 3, 1, 1, 3)
        p = refresh_preview(workbook([a, b], {"WTB": 2}))
        rows = BoughtHistoryRow.objects.order_by("row_number")
        for row, ref in zip(rows, ["Invoice A", "Invoice B"]):
            row.review = {"reference": ref}
            row.save(update_fields=["review"])
        post_preview(p.revision, self.staff)
        receipts = list(PurchaseReceipt.objects.order_by("pk").values_list("pk", flat=True))
        p = refresh_preview(workbook([(DAY, "Ali Express", "WTB", 4, 1, 1, 4), b], {"WTB": 2}))
        changed = BoughtHistoryRow.objects.get(present=True, original__unit_cost="4")
        self.assertNotIn("reference", changed.review)
        post_preview(p.revision, self.staff)
        self.assertEqual(PurchaseOrder.objects.filter(superseded=True).count(), 0)
        changed.review = {"reference": "Invoice A"}
        changed.save(update_fields=["review"])
        post_preview(p.revision, self.staff)
        self.assertEqual(PurchaseOrder.objects.get(reference="Invoice A").total_paid_eur, Decimal("4.00"))
        self.assertEqual(list(PurchaseReceipt.objects.order_by("pk").values_list("pk", flat=True)), receipts)
        self.assertEqual(StockMovement.objects.count(), 2)

    def test_order_notes_and_archived_links(self):
        url = reverse("admin:store_purchaseorder_changelist")
        self.assertContains(self.client.get(url), "10.00 USD")
        edit = reverse("admin:store_purchaseorder_change", args=[self.order.pk])
        editable = self.client.get(edit)
        self.assertContains(editable, "Order notes (optional)")
        self.assertContains(editable, 'name="currency"')
        receive(self.order.pk, DAY, self.staff, "", uuid4(), {self.line.pk: 1})
        received = self.client.get(edit)
        self.assertNotContains(received, "Order notes (optional)")
        self.assertNotContains(received, "Purchase currency")
        self.assertContains(received, "10.00 USD")
        self.assertContains(received, "10.00 EUR")
        self.order.notes = "Ship separately"
        self.order.save(update_fields=["notes"])
        self.assertContains(self.client.get(edit), "Ship separately")
        old = PurchaseOrder.objects.create(reference="Imported", history_group="Imported", order_date=DAY,
                                           currency="BGN", superseded=True)
        current = PurchaseOrder.objects.create(reference="Imported", history_group="Imported", order_date=DAY,
                                               currency="BGN")
        self.assertRedirects(self.client.get(reverse("admin:store_purchaseorder_change", args=[old.pk])),
                             reverse("admin:store_purchaseorder_change", args=[current.pk]))
        self.assertRedirects(self.client.get(url, {"version": "replaced"}), url)
        self.assertNotContains(self.client.get(url), "Order version")

    def test_list_goods_total_uses_all_order_lines_even_when_searching_by_item(self):
        url = reverse("admin:store_purchaseorder_changelist")
        other = InventoryItem.objects.create(item_no="PRX")
        self.order.lines.create(inventory_item=self.item, quantity=2, unit_cost=Decimal("0.50"))
        other_line = self.order.lines.create(inventory_item=other, quantity=1, unit_cost=Decimal("1.005"))
        self.assertContains(self.client.get(url, {"q": "WTB"}), "12.01 USD", count=1)

        other_line.unit_cost = None
        other_line.save(update_fields=["unit_cost"])
        self.assertContains(self.client.get(url, {"q": "WTB"}), "Unknown")
        self.order.lines.update(unit_cost=0)
        self.assertContains(self.client.get(url), "0.00 USD")
        self.order.lines.all().delete()
        self.assertContains(self.client.get(url), "Unknown")

    def test_admin_pages_and_manual_new_order_flow(self):
        add = reverse("admin:store_purchaseorder_add")
        response = self.client.post(
            add,
            {
                "supplier": self.supplier.pk,
                "reference": "A12",
                "order_date": DAY,
                "currency": "USD",
                "total_paid_eur": "12.15",
                "notes": "",
                "lines-TOTAL_FORMS": "1",
                "lines-INITIAL_FORMS": "0",
                "lines-0-inventory_item": self.item.pk,
                "lines-0-quantity": "6",
                "lines-0-unit_cost": "1.75",
                "_save": "Save",
            },
        )
        self.assertEqual(response.status_code, 302)
        order = PurchaseOrder.objects.get(reference="A12")
        line = order.lines.get()
        edit = reverse("admin:store_purchaseorder_change", args=[order.pk])
        self.assertContains(self.client.get(edit), "Receive delivery")
        url = reverse("admin:bought_receive", args=[order.pk])
        receipt = self.client.post(
            url, {"received_on": LATER, "notes": "", "key": str(uuid4()), f"qty_{line.pk}": 6}
        )
        self.assertEqual(receipt.status_code, 302)
        self.assertContains(self.client.get(receipt.url), "WTB")
        detail = self.client.get(edit)
        self.assertContains(detail, "10.50 USD")
        self.assertContains(detail, "12.15 EUR")
        self.assertEqual(self.client.post(edit, {"reference": "unexpected"}).status_code, 403)
        for urlname in [
            "store_purchaseorder_changelist",
            "bought_preview",
            "bought_reconcile",
        ]:
            self.assertEqual(self.client.get(reverse("admin:" + urlname)).status_code, 200)
        ordinary = get_user_model().objects.create_user(
            username="reader", email="reader@example.invalid", is_staff=True
        )
        ordinary.user_permissions.add(Permission.objects.get(codename="view_boughtpreview"))
        self.client.force_login(ordinary)
        self.assertEqual(self.client.get(reverse("admin:bought_preview")).status_code, 200)
        self.assertEqual(self.client.post(reverse("admin:bought_preview"), {"action": "post"}).status_code, 403)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_row_review_retired_item_and_blank_cost(self):
        p = refresh_preview(workbook([(DAY, "Ali Express", "DISCONTINUED", None, 3, None, None)], {"WTB": 0}))
        row = BoughtHistoryRow.objects.get()
        url = reverse("admin:bought_review", args=[row.pk])
        self.assertContains(self.client.get(url), "DISCONTINUED")
        resp = self.client.post(
            url, {"retired": "on", "reference": "Verified supplier invoice", "revision": str(p.revision)}
        )
        self.assertEqual(resp.status_code, 302)
        p.refresh_from_db()
        post_preview(p.revision, self.staff)
        order = PurchaseOrder.objects.get(history_group="Verified supplier invoice")
        self.assertEqual(order.supplier.name, "AliExpress")
        self.assertIsNone(order.total_paid_eur)
        page = self.client.get(reverse("admin:store_purchaseorder_change", args=[order.pk]))
        self.assertEqual(page.context["goods_total"], "Unknown")
        self.assertContains(page, "<dt>Total paid in EUR</dt><dd class=\"mb-0\">Unknown</dd>", html=True)
        self.assertIsNone(order.lines.get().unit_cost)
        self.assertTrue(order.lines.get().inventory_item.historical_only)
        self.assertContains(self.client.get(reverse("admin:bought_preview")), "1 posted")

    def test_signed_correction_is_once_and_requires_a_reason(self):
        url = reverse("admin-outgoing")
        data = {"key": str(uuid4()), "effective_date": DAY, "item_no": "wtb", "quantity_change": -2, "reason": ""}
        self.assertContains(self.client.post(url, data), "required")
        data["reason"] = "Previously unrecorded stock use"
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(list(StockMovement.objects.values_list("delta", flat=True)), [-2])
        self.assertContains(self.client.get(url), "Previously unrecorded stock use")

    def test_outgoing_owns_corrections_and_stock_history_keeps_receipts(self):
        receive(self.order.pk, DAY, self.staff, "", uuid4(), {self.line.pk: 1})
        history = reverse("admin-stock-history")
        outgoing = reverse("admin-outgoing")
        legacy = reverse("admin:bought_movements")
        self.assertRedirects(self.client.get(legacy, {"q": "WTB"}), history + "?q=WTB", status_code=307)
        data = {
            "key": str(uuid4()),
            "effective_date": DAY,
            "item_no": "WTB",
            "quantity_change": 2,
            "reason": "Recount",
        }
        self.assertRedirects(
            self.client.post(legacy, data), outgoing, status_code=307, fetch_redirect_response=False
        )
        self.assertEqual(self.client.post(history, data).status_code, 405)
        self.assertFalse(StockMovement.objects.filter(kind="correction").exists())
        self.assertRedirects(self.client.post(outgoing, data), outgoing)
        self.assertNotContains(self.client.get(outgoing), "Delivery · Test order")
        self.assertContains(self.client.get(history), "Delivery · Test order")
        self.assertContains(self.client.get(history), "Recount")
        self.assertNotContains(self.client.get(history), "Record a stock correction")
        reader = get_user_model().objects.create_user(
            username="ledger", email="ledger@example.invalid", is_staff=True
        )
        self.client.force_login(reader)
        self.assertEqual(self.client.get(outgoing).status_code, 403)
        reader.user_permissions.add(Permission.objects.get(codename="view_stockmovement"))
        page = self.client.get(outgoing)
        self.assertNotContains(page, 'href="' + outgoing + '"')
        self.assertNotContains(page, "Record a stock correction")
        self.assertEqual(self.client.post(outgoing, data).status_code, 403)
        reader.user_permissions.add(Permission.objects.get(codename="view_boughtpreview"))
        reconcile = self.client.get(reverse("admin:bought_reconcile"), {"q": "WTB"})
        self.assertEqual(reconcile.context["title"], "Reconcile by Item No.")
        self.assertRedirects(
            self.client.get("/admin/store/purchaseorder/reconciliation/?q=WTB&all=1"),
            "/admin/store/purchaseorder/reconcile-by-item-no/?q=WTB&all=1",
            status_code=301,
        )
        self.assertContains(reconcile, f'href="{outgoing}?q=WTB"')
        self.assertContains(reconcile, f'href="{history}?q=WTB"')

    def test_bought_lists_orders_and_opens_aliexpress_items_directly(self):
        url = reverse("admin:store_purchaseorder_changelist")
        items_url = reverse("admin:bought_aliexpress_items")
        supplier = Supplier.objects.create(name="AliExpress")
        watch = InventoryItem.objects.create(item_no="PRX", description="Silver connector")
        first = PurchaseOrder.objects.create(reference="Invoice A", order_date=DAY, supplier=supplier, currency="USD")
        watch_line = first.lines.create(inventory_item=watch, quantity=2, unit_cost=0)
        first.lines.create(inventory_item=self.item, quantity=1, unit_cost=1)
        receive(first.pk, DAY, self.staff, "", uuid4(), {watch_line.pk: 1})
        duplicate = receive(first.pk, LATER, self.staff, "", uuid4(), {watch_line.pk: 1})
        reverse_receipt(first.pk, duplicate.pk, self.staff, "Duplicate delivery", LATER)
        latest = PurchaseOrder.objects.create(reference="Invoice B", order_date=LATER, supplier=supplier, currency="EUR")
        latest.lines.create(inventory_item=watch, quantity=3, unit_cost=None)
        replaced = PurchaseOrder.objects.create(
            reference="Old order", order_date=LATER, supplier=supplier, currency="USD", superseded=True
        )
        replaced.lines.create(inventory_item=watch, quantity=12, unit_cost=2)

        home = self.client.get(url)
        self.assertEqual([spec.field.name for spec in home.context["cl"].filter_specs], ["supplier"])
        self.assertContains(home, "AliExpress purchases (2)")
        self.assertContains(home, f'href="{items_url}"')
        self.assertContains(home, self.order.reference)
        self.assertNotContains(home, first.reference)
        self.assertEqual(list(home.context["cl"].result_list), [self.order])
        items = self.client.get(items_url)
        self.assertEqual([line.order_id for line in items.context["page"]], [latest.pk, first.pk, first.pk])
        self.assertEqual([line.last_received for line in items.context["page"]], [None, DAY, None])
        self.assertContains(items, "Silver connector")
        self.assertContains(items, "0 USD")
        self.assertContains(items, "Unknown")
        self.assertContains(items, f'href="{reverse("admin:store_purchaseorder_change", args=[latest.pk])}"')
        self.assertNotContains(items, replaced.reference)
        self.assertNotContains(items, self.order.reference)
        self.assertEqual(self.client.get(items_url, {"q": "silver"}).context["page"].paginator.count, 2)
        self.assertEqual(self.client.get(items_url, {"q": "wtb"}).context["page"].paginator.count, 1)
        self.assertContains(self.client.get(items_url, {"q": "absent"}), "No matching purchases.")

        for filters, expected in [
            ({"q": '"Invoice A"'}, [first]),
            ({"supplier__id__exact": supplier.pk}, [latest, first]),
            ({"currency": "EUR"}, [latest]),
        ]:
            with self.subTest(filters=filters):
                filtered = self.client.get(url, filters)
                self.assertEqual(list(filtered.context["cl"].result_list), expected)
                self.assertNotContains(filtered, f'href="{items_url}"')

        reader = get_user_model().objects.create_user(username="buyer", email="buyer@example.invalid", is_staff=True)
        self.client.force_login(reader)
        self.assertEqual(self.client.get(items_url).status_code, 403)
        reader.user_permissions.add(Permission.objects.get(codename="view_purchaseorder"))
        self.assertContains(self.client.get(items_url), "Silver connector")

    def test_changed_excel_review_does_not_duplicate_posted_order_or_merge_aliexpress_rows(self):
        p = refresh_preview(
            workbook(
                [(DAY, "Ali Express", "WTB", 3, 1, 1, 3), (LATER, "Ali Express", "WTB", 2, 3, 1, 6)], {"WTB": 4}
            )
        )
        self.assertEqual(post_preview(p.revision, self.staff), 0)
        rows = list(BoughtHistoryRow.objects.order_by("row_number"))
        data = {"item_no": "WTB", "reference": "Invoice A", "revision": str(p.revision)}
        self.client.post(reverse("admin:bought_review", args=[rows[0].pk]), data)
        stale = self.client.post(reverse("admin:bought_review", args=[rows[1].pk]), data)
        self.assertContains(stale, "preview changed")
        p.refresh_from_db()
        post_preview(p.revision, self.staff)
        self.assertEqual(PurchaseOrder.objects.filter(history_group="Invoice A").get().lines.count(), 1)
        self.assertEqual(StockMovement.objects.get().delta, 1)


class ConcurrentBoughtTests(TransactionTestCase):
    def test_competing_receipts_cannot_both_claim_last_units(self):
        staff = get_user_model().objects.create_user(username="receive", email="receive@example.invalid")
        item = InventoryItem.objects.create(item_no="WTB", quantity=12)
        order = PurchaseOrder.objects.create(
            reference="Partial", order_date=DAY, currency="USD", total_paid_eur=10
        )
        line = order.lines.create(inventory_item=item, quantity=10, unit_cost=1)
        gate = Barrier(2)

        def submit():
            try:
                gate.wait(timeout=10)
                receive(order.pk, DAY, staff, "", uuid4(), {line.pk: 6})
                return True
            except ValidationError:
                return False
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(submit) for _ in range(2)]
            self.assertEqual(sorted(job.result() for job in jobs), [False, True])
        self.assertEqual(StockMovement.objects.get().delta, 6)
