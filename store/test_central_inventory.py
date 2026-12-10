from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from openpyxl import Workbook
from openpyxl.worksheet.table import Table

from store.inventory import UnavailableSelection, allocate_order_stock
from store.inventory_review import listing_review
from store.management.commands.import_inventory import HEADERS
from store.models import Category, DeviceModel, Order, PhysicalItem, Product, ProductItem, Size, StockMovement
from store.stripe_webhooks import expire_checkout_attempt


class InventoryWorkflowTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_superuser(username="stock", email="stock@example.com", password="x")
        self.client.force_login(self.staff)
        self.category = Category.objects.create(title="HexaBand", slug="hexa", sku="hexa")
        self.item = PhysicalItem.objects.create(item_no="BLUE20", quantity=3, description="Blue band", active=True)
        self.product = Product.objects.create(name="Blue", category=self.category, product_no="20402", price=10,
                                              stock=9, physical_item=self.item, item_no="BLUE20-A")

    def movement(self, kind, delta, **extra):
        data = {"item": self.item.pk, "kind": kind, "delta": delta, "reason": "Counter entry",
                "reference": str(uuid4()), **extra}
        return self.client.post(reverse("admin:store_stockmovement_add"), data)

    def test_staff_adjustments_are_signed_audited_and_cannot_replay_or_overwrite_a_sale(self):
        token = str(uuid4())
        self.assertEqual(self.movement("sale", -1, reference=token).status_code, 302)
        self.assertEqual(self.movement("sale", -1, reference=token).status_code, 200)
        self.assertEqual(self.movement("b2b", 1).status_code, 200)
        self.assertEqual(self.movement("sample", -3).status_code, 200)
        self.assertEqual(self.movement("receipt", 2).status_code, 302)
        edit = reverse("admin:store_physicalitem_change", args=[self.item.pk])
        self.assertEqual(self.client.post(edit, {"description": "Revised", "quantity": "3"}).status_code, 302)
        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity, 4)
        self.assertEqual(list(StockMovement.objects.order_by("pk").values_list("staff_id", "delta")),
                         [(self.staff.pk, -1), (self.staff.pk, 2)])

    def test_repeat_import_refreshes_only_excel_fields_then_activation_switches_all_links(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.xlsx"
            for balance in [100, 8]:
                book = Workbook()
                sheet = book.active
                sheet.title = "Inventory List"
                sheet.append(HEADERS)
                sheet.append(["20402", "BLUE20", "Universal", "HexaBand", "Blue", "20 mm", balance])
                sheet.append(["20402", "BLUE22", "Universal", "HexaBand", "Blue", "22 mm", 2])
                sheet.add_table(Table(displayName="InventoryList", ref="A1:G3"))
                book.save(path)
                call_command("import_inventory", str(path), snapshot_date=date(2026, 12, 10))
        self.item.refresh_from_db()
        self.assertEqual((self.item.quantity, self.item.excel_balance, self.item.active), (3, 8, True))
        self.assertEqual(PhysicalItem.objects.count(), 2)
        staged = PhysicalItem.objects.get(item_no="BLUE22")
        self.assertFalse(staged.active)
        self.assertContains(self.client.get(reverse("admin:store_inventory_list")), "BLUE22")
        for code in ["20403", "20403A"]:
            Product.objects.create(name=code, product_no=code, stock=7, price=10,
                                   category=self.category, physical_item=staged)
        self.item = staged
        self.assertEqual(self.movement("opening", 2).status_code, 200)
        self.assertEqual(self.movement("opening", 2, reconciled="on").status_code, 302)
        self.assertEqual(self.movement("opening", 2, reconciled="on").status_code, 200)
        staged.refresh_from_db()
        self.assertTrue(staged.active)
        self.assertEqual(staged.quantity, 2)
        self.assertEqual(sum(r["status"] == "Active" for r in listing_review()), 3)

    def test_cart_with_active_staged_and_unmapped_choices(self):
        staged = PhysicalItem.objects.create(item_no="B", quantity=0, excel_balance=100)
        pending = Product.objects.create(product_no="P", name="Pending", category=self.category, stock=2,
                                         physical_item=staged, price=10, item_no="P-SKU")
        legacy = Product.objects.create(product_no="L", name="Legacy", category=self.category, stock=1, price=10)
        add = reverse("store:add_to_cart")
        for p, qty in [(self.product, 2), (pending, 2), (legacy, 1)]:
            self.assertEqual(self.client.post(add, {"id": p.pk, "qty": qty}).status_code, 200)
        self.assertEqual(self.client.post(add, {"id": pending.pk, "qty": 1}).status_code, 409)
        self.client.post(reverse("store:create_order"))
        order = Order.objects.get()
        allocate_order_stock(order)
        self.assertEqual(list(order.stock_allocations.values_list("item_id", "quantity")), [(self.item.pk, 2)])
        pending.refresh_from_db()
        staged.refresh_from_db()
        self.assertEqual((pending.stock, staged.quantity), (2, 0))

    def test_reopening_or_expiry_reserves_and_releases_only_once(self):
        order = Order.objects.create()
        order.order_items.create(product=self.product, qty=3)
        allocate_order_stock(order)
        attempt = order.stripe_checkout_attempts.create(session_id="test", currency="eur", amount_minor=3000)
        expire_checkout_attempt(attempt)
        expire_checkout_attempt(attempt)
        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity, 3)
        allocate_order_stock(order)
        order.order_status = "canceled"
        order.save(update_fields=["order_status"])
        self.assertEqual(self.movement("sale", -1).status_code, 302)
        order.order_status = "received"
        with self.assertRaises(UnavailableSelection):
            order.save(update_fields=["order_status"])
        order.refresh_from_db()
        self.assertEqual(order.order_status, "canceled")
        self.assertEqual(self.movement("receipt", 1).status_code, 302)
        order.order_status = "received"
        order.save(update_fields=["order_status"])
        self.item.refresh_from_db()
        self.assertEqual((self.item.quantity, order.stock_allocations.get().quantity), (0, 3))

    def test_matches_include_phones_and_keep_conflicting_sizes_for_review(self):
        self.item.group_no, self.item.color, self.item.size = "20402", "Blue", "20 mm"
        self.item.save()
        p = Product.objects.create(name="Blue", category=self.category, slug="alias", product_no="20402S")
        ProductItem.objects.create(product=p, sku="BLUE20", size=Size.objects.create(name="22 mm"))
        Product.objects.create(product_no="40101", name="Case")
        rows = list(listing_review())
        self.assertEqual([r["status"] for r in rows], ["Active", "Review", "Unmatched"])
        self.assertEqual(rows[1]["candidates"], [self.item])

    def test_phone_match_requires_every_device_and_allows_staging_and_activation(self):
        item = PhysicalItem.objects.create(group_no="40101", item_no="IP17P", make="iPhone", size="17 pro | 18 pro")
        product = Product.objects.create(product_no="40101", name="Protector")
        variant = ProductItem.objects.create(product=product, sku="IP17P")
        device = DeviceModel.objects.create(name="iPhone 17 pro")
        variant.device_models.add(device)
        self.assertEqual(next(listing_review(prefix="4"))["status"], "SKU match")
        wrong = DeviceModel.objects.create(name="iPhone 17 pro max")
        variant.device_models.add(wrong)
        self.assertEqual(next(listing_review(prefix="4"))["status"], "Review")
        variant.device_models.remove(wrong)
        page = self.client.get(reverse("admin:store_inventory_list"), {"view": "review", "series": "400"})
        self.assertEqual(page.context["page"].paginator.count, 1)
        self.assertContains(page, device.name)
        url = reverse("admin:store_productitem_change", args=[variant.pk])
        response = self.client.post(url, {"product": product.pk, "sku": variant.sku, "physical_item": item.pk,
                                         "quantity": 0, "device_models": [device.pk]})
        self.assertEqual(response.status_code, 302)
        variant.refresh_from_db()
        self.assertEqual(variant.physical_item_id, item.pk)
        self.item = item
        self.assertEqual(self.movement("opening", 3, reconciled="on").status_code, 302)

    def test_phone_suggestions_follow_the_verified_family_when_excel_numbers_changed(self):
        product = Product.objects.create(product_no="45301", name="Black")
        sibling = PhysicalItem.objects.create(group_no="42101", item_no="ISAB11", make="iPhone", size="11", color="Black")
        target = PhysicalItem.objects.create(group_no="42101", item_no="ISAB12", make="iPhone", size="12 | 12 pro", color="Black")
        PhysicalItem.objects.create(group_no="45301", item_no="ILB12P", make="iPhone", size="12 pro", color="Black")
        ProductItem.objects.create(product=product, sku="ISAB11", physical_item=sibling)
        variant = ProductItem.objects.create(product=product, sku="ISAB12P")
        variant.device_models.add(DeviceModel.objects.create(name="iPhone 12 pro"))
        row = next(r for r in listing_review(prefix="4") if r["variant"] == variant)
        self.assertEqual((row["status"], row["candidates"]), ("Suggested", [target]))

    def test_staff_link_a_suggestion_in_review_and_keep_working_in_the_same_list(self):
        target = PhysicalItem.objects.create(group_no="42101", item_no="ISAB12", make="iPhone", size="12 | 12 pro")
        product = Product.objects.create(product_no="42101", name="Silicone Black")
        variant = ProductItem.objects.create(product=product, sku="ISAB12", quantity=10)
        variant.device_models.add(DeviceModel.objects.create(name="iPhone 12 pro"))
        url = reverse("admin:store_inventory_list", query={"view": "review", "prefix": "42", "status": "SKU match"})
        self.assertContains(self.client.get(url), "Link ISAB12")
        payload = {"product": product.pk, "variant": variant.pk, "original_sku": "ISAB12", "item_no": "ISAB12"}
        response = self.client.post(url, payload, follow=True)
        self.assertEqual(response.redirect_chain, [(url, 302)])
        self.assertContains(response, "Linked ISAB12 to ISAB12")
        self.assertContains(response, "View linked choice")
        self.assertContains(response, "No matching listings.")
        self.client.post(url, payload)
        variant.refresh_from_db()
        self.assertEqual((variant.physical_item_id, variant.quantity), (target.pk, 10))
        self.assertFalse(StockMovement.objects.exists())
        self.assertContains(self.client.get(reverse("admin:store_inventory_list"), {"view": "review", "q": "iPhone 12 pro"}),
                            "Linked · listing stock")
        self.assertContains(self.client.post(url, {**payload, "item_no": self.item.item_no}, follow=True),
                            "already has a different inventory link")
        variant.refresh_from_db()
        self.assertEqual(variant.physical_item_id, target.pk)

    def test_review_can_link_standalone_with_missing_sku_and_reject_invalid_submissions(self):
        from django.contrib.auth.models import Permission
        target = PhysicalItem.objects.create(item_no="CABLE")
        product = Product.objects.create(product_no="700", name="Cable")
        url = reverse("admin:store_inventory_list", query={"view": "review", "prefix": "7"})
        payload = {"product": product.pk, "item_no": "CABLE", "original_sku": ""}
        self.assertContains(self.client.post(url, payload, follow=True), "Enter a unique Listing SKU")
        self.assertContains(self.client.post(url, {**payload, "item_no": "unknown"}, follow=True), "Could not identify")
        self.assertEqual(self.client.post(url, {**payload, "listing_sku": "WEB-7"}).status_code, 302)
        product.refresh_from_db()
        self.assertEqual((product.item_no, product.physical_item_id), ("WEB-7", target.pk))
        self.staff.is_superuser = False
        self.staff.save()
        self.staff.user_permissions.set(Permission.objects.filter(content_type__app_label="store",
                                                                 codename__in=["view_product", "view_productitem"]))
        self.assertEqual(self.client.post(url, payload).status_code, 403)
        self.assertNotContains(self.client.get(url), "<button class=\"btn btn-outline-primary btn-sm\">")


class InventoryConcurrencyTests(TransactionTestCase):
    def setUp(self):
        cat = Category.objects.create(title="Bands", slug="bands", sku="bands")
        self.p = Product.objects.create(name="Band", product_no="20402", price=10, category=cat)
        for size in ["20 mm", "22 mm"]:
            stock = PhysicalItem.objects.create(item_no=size, quantity=1, active=True)
            ProductItem.objects.create(product=self.p, physical_item=stock, size=Size.objects.create(name=size))

    def test_two_checkouts_compete_for_last_band(self):
        orders = [Order.objects.create(), Order.objects.create()]
        for order in orders:
            order.order_items.create(product=self.p, size="20 mm", qty=1)
        barrier = Barrier(2)

        def buy(order):
            try:
                barrier.wait(timeout=5)
                allocate_order_stock(order)
                return True
            except UnavailableSelection:
                return False
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(buy, orders), [True, False])
        self.assertEqual(PhysicalItem.objects.get(item_no="20 mm").quantity, 0)

    def test_add_to_cart_does_not_wait_for_other_width(self):
        ready, done = Event(), Event()

        def lock_other_width():
            try:
                with transaction.atomic():
                    PhysicalItem.objects.select_for_update().get(item_no="22 mm")
                    ready.set()
                    done.wait(timeout=5)
            finally:
                connections.close_all()

        with ThreadPoolExecutor() as pool:
            future = pool.submit(lock_other_width)
            try:
                self.assertTrue(ready.wait(timeout=5))
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout='500ms'")
                    response = self.client.post(reverse("store:add_to_cart"), {"id": self.p.pk, "qty": 1, "size": "20 mm"})
                    self.assertEqual(response.status_code, 200)
            finally:
                done.set()
                future.result()

    def test_staff_sale_and_checkout_cannot_spend_the_same_unit(self):
        item = PhysicalItem.objects.get(item_no="20 mm")
        order = Order.objects.create()
        order.order_items.create(product=self.p, size="20 mm", qty=1)
        staff = get_user_model().objects.create_superuser(username="counter", email="counter@example.com", password="x")
        self.client.force_login(staff)
        barrier = Barrier(2)

        def website_sale():
            try:
                barrier.wait(timeout=5)
                allocate_order_stock(order)
                return True
            except UnavailableSelection:
                return False
            finally:
                connections.close_all()

        with ThreadPoolExecutor() as pool:
            checkout = pool.submit(website_sale)
            barrier.wait(timeout=5)
            response = self.client.post(reverse("admin:store_stockmovement_add"), {
                "item": item.pk, "kind": "sale", "delta": -1, "reason": "Counter sale", "reference": str(uuid4()),
            })
            self.assertEqual(int(checkout.result()) + int(response.status_code == 302), 1)
        item.refresh_from_db()
        self.assertEqual(item.quantity, 0)
