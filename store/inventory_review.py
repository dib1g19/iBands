"""Read-only listing suggestions. Links are always approved separately in Products."""
import re
from collections import defaultdict

from django.db.models import Prefetch

from store.models import PhysicalItem, Product, ProductItem


def normalized(value):
    return re.sub(r"[^\w]+", "", str(value or "").casefold())


def excluded(number, *names):
    return bool(re.match(r"^4\d{2}", str(number))) or any("iphone" in normalized(name) for name in names)


def listing_excluded(product):
    category = product.category
    names = [product.name]
    while category is not None:
        names.append(category.title)
        category = category.parent
    return excluded(product.product_no, *names)


def listing_review():
    by_group = defaultdict(list)
    by_code = {}
    by_description = defaultdict(list)
    for item in PhysicalItem.objects.order_by("item_no"):
        if excluded(item.group_no, item.make, item.item_type):
            continue
        by_group[item.group_no.casefold()].append(item)
        by_code[item.item_no.casefold()] = item
        by_description[normalized(item.item_type), normalized(item.color)].append(item)

    choices = ProductItem.objects.select_related("size", "physical_item").order_by("pk")
    products = Product.objects.select_related("category__parent__parent__parent", "physical_item").prefetch_related(
        "colors", Prefetch("items", queryset=choices)
    ).order_by("product_no")
    for product in products:
        if listing_excluded(product):
            continue
        title = normalized(product.category.title if product.category_id else product.name)
        colors = {normalized(product.name), *(normalized(c.name_en) for c in product.colors.all())} - {""}
        for variant in list(product.items.all()) or [None]:
            choice = variant or product
            sku = (variant.sku if variant else product.item_no) or ""
            size = normalized(variant.size.name if variant and variant.size_id else "")
            if choice.physical_item_id:
                candidates = [choice.physical_item]
                status = "Active" if choice.physical_item.active else "Approved for staging"
            else:
                group = re.sub(r"(?<=\d)[a-z]$", "", product.product_no.casefold())
                pool = by_group.get(group, [])
                exact = by_code.get(sku.casefold())
                if not pool:
                    pool = [i for color in colors for i in by_description.get((title, color), [])]
                matches = [i for i in pool if (not size or size == normalized(i.size))
                           and (not i.color or normalized(i.color) in colors)]
                candidates = list(dict.fromkeys(([exact] if exact else []) + (matches or pool)))
                if (exact and (not pool or exact in matches)
                        and (not exact.color or normalized(exact.color) in colors)
                        and (not size or size == normalized(exact.size))):
                    candidates, status = [exact], "SKU match"
                elif len(matches) == 1 and not exact:
                    status = "Suggested"
                elif candidates:
                    status = "Review"
                else:
                    status = "Unmatched"
            yield {"product": product, "variant": variant, "sku": sku, "size": variant.size if variant else None,
                   "candidates": candidates, "status": status}
