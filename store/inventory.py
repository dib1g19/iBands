from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from django.db.models import Prefetch

from store.catalog.queries import public_products
from store.catalog.taxonomy import Taxonomy
from store.models import ProductItem


class UnavailableSelection(Exception):
    pass


@dataclass(frozen=True)
class PurchaseOption:
    item_id: int | None
    quantity: int
    delta: Decimal = Decimal("0")
    wrist_fit: str = ""


def product_items():
    return ProductItem.objects.select_related("size").prefetch_related("device_models").order_by("pk")


class PurchaseOptions:
    def __init__(self, product, items):
        self.product = product
        self.has_skus = bool(items)
        self.sizes = {}
        self.devices = {}
        candidates = []
        for item in items:
            devices = list(item.device_models.all())
            if item.size:
                self.sizes[item.size.name] = item.size
            self.devices.update((device.name, device) for device in devices)
            candidates.append((item, devices))
        self.choices = {}
        for item, devices in candidates:
            if bool(item.size_id) != bool(self.sizes) or bool(devices) != bool(self.devices):
                continue
            option = PurchaseOption(item.pk, item.quantity, item.price_delta or Decimal("0"), item.wrist_fit)
            for device in devices or [None]:
                key = (item.size.name if item.size else None, device.name if device else None)
                existing = self.choices.get(key)
                if existing is None or (not existing.quantity and option.quantity):
                    self.choices[key] = option

    def resolve(self, size, device):
        size, device = size or None, device or None
        if not self.has_skus and not (size or device):
            return PurchaseOption(None, self.product.stock or 0)
        if (size, device) not in self.choices:
            raise UnavailableSelection("Избраната комбинация не е налична.")
        return self.choices[size, device]

    def detail_context(self, cart_lines=()):
        reserved = Counter()
        for size, model, qty in cart_lines:
            try:
                reserved[self.resolve(size, model).item_id] += qty
            except UnavailableSelection:
                continue
        choices = self.choices if self.has_skus else {(None, None): self.resolve(None, None)}
        rows = [
            {"size": size, "model": device, "delta": float(option.delta), "stock": option.quantity,
             "qty": max(0, option.quantity - reserved[option.item_id]),
             "pool": option.item_id, "fit": option.wrist_fit}
            for (size, device), option in choices.items()
        ]
        return {
            "sizes": sorted(self.sizes.values(), key=lambda size: (size.sort_order, size.name.lower())),
            "device_models": sorted(self.devices.values(), key=lambda device: (device.sort_order, device.name.lower())),
            "sku_data": rows,
            "has_skus": self.has_skus,
            "total_stock": max((row["qty"] for row in rows), default=0),
        }


def inventories_for_lines(lines):
    if not lines:
        return {}
    products = public_products(Taxonomy()).filter(pk__in={line.product_id for line in lines}).with_catalog_price()
    products = products.prefetch_related(Prefetch("items", queryset=product_items()))
    return {product.pk: PurchaseOptions(product, list(product.items.all())) for product in products}


def cart_quantity_limits(lines):
    inventories = inventories_for_lines(lines)
    used = Counter()
    resolved = {}
    limits = {}
    for line in lines:
        limits[line.pk] = 0
        inventory = inventories.get(line.product_id)
        if inventory is None:
            continue
        try:
            option = inventory.resolve(line.size, line.model)
        except UnavailableSelection:
            continue
        pool = (line.product_id, option.item_id)
        used[pool] += line.qty or 0
        price = inventory.product.catalog_price
        if price is not None and price + option.delta >= 0:
            resolved[line.pk] = (pool, option.quantity, line.qty or 0)

    for pk, (pool, stock, qty) in resolved.items():
        limits[pk] = max(0, stock - (used[pool] - qty))
    return limits


def validate_purchase(lines):
    """Check requested quantities by inventory row, including SKUs shared across devices."""
    options = inventories_for_lines(lines)
    quantities = Counter()
    prices = []
    for line in lines:
        inventory = options.get(line.product_id)
        if inventory is None:
            raise UnavailableSelection("Продуктът вече не е наличен.")
        product = inventory.product
        option = inventory.resolve(line.size, line.model)
        key = (product.pk, option.item_id)
        quantities[key] += line.qty or 0
        if not line.qty or line.qty < 0 or quantities[key] > option.quantity:
            raise UnavailableSelection("Недостатъчна наличност.")
        if product.catalog_price is None or product.catalog_price + option.delta < 0:
            raise UnavailableSelection("Цената на продукта не е налична.")
        prices.append(product.catalog_price + option.delta)
    return prices


def validate_order_stock(order):
    validate_purchase([line for line in order.order_items.all() if not line.is_prize])
