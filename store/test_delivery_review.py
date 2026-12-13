import re
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import requests
from django.core import mail
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse

from store.models import Category, Order, Product, SpinEntry


class DeliveryReviewTests(TestCase):
    def setUp(self):
        self.order = Order.objects.create(sub_total=20, total=20)
        session = self.client.session
        session["checkout_order_ids"] = [str(self.order.order_id)]
        session.save()
        self.destination = {
            "delivery_method": "speedy", "site_id": "1", "city": "София", "address": "ул. Тест 12",
            "name": "Ива", "phone": "0888000000", "email": "buyer@example.test",
            "payment_method": "cash_on_delivery",
        }

    def url(self, name):
        return reverse("store:" + name, args=[self.order.order_id])

    def quote(self):
        with patch("store.views._speedy_quote", side_effect=requests.Timeout):
            return self.client.post(self.url("speedy_quote"), self.destination, content_type="application/json")

    def send(self, **overrides):
        return self.client.post(self.url("request_delivery_review"), {**self.destination, **overrides}, content_type="application/json")

    def staff(self):
        client = Client()
        client.force_login(get_user_model().objects.create_superuser(username="packer", email="staff@example.test", password="test"))
        return client

    def test_only_a_verified_outage_and_complete_matching_details_allow_a_request(self):
        token = self.quote().json()["outage_token"]
        self.assertEqual(self.send(outage_token="wrong").status_code, 409)
        self.assertEqual(self.send(outage_token=token, address="Друга улица").status_code, 409)
        self.assertEqual(self.send(outage_token=token, email="wrong").status_code, 400)
        self.assertEqual(self.send(outage_token=token, phone="1").status_code, 400)
        self.assertEqual(Client().post(self.url("request_delivery_review")).status_code, 404)
        self.destination["address"] = ""
        invalid = self.quote()
        self.assertEqual(invalid.status_code, 400)
        self.assertNotIn("outage_token", invalid.json())
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, "initiated")

    def test_office_review_honours_the_reserved_wheel_prize_after_midnight(self):
        buyer = get_user_model().objects.create_user(email="review@example.test", username="review")
        self.order.customer = buyer
        self.order.save(update_fields=["customer"])
        self.client.force_login(buyer)
        wheel = SpinEntry.objects.create(user=buyer, prize_type="free_shipping")
        self.destination.update(delivery_method="speedy_office", address="", office_code="12", office_name="Тест офис")
        token = self.quote().json()["outage_token"]
        self.assertEqual(self.send(outage_token=token).status_code, 200)
        wheel.refresh_from_db()
        self.assertEqual(wheel.reserved_order, self.order)
        wheel.date -= timedelta(days=1)
        wheel.save(update_fields=["date"])
        staff, url = self.admin_order()
        self.assertEqual(staff.post(url, {"shipping": "6.20", "_complete_delivery": "1"}).status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, "received")
        self.assertTrue(self.order.prize_free_shipping)
        self.assertEqual(self.order.total, Decimal("20.00"))

    def admin_order(self):
        staff = self.staff()
        mail.outbox.clear()
        return staff, reverse("admin:store_order_change", args=[self.order.pk])

    @patch("store.views.send_meta_purchase_event")
    @patch("store.views._send_shipment")
    def test_cash_receipt_is_sent_once_when_staff_finishes(self, shipment, purchase):
        token = self.quote().json()["outage_token"]
        for _ in range(2):
            self.assertEqual(self.send(outage_token=token).json()["returnUrl"], self.url("payment_status"))
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, "shipping_review")
        self.assertEqual(self.order.address.phone, self.destination["phone"])
        self.assertContains(self.client.get(self.url("payment_status")), "Получихме заявката ви")
        self.assertEqual(self.client.post(self.url("cod_payment")).status_code, 302)
        self.assertEqual(self.client.post(self.url("stripe_payment")).status_code, 404)
        self.order.order_status = "shipped"
        with self.assertRaises(ValidationError):
            self.order.clean()

        staff, url = self.admin_order()
        self.assertContains(staff.get(url), "Завърши поръчката")
        self.assertEqual(staff.post(url, {"shipping": "3.50", "_save": "Save"}).status_code, 302)
        self.assertNotContains(self.client.get(self.url("payment_status")), "23,50 €")
        self.assertFalse(mail.outbox)
        with self.captureOnCommitCallbacks(execute=True):
            staff.post(url, {"shipping": "3.50", "_complete_delivery": "1"})
            staff.post(url, {"shipping": "3.50", "_complete_delivery": "1"})
        self.order.refresh_from_db()
        self.assertEqual((self.order.order_status, self.order.payment_status, self.order.total),
                         ("received", "cash_on_delivery", Decimal("23.50")))
        shipment.assert_called_once()
        purchase.assert_called_once_with(self.order, None)
        receipts = [msg for msg in mail.outbox if msg.to == [self.destination["email"]]]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0].subject, f"Поръчка #{self.order.order_id} е получена")
        self.assertRegex(receipts[0].body, r"Общо: 23[.,]50")
        self.assertNotIn("Прегледай и потвърди", receipts[0].body)
        self.assertContains(self.client.get(self.url("payment_status")), "Благодарим за поръчката!")

    @patch("store.views._finish_checkout")
    @patch("store.views.stripe.checkout.Session.create")
    def test_card_link_opens_stripe_and_finishes_only_after_payment(self, create, finish):
        category = Category.objects.create(title="Каишки", slug="bands", sku="BANDS")
        band = Product.objects.create(name="Текстилна каишка", category=category, slug="textile", product_no="TEXTILE",
                                      price=10, stock=2, image="")
        self.order.order_items.create(product=band, qty=2, price=10, sub_total=20)
        self.destination["payment_method"] = "card"
        self.assertEqual(self.send(outage_token=self.quote().json()["outage_token"]).status_code, 200)
        staff, url = self.admin_order()
        data = {"shipping": "3", "_complete_delivery": "1"}
        with patch("store.emails.EmailMultiAlternatives.send", side_effect=OSError):
            self.assertContains(staff.post(url, data, follow=True), "Имейлът не е изпратен")
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, "shipping_review")
        for _ in range(2):
            staff.post(url, data)
        create.assert_not_called()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("23,00 €", mail.outbox[0].body)
        path = re.search(r"https?://[^/]+(/delivery-payment/\S+)", mail.outbox[0].body)[1]
        html, mime_type = mail.outbox[0].alternatives[0]
        self.assertEqual(mime_type, "text/html")
        for body in (html, mail.outbox[0].body):
            for detail in (band.name, "Доставка", "3,00 €", "Общо", "23,00 €"):
                self.assertIn(detail, body)
            self.assertLess(body.index("23,00 €"), body.index("Плати с карта"))
        self.assertIn(f'href="http://testserver{path}"', html)
        self.assertIn(">Плати с карта</a>", html)
        guest = Client()
        self.assertEqual(guest.get(self.url("payment_status")).status_code, 404)
        self.assertEqual(guest.get(path.rstrip("/") + "x/").status_code, 404)
        create.return_value = SimpleNamespace(id="cs_review", url="https://checkout.stripe.test/review")
        self.assertRedirects(guest.get(path), create.return_value.url, fetch_redirect_response=False)
        self.assertEqual(create.call_args.kwargs["line_items"][0]["price_data"]["unit_amount"], 2300)
        finish.assert_not_called()
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, "awaiting_card_payment")
        with patch("store.views.stripe.checkout.Session.retrieve", return_value={
            "id": "cs_review", "mode": "payment", "client_reference_id": str(self.order.pk),
            "payment_status": "paid", "amount_total": 2300, "currency": "eur", "payment_intent": "pi_review",
        }):
            for _ in range(2):
                guest.get(self.url("stripe_payment_verify"), {"session_id": "cs_review"})
        finish.assert_called_once()
        self.assertFalse(finish.call_args.kwargs["clear_basket"])
        self.order.refresh_from_db()
        self.assertEqual((self.order.order_status, self.order.payment_status), ("received", "paid"))
