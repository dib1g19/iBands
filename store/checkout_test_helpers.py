from store.views import _destination_fields, _sign_shipping_quote


def verified_shipping(order, *, destination=None, payment_method="cash_on_delivery", price=None):
    if destination is None:
        destination = vars(order.address)
    fields = _destination_fields(destination, destination["delivery_method"])
    return {
        "payment_method": payment_method,
        "quote_token": _sign_shipping_quote(order, fields, payment_method, order.shipping if price is None else price),
    }
