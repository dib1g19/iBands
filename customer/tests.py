from decimal import Decimal

from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse

from customer.models import Wishlist
from store.models import Cart, Category, Color, ColorGroup, Coupon, Order, OrderItem, Product
from store.templatetags.pricing import dual_price


class OrderPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.buyer = get_user_model().objects.create_user(
            email="details@example.com", username="details", password="secret",
        )
        cls.order = Order.objects.create(customer=cls.buyer)
        cls.detail_url = reverse("customer:order_detail", args=[cls.order.order_id])
        cls.method_url = reverse("store:set_payment_method", args=[cls.order.order_id])

    def setUp(self):
        self.client.force_login(self.buyer)

    def test_selected_colourway_has_the_same_label_in_shopping_and_order_history(self):
        family = Category.objects.create(title="Milanese Loop", slug="milanese", is_color_family=True)
        band = Product.objects.create(name="Black", product_no="MIL-BLACK", category=family, price=20, stock=5)
        self.assertEqual(band.selected_product_name, "Milanese Loop - Black")
        group = ColorGroup.objects.create(name_bg="Черна", name_en="Black", hex_code="#000000")
        band.colors.add(Color.objects.create(group=group, name_bg="Черна", name_en="Black", hex_code="#000000"))
        label = "Milanese Loop - Черна"
        session = self.client.session
        session["cart_id"] = "family-cart"
        session.save()
        Cart.objects.create(product=band, user=self.buyer, cart_id="family-cart", qty=1, price=20, sub_total=20)
        Wishlist.objects.create(product=band, user=self.buyer)
        line = OrderItem.objects.create(order=self.order, product=band, qty=1, price=20, sub_total=20)
        for url in (reverse("store:cart"), reverse("customer:wishlist"), self.detail_url,
                    reverse("customer:dashboard"), reverse("store:checkout", args=[self.order.order_id])):
            with self.subTest(url=url):
                self.assertContains(self.client.get(url), label)
        for template in ("email/order.html", "email/order.txt"):
            self.assertIn(label, render_to_string(template, {"order": self.order, "order_items": [line]}))

    def test_selected_method_is_visible_while_awaiting_confirmation(self):
        detail = self.client.get(self.detail_url)
        self.assertContains(detail, ">Няма записан метод</dd>")
        self.assertContains(detail, "Очаква потвърждение")

        for method, label in (("card", "Карта"), ("cash_on_delivery", "Наложен платеж")):
            with self.subTest(method=method):
                response = self.client.post(self.method_url, {"payment_method": method}, content_type="application/json")
                self.assertEqual(response.status_code, 200)
                detail = self.client.get(self.detail_url)
                self.assertContains(detail, f">{label}</dd>")
                self.assertContains(detail, "Очаква потвърждение")

    def test_order_detail_displays_the_saved_payment_status(self):
        for method, status, label, badge_style in (
            ("card", "paid", "Платено", "bg-light-primary text-primary"),
            ("cash_on_delivery", "cash_on_delivery", "Потвърден наложен платеж", "bg-light-primary text-primary"),
            ("card", "failed", "Неуспешно плащане", "alert-danger"),
        ):
            with self.subTest(status=status):
                self.order.payment_method = method
                self.order.payment_status = status
                self.order.order_status = "initiated" if status == "failed" else "received"
                self.order.save(update_fields=["payment_method", "payment_status", "order_status"])
                detail = self.client.get(self.detail_url)
                self.assertContains(detail, f'{badge_style}">{label}</span>')

    def test_promo_code_is_shown_with_the_saved_discount(self):
        coupon = Coupon.objects.create(code="DETAIL-SAVE10", discount=10)
        self.order.coupons.add(coupon)
        self.assertNotContains(self.client.get(self.detail_url), "Промокод")

        self.order.saved = Decimal("10.00")
        self.order.save(update_fields=["saved"])
        detail = self.client.get(self.detail_url)
        self.assertContains(detail, "Промокод")
        self.assertContains(detail, coupon.code)
        self.assertContains(detail, f"-{dual_price(self.order.saved)}")

        self.order.coupons.remove(coupon)
        detail = self.client.get(self.detail_url)
        self.assertNotContains(detail, "Промокод")
        self.assertContains(detail, f"-{dual_price(self.order.saved)}")

    def test_item_rows_use_saved_quantities_and_amounts(self):
        category = Category.objects.create(title="Mystery boxes", slug="boxes")
        product = Product.objects.create(
            name="Mystery box", product_no="DETAIL-BOX", price=Decimal("43.70"), sale_price=Decimal("35.00"),
            category=category,
        )
        item = OrderItem.objects.create(
            order=self.order, product=product, qty=3, price=Decimal("12.00"), sub_total=Decimal("24.00"),
            mystery_device_models=["Apple Watch Series 9", "Apple Watch Ultra"],
        )
        older_product = Product.objects.create(name="Older band", product_no="DETAIL-OLD")
        OrderItem.objects.create(order=self.order, product=older_product, qty=1)

        detail = self.client.get(self.detail_url)
        for label, value in (
            ("Количество", item.qty),
            ("Единична цена", dual_price(item.price)),
            ("Общо за артикула", dual_price(item.sub_total)),
        ):
            self.assertContains(
                detail,
                f'<div class="col-4"><p class="small mb-1 text-muted">{label}</p><p class="mb-0 fw-semibold">{value}</p></div>',
                html=True,
                count=1,
            )
        self.assertContains(detail, "Apple Watch Series 9, Apple Watch Ultra")
        self.assertContains(detail, "Older band")
        self.assertNotContains(detail, dual_price(product.price))
        for label in ("Статус на поръчката", "Метод на плащане", "Платежен статус"):
            self.assertContains(detail, f">{label}</dt>", count=1)

    def test_dashboard_displays_saved_items_and_one_summary_per_order(self):
        self.order.payment_status = "failed"
        self.order.payment_method = "card"
        self.order.saved = Decimal("4.00")
        self.order.save(update_fields=["payment_status", "payment_method", "saved"])
        self.order.coupons.add(Coupon.objects.create(code="DASHBOARD-APPLIED"))
        pending_order = Order.objects.create(customer=self.buyer)
        pending_order.coupons.add(Coupon.objects.create(code="DASHBOARD-ZERO"))
        product = Product.objects.create(
            name="Archived band", product_no="DASHBOARD-BAND", image="",
            price=Decimal("43.70"), sale_price=Decimal("35.00"),
        )
        OrderItem.objects.create(
            order=self.order, product=product, qty=3,
            price=Decimal("12.00"), sub_total=Decimal("24.00"),
        )
        OrderItem.objects.create(order=self.order, product=product, qty=1)

        dashboard = self.client.get(reverse("customer:dashboard"))

        self.assertContains(dashboard, "Количество", count=2)
        self.assertContains(dashboard, ">3</p>")
        self.assertContains(dashboard, dual_price(Decimal("24.00")))
        self.assertNotContains(dashboard, dual_price(product.price))
        self.assertContains(dashboard, ">Платежен статус</dt>", count=2)
        self.assertContains(dashboard, 'alert-danger">Неуспешно плащане</span>')
        self.assertContains(dashboard, ">Карта</dd>")
        self.assertContains(dashboard, ">Няма записан метод</dd>")
        self.assertContains(dashboard, "DASHBOARD-APPLIED")
        self.assertNotContains(dashboard, "DASHBOARD-ZERO")
        self.assertNotContains(dashboard, "Платено с")
