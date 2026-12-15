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

    def test_admin_pages_and_manual_new_order_flow(self):
        add = reverse("admin:store_purchaseorder_add")
        response = self.client.post(
            add,
            {
                "supplier": self.supplier.pk,
                "reference": "A12",
                "order_date": DAY,
                "marketplace": "Shop",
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
        self.assertContains(self.client.get(edit), "12.15")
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
        self.assertEqual(order.marketplace, "AliExpress")
        self.assertIsNone(order.total_paid_eur)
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
        self.assertContains(reconcile, f'href="{outgoing}?q=WTB"')
        self.assertContains(reconcile, f'href="{history}?q=WTB"')

    def test_bought_groups_by_supplier_and_opens_individual_filtered_orders(self):
        url = reverse("admin:store_purchaseorder_changelist")
        supplier = Supplier.objects.create(name="AliExpress")
        purchases = [
            PurchaseOrder.objects.create(
                reference=ref, order_date=DAY, supplier=seller, marketplace="AliExpress", currency=currency
            )
            for ref, seller, currency in [
                ("Marketplace order A", supplier, "USD"),
                ("Marketplace order B", supplier, "EUR"),
                ("Known seller order", self.supplier, "USD"),
                ("Unknown seller order", None, "USD"),
            ]
        ]
        page = self.client.get(url)
        groups = {g["name"]: g for g in page.context["cl"].supplier_groups}
        self.assertEqual({name: g["count"] for name, g in groups.items()}, {
            "AliExpress": 2, self.supplier.name: 2, "Unassigned supplier": 1,
        })
        self.assertNotContains(page, self.order.reference)
        self.assertContains(page, f'href="{groups["AliExpress"]["url"]}"')
        self.assertNotContains(page, f'href="{reverse("admin-outgoing")}"')
        group = self.client.get(url + groups["AliExpress"]["url"])
        self.assertEqual(set(group.context["cl"].result_list), set(purchases[:2]))
        self.assertContains(group, purchases[0].reference)
        self.assertContains(group, "Back to supplier groups")
        unassigned = self.client.get(url + groups["Unassigned supplier"]["url"])
        self.assertEqual(list(unassigned.context["cl"].result_list), [purchases[3]])
        self.assertContains(self.client.get(url, {"q": purchases[0].reference}), purchases[0].reference)
        bookmark = self.client.get(url, {"marketplace__iexact": "AliExpress"})
        self.assertEqual(set(bookmark.context["cl"].result_list), set(purchases))
        limited = self.client.get(url, {"currency": "EUR"})
        [euro_group] = limited.context["cl"].supplier_groups
        self.assertEqual(euro_group["count"], 1)
        narrowed_group = self.client.get(url + euro_group["url"])
        self.assertEqual(list(narrowed_group.context["cl"].result_list), [purchases[1]])
        self.assertContains(self.client.get(url, {"version": "replaced"}), "No purchase orders match")

    def test_changed_excel_review_does_not_duplicate_posted_order_or_merge_marketplace_rows(self):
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
