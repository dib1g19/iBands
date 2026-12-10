from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from django.db import transaction
from django.db.models import F, Prefetch

from store.catalog.queries import public_products
from store.catalog.taxonomy import Taxonomy
from store.models import Order, OrderItem, OrderStockAllocation, PhysicalItem, ProductItem


class UnavailableSelection(Exception):
    pass


@dataclass(frozen=True)
class PurchaseOption:
    item_id: int | None
    quantity: int
    delta: Decimal
    wrist_fit: str
    item_no: str
    physical_id: int | None
    staged_id: int | None

    def pool(self, product_id):
        return ("physical", self.physical_id) if self.physical_id else (product_id, self.item_id)


def product_items():
    return ProductItem.objects.select_related("size", "physical_item").prefetch_related("device_models").order_by("pk")


def purchase_option(source, item_id, stock, number, delta=Decimal("0"), fit=""):
    physical_id = None
    if source.physical_item_id and source.physical_item.active:
        physical_id = source.physical_item_id
        stock = source.physical_item.quantity
        number = source.physical_item.item_no
    return PurchaseOption(item_id, stock or 0, delta, fit, number or "", physical_id,
                          source.physical_item_id if physical_id is None else None)


class PurchaseOptions:
    def __init__(self, product, items, credit=None):
        credit = credit or {}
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
            option = purchase_option(item, item.pk, item.quantity, item.sku, item.price_delta or Decimal("0"), item.wrist_fit)
            for device in devices or [None]:
                key = (item.size.name if item.size else None, device.name if device else None)
                existing = self.choices.get(key)
                if existing is None or (
                    not (existing.quantity + credit.get(existing.physical_id, 0))
                    and (option.quantity + credit.get(option.physical_id, 0))
                ):
                    self.choices[key] = option
        if not items:
            self.choices[None, None] = purchase_option(product, None, product.stock, product.item_no)

    def resolve(self, size, device):
        key = (size or None, device or None)
        if key not in self.choices:
            raise UnavailableSelection("Избраната комбинация не е налична.")
        return self.choices[key]

    def detail_context(self, cart_lines=(), *, other_usage=None):
        used = Counter(other_usage or {})
        for size, model, qty in cart_lines:
            try:
                option = self.resolve(size, model)
            except UnavailableSelection:
                continue
            used[option.pool(self.product.pk)] += qty
        rows = []
        for (size, device), option in self.choices.items():
            row = {"size": size, "model": device, "delta": float(option.delta), "stock": option.quantity,
                   "qty": max(0, option.quantity - used[option.pool(self.product.pk)]),
                   "pool": f"shared-{option.physical_id}" if option.physical_id else option.item_id, "fit": option.wrist_fit}
            rows.append(row)
        return {
            "sizes": sorted(self.sizes.values(), key=lambda size: (size.sort_order, size.name.lower())),
            "device_models": sorted(self.devices.values(), key=lambda device: (device.sort_order, device.name.lower())),
            "sku_data": rows,
            "has_skus": self.has_skus,
            "total_stock": max((row["qty"] for row in rows), default=0),
        }


def inventories_for_lines(lines, credit=None):
    if not lines:
        return {}
    products = public_products(Taxonomy()).filter(pk__in={line.product_id for line in lines}).with_catalog_price()
    products = products.select_related("physical_item").prefetch_related(Prefetch("items", queryset=product_items()))
    return {product.pk: PurchaseOptions(product, list(product.items.all()), credit) for product in products}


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
        limits[line.pk] = max(0, option.quantity - used[option.pool(line.product_id)] + line.qty) if option else 0
    return limits


def product_cart_context(inventory, cart):
    shared = any(opt.physical_id for opt in inventory.choices.values())
    other_usage = cart_usage(list(cart.exclude(product=inventory.product)))[0] if shared else {}
    return inventory.detail_context(cart.filter(product=inventory.product).values_list("size", "model", "qty"), other_usage=other_usage)


def purchase_lines(lines, *, used=None, credit=None):
    inventories = inventories_for_lines(lines, credit)
    quantities = Counter(used or {})
    credit = credit or {}
    selections = []
    for line in lines:
        inventory = inventories.get(line.product_id)
        if inventory is None:
            raise UnavailableSelection("Продуктът вече не е наличен.")
        option = inventory.resolve(line.size, line.model)
        key = option.pool(inventory.product.pk)
        quantities[key] += line.qty or 0
        if not line.qty or line.qty < 1 or quantities[key] > option.quantity + credit.get(option.physical_id, 0):
            raise UnavailableSelection("Недостатъчна наличност.")
        price = inventory.product.catalog_price
        if price is None or price + option.delta < 0:
            raise UnavailableSelection("Цената на продукта не е налична.")
        selections.append((line, inventory.product, option, price + option.delta))
    return selections


def validate_purchase(lines, *, other_usage=None):
    return [price for _, _, _, price in purchase_lines(lines, used=other_usage)]


def validate_order_stock(order):
    credit = dict(order.stock_allocations.values_list("item_id", "quantity"))
    purchase_lines([line for line in order.order_items.all() if not line.is_prize], credit=credit)


@transaction.atomic
def allocate_order_stock(order):
    """Allocate physical stock once, before accepting cash or handing a session to Stripe."""
    Order.objects.select_for_update().only("pk").get(pk=order.pk)
    credit = dict(order.stock_allocations.values_list("item_id", "quantity"))
    lines = [line for line in order.order_items.all() if not line.is_prize]
    selected = purchase_lines(lines, credit=credit)
    staged = {option.staged_id for _, _, option, _ in selected if option.staged_id}
    if staged:
        # Keep a staged checkout and a simultaneous stock cutover in a defined order.
        states = list(PhysicalItem.objects.select_for_update().filter(pk__in=staged)
                      .order_by("pk").values_list("active", flat=True))
        if any(states):
            selected = purchase_lines(lines, credit=credit)
    required = Counter()
    for line, product, option, _ in selected:
        if option.physical_id:
            required[option.physical_id] += line.qty
        line.listing_no = product.product_no
        line.packed_item_no = option.item_no
    if credit and required != credit:
        raise UnavailableSelection("Запазените артикули вече не съответстват на поръчката.")
    if not credit:
        for pk, qty in sorted(required.items()):
            if not PhysicalItem.objects.filter(pk=pk, quantity__gte=qty).update(quantity=F("quantity") - qty):
                raise UnavailableSelection("Недостатъчна наличност.")
            OrderStockAllocation.objects.create(order=order, item_id=pk, quantity=qty)
    OrderItem.objects.bulk_update(lines, ["listing_no", "packed_item_no"])


@transaction.atomic
def release_order_stock(order):
    Order.objects.select_for_update().only("pk").get(pk=order.pk)
    allocations = order.stock_allocations.order_by("item_id")
    for item_id, qty in allocations.values_list("item_id", "quantity"):
        PhysicalItem.objects.filter(pk=item_id).update(quantity=F("quantity") + qty)
    allocations.delete()
