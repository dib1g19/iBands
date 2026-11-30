from secrets import token_hex

from django.db import transaction
from django.utils.crypto import salted_hmac

from customer import models as customer_models
from store import models as store_models
from store.prizes import sync_order_milestones


def get_order_for_customer(user, order_id, queryset=None):
    """Return an order the user may view, claiming guest orders with the same email."""
    qs = queryset if queryset is not None else store_models.Order.objects.all()
    order = qs.filter(order_id=order_id).select_related("address").first()
    if not order:
        return None
    if order.customer_id == user.id:
        return order
    if order.customer_id is not None:
        return None

    address_email = ""
    if order.address_id and order.address:
        address_email = (order.address.email or "").strip().lower()
    user_email = (getattr(user, "email", None) or "").strip().lower()
    if address_email and user_email and address_email == user_email:
        order.customer = user
        order.save(update_fields=["customer"])
        if order.order_status in store_models.PLACED_ORDER_STATUSES:
            sync_order_milestones(user, order)
        return order
    return None


def wishlist_owner(request, *, create=False):
    if request.user.is_authenticated:
        return customer_models.Wishlist.objects.filter(user=request.user)
    guest_id = request.session.get("guest_wishlist_id")
    if not guest_id and create:
        session_key = request.session.session_key
        if session_key:
            guest_id = salted_hmac("customer.guest-wishlist", session_key, algorithm="sha256").hexdigest()
        else:
            guest_id = token_hex(32)
        request.session["guest_wishlist_id"] = guest_id
    if not guest_id:
        return customer_models.Wishlist.objects.none()
    return customer_models.Wishlist.objects.filter(wishlist_id=guest_id, user=None)


def claim_guest_wishlist(request, user):
    guest_id = request.session.get("guest_wishlist_id")
    if not guest_id:
        return
    with transaction.atomic():
        guest = customer_models.Wishlist.objects.filter(wishlist_id=guest_id, user=None)
        customer_models.Wishlist.objects.bulk_create([
            customer_models.Wishlist(user=user, product_id=product_id)
            for product_id in guest.values_list("product_id", flat=True)
        ], ignore_conflicts=True)
        guest.delete()
    request.session.pop("guest_wishlist_id", None)


def get_user_wishlist_products(request, product_ids=None):
    products = wishlist_owner(request).filter(product__status="published")
    if product_ids is not None:
        products = products.filter(product_id__in=product_ids)
    return set(products.values_list("product_id", flat=True))
