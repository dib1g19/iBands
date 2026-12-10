"""Resolve inventory suggestions for each sellable catalog choice."""
import re
from collections import defaultdict

from django.db import transaction
from django.db.models import Prefetch
from django.db.models.functions import Lower

from store.models import PhysicalItem, Product, ProductItem


def normalized(value):
    return re.sub(r"[^\w]+", "", str(value or "").casefold().replace("+", "plus"))


def color_key(value):
    # Alternate spellings present in the imported Inventory List.
    spelling = {"levender": "lavender", "levander": "lavender", "pistacio": "pistachio", "orignal": "original"}
    return normalized(" ".join(spelling.get(word, word) for word in value.casefold().split()))


def connector_size(value):
    parts = re.fullmatch(r"(\d+)(?:\s*mm)?\s*(?:към|->|→)\s*(ultra|\d+(?:/\d+)*)(?:\s*mm)?",
                         value.strip(), re.I)
    return (parts[1], parts[2].lower()) if parts else None


# 42 mm moved from the large case to the small case with Series 10.
WATCH_CASES = {
    "38": ("small", {"1", "2", "3"}), "40": ("small", {"4", "5", "6", "se", "se2", "se3"}),
    "41": ("small", {"7", "8", "9"}), "44": ("large", {"4", "5", "6", "se", "se2", "se3"}),
    "45": ("large", {"7", "8", "9"}), "46": ("large", {"10", "11", "12"}),
}


def watch_case(device):
    label = device.casefold().removeprefix("apple watch ").strip()
    if re.fullmatch(r"ultra(?: [1-4](?:/[1-4])*)? 49\s*mm", label):
        return "large", "49mm"
    match = re.fullmatch(r"series ([\w/]+) (\d+)\s*mm", label)
    if not match:
        return None
    generations = set(match[1].split("/"))
    mm = match[2]
    if mm == "42":
        if generations <= {"1", "2", "3"}:
            return "large", "42mm"
        if generations <= {"10", "11", "12"}:
            return "small", "42mm"
    elif mm in WATCH_CASES:
        family, supported = WATCH_CASES[mm]
        if generations <= supported:
            return family, mm + "mm"
    return None


def size_key(label):
    return "".join(label.casefold().split()).replace("+", "plus")


def model_key(label, make):
    key = size_key(label).removeprefix(size_key(make))
    if make.casefold() == "iphone":
        key = re.sub(r"^(\d+)pm$", r"\1promax", key)
    if make.casefold() == "mi band":
        key = key.removeprefix("xiaomismartband")
        key = re.sub(r"^pro(\d+)$", r"\1pro", key)
    return key


def color_matches(item, display_colors, tags, name):
    color = re.sub(r"\s*\([^()]+\)\s*$", "", item.color)
    if not color:
        return not tags
    key = color_key(color)
    return key in display_colors or (normalized(name) == normalized(item.item_type) and tags == {key})


def inventory_fit(item, devices, size_label, phone):
    size = size_key(size_label)
    excel = size_key(item.size)
    cases = [watch_case(device) for device in devices]
    if item.make.casefold() == "apple" and excel.startswith(("small", "large")):
        return bool(cases) and all(case and case[0] + size == excel for case in cases)
    if cases and all(cases) and not size:
        widths = {size_key(part) for part in item.size.split("|")}
        return all(case[1] in widths for case in cases)
    if size and not phone:
        if item.make.casefold() == "connector":
            connector = connector_size(size_label)
            return not devices and connector is not None and connector == connector_size(item.size)
        if size != excel:
            return False
        if not devices:
            return True
        # Some band rows put the wrist length in SIZE and the device family in TYPE.
        supported = set()
        for part in item.item_type.split("|"):
            match = re.fullmatch(r"([a-z ]+?)\s*(\d+(?:/\d+)*)", part.strip(), re.I)
            if match:
                supported.update(normalized(match[1]) + n for n in match[2].split("/"))
        return all(normalized(device) in supported for device in devices)
    if devices:
        if not excel:
            return (item.make.casefold() == "samsung ultra"
                    and all(normalized(d) == "samsunggalaxywatchultra" for d in devices))
        supported = {model_key(part, item.make) for part in item.size.split("|") if part.strip()}
        labels = [*devices, size_label] if size else devices
        return all(model_key(label, item.make) in supported for label in labels)
    return size == excel and (bool(size) or not phone)


def listing_review(*, prefix="", product_id=None, lock=False):
    choices = ProductItem.objects.select_related("size", "physical_item").prefetch_related("device_models").order_by("pk")
    products = Product.objects.select_related("category", "physical_item").order_by("pk" if lock else "product_no")
    if prefix:
        products = products.filter(product_no__istartswith=prefix)
    if product_id is not None:
        products = products.filter(pk=product_id)
    if lock:
        # FOR NO KEY UPDATE permits checkout to reference listings during a catalog pass.
        products = products.select_for_update(of=("self",), no_key=True)
        choices = choices.select_for_update(of=("self",), no_key=True)
    products = list(products.prefetch_related("colors", Prefetch("items", queryset=choices)))
    inventory = PhysicalItem.objects.order_by("item_no")
    if product_id is not None:
        # A product save only needs inventory rows whose codes it could actually link.
        codes = {(v.sku or "").lower() for p in products for v in p.items.all()}
        codes.update((p.item_no or "").lower() for p in products)
        inventory = inventory.annotate(code=Lower("item_no")).filter(code__in=codes - {""})
    by_group = defaultdict(list)
    by_code = defaultdict(list)
    by_description = defaultdict(list)
    for item in inventory:
        by_group[item.group_no.casefold()].append(item)
        by_code[item.item_no.casefold()].append(item)
        by_description[normalized(item.item_type), normalized(item.color)].append(item)
    for product in products:
        phone = bool(re.match(r"^4[0-9]{2}", product.product_no))
        title = normalized(product.category.title if product.category_id else product.name)
        tags = {color_key(c.name_en) for c in product.colors.all()}
        labels = [product.name, product.name.rsplit(" - ", 1)[-1], *re.findall(r'["“]([^"”]+)["”]', product.name)]
        colors = tags | {normalized(label) for label in labels}
        display_colors = {color_key(re.sub(r"\s+buckle$", "", label, flags=re.I)) for label in labels}
        variants = list(product.items.all())
        # Website group numbers can have a different meaning in Excel after renumbering.
        linked_groups = {v.physical_item.group_no.casefold() for v in variants if v.physical_item_id}
        for variant in variants or [None]:
            choice = variant or product
            sku = (variant.sku if variant else product.item_no) or ""
            size = variant.size.name if variant and variant.size_id else ""
            devices = [d.name for d in variant.device_models.all()] if variant else []
            reason = ""
            if choice.physical_item_id:
                candidates = [choice.physical_item]
                status = "Linked"
            else:
                number = product.product_no.casefold()
                numbered = re.fullmatch(r"(\d+[a-z]?) - .+", number)
                group = re.sub(r"(?<=\d)[a-z]$", "", numbered[1] if numbered else number)
                groups = linked_groups if phone and linked_groups else {group}
                pool = [item for key in sorted(groups) for item in by_group.get(key, [])]
                codes = by_code.get(sku.casefold(), [])
                exact = codes[0] if len(codes) == 1 else None
                if not pool:
                    pool = [i for color in colors for i in by_description.get((title, color), [])]

                matches = [i for i in pool if color_matches(i, display_colors, tags, product.name) and inventory_fit(i, devices, size, phone)]
                candidates = list(dict.fromkeys(codes + (matches or pool)))
                if exact:
                    reasons = []
                    if groups != {exact.group_no.casefold()}:
                        reasons.append("Product No. and inventory group differ")
                    if not color_matches(exact, display_colors, tags, product.name):
                        reasons.append("Color differs or is missing")
                    if not inventory_fit(exact, devices, size, phone):
                        reasons.append("Size or compatible models differ or are missing")
                    if variants and (product.physical_item_id or product.item_no):
                        reasons.append("The parent listing also has a SKU or packing item")
                    if reasons:
                        status, reason = "Review", ". ".join(reasons) + "."
                    else:
                        candidates, status = [exact], "SKU match"
                elif len(matches) == 1 and not codes and (not phone or linked_groups):
                    status = "Suggested"
                elif candidates:
                    status = "Review"
                else:
                    status = "Unmatched"
                if not exact:
                    if not sku:
                        reason = "The listing has no SKU."
                    elif codes:
                        reason = "Several inventory codes differ only by letter case."
                    else:
                        reason = "No Inventory Item No. equals the Listing SKU."
            yield {"reason": reason, "product": product, "variant": variant, "sku": sku, "size": variant.size if variant else None, "devices": devices,
                   "candidates": candidates, "status": status}


@transaction.atomic
def link_exact_matches(*, product_id=None, apply=False):
    """Fill empty packing links only. Review and persistence share the same exact-match rule."""
    matches = defaultdict(list)
    for row in listing_review(product_id=product_id, lock=apply):
        if row["status"] == "SKU match":
            choice = row["variant"] or row["product"]
            choice.physical_item_id = row["candidates"][0].pk
            matches[type(choice)].append(choice)
    if not apply:
        return sum(map(len, matches.values()))
    return sum(model.objects.filter(physical_item__isnull=True).bulk_update(choices, ["physical_item"], batch_size=250)
               for model, choices in matches.items())
