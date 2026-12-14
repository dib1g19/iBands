from decimal import Decimal
import re
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from customer.models import Address
from store.models import Cart, Category, DeviceModel, Order, Product, ProductVariant, ProductURLAlias, Size


class CatalogPurchaseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.category = Category.objects.create(title="Bands", slug="bands", sku="BANDS")
        cls.product = Product.objects.create(
            name="Midnight", product_no="BAND-1", category=cls.category, price=Decimal("25"),
            sale_price=Decimal("-1"), stock=99,
        )
        cls.small = Size.objects.create(name="Small")
        cls.large = Size.objects.create(name="Large")
        cls.watch6 = DeviceModel.objects.create(name="Watch 6")
        cls.watch7 = DeviceModel.objects.create(name="Watch 7")
        cls.watch8 = DeviceModel.objects.create(name="Watch 8")
        old = ProductVariant.objects.create(product=cls.product, size=cls.small, quantity=0)
        old.device_models.add(cls.watch6)
        cls.available = ProductVariant.objects.create(
            product=cls.product, size=cls.small, price_delta=Decimal("4.50"), quantity=3,
        )
        cls.available.device_models.add(cls.watch6, cls.watch7)
        large = ProductVariant.objects.create(product=cls.product, size=cls.large, quantity=2)
        large.device_models.add(cls.watch8)

    def add(self, qty=1, *, size="Small", model="Watch 6"):
        return self.client.post(reverse("store:add_to_cart"), {
            "id": self.product.pk, "qty": qty,
            "size": size, "model": model,
        })

    def test_only_model_is_shown_as_text_and_packs_its_item(self):
        from store.inventory import PurchaseOptions, product_variants
        from store.models import InventoryItem

        product = Product.objects.create(name="Black", product_no="32601", category=self.category, price=15)
        physical = InventoryItem.objects.create(item_no="MSB9A")
        variant = ProductVariant.objects.create(product=product, inventory_item=physical)
        variant.device_models.add(self.watch6)
        page = self.client.get(product.get_absolute_url())
        self.assertContains(page, 'type="radio" name="model" value="Watch 6" checked hidden')
        self.assertNotContains(page, '<legend>Модел</legend>')
        self.assertTrue(page.context["can_purchase"])
        self.assertEqual(self.client.post(product.get_absolute_url(), {
            "id": product.pk, "model": "Watch 6", "reviewed_model": "Watch 6", "qty": 1,
        }).status_code, 302)
        self.assertEqual(Cart.objects.get(product=product).model, "Watch 6")
        # Older orders for formerly simple products have no saved model.
        options = PurchaseOptions(product, product_variants().filter(product=product))
        self.assertEqual(options.resolve(None, None).item_no, "MSB9A")
        response = self.client.post(reverse("store:add_to_cart"), {
            "id": product.pk, "model": "Watch 8", "qty": 1,
        })
        self.assertEqual(response.status_code, 409)
        Product.objects.filter(pk=product.pk).update(price=None)
        self.assertEqual(self.client.get(product.get_absolute_url()).status_code, 200)

    def test_page_and_cart_use_same_purchasable_variant_when_duplicate_is_sold_out(self):
        page = self.client.get(self.product.get_absolute_url())
        self.assertEqual([item for item in page.context["sku_data"] if item["model"] == "Watch 6"],
                         [{"size": "Small", "model": "Watch 6", "delta": 4.50, "stock": 10, "qty": 10, "pool": self.available.pk, "fit": ""}])
        self.assertContains(page, "25.00")
        self.assertEqual(self.add(model="Watch 8").status_code, 409)
        self.assertEqual(self.add(model="").status_code, 409)
        self.assertEqual(self.add(qty="unknown").status_code, 400)
        self.assertEqual(self.add(qty=9).status_code, 200)
        self.assertEqual(self.add(qty=2).status_code, 409)
        self.assertEqual(self.add(qty=2, model="Watch 7").status_code, 409)
        line = Cart.objects.get()
        self.assertEqual((line.qty, line.price), (9, Decimal("29.50")))
        update = {"cart_id": line.cart_id, "item_id": line.pk, "qty": 1}
        self.assertEqual(self.client.post(reverse("store:add_to_cart"), update).status_code, 200)
        self.assertEqual(self.client.post(reverse("store:add_to_cart"), update).status_code, 409)
        line.refresh_from_db()
        self.assertEqual((line.qty, line.price, line.sub_total), (10, Decimal("29.50"), Decimal("295.00")))

    def test_discount_badge_matches_the_displayed_variant_prices(self):
        url = self.product.get_absolute_url()
        self.assertNotContains(self.client.get(url), 'class="discount-badge"')
        Product.objects.filter(pk=self.product.pk).update(sale_price=20)
        for selection, expected in (({}, 20), ({"model": "Watch 6", "size": "Small"}, 16)):
            page = self.client.get(url, selection)
            self.assertContains(page, f'<span class="discount-badge">-{expected}%</span>', html=True)
            self.assertEqual({row["discount_percent"] for row in page.context["sku_data"]}, {16, 20})

    def test_cart_count_tracks_units_across_variants_and_removals(self):
        self.assertEqual(self.add().json()["total_cart_items"], 1)
        self.assertEqual(self.add().json()["total_cart_items"], 2)
        self.assertEqual(self.add(qty=2, size="Large", model="Watch 8").json()["total_cart_items"], 4)
        self.assertEqual(self.client.get(self.product.get_absolute_url()).context["total_cart_items"], 4)
        large = Cart.objects.get(size="Large")
        update = self.client.post(reverse("store:add_to_cart"), {"item_id": large.pk, "qty": -1})
        self.assertEqual(update.json()["total_cart_items"], 3)
        for line, remaining in [(large, 2), (Cart.objects.get(size="Small"), 0)]:
            removed = self.client.post(reverse("store:delete_cart_item"), {"item_id": line.pk})
            self.assertEqual(removed.json()["total_cart_items"], remaining)
        self.assertEqual(self.client.get(self.product.get_absolute_url()).context["total_cart_items"], 0)

    def test_device_labels_for_one_variant_share_the_temporary_cart_limit(self):
        self.add(qty=2)
        result = self.add(model="Watch 7").json()
        first = Cart.objects.get(model="Watch 6")
        second = Cart.objects.get(model="Watch 7")
        self.assertEqual(result["lines"][str(first.pk)]["max_qty"], 9)
        self.assertEqual(result["lines"][str(second.pk)]["max_qty"], 8)
        page = self.client.get(reverse("store:cart"))
        self.assertEqual({row.pk: row.max_qty for row in page.context["items"]}, {first.pk: 9, second.pk: 8})
        edit = reverse("store:add_to_cart")
        result = self.client.post(edit, {"item_id": first.pk, "qty": -1}).json()
        self.assertEqual(result["lines"][str(second.pk)]["max_qty"], 9)
        ProductVariant.objects.filter(pk=self.available.pk).update(quantity=1)
        conflict = self.client.post(edit, {"item_id": second.pk, "qty": 9})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["lines"][str(second.pk)]["max_qty"], 9)
        result = self.client.post(reverse("store:delete_cart_item"), {"item_id": first.pk}).json()
        self.assertEqual(result["lines"][str(second.pk)]["max_qty"], 10)

    def test_stored_quantity_change_does_not_change_the_cart_limit(self):
        product = Product.objects.create(name="Cable", product_no="CABLE", category=self.category, stock=3, price=10)
        edit = reverse("store:add_to_cart")
        self.client.post(edit, {"id": product.pk, "qty": 3})
        line = Cart.objects.get()
        Product.objects.filter(pk=product.pk).update(stock=1)
        result = self.client.post(edit, {"item_id": line.pk, "qty": -1}).json()
        self.assertEqual(result["lines"][str(line.pk)]["max_qty"], 10)
        self.assertEqual(result["current_qty"], 2)
        self.assertEqual(result["cart_sub_total"], "20.00")

    def test_old_product_links_resolve_directly_to_current_public_colour_and_keep_selection(self):
        ProductURLAlias.objects.create(path="bands/old-name", product=self.product)
        ProductURLAlias.objects.create(path="old-category/old-name", product=self.product)
        Product.objects.filter(pk=self.product.pk).update(slug="new-colour")
        query = "?model=Watch+6&size=Small"
        target = "/products/bands/new-colour/" + query
        for path in ("bands/old-name", "old-category/old-name"):
            old = f"/products/{path}/" + query
            self.assertRedirects(self.client.get(old), target, status_code=301)
            self.assertRedirects(self.client.head(old), target, status_code=301, fetch_redirect_response=False)
            self.assertRedirects(self.client.post(old), target, status_code=308, fetch_redirect_response=False)
        other = Product(name="Other", category=self.category, slug="old-name")
        with self.assertRaisesMessage(ValidationError, "reserved"):
            other.clean()
        Product.objects.filter(pk=self.product.pk).update(status="disabled")
        self.assertEqual(self.client.get(old).status_code, 404)

    def test_family_heading_and_subtitle_are_shared_only_within_colour_families(self):
        family = Category.objects.filter(pk=self.category.pk)
        family.update(is_color_family=True)
        url = self.product.get_absolute_url()
        fallback = self.client.get(url)
        self.assertContains(fallback, '<header class="pdp-heading"><h1>Bands</h1></header>', html=True)
        self.assertContains(fallback, "<title>Bands | iBands</title>", html=True)
        self.assertNotContains(fallback, 'class="pdp-subtitle"')

        sibling = Product.objects.create(name="Silver", product_no="SILVER", category=self.category)
        family.update(product_heading="Метална каишка за Apple Watch", product_subtitle="С магнитно закопчаване.")
        for product in (self.product, sibling):
            page = self.client.get(product.get_absolute_url())
            self.assertContains(page, "<title>Метална каишка за Apple Watch | iBands</title>", html=True)
            self.assertContains(page, "<h1>Метална каишка за Apple Watch</h1>", html=True)
            self.assertContains(page, '<p class="pdp-subtitle">С магнитно закопчаване.</p>', html=True)

        family.update(is_color_family=False)
        Product.objects.filter(pk=self.product.pk).update(h1_override="Individual heading")
        individual = self.client.get(url)
        self.assertContains(individual, '<header class="pdp-heading"><h1>Individual heading</h1></header>', html=True)
        self.assertContains(individual, "<title>Bands - Midnight</title>", html=True)
        self.assertNotContains(individual, 'class="pdp-subtitle"')

    def test_letter_family_identifies_the_selected_product_on_the_page_and_order(self):
        self.category.is_color_family = True
        self.category.family_option_label = "Буква"
        self.category.family_option_display = "text"
        self.category.save()
        for letter in ("A", "B"):
            option = Product.objects.create(name=letter, product_no=f"PIN-{letter}", category=self.category)
        page = self.client.get(option.get_absolute_url())
        self.assertContains(page, "<h2>Буква <span>B</span></h2>", html=True)
        self.assertContains(page, "<title>Bands – буква B | iBands</title>", html=True)
        for letter in ("A", "B"):
            self.assertRegex(page.content.decode(), rf'aria-label="Буква {letter}"[^>]*>\s*{letter}\s*</a>')
        self.assertEqual(option.selected_product_name, "Bands - Буква B")

    def test_coverage_options_show_product_photos_with_accessible_side_names(self):
        Category.objects.filter(pk=self.category.pk).update(is_color_family=True, family_option_label="Покритие")
        for side, slug in (("Предна страна", "front"), ("Задна страна", "back"), ("Двете страни", "front-and-back")):
            Product.objects.create(name=side, slug=slug, product_no=slug, category=self.category, image=f"images/{slug}.avif")
        options = list(Product.objects.filter(category=self.category).exclude(pk=self.product.pk))
        for selected in options:
            page = self.client.get(selected.get_absolute_url())
            self.assertContains(page, f"<h2>Покритие <span>{selected.name}</span></h2>", html=True)
            for option in options:
                label = f"Покритие {option.name}"
                current = ' aria-current="page"' if selected == option else ""
                self.assertContains(page, (
                    f'<a class="pdp-color" href="{option.get_absolute_url()}" title="{label}" aria-label="{label}"{current}>'
                    f'<img src="{option.image.url}" loading="lazy" width="56" height="56" alt=""></a>'
                ), html=True)
        Category.objects.filter(pk=self.category.pk).update(family_option_display="text")
        page = self.client.get(selected.get_absolute_url())
        for option in options:
            self.assertRegex(page.content.decode(), rf'aria-label="Покритие {option.name}"[^>]*>\s*{option.name}\s*</a>')

    def test_colour_links_require_curated_family_and_public_product(self):
        sibling = Product.objects.create(name="Orange", product_no="ORANGE", category=self.category)
        hidden = Product.objects.create(name="Hidden", product_no="HIDDEN", category=self.category, status="disabled")
        url = self.product.get_absolute_url()
        self.assertFalse(self.client.get(url).context["colorways"])
        Category.objects.filter(pk=self.category.pk).update(is_color_family=True)
        page = self.client.get(url)
        for current in (self.product, sibling):
            with self.subTest(current=current.name):
                rendered = self.client.get(current.get_absolute_url()).content.decode()
                swatches = re.findall(r'<a class="pdp-color" href="([^"]+)"([^>]*)>', rendered)
                self.assertEqual(
                    [(href, 'aria-current="page"' in attrs) for href, attrs in swatches],
                    [(p.get_absolute_url(), p == current) for p in (self.product, sibling)],
                )
        self.assertContains(page, sibling.get_absolute_url())
        self.assertNotContains(page, hidden.get_absolute_url())
        self.assertFalse(page.context["products"])
        ProductVariant.objects.create(product=sibling, size=self.small, quantity=1).device_models.add(self.watch6)
        selection = {"size": "Small", "model": "Watch 6"}
        selected = self.client.get(url, selection)
        self.assertContains(selected, sibling.get_absolute_url() + "?size=Small&amp;model=Watch+6")
        self.assertEqual(self.client.get(sibling.get_absolute_url(), selection).context["selected"]["qty"], 10)

    def test_exact_generation_selects_its_price_fit_and_remaining_shared_stock(self):
        newer = "Series 10 42mm"
        legacy = "Series 1/2/3 42mm"
        DeviceModel.objects.filter(pk=self.watch6.pk).update(name=newer)
        DeviceModel.objects.filter(pk=self.watch8.pk).update(name=legacy)
        ProductVariant.objects.filter(pk=self.available.pk).update(wrist_fit="150–185 mm")
        url = self.product.get_absolute_url()
        self.assertIsNone(self.client.get(url).context["selected"])
        self.assertIsNone(self.client.get(url, {"size": "Large", "model": newer}, follow=True).context["selected"])
        self.assertEqual(self.add(qty=2, model="Watch 7").status_code, 200)
        page = self.client.get(url, {"size": "Small", "model": newer})
        self.assertEqual(page.context["selected"]["qty"], 8)
        self.assertEqual(page.context["selected"]["fit"], "150–185 mm")
        self.assertEqual(page.context["display_price"], Decimal("29.50"))
        older = self.client.get(url, {"size": "Large", "model": legacy})
        self.assertEqual(older.context["selected"]["fit"], "")
        self.assertEqual(older.context["display_price"], Decimal("25"))

    def test_native_form_reviews_then_purchases_the_same_selection(self):
        url = self.product.get_absolute_url()
        fields = {"id": self.product.pk, "size": "Small", "model": "Watch 6", "qty": 2}
        page = self.client.post(url, {**fields, "review": "1"})
        self.assertEqual(page.context["display_price"], Decimal("29.50"))
        self.assertFalse(Cart.objects.exists())
        fields.update(reviewed_size="Small", reviewed_model="Watch 6")
        failure = self.client.post(url, {**fields, "qty": 11})
        self.assertContains(failure, "Недостатъчна наличност.")
        self.assertEqual(failure.context["selected"]["model"], "Watch 6")
        self.assertRedirects(self.client.post(url, fields), reverse("store:cart"), fetch_redirect_response=False)
        self.assertEqual(Cart.objects.get().qty, 2)

    def test_checkout_reprices_promotions_and_rejects_removed_variant_before_payment(self):
        Product.objects.filter(pk=self.product.pk).update(promo_type="buy_x_get_y", promo_buy_qty=1, promo_get_qty=1)
        self.assertEqual(self.add(qty=2).status_code, 200)
        ProductVariant.objects.filter(pk=self.available.pk).update(price_delta=Decimal("5.50"))
        start = self.client.post(reverse("store:create_order"))
        order = Order.objects.get()
        self.assertRedirects(start, reverse("store:checkout", args=[order.order_id]), fetch_redirect_response=False)
        item = order.order_items.get()
        self.assertEqual((item.price, item.sub_total, order.sub_total), (Decimal("30.50"),) * 3)

        ProductVariant.objects.filter(product=self.product, size=self.small).delete()
        self.assertRedirects(self.client.post(reverse("store:create_order")), reverse("store:cart"))
        self.assertEqual(Order.objects.count(), 1)
        order.address = Address.objects.create(
            email="shopper@example.test", phone="0888000000", delivery_method="pickup", city="София",
            address="Магазин",
        )
        order.save(update_fields=["address"])
        with patch("store.views.stripe.checkout.Session.create") as stripe:
            self.assertEqual(self.client.post(reverse("store:stripe_payment", args=[order.order_id])).status_code, 409)
            stripe.assert_not_called()
        self.assertEqual(self.client.post(reverse("store:cod_payment", args=[order.order_id])).status_code, 409)
        order.refresh_from_db()
        self.assertEqual(order.order_status, "initiated")

    def test_storefront_cannot_purchase_published_products_on_a_disabled_path(self):
        Category.objects.filter(pk=self.category.pk).update(status="disabled")
        self.assertEqual(self.add().status_code, 409)
        self.assertFalse(Cart.objects.exists())

    def test_cart_mutations_require_csrf_and_keep_the_session_cart_private(self):
        from django.test import Client

        shopper = Client(enforce_csrf_checks=True)
        add_url = reverse("store:add_to_cart")
        data = {"id": self.product.pk, "qty": 1, "size": "Small", "model": "Watch 6",
                "cart_id": "client-supplied"}
        self.assertEqual(shopper.get(add_url, data).status_code, 405)
        self.assertEqual(shopper.post(add_url, data).status_code, 403)
        shopper.get(self.product.get_absolute_url())
        csrf = {"X-CSRFToken": shopper.cookies["csrftoken"].value}
        self.assertEqual(shopper.post(add_url, data, headers=csrf).status_code, 200)
        line = Cart.objects.get()
        self.assertNotEqual(line.cart_id, "client-supplied")
        other = Client()
        payload = {"cart_id": line.cart_id, "item_id": line.pk, "qty": 1}
        self.assertEqual(other.post(add_url, payload).status_code, 404)
        delete_url = reverse("store:delete_cart_item")
        self.assertEqual(other.post(delete_url, payload).status_code, 404)
        self.assertEqual(shopper.get(delete_url, payload).status_code, 405)
        self.assertEqual(shopper.post(delete_url, payload, headers=csrf).status_code, 200)
        self.assertFalse(Cart.objects.exists())

    def test_weekly_deal_and_product_page_show_the_same_purchase_price(self):
        from django.utils import timezone
        from store.models import BandOfTheWeek

        BandOfTheWeek.objects.create(product=self.product, week_start=timezone.localdate())
        detail = self.client.get(self.product.get_absolute_url())
        weekly = self.client.get(reverse("store:band_of_the_week"))
        self.assertEqual(detail.context["display_sale"], Decimal("12.50"))
        self.assertEqual(weekly.context["display_sale"], detail.context["display_sale"])
        home = self.client.get(reverse("store:index"))
        self.assertContains(home, 'id="band-of-the-week"')
        self.assertEqual(home.context["weekly_prices"]["display_price"], detail.context["display_price"])
        self.assertTrue(home.context["weekly_prices"]["price_varies"])
        self.assertContains(weekly, 'id="purchase"')
        self.assertEqual(self.add().status_code, 200)
        self.assertEqual(Cart.objects.get().price, Decimal("17.00"))

    def test_future_week_is_a_preview_and_home_requires_a_current_deal(self):
        from django.utils import timezone
        from store.models import BandOfTheWeek

        future = BandOfTheWeek.objects.create(product=self.product, week_start=timezone.localdate() + timezone.timedelta(weeks=1))
        self.assertNotContains(self.client.get(reverse("store:index")), 'id="band-of-the-week"')
        preview = self.client.get(reverse("store:band_of_the_week"), {"date": future.week_start.isoformat()})
        self.assertContains(preview, "Очаквайте скоро")
        self.assertNotContains(preview, 'id="purchase"')
        self.assertNotContains(preview, "data-week-end=")

    def test_cart_variant_discount_and_promo_rows_match_after_deleting_a_line(self):
        Product.objects.filter(pk=self.product.pk).update(
            sale_price=Decimal("20"), promo_type="buy_x_get_y", promo_buy_qty=1, promo_get_qty=1,
        )
        self.assertEqual(self.add().status_code, 200)
        self.assertEqual(self.add(model="Watch 7").status_code, 200)
        page = self.client.get(reverse("store:cart"))
        self.assertContains(page, "29.50 €")
        free = Cart.objects.get(sub_total=0)
        paid = Cart.objects.exclude(pk=free.pk).get()
        result = self.client.post(reverse("store:delete_cart_item"), {"item_id": paid.pk}).json()
        self.assertEqual(result["lines"][str(free.pk)], {
            "qty": 1, "max_qty": 10, "unit_price": "24.50", "sub_total": "24.50", "free_units": 0,
        })
        self.assertEqual(result["cart_sub_total"], "24.50")

    def test_connector_and_standalone_each_allow_ten_and_keep_the_same_packing_code(self):
        from store.inventory import record_packing_codes, release_order_stock, validate_order_stock
        from store.models import InventoryItem

        stock = InventoryItem.objects.create(item_no="SHBL20", description="Blue 20 mm", quantity=3, active=True)
        base = Product.objects.create(product_no="20402", name="Quick Release", price=20, category=self.category, inventory_item=stock)
        ProductVariant.objects.filter(pk=self.available.pk).update(inventory_item=stock)
        self.assertEqual(self.add(qty=10).status_code, 200)
        page = self.client.get(base.get_absolute_url())
        self.assertEqual(page.context["selected"]["qty"], 10)
        add_url = reverse("store:add_to_cart")
        self.assertEqual(self.client.post(add_url, {"id": base.pk, "qty": 11}).status_code, 409)
        self.assertEqual(self.client.post(add_url, {"id": base.pk, "qty": 10}).status_code, 200)
        self.client.post(reverse("store:create_order"))
        order = Order.objects.get()
        record_packing_codes(order)
        record_packing_codes(order)
        validate_order_stock(order)
        stock.refresh_from_db()
        self.assertEqual(stock.quantity, 3)
        self.assertFalse(order.stock_allocations.exists())
        self.assertEqual(set(order.order_items.values_list("listing_no", "packed_item_no")),
                         {("BAND-1", "SHBL20"), ("20402", "SHBL20")})
        other = Order.objects.create()
        other.order_items.create(product=base, qty=1)
        record_packing_codes(other)
        self.assertEqual(other.order_items.get().packed_item_no, "SHBL20")
        release_order_stock(order)
        release_order_stock(order)
        stock.refresh_from_db()
        self.assertEqual(stock.quantity, 3)
