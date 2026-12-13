import hmac
import json
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from customer import models as customer_models
from store import models as store_models
from store.checkout_test_helpers import verified_shipping
from store.prizes import customer_rewards, order_ladder, sync_order_milestones


class OrderLadderTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            email="ladder@example.com", username="ladder", password="secret",
        )

    def _order(self, status="initiated", customer=None, email="ladder@example.com", sub_total=Decimal("20.00")):
        order = store_models.Order.objects.create(
            customer=customer, order_status=status, sub_total=sub_total, total=sub_total,
        )
        order.address = customer_models.Address.objects.create(
            name="Test", phone="0888", email=email, delivery_method="econt_office", city="София",
            office_code="1234",
        )
        order.save(update_fields=["address"])
        return order

    def _pay_cash(self, order):
        with patch("store.views.send_order_notification_email") as send, \
             patch("store.views.send_order_to_econt", return_value=None), \
             patch("store.views.send_meta_purchase_event"):
            response = self.client.post(reverse("store:cod_payment", args=[order.order_id]), verified_shipping(order))
        return response, send

    def _ship_to_office(self, order):
        destination = {
            "name": "Test", "phone": "0888123456", "email": "ladder@example.com", "city": "София",
            "delivery_method": "econt_office", "office_code": "1234", "office_name": "Офис Еконт", "post_code": "1000",
        }
        self.client.post(
            reverse("store:save_econt_address", args=[order.order_id]),
            data={**destination, **verified_shipping(order, destination=destination, price="6.20")},
            content_type="application/json",
        )
        order.refresh_from_db()
        return order

    def _awards(self):
        return store_models.SpinMilestoneAward.objects.filter(user=self.user, milestone__counts="orders")

    def test_only_the_completed_replacement_order_earns_progress(self):
        self.client.force_login(self.user)
        order = self._order(customer=self.user)

        response, send = self._pay_cash(order)
        self.assertNotContains(self.client.get(response["Location"]), "Тази поръчка отключи")
        self.assertNotIn("unlocked", send.call_args_list[0].kwargs)
        replacement = self._order(customer=self.user)
        self._pay_cash(replacement)
        order.order_status = "canceled"
        order.save(update_fields=["order_status"])
        self.assertEqual(order_ladder(self.user)["count"], 0)
        self.assertFalse(self._awards().exists())
        replacement.refresh_from_db()
        replacement.order_status = "completed"
        replacement.save(update_fields=["order_status"])
        self.assertEqual(order_ladder(self.user)["count"], 1)
        page = self.client.get(reverse("store:payment_status", args=[replacement.order_id]))

        award = self._awards().get()
        self.assertEqual(award.prize_type, "free_shipping")
        self.assertEqual(award.min_order_total, Decimal("10.00"))
        self.assertEqual(award.earned_order, replacement)
        self.assertContains(page, "Тази поръчка отключи")
        self.assertContains(page, "Безплатна доставка до офис при поръчка от поне 10.00 €")

    @patch("store.views.send_meta_purchase_event")
    @patch("store.views._send_shipment")
    @patch("store.views.stripe.checkout.Session.retrieve")
    @patch("store.views.stripe.checkout.Session.create")
    def test_declined_card_order_keeps_reward_available_and_two_paid_quotes_claim_it_once(self, create, retrieve, shipment, purchase):
        from store.stripe_webhooks import _record_payment_failure, _claim_paid_session_reward
        self.client.force_login(self.user)
        self._order(status="completed", customer=self.user)
        loyalty = self._awards().get()
        wheel = store_models.SpinEntry.objects.create(user=self.user, prize_type="free_shipping", min_order_total=15)
        orders = []
        for sid in ("cs_first", "cs_replacement"):
            order = self._ship_to_office(self._order(customer=self.user))
            orders.append(order)
            self.assertTrue(order.prize_free_shipping)
            create.return_value = SimpleNamespace(id=sid)
            response = self.client.post(reverse("store:stripe_payment", args=[order.order_id]),
                                        verified_shipping(order, payment_method="card", price="6.20"))
            self.assertEqual(response.json()["sessionId"], sid)
            attempt = order.stripe_checkout_attempts.get()
            self.assertEqual(attempt.quoted_shipping_reward, f"spinentry:{wheel.pk}")
            wheel.refresh_from_db()
            self.assertIsNone(wheel.reserved_order_id)
            if sid == "cs_first":
                _record_payment_failure({"created": int(timezone.now().timestamp()), "data": {"object": {
                    "id": "pi_first", "amount": 2000, "currency": "eur",
                    "metadata": {"ibands_checkout_attempt": str(attempt.reference)},
                }}})
                order.refresh_from_db()
                self.assertEqual(order.payment_status, "failed")

        wheel.date -= timedelta(days=1)
        wheel.save(update_fields=["date"])
        for order, sid, intent in ((orders[1], "cs_replacement", "pi_retry"), (orders[0], "cs_first", "pi_first")):
            session = {"id": sid, "client_reference_id": str(order.pk), "mode": "payment", "payment_status": "paid",
                       "amount_total": 2000, "currency": "eur", "payment_intent": intent}
            if sid == "cs_replacement":
                store_models.Order.objects.filter(pk=order.pk).update(prize_free_shipping=False)
                _claim_paid_session_reward({**session, "payment_status": "unpaid"})
                wheel.refresh_from_db()
                self.assertIsNone(wheel.reserved_order_id)
            else:
                _claim_paid_session_reward(session)
            retrieve.return_value = session
            verify = reverse("store:stripe_payment_verify", args=[order.order_id])
            self.client.get(verify, {"session_id": sid})
            self.client.get(verify, {"session_id": sid})
            order.refresh_from_db()
            self.assertTrue(order.prize_free_shipping)
            self.assertEqual((order.payment_status, order.shipping, order.total), ("paid", Decimal("0"), Decimal("20")))
            wheel.refresh_from_db()
            self.assertEqual(wheel.reserved_order_id, orders[1].pk)
        orders[1].order_status = "completed"
        orders[1].save(update_fields=["order_status"])
        wheel.refresh_from_db()
        loyalty.refresh_from_db()
        self.assertEqual(wheel.redeemed_order_id, orders[1].pk)
        self.assertIsNone(loyalty.reserved_order_id)
        self.assertIsNone(loyalty.redeemed_order_id)

    @override_settings(STRIPE_WEBHOOK_SECRET="whsec_reward_test")
    def test_paid_webhook_claims_exact_milestone_without_a_browser_return(self):
        self._order(status="completed", customer=self.user)
        prize = self._awards().get()
        order = self._order(customer=self.user)
        order.stripe_checkout_attempts.create(session_id="cs_paid", amount_minor=2000, currency="eur",
                                             quoted_shipping_reward=f"spinmilestoneaward:{prize.pk}")
        session = {"id": "cs_paid", "client_reference_id": str(order.pk), "mode": "payment",
                   "payment_status": "paid", "amount_total": 2000, "currency": "eur"}
        def deliver(session):
            payload = json.dumps({"object": "event", "type": "checkout.session.completed",
                                  "data": {"object": session}}).encode()
            now = int(timezone.now().timestamp())
            signature = hmac.digest(b"whsec_reward_test", f"{now}.".encode() + payload, "sha256").hex()
            response = self.client.post(reverse("store:stripe_webhook"), data=payload, content_type="application/json",
                                        HTTP_STRIPE_SIGNATURE=f"t={now},v1={signature}")
            self.assertEqual(response.status_code, 200)

        deliver({**session, "amount_total": 2100})
        prize.refresh_from_db()
        self.assertIsNone(prize.reserved_order_id)
        deliver(session)
        deliver(session)
        prize.refresh_from_db()
        self.assertEqual(prize.reserved_order_id, order.pk)

    def test_late_expiry_event_cannot_release_another_reviewed_attempts_reservation(self):
        order = self._order(status="awaiting_card_payment", customer=self.user)
        wheel = store_models.SpinEntry.objects.create(user=self.user, prize_type="free_shipping", reserved_order=order)
        old, current = [order.stripe_checkout_attempts.create(session_id=sid, amount_minor=2000, currency="eur")
                        for sid in ("cs_old", "cs_latest")]
        from store.stripe_webhooks import _release_expired_shipping_reward
        def expire(attempt):
            _release_expired_shipping_reward({"id": attempt.session_id, "client_reference_id": str(order.pk),
                                              "status": "expired", "payment_status": "unpaid"})
            wheel.refresh_from_db()
        expire(old)
        self.assertEqual(wheel.reserved_order, order)
        expire(current)
        self.assertIsNone(wheel.reserved_order_id)
        expire(current)
        self.assertIsNone(wheel.redeemed_order_id)

    def test_cancel_before_completion_returns_the_reserved_loyalty_reward(self):
        self.client.force_login(self.user)
        self._order(status="completed", customer=self.user)
        award = self._awards().get()
        duplicate = self._ship_to_office(self._order(customer=self.user))
        response, _ = self._pay_cash(duplicate)
        self.assertEqual(response.status_code, 302)
        award.refresh_from_db()
        self.assertEqual(award.reserved_order, duplicate)
        next_order = self._ship_to_office(self._order(customer=self.user))
        self.assertEqual(next_order.shipping, Decimal("6.20"))
        duplicate.order_status = "canceled"
        duplicate.save(update_fields=["order_status"])
        self.assertEqual(order_ladder(self.user)["count"], 1)
        award.refresh_from_db()
        self.assertIsNone(award.reserved_order_id)
        self.assertTrue(self._ship_to_office(next_order).prize_free_shipping)

    def test_the_third_order_issues_a_personal_ten_percent_coupon(self):
        for _ in range(3):
            self._order(status="completed", customer=self.user)

        sync_order_milestones(self.user)

        award = self._awards().get(milestone__prize_type="discount_percent")
        coupon = store_models.Coupon.objects.get(code=award.coupon_code)
        self.assertTrue(coupon.code.startswith("LO-"))
        self.assertEqual(coupon.owner, self.user)
        self.assertEqual(coupon.discount, 10)
        self.assertEqual(coupon.usage_limit, 1)

    def test_canceling_takes_back_rewards_that_were_not_used(self):
        orders = [self._order(status="completed", customer=self.user) for _ in range(3)]
        sync_order_milestones(self.user)
        code = self._awards().get(milestone__prize_type="discount_percent").coupon_code

        orders[2].order_status = "canceled"
        orders[2].save()

        self.assertFalse(self._awards().filter(milestone__threshold_spins=3).exists())
        self.assertFalse(store_models.Coupon.objects.filter(code=code).exists())
        self.assertTrue(self._awards().filter(milestone__threshold_spins=1).exists())

    def test_canceling_keeps_a_reward_that_was_already_used(self):
        self._order(status="completed", customer=self.user)
        sync_order_milestones(self.user)
        award = self._awards().get()
        award.redeemed_order = self._order(status="completed", customer=self.user)
        award.save(update_fields=["redeemed_order"])

        for order in store_models.Order.objects.filter(customer=self.user):
            order.order_status = "canceled"
            order.save()

        self.assertTrue(self._awards().filter(pk=award.pk).exists())

    def test_the_next_office_order_ships_free_after_the_first(self):
        self.client.force_login(self.user)
        self._order(status="completed", customer=self.user)

        later = self._ship_to_office(self._order(customer=self.user))

        self.assertEqual(later.shipping, Decimal("0.00"))
        self.assertTrue(later.prize_free_shipping)

    def test_free_shipping_needs_an_order_of_at_least_ten_euro(self):
        self.client.force_login(self.user)
        self._order(status="completed", customer=self.user)

        small = self._ship_to_office(self._order(customer=self.user, sub_total=Decimal("9.99")))

        self.assertEqual(small.shipping, Decimal("6.20"))
        self.assertFalse(small.prize_free_shipping)

    def test_an_earned_reward_keeps_its_terms_when_the_milestone_changes(self):
        self.client.force_login(self.user)
        self._order(status="completed", customer=self.user)
        store_models.SpinMilestone.objects.filter(counts="orders", threshold_spins=1).update(
            label="Безплатна доставка", min_order_total=Decimal("50.00"),
        )

        later = self._ship_to_office(self._order(customer=self.user))
        shipping = next(r for r in customer_rewards(self.user) if r["source"] == "Награда за 1 поръчка")

        self.assertTrue(later.prize_free_shipping)
        self.assertEqual(shipping["label"], "Безплатна доставка до офис")
        self.assertIn("поне 10.00 €", shipping["how"])

    def test_starting_a_checkout_grants_rewards_from_past_orders(self):
        self._order(status="completed", customer=self.user)
        category = store_models.Category.objects.create(title="Bands", sku="LADDER", slug="ladder")
        product = store_models.Product.objects.create(
            name="Band", product_no="SKU-LADDER", description="Band", price=Decimal("10.00"),
            stock=1, category=category,
        )
        store_models.Cart.objects.create(
            cart_id="ladder-cart", user=self.user, product=product, qty=1, price=Decimal("10.00"), sub_total=Decimal("10.00"),
        )
        self.client.force_login(self.user)
        session = self.client.session
        session["cart_id"] = "ladder-cart"
        session.save()

        self.client.post(reverse("store:create_order"))

        self.assertTrue(self._awards().filter(milestone__prize_type="free_shipping").exists())

    def test_a_claimed_guest_order_counts(self):
        guest = self._order(status="completed")
        self.client.force_login(self.user)

        self.client.get(reverse("customer:order_detail", args=[guest.order_id]))

        self.assertEqual(self._awards().get().earned_order, guest)

    def test_a_guest_is_invited_to_sign_up_for_rewards(self):
        guest = self._order()
        session = self.client.session
        session["checkout_order_ids"] = [str(guest.order_id)]
        session.save()

        response, _send = self._pay_cash(guest)
        page = self.client.get(response["Location"])

        self.assertContains(page, "Създай профил")
        self.assertContains(page, "Първата: Безплатна доставка до офис при поръчка от поне 10.00 €.")

    def test_spins_do_not_reach_order_milestones(self):
        self.client.force_login(self.user)

        self.client.post(reverse("store:spin_perform"))

        self.assertFalse(self._awards().exists())

    def test_rewards_say_where_they_came_from_how_they_apply_and_until_when(self):
        self._order(status="completed", customer=self.user)
        sync_order_milestones(self.user)
        spin_box = store_models.SpinMilestone.objects.create(
            threshold_spins=10, prize_type="mystery_box_min_total", min_order_total=Decimal("25.00"), label="Mini кутия",
        )
        store_models.SpinMilestoneAward.objects.create(user=self.user, milestone=spin_box)
        store_models.SpinEntry.objects.create(
            user=self.user, result_label="Отстъпка 5%", prize_type="discount_percent", coupon_code="SPIN-1-1",
        )

        rewards = {reward["source"]: reward for reward in customer_rewards(self.user)}

        today = rewards["Колелото на късмета днес"]
        self.assertEqual(today["valid"], "Важи до края на деня")
        self.assertEqual(today["code"], "SPIN-1-1")
        self.assertIn("Код за отстъпка", today["how"])
        shipping = rewards["Награда за 1 поръчка"]
        self.assertEqual(shipping["label"], "Безплатна доставка до офис")
        self.assertEqual(shipping["valid"], "")
        box = rewards["Награда за 10 завъртания"]
        self.assertEqual(box["how"], "Добавя се сама в поръчка от поне 25.00 €.")

    def test_a_coupon_reward_shows_the_minimum_the_coupon_enforces(self):
        for _ in range(3):
            self._order(status="completed", customer=self.user)
        sync_order_milestones(self.user)
        store_models.SpinMilestone.objects.filter(counts="orders", threshold_spins=3).update(min_order_total=Decimal("30.00"))

        coupon = next(r for r in customer_rewards(self.user) if r["code"])

        self.assertEqual(coupon["how"], "Въведете кода в полето „Код за отстъпка“ при поръчка.")

    def test_the_ladder_points_at_the_next_reward(self):
        for _ in range(2):
            self._order(status="completed", customer=self.user)
        self._order(status="initiated", customer=self.user)

        ladder = order_ladder(self.user)

        self.assertEqual(ladder["count"], 2)
        self.assertEqual(ladder["next"].threshold_spins, 3)
        self.assertEqual(ladder["remaining"], 1)
        self.assertEqual(ladder["progress"], 66)

    def test_the_dashboard_names_the_minimum_of_the_next_reward(self):
        for _ in range(4):
            self._order(status="completed", customer=self.user)
        self.client.force_login(self.user)

        page = self.client.get(reverse("customer:dashboard"))

        self.assertContains(page, "и отключвате: Mini мистериозна кутия при поръчка от поне 25.00 €")
