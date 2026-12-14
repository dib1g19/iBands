from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from openpyxl import Workbook
from openpyxl.worksheet.table import Table

from store.inventory import record_packing_codes
from store.inventory_review import inventory_fit, link_exact_matches, listing_review
from store.inventory_import import HEADERS
from store.models import Category, DeviceModel, InventoryShortcut, InventorySnapshot, Order, InventoryItem, Product, ProductVariant, Size, StockMovement
from store.stripe_webhooks import expire_checkout_attempt


class InventoryWorkflowTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_superuser(username="stock", email="stock@example.com", password="x")
        self.client.force_login(self.staff)
        self.category = Category.objects.create(title="HexaBand", slug="hexa", sku="hexa")
        self.item = InventoryItem.objects.create(item_no="BLUE20", quantity=3, description="Blue band", active=True)
        self.product = Product.objects.create(name="Blue", category=self.category, product_no="20402", price=10,
                                              stock=9, inventory_item=self.item)
        self.product.former_codes.create(code="BLUE20-A", was_item_no=True)

    def test_inventory_admin_focuses_on_items_and_preserves_quantity_on_edit(self):
        page = self.client.get(reverse("admin:store_inventory_list"))
        self.assertNotContains(page, "Record stock movement")
        self.assertNotContains(page, "Movement history")
        self.assertContains(page, "Temporary stock")
        self.assertEqual(self.item.temporary_stock, 10)
        edit = reverse("admin:store_inventoryitem_change", args=[self.item.pk])
        self.assertEqual(self.client.post(edit, {"description": "Revised", "quantity": "99"}).status_code, 302)
        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity, 3)

    def test_repeat_import_refreshes_only_excel_fields(self):
        listing = Product.objects.create(product_no="20402S", name="Blue")
        variant = ProductVariant.objects.create(product=listing, size=Size.objects.create(name="22 mm"))
        variant.former_codes.create(code="BLUE22", was_item_no=True)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.xlsx"
            for balance in [100, 8]:
                book = Workbook()
                sheet = book.active
                sheet.title = "Inventory List"
                sheet.append(["200 - Samsung Quick Release"])
                sheet.append(["204 - HexaBand"])
                sheet.append(HEADERS)
                sheet.append(["20402", "BLUE20", "Universal", "HexaBand", "Blue", "20 mm", balance])
                sheet.append(["20402", "BLUE22", "Universal", "HexaBand", "Blue", "22 mm", 2])
                sheet.add_table(Table(displayName="InventoryList", ref="A3:G5"))
                book.save(path)
                if balance == 100:
                    call_command("import_inventory", str(path), snapshot_date=date(2026, 12, 10), dry_run=True)
                    variant.refresh_from_db()
                    self.assertIsNone(variant.inventory_item_id)
                    self.assertFalse(InventoryItem.objects.filter(item_no="BLUE22").exists())
                    self.assertFalse(InventoryShortcut.objects.exists())
                    self.assertFalse(InventorySnapshot.objects.exists())
                call_command("import_inventory", str(path), snapshot_date=date(2026, 12, 10))
        self.item.refresh_from_db()
        self.assertEqual((self.item.quantity, self.item.excel_balance, self.item.active), (3, 8, True))
        self.assertEqual(InventoryItem.objects.count(), 2)
        self.assertEqual(dict(InventoryShortcut.objects.values_list("prefix", "label")), {"2": "Samsung Quick Release", "204": "HexaBand"})
        self.assertEqual(InventorySnapshot.objects.filter(imported_by="", filename="inventory.xlsx").count(), 2)
        staged = InventoryItem.objects.get(item_no="BLUE22")
        variant.refresh_from_db()
        self.assertEqual(variant.inventory_item_id, staged.pk)
        self.assertFalse(staged.active)
        self.assertContains(self.client.get(reverse("admin:store_inventory_list")), "BLUE22")

    def test_cart_with_active_staged_and_unmapped_choices(self):
        staged = InventoryItem.objects.create(item_no="B", quantity=0, excel_balance=100)
        pending = Product.objects.create(product_no="P", name="Pending", category=self.category, stock=2,
                                         inventory_item=staged, price=10)
        pending.former_codes.create(code="P-SKU", was_item_no=True)
        legacy = Product.objects.create(product_no="L", name="Legacy", category=self.category, stock=0, price=10)
        add = reverse("store:add_to_cart")
        for p, qty in [(self.product, 10), (pending, 10), (legacy, 10)]:
            self.assertEqual(self.client.post(add, {"id": p.pk, "qty": qty}).status_code, 200)
        self.assertEqual(self.client.post(add, {"id": pending.pk, "qty": 1}).status_code, 409)
        self.client.post(reverse("store:create_order"))
        order = Order.objects.get()
        record_packing_codes(order)
        self.assertFalse(order.stock_allocations.exists())
        self.assertEqual(order.order_items.get(product=pending).packed_item_no, "B")
        pending.refresh_from_db()
        staged.refresh_from_db()
        self.assertEqual((pending.stock, staged.quantity), (2, 0))

    def test_retries_expiry_and_reopening_keep_original_packing_code_and_balance(self):
        order = Order.objects.create()
        order.order_items.create(product=self.product, qty=10)
        record_packing_codes(order)
        attempt = order.stripe_checkout_attempts.create(session_id="test", currency="eur", amount_minor=3000)
        expire_checkout_attempt(attempt)
        expire_checkout_attempt(attempt)
        Product.objects.filter(pk=self.product.pk).update(inventory_item=InventoryItem.objects.create(item_no="NEW"))
        record_packing_codes(order)
        order.order_status = "canceled"
        order.save(update_fields=["order_status"])
        order.order_status = "received"
        order.save(update_fields=["order_status"])
        self.item.refresh_from_db()
        self.assertEqual(order.order_items.get().packed_item_no, "BLUE20")
        self.assertEqual(self.item.quantity, 3)
        self.assertFalse(order.stock_allocations.exists())

    def test_bundle_checkout_keeps_one_priced_line_and_snapshots_each_packing_item(self):
        back = InventoryItem.objects.create(item_no="APB", quantity=4)
        bundle = Product.objects.create(product_no="50703", name="Both sides", category=self.category, price="1.49", stock=10)
        front_part = bundle.bundle_components.create(item=self.item)
        bundle.bundle_components.create(item=back)
        add = reverse("store:add_to_cart")
        for product, qty in [(bundle, 2), (self.product, 1)]:
            self.assertEqual(self.client.post(add, {"id": product.pk, "qty": qty}).status_code, 200)
        self.client.post(reverse("store:create_order"))
        order = Order.objects.get()
        line = order.order_items.get(product=bundle)
        self.assertEqual(order.order_items.count(), 2)
        self.assertEqual((line.listing_no, line.price, line.sub_total), ("50703", Decimal("1.49"), Decimal("2.98")))
        self.assertEqual((line.packed_item_no, line.packed_components), ("", {"BLUE20": 1, "APB": 1}))
        self.assertEqual(set(line.packing_list.split(", ")), {"2 × BLUE20", "2 × APB"})
        self.assertEqual(order.order_items.get(product=self.product).packed_item_no, "BLUE20")
        front_part.delete()
        for _ in range(2):
            record_packing_codes(order)
        line.refresh_from_db()
        self.assertEqual(line.packed_components, {"BLUE20": 1, "APB": 1})
        self.assertFalse(order.stock_allocations.exists())
        self.assertFalse(StockMovement.objects.exists())
        self.assertEqual(dict(InventoryItem.objects.values_list("item_no", "quantity")), {"BLUE20": 3, "APB": 4})

    def test_bundle_appears_under_its_inventory_items_and_as_linked_in_review(self):
        bundle = Product.objects.create(product_no="50703", name="Both sides")
        bundle.bundle_components.create(item=self.item)
        review = reverse("admin:store_listing_match_review")
        response = self.client.get(review, {"prefix": "50703", "status": "Linked", "q": "BLUE20"})
        self.assertContains(response, "1 × BLUE20")
        self.assertFalse(response.context["page"][0]["can_link"])
        self.assertEqual(self.client.get(review, {"prefix": "50703", "status": "pending"}).context["page"].paginator.count, 0)
        inventory = self.client.get(reverse("admin:store_inventory_list"), {"q": "BLUE20"})
        self.assertContains(inventory, reverse("admin:store_product_change", args=[bundle.pk]))
        self.assertContains(inventory, reverse("admin:store_product_change", args=[self.product.pk]))

    def test_variant_bundles_follow_selected_model_and_keep_the_original_order_packing(self):
        pack = Product.objects.create(product_no="459", name="Five pack", price=15, category=self.category)
        expected = {}
        for model, suffix, qty in [("iPhone 17", "17", 1), ("iPhone 17 Pro", "17P", 2)]:
            variant = pack.items.create()
            variant.former_codes.create(code="OLD" + suffix, was_item_no=True)
            variant.device_models.add(DeviceModel.objects.create(name=model))
            recipe = {"SCREEN" + suffix: 2, "CAM" + suffix: 2, "CASE" + suffix: 1}
            for code, units in recipe.items():
                variant.bundle_components.create(item=InventoryItem.objects.create(item_no=code, quantity=7), quantity=units)
            expected[model] = (qty, recipe)
            self.assertEqual(self.client.post(reverse("store:add_to_cart"), {"id": pack.pk, "model": model, "qty": qty}).status_code, 200)
        self.client.post(reverse("store:create_order"))
        order = Order.objects.get()
        self.assertEqual(order.order_items.count(), 2)
        variant.bundle_components.all().delete()
        record_packing_codes(order)
        for line in order.order_items.all():
            qty, recipe = expected[line.model]
            self.assertEqual((line.listing_no, line.packed_item_no, line.packed_components), ("459", "", recipe))
            self.assertEqual((line.qty, line.sub_total), (qty, 15 * qty))
            self.assertEqual(set(line.packing_list.split(", ")), {f"{qty * n} × {code}" for code, n in recipe.items()})
        self.assertEqual(InventoryItem.objects.filter(quantity=7).count(), 6)
        self.assertFalse(order.stock_allocations.exists())

    def test_matches_include_phones_and_keep_conflicting_sizes_for_review(self):
        self.item.group_no, self.item.color, self.item.size = "20402", "Blue", "20 mm"
        self.item.save()
        p = Product.objects.create(name="Blue", category=self.category, slug="alias", product_no="20402S")
        variant = ProductVariant.objects.create(product=p, size=Size.objects.create(name="22 mm"))
        variant.former_codes.create(code="BLUE20", was_item_no=True)
        Product.objects.create(product_no="40101", name="Case")
        rows = list(listing_review())
        self.assertEqual([r["status"] for r in rows], ["Linked", "Review", "Unmatched"])
        self.assertEqual(rows[1]["candidates"], [self.item])

    def test_staff_packed_listing_with_matching_code_keeps_its_order_line_without_an_item(self):
        box = Product.objects.create(product_no="91001", name="Gift box", category=self.category, price=10,
                                     is_mystery_box=True)
        box.former_codes.create(code="SAMPLE", was_item_no=True)
        InventoryItem.objects.create(group_no="91001", item_no="SAMPLE")
        self.assertEqual(list(listing_review(product_id=box.pk)), [])
        self.assertEqual(link_exact_matches(apply=True), 0)
        url = reverse("admin:store_listing_match_review")
        self.client.post(url, {"product": box.pk, "original_sku": "SAMPLE", "item_no": "SAMPLE"})
        box.refresh_from_db()
        self.assertIsNone(box.inventory_item_id)
        self.client.post(reverse("store:add_to_cart"), {"id": box.pk, "qty": 1, "note": "Silver"})
        self.client.post(reverse("store:create_order"))
        line = Order.objects.get().order_items.get()
        self.assertEqual((line.listing_no, line.packed_item_no, line.packed_components, line.note),
                         ("91001", "", {}, "Silver"))

    def test_exact_watch_choices_link_once_and_keep_packing_and_stock_values(self):
        product = Product.objects.create(product_no="10101", name="Black")
        small = DeviceModel.objects.create(name="Series 10/11/12 42mm")
        large = DeviceModel.objects.create(name="Series 1/2/3 42mm")
        variants = []
        for sku, length, family, watch in [
            ("ASBS", "S/M", "Small", small), ("ASBL", "S/M", "Large", large),
            ("ASBSM", "M/L", "Small", small), ("ASBLM", "M/L", "Large", large),
        ]:
            item = InventoryItem.objects.create(group_no="10101", item_no=sku, make="Apple",
                                              color="Black", size=f"{family} {length}", quantity=2)
            size, _ = Size.objects.get_or_create(name=length)
            v = ProductVariant.objects.create(product=product, size=size, quantity=9)
            v.former_codes.create(code=sku.lower(), was_item_no=True)
            v.device_models.add(watch)
            variants.append((v, item))
        self.assertEqual(link_exact_matches(), 4)
        self.assertFalse(product.items.filter(inventory_item__isnull=False).exists())
        variants[0][0].device_models.add(large)
        self.assertEqual(link_exact_matches(apply=True), 3)
        variants[0][0].device_models.remove(large)
        self.assertEqual(link_exact_matches(product_id=product.pk, apply=True), 1)
        self.assertEqual(link_exact_matches(apply=True), 0)
        for v, item in variants:
            v.refresh_from_db()
            item.refresh_from_db()
            self.assertEqual((v.inventory_item_id, v.previous_item_code, v.quantity, item.quantity),
                             (item.pk, item.item_no.lower(), 9, 2))

    def test_exact_codes_with_conflicts_or_missing_evidence_stay_in_review(self):
        product = Product.objects.create(product_no="10101", name="Black")
        product.former_codes.create(code="ASBS", was_item_no=True)
        item = InventoryItem.objects.create(group_no="10102", item_no="ASBS", color="Blue", make="Apple", size="Small S/M")
        row = next(listing_review(prefix="10101"))
        self.assertEqual(row["status"], "Review")
        for reason in ["Product No.", "Color", "Size"]:
            self.assertIn(reason, row["reason"])
        self.assertEqual(link_exact_matches(apply=True), 0)
        item.group_no, item.color, item.size = product.product_no, "Black", ""
        item.save()
        InventoryItem.objects.create(item_no="asbs", group_no=product.product_no, color="Black")
        self.assertEqual(link_exact_matches(product_id=product.pk, apply=True), 0)
        product.refresh_from_db()
        self.assertIsNone(product.inventory_item_id)

    def test_plus_case_widths_and_different_connector_ends(self):
        for make, inventory, devices, size, expected in [
            ("Samsung", "S24", ["S24 +"], "", False), ("Samsung", "S24+", ["S24 plus"], "", True),
            ("iPhone", "14 plus | 13pm", ["iPhone 13 Pro Max", "iPhone 14 plus"], "", True),
            ("iPhone", "14 plus | 13pm", ["iPhone 13 Pro"], "", False),
            ("Case", "40mm | 41mm", ["Series 4/5/6/SE/SE2/SE3 40mm", "Series 7/8/9 41mm"], "", True),
            ("Apple", "Small M/L", ["Series 10/11/12 42mm"], "S/M", False),
            ("Apple", "Small", ["Series 13 42mm"], "", False),
            ("Connector", "20 -> 22", [], "20mm към 22mm", True),
            ("Connector", "20 -> 22", [], "22mm към 20mm", False),
            ("Samsung", "22mm", [], "2.2mm", False),
        ]:
            with self.subTest(make=make, inventory=inventory, devices=devices, size=size):
                item = InventoryItem(make=make, size=inventory)
                self.assertEqual(inventory_fit(item, devices, size, make in ("Samsung", "iPhone") and bool(devices)), expected)

    def test_luminous_bands_match_the_type_and_color_together(self):
        category = Category.objects.create(title="Silicone band", sku="SIL", slug="silicone")
        product = Product.objects.create(product_no="10110", name="Luminous Green", category=category)
        watch = DeviceModel.objects.create(name="Series 1/2/3 42mm")
        choice = ProductVariant.objects.create(product=product)
        choice.former_codes.create(code="ASLGL", was_item_no=True)
        choice.device_models.add(watch)
        item = InventoryItem.objects.create(group_no="10110", item_no="ASLGL", make="Apple",
                                          item_type="Silicone", color="Green", size="Large")
        self.assertEqual(link_exact_matches(product_id=product.pk), 0)
        item.item_type = "Silicone Luminous"
        item.size = "Small"
        item.save()
        self.assertEqual(link_exact_matches(product_id=product.pk), 0)
        item.size = "Large"
        item.save()
        self.assertEqual(link_exact_matches(apply=True), 1)
        choice.refresh_from_db()
        self.assertEqual(choice.inventory_item_id, item.pk)

    def test_connector_sku_needs_a_documented_conversion_and_preserves_listing_sku(self):
        product = Product.objects.create(product_no="24901G", name="Black")
        choice = ProductVariant.objects.create(product=product, size=Size.objects.create(name="22 mm"))
        choice.former_codes.create(code="B20G", was_item_no=True)
        item = InventoryItem.objects.create(group_no="24901", item_no="B20", make="Samsung", color="Black", size="20mm")
        adapter = InventoryItem.objects.create(item_no="CONNECTOR", make="Connector", item_type="Quickfit", size="22 -> 20")
        self.assertEqual(link_exact_matches(product_id=product.pk), 0)
        adapter.size = "20 -> 22"
        adapter.save()
        conflict = InventoryItem.objects.create(group_no="24902", item_no="B20G", color="Black", size="22mm")
        self.assertEqual(link_exact_matches(apply=True), 0)
        conflict.delete()
        self.assertEqual(link_exact_matches(product_id=product.pk, apply=True), 1)
        choice.refresh_from_db()
        self.assertEqual((choice.previous_item_code, choice.inventory_item_id), ("B20G", item.pk))
        self.assertEqual(link_exact_matches(apply=True), 0)

    def test_apple_adapter_checks_every_watch_family_and_snapfit_keeps_conflicting_codes_for_review(self):
        item = InventoryItem.objects.create(group_no="20402", item_no="SHBL22", make="Samsung", size="22mm", color="Blue")
        product = Product.objects.create(product_no="20402A", name="Blue")
        choice = ProductVariant.objects.create(product=product)
        choice.former_codes.create(code="SHBL22A", was_item_no=True)
        choice.device_models.add(DeviceModel.objects.create(name="Series 1/2/3 42mm"),
                                 DeviceModel.objects.create(name="Series 10/11/12 42mm"))
        InventoryItem.objects.create(item_no="CL", make="Connector", item_type="Apple Watch", size="22 -> 42/44/45/49")
        self.assertEqual(link_exact_matches(product_id=product.pk), 0)
        InventoryItem.objects.create(item_no="CS", make="Connector", item_type="Apple Watch", size="22 -> 38/40/41")
        self.assertEqual(link_exact_matches(product_id=product.pk, apply=True), 1)
        choice.refresh_from_db()
        self.assertEqual(choice.inventory_item_id, item.pk)

        product = Product.objects.create(product_no="20901", name="Black")
        choice = ProductVariant.objects.create(product=product, size=Size.objects.create(name="20mm"))
        choice.former_codes.create(code="SSFBS", was_item_no=True)
        item = InventoryItem.objects.create(group_no="20902", item_no="SSFB20", size="20mm", make="Samsung", color="White")
        self.assertEqual(link_exact_matches(product_id=product.pk), 0)
        item.group_no, item.color = "20901", "Black"
        item.save()
        self.assertEqual(link_exact_matches(product_id=product.pk, apply=True), 1)
        choice.refresh_from_db()
        self.assertEqual(choice.inventory_item_id, item.pk)

    def test_admin_saving_device_models_auto_links_variant(self):
        product = Product.objects.create(product_no="10101", name="Black")
        item = InventoryItem.objects.create(group_no="10101", item_no="ASBS", color="Black", make="Apple", size="Small S/M")
        variant = ProductVariant.objects.create(product=product)
        variant.former_codes.create(code="ASBS", was_item_no=True)
        size = Size.objects.create(name="S/M")
        watch = DeviceModel.objects.create(name="Series 10/11/12 42mm")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("admin:store_productvariant_change", args=[variant.pk]), {
                "product": product.pk, "sku": variant.previous_item_code, "size": size.pk, "device_models": [watch.pk],
                "bundle_components-TOTAL_FORMS": 0, "bundle_components-INITIAL_FORMS": 0,
            })
        self.assertEqual(response.status_code, 302)
        variant.refresh_from_db()
        self.assertEqual(variant.inventory_item_id, item.pk)

    def test_phone_match_requires_every_device_and_allows_linking(self):
        item = InventoryItem.objects.create(group_no="40101", item_no="IP17P", make="iPhone", size="17 pro | 18 pro")
        product = Product.objects.create(product_no="40101", name="Protector")
        variant = ProductVariant.objects.create(product=product, quantity=4)
        variant.former_codes.create(code="IP17P", was_item_no=True)
        device = DeviceModel.objects.create(name="iPhone 17 pro")
        variant.device_models.add(device)
        self.assertEqual(next(listing_review(prefix="4"))["status"], "SKU match")
        wrong = DeviceModel.objects.create(name="iPhone 17 pro max")
        variant.device_models.add(wrong)
        self.assertEqual(next(listing_review(prefix="4"))["status"], "Review")
        variant.device_models.remove(wrong)
        page = self.client.get(reverse("admin:store_listing_match_review"), {"series": "400"})
        self.assertEqual(page.context["page"].paginator.count, 1)
        self.assertContains(page, device.name)
        url = reverse("admin:store_productvariant_change", args=[variant.pk])
        response = self.client.post(url, {"product": product.pk, "sku": variant.previous_item_code, "inventory_item": item.pk,
                                         "quantity": 0, "device_models": [device.pk],
                                         "bundle_components-TOTAL_FORMS": 0, "bundle_components-INITIAL_FORMS": 0})
        self.assertEqual(response.status_code, 302)
        variant.refresh_from_db()
        self.assertEqual((variant.inventory_item_id, variant.quantity), (item.pk, 4))
        self.assertFalse(item.active)

    def test_phone_suggestions_follow_the_verified_family_when_excel_numbers_changed(self):
        product = Product.objects.create(product_no="45301", name="Black")
        sibling = InventoryItem.objects.create(group_no="42101", item_no="ISAB11", make="iPhone", size="11", color="Black")
        target = InventoryItem.objects.create(group_no="42101", item_no="ISAB12", make="iPhone", size="12 | 12 pro", color="Black")
        InventoryItem.objects.create(group_no="45301", item_no="ILB12P", make="iPhone", size="12 pro", color="Black")
        variant = ProductVariant.objects.create(product=product, inventory_item=sibling)
        variant.former_codes.create(code="ISAB11", was_item_no=True)
        variant = ProductVariant.objects.create(product=product)
        variant.former_codes.create(code="ISAB12P", was_item_no=True)
        variant.device_models.add(DeviceModel.objects.create(name="iPhone 12 pro"))
        row = next(r for r in listing_review(prefix="4") if r["variant"] == variant)
        self.assertEqual((row["status"], row["candidates"]), ("Suggested", [target]))

    def test_staff_link_a_suggestion_in_review_and_keep_working_in_the_same_list(self):
        target = InventoryItem.objects.create(group_no="42101", item_no="ISAB12", make="iPhone", size="12 | 12 pro")
        product = Product.objects.create(product_no="42101", name="Silicone Black")
        variant = ProductVariant.objects.create(product=product, quantity=10)
        variant.former_codes.create(code="ISAB12", was_item_no=True)
        variant.device_models.add(DeviceModel.objects.create(name="iPhone 12 pro"))
        url = reverse("admin:store_listing_match_review", query={"prefix": "42", "status": "SKU match"})
        self.assertContains(self.client.get(url), 'data-pick="ISAB12"')
        payload = {"product": product.pk, "variant": variant.pk, "original_sku": "ISAB12", "item_no": "ISAB12"}
        response = self.client.post(url, payload, follow=True)
        self.assertEqual(response.redirect_chain, [(url, 302)])
        self.assertContains(response, "Linked product 42101 to ISAB12")
        self.assertContains(response, "View inventory link")
        self.assertContains(response, "No matching products.")
        self.client.post(url, payload)
        variant.refresh_from_db()
        self.assertEqual((variant.inventory_item_id, variant.quantity), (target.pk, 10))
        self.assertFalse(StockMovement.objects.exists())
        self.assertContains(self.client.get(reverse("admin:store_listing_match_review"), {"status": "Linked", "q": "iPhone 12 pro"}),
                            "Linked")
        self.assertContains(self.client.post(url, {**payload, "item_no": self.item.item_no}, follow=True),
                            "already has a different inventory link")
        variant.refresh_from_db()
        self.assertEqual(variant.inventory_item_id, target.pk)

    def test_review_can_link_standalone_with_missing_sku_and_reject_invalid_submissions(self):
        from django.contrib.auth.models import Permission
        target = InventoryItem.objects.create(item_no="CABLE")
        product = Product.objects.create(product_no="700", name="Cable")
        url = reverse("admin:store_listing_match_review", query={"prefix": "7"})
        payload = {"product": product.pk, "item_no": "CABLE", "original_sku": ""}
        self.assertContains(self.client.post(url, {**payload, "item_no": "unknown"}, follow=True), "Could not identify")
        self.assertEqual(self.client.post(url, payload).status_code, 302)
        product.refresh_from_db()
        self.assertEqual((product.previous_item_code, product.inventory_item_id), (None, target.pk))
        self.staff.is_superuser = False
        self.staff.save()
        self.staff.user_permissions.set(Permission.objects.filter(content_type__app_label="store",
                                                                 codename__in=["view_product", "view_productvariant"]))
        self.assertEqual(self.client.post(url, payload).status_code, 403)
        self.assertNotContains(self.client.get(url), "<button class=\"btn btn-outline-primary btn-sm\">")


class InventoryConcurrencyTests(TransactionTestCase):
    def setUp(self):
        cat = Category.objects.create(title="Bands", slug="bands", sku="bands")
        self.p = Product.objects.create(name="Band", product_no="20402", price=10, category=cat)
        for size in ["20 mm", "22 mm"]:
            stock = InventoryItem.objects.create(item_no=size, quantity=1, active=True)
            ProductVariant.objects.create(product=self.p, inventory_item=stock, size=Size.objects.create(name=size))

    def test_two_checkouts_can_each_buy_ten_without_reserving_stock(self):
        orders = [Order.objects.create(), Order.objects.create()]
        for order in orders:
            order.order_items.create(product=self.p, size="20 mm", qty=10)
        barrier = Barrier(2)

        def buy(order):
            try:
                barrier.wait(timeout=5)
                record_packing_codes(order)
                return True
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(buy, orders), [True, True])
        self.assertEqual(InventoryItem.objects.get(item_no="20 mm").quantity, 1)

    def test_add_to_cart_does_not_wait_for_other_width(self):
        ready, done = Event(), Event()

        def lock_other_width():
            try:
                with transaction.atomic():
                    InventoryItem.objects.select_for_update().get(item_no="22 mm")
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
