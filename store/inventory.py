from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from django.db import transaction
from django.db.models import F, Prefetch, Q

from store.outgoing import available, live
from store.catalog.queries import public_products
from store.catalog.taxonomy import Taxonomy
from store.models import TEMPORARY_STOCK, BundleComponent, Order, OrderItem, InventoryItem, ProductVariant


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


def product_variants():
    return ProductVariant.objects.select_related("size", "inventory_item").prefetch_related("device_models").order_by("pk")


def purchase_option(source, item_id, delta=Decimal("0"), fit=""):
    number = source.inventory_item.item_no if source.inventory_item_id else ""
    return PurchaseOption(item_id, delta, fit, number)


def live_capacities(choices, used, exclude_order=None, stock_by_choice=None):
    """Remaining sellable units per choice after demand for shared components."""
    by_variant = {variant: product for product,variant in choices if variant is not None}
    simple = [product for product,variant in choices if variant is None]
    recipes = {key: Counter({code: 1}) if code else Counter() for key,code in choices.items()}
    bundled = set()
    parts = BundleComponent.objects.filter(Q(product_id__in=simple) | Q(variant_id__in=by_variant))
    for product,variant,code,qty in parts.values_list("product_id","variant_id","item__item_no","quantity"):
        key = (product or by_variant.get(variant), variant)
        if key not in bundled:
            recipes[key] = Counter()
            bundled.add(key)
        recipes[key][code] += qty
    codes = {code for parts in recipes.values() for code in parts}
    items = dict(InventoryItem.objects.filter(item_no__in=codes).values_list("item_no","pk"))
    stock = available(items.values(),exclude_order=exclude_order)
    demand = Counter()
    for key,parts in recipes.items():
        for code,qty in parts.items():
            demand[code] += used[key]*qty
    remaining = {}
    for key,parts in recipes.items():
        if stock_by_choice is not None:
            stock_by_choice[key]=min((stock[items[code]]//qty for code,qty in parts.items()),default=TEMPORARY_STOCK)
        remaining[key] = min(((stock[items[code]]-demand[code])//qty for code,qty in parts.items()),
                             default=TEMPORARY_STOCK-used[key])
    return remaining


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
            option = purchase_option(item, item.pk, item.price_delta or Decimal("0"), item.wrist_fit)
            for device in devices or [None]:
                key = (item.size.name if item.size else None, device.name if device else None)
                self.choices.setdefault(key, option)
        if not items:
            self.choices[None, None] = purchase_option(product, None)
        self.single_model = next(iter(self.devices)) if len(self.devices) == 1 else None

    def resolve(self, size, device):
        key = (size or None, device or self.single_model)
        if key not in self.choices:
            raise UnavailableSelection("Избраната комбинация не е налична.")
        return self.choices[key]

    def detail_context(self, cart_lines=(), other_choices=None, other_usage=None):
        used = Counter()
        for size, model, qty in cart_lines:
            try:
                option = self.resolve(size, model)
            except UnavailableSelection:
                continue
            used[option.pool(self.product.pk)] += qty
        capacities = {}
        stock = {}
        if live():
            choices = dict(other_choices or {})
            choices.update({o.pool(self.product.pk):o.item_no for o in self.choices.values()})
            used.update(other_usage or {})
            capacities = live_capacities(choices,used,stock_by_choice=stock)
        rows = []
        for (size, device), option in self.choices.items():
            row = {"size": size, "model": device, "delta": float(option.delta), "stock": max(0,stock.get(option.pool(self.product.pk), TEMPORARY_STOCK)),
                   "qty": max(0, capacities.get(option.pool(self.product.pk), TEMPORARY_STOCK - used[option.pool(self.product.pk)])),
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
    products = products.select_related("inventory_item").prefetch_related(Prefetch("items", queryset=product_variants()))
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
    remaining = live_capacities({resolved[l.pk].pool(l.product_id):resolved[l.pk].item_no for l in lines if l.pk in resolved},used) if live() else {}
    limits = {}
    for line in lines:
        option = resolved.get(line.pk)
        limits[line.pk] = max(0, remaining.get(option.pool(line.product_id),TEMPORARY_STOCK - used[option.pool(line.product_id)]) + line.qty) if option else 0
    return limits


def product_cart_context(inventory, cart):
    if live():
        others=list(cart.exclude(product=inventory.product))
        used, resolved=cart_usage(others)
        choices={resolved[l.pk].pool(l.product_id):resolved[l.pk].item_no for l in others if l.pk in resolved}
        return inventory.detail_context(cart.filter(product=inventory.product).values_list("size","model","qty"),choices,used)
    return inventory.detail_context(cart.filter(product=inventory.product).values_list("size", "model", "qty"))


def purchase_lines(lines, *, exclude_order=None, check_stock=True):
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
        if not line.qty or line.qty < 1 or (not live() and quantities[key] > TEMPORARY_STOCK):
            raise UnavailableSelection("Недостатъчна наличност.")
        price = inventory.product.catalog_price
        if price is None or price + option.delta < 0:
            raise UnavailableSelection("Цената на продукта не е налична.")
        selections.append((line, inventory.product, option, price + option.delta))
    if live() and check_stock:
        remaining=live_capacities({o.pool(p.pk):o.item_no for _,p,o,_ in selections},quantities,exclude_order)
        if any(v<0 for v in remaining.values()):
            raise UnavailableSelection("Недостатъчна наличност.")
    return selections


def validate_order_stock(order):
    return purchase_lines([line for line in order.order_items.all() if not line.is_prize], exclude_order=order.pk)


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


def record_packing_codes(order, *, reserve=True):
    """Keep the original packing instructions across payment retries and reopening."""
    current = purchase_lines([line for line in order.order_items.all() if not line.is_prize],
                             exclude_order=order.pk, check_stock=False)
    missing = [(line, product, option) for line, product, option, _ in current
               if not line.listing_no and not line.packed_item_no and not line.packed_components]
    if missing:
        snapshots = order_packing(missing)
        for line, _, _ in missing:
            for field, value in snapshots[line.pk].items():
                setattr(line, field, value)
        OrderItem.objects.bulk_update([line for line, _, _ in missing], ["listing_no", "packed_item_no", "packed_components"])

    from store.outgoing import hold_order, live
    if reserve and live():
        hold_order(order)


@transaction.atomic
def release_order_stock(order):
    Order.objects.select_for_update().only("pk").get(pk=order.pk)
    allocations = order.stock_allocations.order_by("item_id")
    from store.outgoing import live
    if live():
        allocations.delete()
        return
    for item_id, qty in allocations.values_list("item_id", "quantity"):
        InventoryItem.objects.filter(pk=item_id).update(quantity=F("quantity") + qty)
    allocations.delete()
