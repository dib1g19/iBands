from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from io import BytesIO
from threading import Barrier
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.worksheet.table import Table

from store.inventory import UnavailableSelection, record_packing_codes
from store.models import (
    Category,
    InventoryItem,
    Order,
    OutgoingEntry,
    OutgoingHistoryRow,
    Product,
    StockMovement,
)
from store.outgoing import finish_packing, record_entry, totals
from store.outgoing_import import post_group, reconcile, refresh

DAY = date(2025, 9, 1)
ACTIVE = "2025-01-01T00:00:00+02:00"


def excel():
    book = Workbook()
    book.remove(book.active)
    base = [
        "ORDER DATE",
        "NAME",
        "PHONE",
        "ORDER TYPE",
        "SEND TYPE",
        "ITEM NO",
        "ITEM COST",
        "QTY",
        "TOTAL COST",
        "PAYMENT DATE",
        "NOTES",
    ]
    for title, table, headers, rows in [
        (
            "Sales Report",
            "SalesReport",
            base + ["NET COST", "DELIVERY", "TAX"],
            [
                [DAY, "Test", None, "OLX", "Speedy", "A", 10, 2, 19, None, None, 17, 2, 0.05],
                [DAY, "Test", None, "OLX", "Speedy", "B", 5, 1, 5, None, None, 5, 0, 0],
            ],
        ),
        ("B2B Report", "B2BReport", base, [[DAY, "Shop", None, "OLX", None, "A", 3, 1, 3, None, None]]),
        (
            "Free Sample Report",
            "FreeSampleReport",
            ["ORDER DATE", "NAME", "ORDER TYPE", "ITEM NO", "QTY", "Notes"],
            [
                [DAY, "Stock Correction", "Connectors", "B", -2, None],
                [DAY, "Tester", "Free Sample", "A", 1, None],
                [DAY, "Stock Correction", "Check", "B", 0, None],
            ],
        ),
        (
            "Inventory List",
            "InventoryList",
            ["ITEM NO", "STOCK", "BOUGHT", "SOLD", "B2B", "FREE"],
            [["A", 6, 10, 2, 1, 1], ["B", 11, 10, 1, 0, -2]],
        ),
    ]:
        sheet = book.create_sheet(title)
        sheet.append(headers)
        for row in rows:
            sheet.append(row)
        sheet.add_table(Table(displayName=table, ref=sheet.dimensions))
    out = BytesIO()
    book.save(out)
    out.seek(0)
    out.name = "Inventory Main.xlsx"
    out.size = len(out.getvalue())
    return out


class OutgoingTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_superuser(
            username="rep", email="rep@example.invalid", password="x"
        )
        self.client.force_login(self.staff)
        self.a = InventoryItem.objects.create(item_no="A")
        self.b = InventoryItem.objects.create(item_no="B")
        self.fields = {
            "effective_date": DAY,
            "channel": "OLX",
            "fee_percent": Decimal(5),
            "delivery_expense": Decimal(2),
        }
        category = Category.objects.create(title="Cat", slug="cat", sku="cat")
        self.product = Product.objects.create(name="Pack", category=category, product_no="50703", price=10)

    def test_staff_two_item_sale_payment_and_separate_refund(self):
        url = reverse("outgoing-new")
        data = {
            "key": str(uuid4()),
            "effective_date": DAY,
            "channel": "OLX",
            "customer": "Buyer",
            "delivery_expense": "2",
            "fee_percent": "5",
            "form-TOTAL_FORMS": "2",
            "form-INITIAL_FORMS": "0",
            "form-0-item_no": "A",
            "form-0-quantity": "2",
            "form-0-price": "10",
            "form-1-item_no": "B",
            "form-1-quantity": "1",
            "form-1-price": "5",
        }
        for _ in range(2):
            self.assertEqual(self.client.post(url, data).status_code, 302)
        entry = OutgoingEntry.objects.get()
        self.assertEqual(totals(entry)["net"], Decimal("21.75"))
        detail = reverse("outgoing-detail", args=[entry.pk])
        self.assertContains(self.client.get(detail), "21.75")
        self.assertContains(self.client.get(reverse("admin-outgoing"), {"q": "B"}), "Buyer")
        self.client.post(detail, {"action": "paid", "payment_date": DAY})
        entry.refresh_from_db()
        self.assertEqual(entry.payment_date, DAY)
        ret = record_entry(
            "return", {"effective_date": DAY}, [(None, 0, Decimal(10))], uuid4(), self.staff, entry
        )
        self.assertEqual(totals(ret)["net"], -10)
        self.assertFalse(StockMovement.objects.filter(outgoing_line__entry=ret).exists())
        record_entry("return", {"effective_date": DAY}, [(self.b, 1, None)], uuid4(), self.staff, entry)
        with self.assertRaises(ValidationError):
            record_entry("return", {"effective_date": DAY}, [(self.b, 1, None)], uuid4(), self.staff, entry)
        with self.assertRaises(ValidationError):
            record_entry(
                "return", {"effective_date": DAY}, [(None, 0, Decimal(16))], uuid4(), self.staff, entry
            )
        data["form-0-price"] = "12"
        self.assertContains(self.client.post(url, data), "different details")

    def test_b2b_samples_and_signed_corrections(self):
        entry = record_entry(
            "b2b",
            {**self.fields, "customer": "Shop"},
            [(self.a, 2, Decimal(5)), (self.b, 3, Decimal(3))],
            uuid4(),
            self.staff,
        )
        self.assertIsNone(entry.payment_date)
        record_entry(
            "sample",
            {"effective_date": DAY, "customer": "Reviewer"},
            [(self.b, 1, None)],
            uuid4(),
            self.staff,
        )
        record_entry(
            "correction",
            {"effective_date": DAY, "notes": "Recount"},
            [(self.b, 2, None)],
            uuid4(),
            self.staff,
        )
        self.assertEqual(
            list(StockMovement.objects.order_by("pk").values_list("delta", flat=True)), [-2, -3, -1, 2]
        )

    def test_excel_review_post_repeat_and_reconcile(self):
        for item in (self.a, self.b):
            StockMovement.objects.create(
                kind="receipt", item=item, delta=10, reference=uuid4(), effective_date=DAY, staff=self.staff
            )
        from types import SimpleNamespace

        from store.outgoing_import import correction_ref

        correction = StockMovement.objects.create(
            kind="correction",
            item=self.b,
            delta=2,
            effective_date=DAY,
            staff=self.staff,
            reference=correction_ref(
                {"day": DAY, "row": SimpleNamespace(original={"ORDER TYPE": "Connectors", "ITEM NO": "B"})}
            ),
        )
        preview = refresh(excel())
        self.assertEqual(OutgoingHistoryRow.objects.count(), 6)
        for key in list(OutgoingHistoryRow.objects.values_list("group_key", flat=True).distinct()):
            ids = list(OutgoingHistoryRow.objects.filter(group_key=key).values_list("pk", flat=True))
            post_group(key, ids, preview.revision, self.staff)
            post_group(key, ids, preview.revision, self.staff)
        correction.refresh_from_db()
        self.assertIsNotNone(correction.outgoing_line_id)
        preview = refresh(excel())
        diffs, months, pending = reconcile(preview)
        self.assertEqual((diffs, pending), ([], 0))
        self.assertTrue(all(not r[-1] for r in months))
        self.assertEqual(OutgoingEntry.objects.count(), 5)
        for name in ("outgoing-history", "outgoing-comparison"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200)
        self.assertEqual(self.client.get(reverse("outgoing-group", args=[key])).status_code, 200)

    @override_settings(OUTGOING_CUTOVER_AT=ACTIVE)
    def test_web_bundle_mystery_cancel_reopen_and_pickup(self):
        for item in (self.a, self.b):
            StockMovement.objects.create(
                kind="receipt", item=item, delta=6, reference=uuid4(), staff=self.staff
            )
        order = Order.objects.create(
            sub_total=20, total=20, payment_method="cash_on_delivery", payment_status="cash_on_delivery"
        )
        order.order_items.create(
            product=self.product,
            qty=2,
            price=10,
            sub_total=20,
            listing_no="50703",
            packed_components={"A": 1, "B": 2},
        )
        mystery = order.order_items.create(product=self.product, qty=1, price=0, sub_total=0, listing_no="M")
        for _ in range(2):
            order.order_status = "received"
            order.save(update_fields=["order_status"])
        entry = order.outgoing_entry
        self.assertEqual(entry.lines.count(), 2)
        self.assertFalse(order.stock_allocations.exists())
        self.assertIsNone(entry.payment_date)
        self.assertEqual(totals(entry)["goods"], 20)
        line = entry.lines.get(order_line=mystery)
        for _ in range(2):
            finish_packing(entry.pk, line.pk, [(self.a, 1)], self.staff)
        order._skip_order_email = True
        for status in ("canceled", "canceled", "received", "received", "shipped", "canceled"):
            order.order_status = status
            order.save(update_fields=["order_status"])
        entry.refresh_from_db()
        self.assertTrue(entry.handed_over)
        self.assertFalse(entry.canceled)
        self.assertEqual(
            sum(
                StockMovement.objects.filter(outgoing_line__entry=entry, item=self.a).values_list(
                    "delta", flat=True
                )
            ),
            -3,
        )
        self.assertEqual(
            sum(
                StockMovement.objects.filter(outgoing_line__entry=entry, item=self.b).values_list(
                    "delta", flat=True
                )
            ),
            -4,
        )

    @override_settings(OUTGOING_CUTOVER_AT=ACTIVE)
    def test_card_hold_expiry_and_paid_confirmation_retries(self):
        from customer.models import Address
        from store.inventory import record_packing_codes
        from store.outgoing import available
        from store.stripe_webhooks import expire_checkout_attempt
        from store.views import confirm_paid_session

        StockMovement.objects.create(
            kind="receipt", item=self.a, delta=1, reference=uuid4(), staff=self.staff
        )
        self.product.inventory_item = self.a
        self.product.save()
        addr = Address.objects.create(
            name="Buyer",
            email="buyer@example.invalid",
            phone="0888000000",
            delivery_method="pickup",
            city="София",
            address="Магазин",
        )
        order = Order.objects.create(sub_total=10, total=10, address=addr, payment_method="card")
        order.order_items.create(
            product=self.product, listing_no="50703", packed_item_no="A", qty=1, price=10, sub_total=10
        )
        record_packing_codes(order)
        attempt = order.stripe_checkout_attempts.create(session_id="test1", amount_minor=1000, currency="eur")
        self.assertEqual(available([self.a.pk])[self.a.pk], 0)
        with self.assertRaises(ValidationError):
            record_entry("sale", self.fields, [(self.a, 1, Decimal(10))], uuid4(), self.staff)
        expire_checkout_attempt(attempt)
        expire_checkout_attempt(attempt)
        self.assertEqual(available([self.a.pk])[self.a.pk], 1)
        record_packing_codes(order)
        attempt = order.stripe_checkout_attempts.create(session_id="test2", amount_minor=1000, currency="eur")
        session = {
            "id": "test2",
            "client_reference_id": str(order.pk),
            "payment_intent": "pi_test",
            "mode": "payment",
            "payment_status": "paid",
            "amount_total": 1000,
            "currency": "eur",
        }
        self.assertTrue(confirm_paid_session(order, attempt, session)[0])
        self.assertFalse(confirm_paid_session(order, attempt, session)[0])
        self.assertEqual(available([self.a.pk])[self.a.pk], 0)
        self.assertEqual(OutgoingEntry.objects.count(), 1)
        self.assertFalse(order.stock_allocations.exists())

    def test_preview_changed_row_requires_explicit_withdrawal(self):
        from store.outgoing_import import withdraw_removed

        preview = refresh(excel())
        original = OutgoingHistoryRow.objects.filter(sheet="Sales Report").first()
        key = original.group_key
        ids = list(OutgoingHistoryRow.objects.filter(group_key=key).values_list("pk", flat=True))
        post_group(key, ids, preview.revision, self.staff)
        original.present = False
        original.save(update_fields=["present"])
        original.refresh_from_db()
        entry = original.line.entry
        withdraw_removed(original, self.staff, "Corrected in workbook")
        entry.refresh_from_db()
        self.assertTrue(entry.canceled)
        self.assertFalse(OutgoingHistoryRow.objects.filter(group_key=key, line__isnull=False).exists())
        self.assertEqual(sum(StockMovement.objects.values_list("delta", flat=True)), 0)

    def test_temporary_checkout_never_posts(self):
        order = Order.objects.create()
        order.order_items.create(product=self.product, qty=1, packed_item_no="A")
        order.order_status = "received"
        order.save(update_fields=["order_status"])
        self.assertFalse(OutgoingEntry.objects.exists())


@override_settings(OUTGOING_CUTOVER_AT=ACTIVE)
class LastItemTest(TransactionTestCase):
    def test_two_confirmations_compete_for_one_physical_item(self):
        item = InventoryItem.objects.create(item_no="LAST")
        StockMovement.objects.create(item=item, kind="receipt", delta=1, reference=uuid4())
        barrier = Barrier(2)
        category = Category.objects.create(title="Competition", slug="competition", sku="competition")
        orders = []
        for i in range(2):
            p = Product.objects.create(
                name=str(i),
                product_no=str(i),
                price=10,
                inventory_item=item,
                category=category,
                status="published",
            )
            order = Order.objects.create(sub_total=10, total=10)
            order.order_items.create(
                product=p, listing_no=p.product_no, packed_item_no="LAST", price=10, sub_total=10, qty=1
            )
            orders.append(order.pk)

        def confirm(pk):
            try:
                barrier.wait(timeout=5)
                with transaction.atomic():
                    order = Order.objects.select_for_update().get(pk=pk)
                    record_packing_codes(order)
                    order.payment_status = "paid"
                    order.order_status = "received"
                    order.save()
                return True
            except UnavailableSelection:
                return False
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(confirm, orders)), [False, True])
        self.assertEqual(OutgoingEntry.objects.count(), 1)
        self.assertEqual(OutgoingEntry.objects.get().payment_date, timezone.localdate())


class OutgoingPermissions(TestCase):
    def test_stock_history_permission_alone_does_not_expose_sale_contacts(self):
        from django.contrib.auth.models import Permission

        reader = get_user_model().objects.create_user("reader", email="reader@example.invalid", is_staff=True)
        reader.user_permissions.add(Permission.objects.get(codename="view_stockmovement"))
        self.client.force_login(reader)
        self.assertEqual(self.client.get(reverse("outgoing-history")).status_code, 403)
        self.assertEqual(self.client.get(reverse("outgoing-new")).status_code, 403)
