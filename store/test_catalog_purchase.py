from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from customer.models import Address
from store.models import Cart, Category, DeviceModel, Order, Product, ProductItem, Size


class CatalogPurchaseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.category = Category.objects.create(title="Bands", slug="bands", sku="BANDS")
        cls.product = Product.objects.create(
            name="Midnight", sku="BAND-1", category=cls.category, price=Decimal("25"),
            sale_price=Decimal("-1"), stock=99,
        )
        cls.small = Size.objects.create(name="Small")
        cls.large = Size.objects.create(name="Large")
        cls.watch6 = DeviceModel.objects.create(name="Watch 6")
        cls.watch7 = DeviceModel.objects.create(name="Watch 7")
        cls.watch8 = DeviceModel.objects.create(name="Watch 8")
        old = ProductItem.objects.create(product=cls.product, size=cls.small, quantity=0)
        old.device_models.add(cls.watch6)
        cls.available = ProductItem.objects.create(
            product=cls.product, size=cls.small, price_delta=Decimal("4.50"), quantity=3,
        )
        cls.available.device_models.add(cls.watch6, cls.watch7)
        large = ProductItem.objects.create(product=cls.product, size=cls.large, quantity=2)
        large.device_models.add(cls.watch8)

    def add(self, qty=1, *, size="Small", model="Watch 6"):
        return self.client.post(reverse("store:add_to_cart"), {
            "id": self.product.pk, "qty": qty,
            "size": size, "model": model,
        })

    def test_page_and_cart_use_same_purchasable_variant_when_duplicate_is_sold_out(self):
        page = self.client.get(self.product.get_absolute_url())
        self.assertEqual([item for item in page.context["sku_data"] if item["model"] == "Watch 6"],
                         [{"size": "Small", "model": "Watch 6", "delta": 4.50, "qty": 3}])
        self.assertContains(page, "25.00")
        self.assertEqual(self.add(model="Watch 8").status_code, 409)
        self.assertEqual(self.add(model="").status_code, 409)
        self.assertEqual(self.add(qty="unknown").status_code, 400)
        self.assertEqual(self.add(qty=2).status_code, 200)
        self.assertEqual(self.add(qty=2).status_code, 409)
        self.assertEqual(self.add(qty=2, model="Watch 7").status_code, 409)
        line = Cart.objects.get()
        self.assertEqual((line.qty, line.price), (2, Decimal("29.50")))
        update = {"cart_id": line.cart_id, "item_id": line.pk, "qty": 1}
        self.assertEqual(self.client.post(reverse("store:add_to_cart"), update).status_code, 200)
        self.assertEqual(self.client.post(reverse("store:add_to_cart"), update).status_code, 409)
        line.refresh_from_db()
        self.assertEqual((line.qty, line.price, line.sub_total), (3, Decimal("29.50"), Decimal("88.50")))

    def test_checkout_reprices_promotions_and_rejects_stale_stock_before_payment(self):
        Product.objects.filter(pk=self.product.pk).update(promo_type="buy_x_get_y", promo_buy_qty=1, promo_get_qty=1)
        self.assertEqual(self.add(qty=2).status_code, 200)
        ProductItem.objects.filter(pk=self.available.pk).update(price_delta=Decimal("5.50"))
        start = self.client.post(reverse("store:create_order"))
        order = Order.objects.get()
        self.assertRedirects(start, reverse("store:checkout", args=[order.order_id]), fetch_redirect_response=False)
        item = order.order_items.get()
        self.assertEqual((item.price, item.sub_total, order.sub_total), (Decimal("30.50"),) * 3)

        ProductItem.objects.filter(pk=self.available.pk).update(quantity=1)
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
        product_url = self.product.get_absolute_url()
        self.assertContains(shopper.get(product_url), 'class="dn-counter total_cart_items">0</span>')
        csrf = {"X-CSRFToken": shopper.cookies["csrftoken"].value}
        self.assertEqual(shopper.post(add_url, data, headers=csrf).status_code, 200)
        self.assertContains(shopper.get(product_url), 'class="dn-counter total_cart_items is-filled">1</span>')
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
        self.assertContains(shopper.get(product_url), 'class="dn-counter total_cart_items">0</span>')

    def test_weekly_deal_and_product_page_show_the_same_purchase_price(self):
        from django.utils import timezone
        from store.models import BandOfTheWeek

        BandOfTheWeek.objects.create(product=self.product, week_start=timezone.localdate())
        detail = self.client.get(self.product.get_absolute_url())
        weekly = self.client.get(reverse("store:band_of_the_week"))
        self.assertEqual(detail.context["display_sale"], Decimal("12.50"))
        self.assertEqual(weekly.context["display_sale"], detail.context["display_sale"])
        self.assertEqual(self.add().status_code, 200)
        self.assertEqual(Cart.objects.get().price, Decimal("17.00"))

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
            "qty": 1, "unit_price": "24.50", "sub_total": "24.50", "free_units": 0,
        })
        self.assertEqual(result["cart_sub_total"], "24.50")
