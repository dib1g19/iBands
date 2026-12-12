from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from django.db import transaction
from django.db.models import F, Prefetch, Q

from store.catalog.queries import public_products
from store.catalog.taxonomy import Taxonomy
from store.models import TEMPORARY_STOCK, BundleComponent, Order, OrderItem, PhysicalItem, ProductItem


class UnavailableSelection(Exception):
    pass


@dataclass(frozen=True)
class PurchaseOption:
    item_id: int | None
    delta: Decimal
    wrist_fit: str
    item_no: str

    def pool(self, product_id):
        return (product_id, self.item_id)


def product_items():
    return ProductItem.objects.select_related("size", "physical_item").prefetch_related("device_models").order_by("pk")


def purchase_option(source, item_id, number, delta=Decimal("0"), fit=""):
    if source.physical_item_id:
        number = source.physical_item.item_no
    return PurchaseOption(item_id, delta, fit, number or "")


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
        # Preserve the existing SKU/price when legacy rows describe the same size and device.
        for item, devices in sorted(candidates, key=lambda pair: not bool(pair[0].quantity)):
            if bool(item.size_id) != bool(self.sizes) or bool(devices) != bool(self.devices):
                continue
            option = purchase_option(item, item.pk, item.sku, item.price_delta or Decimal("0"), item.wrist_fit)
            for device in devices or [None]:
                key = (item.size.name if item.size else None, device.name if device else None)
                self.choices.setdefault(key, option)
        if not items:
            self.choices[None, None] = purchase_option(product, None, product.item_no)
        self.single_model = next(iter(self.devices)) if len(self.devices) == 1 else None

    def resolve(self, size, device):
        key = (size or None, device or self.single_model)
        if key not in self.choices:
            raise UnavailableSelection("Избраната комбинация не е налична.")
        return self.choices[key]

    def detail_context(self, cart_lines=()):
        used = Counter()
        for size, model, qty in cart_lines:
            try:
                option = self.resolve(size, model)
            except UnavailableSelection:
                continue
            used[option.pool(self.product.pk)] += qty
        rows = []
        for (size, device), option in self.choices.items():
            row = {"size": size, "model": device, "delta": float(option.delta), "stock": TEMPORARY_STOCK,
                   "qty": max(0, TEMPORARY_STOCK - used[option.pool(self.product.pk)]),
                   "pool": option.item_id, "fit": option.wrist_fit}
            rows.append(row)
        return {
            "sizes": sorted(self.sizes.values(), key=lambda size: (size.sort_order, size.name.lower())),
            "device_models": sorted(self.devices.values(), key=lambda device: (device.sort_order, device.name.lower())),
            "single_model": self.single_model,
            "sku_data": rows,
            "has_skus": self.has_skus,
            "total_stock": max((row["qty"] for row in rows), default=0),
        }


def inventories_for_lines(lines):
    if not lines:
        return {}
    products = public_products(Taxonomy()).filter(pk__in={line.product_id for line in lines}).with_catalog_price()
    products = products.select_related("physical_item").prefetch_related(Prefetch("items", queryset=product_items()))
    return {product.pk: PurchaseOptions(product, list(product.items.all())) for product in products}


def cart_usage(lines):
    inventories = inventories_for_lines(lines)
    used = Counter()
    resolved = {}
    for line in lines:
        inventory = inventories.get(line.product_id)
        if inventory is None:
            continue
        try:
            option = inventory.resolve(line.size, line.model)
        except UnavailableSelection:
            continue
        used[option.pool(line.product_id)] += line.qty or 0
        price = inventory.product.catalog_price
        if price is not None and price + option.delta >= 0:
            resolved[line.pk] = option
    return used, resolved


def cart_quantity_limits(lines):
    used, resolved = cart_usage(lines)
    limits = {}
    for line in lines:
        option = resolved.get(line.pk)
        limits[line.pk] = max(0, TEMPORARY_STOCK - used[option.pool(line.product_id)] + line.qty) if option else 0
    return limits


def product_cart_context(inventory, cart):
    return inventory.detail_context(cart.filter(product=inventory.product).values_list("size", "model", "qty"))


def purchase_lines(lines):
    inventories = inventories_for_lines(lines)
    quantities = Counter()
    selections = []
    for line in lines:
        inventory = inventories.get(line.product_id)
        if inventory is None:
            raise UnavailableSelection("Продуктът вече не е наличен.")
        option = inventory.resolve(line.size, line.model)
        key = option.pool(inventory.product.pk)
        quantities[key] += line.qty or 0
        if not line.qty or line.qty < 1 or quantities[key] > TEMPORARY_STOCK:
            raise UnavailableSelection("Недостатъчна наличност.")
        price = inventory.product.catalog_price
        if price is None or price + option.delta < 0:
            raise UnavailableSelection("Цената на продукта не е налична.")
        selections.append((line, inventory.product, option, price + option.delta))
    return selections


def validate_order_stock(order):
    return purchase_lines([line for line in order.order_items.all() if not line.is_prize])


def order_packing(selections):
    """Snapshot component units per bundle; the order line keeps its own quantity and price."""
    bundles = {}
    variant_ids = {choice.item_id for _, _, choice in selections if choice and choice.item_id}
    product_ids = {product.pk for _, product, choice in selections if not choice or not choice.item_id}
    components = BundleComponent.objects.filter(Q(product_id__in=product_ids) | Q(variant_id__in=variant_ids))
    for product_id, variant_id, code, units in components.values_list("product_id", "variant_id", "item__item_no", "quantity"):
        bundles.setdefault((product_id, variant_id), {})[code] = units
    snapshots = {}
    for line, product, choice in selections:
        owner = (None, choice.item_id) if choice and choice.item_id else (product.pk, None)
        parts = {} if product.is_mystery_box else bundles.get(owner, {})
        snapshots[line.pk] = {
            "listing_no": product.product_no,
            "packed_item_no": choice.item_no if choice and not parts and not product.is_mystery_box else "",
            "packed_components": parts,
        }
    return snapshots


def record_packing_codes(order):
    """Keep the original packing instructions across payment retries and reopening."""
    missing = [(line, product, option) for line, product, option, _ in validate_order_stock(order)
               if not line.listing_no and not line.packed_item_no and not line.packed_components]
    if missing:
        snapshots = order_packing(missing)
        for line, _, _ in missing:
            for field, value in snapshots[line.pk].items():
                setattr(line, field, value)
        OrderItem.objects.bulk_update([line for line, _, _ in missing], ["listing_no", "packed_item_no", "packed_components"])


@transaction.atomic
def release_order_stock(order):
    Order.objects.select_for_update().only("pk").get(pk=order.pk)
    allocations = order.stock_allocations.order_by("item_id")
    for item_id, qty in allocations.values_list("item_id", "quantity"):
        PhysicalItem.objects.filter(pk=item_id).update(quantity=F("quantity") + qty)
    allocations.delete()
