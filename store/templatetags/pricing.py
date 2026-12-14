from decimal import Decimal, ROUND_HALF_UP
from django import template
from django.contrib.humanize.templatetags.humanize import intcomma
from store.inventory import PurchaseOptions, UnavailableSelection, product_variants

register = template.Library()


def _to_decimal(value):
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal("0")


@register.filter
def dual_price(value, decimals=2):
    """Format a price in euro."""
    try:
        decimals = int(decimals)
    except Exception:
        decimals = 2
    q = Decimal("1." + ("0" * decimals))
    amount_eur = _to_decimal(value)
    eur_str = intcomma(amount_eur.quantize(q, rounding=ROUND_HALF_UP))
    return f"{eur_str} €"


@register.simple_tag
def regular_plus_delta(product, size_name=None, model_name=None):
    """
    Returns regular price (product.price) plus the ProductVariant.price_delta for the
    given size/model combination if such SKU exists; otherwise returns product.price.
    size_name/model_name are expected to be plain strings as stored in Cart/OrderItem.
    """
    base = product.price or Decimal("0")
    choices = PurchaseOptions(product, list(product_variants().filter(product=product)))
    try:
        return base + choices.resolve(size_name, model_name).delta
    except UnavailableSelection:
        return base


@register.simple_tag
def promo_label(product):
    try:
        label = product.promo_label()
        return label or ""
    except Exception:
        return ""


@register.simple_tag
def promo_paid_units(product, qty):
    try:
        return product.compute_promo_paid_units(qty)
    except Exception:
        return qty


@register.simple_tag
def promo_free_units(product, qty):
    try:
        return product.compute_promo_free_units(qty)
    except Exception:
        return 0


