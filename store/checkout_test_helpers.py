from customer.models import OFFICE_DELIVERY_METHODS
from store.prizes import quoted_shipping
from store.views import _destination_fields, _sign_shipping_quote


def verified_shipping(order, *, destination=None, payment_method="cash_on_delivery", price=None):
    if destination is None:
        destination = vars(order.address)
    fields = _destination_fields(destination, destination["delivery_method"])
    price = order.shipping if price is None else price
    charge, offer = quoted_shipping(order, order.customer, price, fields["delivery_method"] in OFFICE_DELIVERY_METHODS)
    return {
        "payment_method": payment_method,
        "quote_token": _sign_shipping_quote(order, fields, payment_method, price, charge, offer),
    }
