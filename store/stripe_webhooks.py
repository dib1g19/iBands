import logging
from datetime import UTC, datetime
from uuid import UUID

import stripe
from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from store.inventory import release_order_stock
from store.models import Order, StripeCheckoutAttempt
from store.prizes import claim_paid_shipping_reward, finish_shipping_reservation, sync_order_milestones


logger = logging.getLogger(__name__)
ATTEMPT_METADATA_KEY = "ibands_checkout_attempt"


@csrf_exempt
@require_POST
def checkout_webhook(request):
    if not settings.STRIPE_WEBHOOK_SECRET:
        return HttpResponse(status=503)

    try:
        event = stripe.Webhook.construct_event(
            request.body,
            request.headers.get("Stripe-Signature", ""),
            settings.STRIPE_WEBHOOK_SECRET,
        )
    except (ValueError, stripe.error.SignatureVerificationError):
        return HttpResponse(status=400)

    if event.get("type") == "payment_intent.payment_failed":
        try:
            _record_payment_failure(event)
        except IntegrityError:
            logger.warning("Could not bind Stripe failure event %s to a unique attempt", event.get("id"))
            return HttpResponse(status=409)
    elif event.get("type") == "checkout.session.completed":
        from store.outgoing import live
        session=event["data"]["object"]
        if live() and session.get("mode")=="payment" and session.get("payment_status")=="paid":
            attempt=StripeCheckoutAttempt.objects.select_related("order").filter(session_id=session.get("id")).first()
            if attempt is None:
                return HttpResponse(status=409)
            from django.core.exceptions import ValidationError
            from store.views import confirm_paid_session, _finish_checkout
            try:
                posted,_=confirm_paid_session(attempt.order,attempt,session)
            except ValidationError:
                return HttpResponse(status=409)
            if posted:
                attempt.order.refresh_from_db()
                _finish_checkout(None,attempt.order,clear_basket=False)
        else:
            _claim_paid_session_reward(session)
    elif event.get("type") == "checkout.session.expired":
        _release_expired_shipping_reward(event["data"]["object"])
    return HttpResponse(status=200)


@transaction.atomic
def _claim_paid_session_reward(session):
    if session.get("mode") != "payment" or session.get("payment_status") != "paid":
        return
    attempt = StripeCheckoutAttempt.objects.filter(
        session_id=session.get("id"), currency=session.get("currency"), amount_minor=session.get("amount_total"),
    ).exclude(quoted_shipping_reward="").first()
    if not attempt or session.get("client_reference_id") != str(attempt.order_id):
        return
    order = Order.objects.select_for_update().get(pk=attempt.order_id)
    if order.order_status == "initiated" and int(order.total * 100) == attempt.amount_minor:
        claim_paid_shipping_reward(order, attempt)


def _release_expired_shipping_reward(session):
    if session.get("status") != "expired" or session.get("payment_status") != "unpaid":
        return
    attempt = StripeCheckoutAttempt.objects.filter(session_id=session.get("id")).first()
    if not attempt or session.get("client_reference_id") != str(attempt.order_id):
        return
    expire_checkout_attempt(attempt)


@transaction.atomic
def expire_checkout_attempt(attempt):
    """Only the current unpaid attempt may release its order's reservation, once."""
    order = Order.objects.select_for_update().get(pk=attempt.order_id)
    if not StripeCheckoutAttempt.objects.filter(pk=attempt.pk, expired=False).update(expired=True):
        return
    if order.stripe_checkout_attempts.filter(pk__gt=attempt.pk).exists():
        return
    if order.order_status in ("initiated", "awaiting_card_payment") and order.payment_status not in ("paid", "cash_on_delivery", "cash_at_pickup"):
        release_order_stock(order)
    if order.order_status != "awaiting_card_payment":
        return
    if finish_shipping_reservation(order):
        sync_order_milestones(order.customer)
    if order.prize_free_shipping:
        # A fresh staff quote is needed before sending another payment link.
        order.order_status = "shipping_review"
        order.prize_free_shipping = False
        order.save(update_fields=["order_status", "prize_free_shipping"])


def _record_payment_failure(event):
    intent = event["data"]["object"]
    reference = (intent.get("metadata") or {}).get(ATTEMPT_METADATA_KEY)
    if not isinstance(reference, str) or not reference:
        return
    try:
        reference = UUID(reference)
        failed_at = datetime.fromtimestamp(event["created"], UTC)
    except (ValueError, TypeError, OverflowError, OSError):
        return

    payment_intent_id = intent.get("id")
    if not isinstance(payment_intent_id, str) or not payment_intent_id:
        return
    payment_error = intent.get("last_payment_error") or {}
    failure_code = payment_error.get("decline_code") or payment_error.get("code") or ""

    with transaction.atomic():
        attempt = StripeCheckoutAttempt.objects.filter(reference=reference).first()
        if attempt is None:
            return
        order = Order.objects.select_for_update().filter(pk=attempt.order_id).first()
        if order is None:
            return
        attempt.refresh_from_db(fields=["payment_intent_id", "last_failed_at"])
        if (
            intent.get("amount") != attempt.amount_minor
            or intent.get("currency") != attempt.currency
            or attempt.payment_intent_id not in (None, payment_intent_id)
            or (attempt.last_failed_at and failed_at <= attempt.last_failed_at)
        ):
            return

        attempt.payment_intent_id = payment_intent_id
        attempt.last_failed_at = failed_at
        attempt.failure_code = failure_code[:80]
        attempt.save(update_fields=["payment_intent_id", "last_failed_at", "failure_code"])

        if (
            order.order_status in ("initiated", "awaiting_card_payment")
            and order.payment_method == "card"
            and order.payment_status == "processing"
            and not order.stripe_checkout_attempts.filter(pk__gt=attempt.pk).exists()
        ):
            order.payment_status = "failed"
            order.save(update_fields=["payment_status"])
