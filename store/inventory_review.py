"""Read-only listing suggestions. Links are always approved separately in Products."""
import re
from collections import defaultdict

from django.db.models import Prefetch

from store.models import PhysicalItem, Product, ProductItem


def normalized(value):
    return re.sub(r"[^\w]+", "", str(value or "").casefold())


def phone_fit(item, devices, size):
    # Excel lists compatible models together, e.g. "17 pro | 18 pro".
    make = normalized(item.make)

    def model(value):
        return normalized(value).removeprefix(make)

    fits = {model(part) for part in item.size.split("|") if part.strip()}
    if devices:
        return all(model(device) in fits for device in devices)
    return bool(size and model(size) in fits)


def listing_review(*, series_400=False):
    by_group = defaultdict(list)
    by_code = {}
    by_description = defaultdict(list)
    for item in PhysicalItem.objects.order_by("item_no"):
        by_group[item.group_no.casefold()].append(item)
        by_code[item.item_no.casefold()] = item
        by_description[normalized(item.item_type), normalized(item.color)].append(item)

    choices = ProductItem.objects.select_related("size", "physical_item").prefetch_related("device_models").order_by("pk")
    products = Product.objects.select_related("category", "physical_item").prefetch_related(
        "colors", Prefetch("items", queryset=choices)
    ).order_by("product_no")
    if series_400:
        products = products.filter(product_no__regex=r"^4[0-9]{2}")
    for product in products:
        phone = bool(re.match(r"^4[0-9]{2}", product.product_no))
        title = normalized(product.category.title if product.category_id else product.name)
        colors = {normalized(product.name), *(normalized(c.name_en) for c in product.colors.all())} - {""}
        variants = list(product.items.all())
        # Website group numbers can have a different meaning in Excel after renumbering.
        linked_groups = {v.physical_item.group_no.casefold() for v in variants if v.physical_item_id}
        for variant in variants or [None]:
            choice = variant or product
            sku = (variant.sku if variant else product.item_no) or ""
            size = normalized(variant.size.name if variant and variant.size_id else "")
            devices = [d.name for d in variant.device_models.all()] if variant else []
            if choice.physical_item_id:
                candidates = [choice.physical_item]
                status = "Active" if choice.physical_item.active else "Approved for staging"
            else:
                group = re.sub(r"(?<=\d)[a-z]$", "", product.product_no.casefold())
                groups = linked_groups if phone and linked_groups else {group}
                pool = [item for key in sorted(groups) for item in by_group.get(key, [])]
                exact = by_code.get(sku.casefold())
                if not pool:
                    pool = [i for color in colors for i in by_description.get((title, color), [])]

                def fits(item):
                    if phone:
                        return phone_fit(item, devices, size)
                    return not size or size == normalized(item.size)

                matches = [i for i in pool if fits(i)
                           and (not i.color or normalized(i.color) in colors)]
                candidates = list(dict.fromkeys(([exact] if exact else []) + (matches or pool)))
                if (exact and (not phone or exact.group_no.casefold() in groups)
                        and (not pool or exact in matches)
                        and (not exact.color or normalized(exact.color) in colors)
                        and fits(exact)):
                    candidates, status = [exact], "SKU match"
                elif len(matches) == 1 and not exact and (not phone or linked_groups):
                    status = "Suggested"
                elif candidates:
                    status = "Review"
                else:
                    status = "Unmatched"
            yield {"product": product, "variant": variant, "sku": sku, "size": variant.size if variant else None, "devices": devices,
                   "candidates": candidates, "status": status}
