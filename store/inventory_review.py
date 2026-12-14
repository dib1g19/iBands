"""Resolve inventory suggestions for each sellable catalog choice."""
import re
from collections import Counter, defaultdict

from django.db import transaction
from django.db.models import Prefetch, Q
from django.db.models.functions import Lower

from store.models import BundleComponent, InventoryItem, Product, ProductVariant


def normalized(value):
    return re.sub(r"[^\w]+", "", str(value or "").casefold().replace("+", "plus"))


def color_key(value):
    # Alternate spellings present in the imported Inventory List.
    spelling = {"levender": "lavender", "levander": "lavender", "pistacio": "pistachio",
                "orignal": "original", "platinium": "platinum", "gray": "grey"}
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


def color_matches(item, display_colors, tags, name, category):
    color = re.sub(r"\s*\([^()]+\)\s*$", "", item.color)
    if not color:
        return not tags
    key = color_key(color)
    if key in display_colors or (normalized(name) == normalized(item.item_type) and tags == {key}):
        return True
    family = re.sub(r"\s+(band|loop)$", "", category.strip(), flags=re.I)
    if color_key(f"{family} {name}") == color_key(f"{item.item_type} {color}"):
        # The website calls it "Silicone band / Luminous Green", Excel "Silicone Luminous / Green".
        return True
    if color_key(family) != color_key(item.item_type):
        return False
    if tags == {key} and (color_key(name), key) in {("midnightblue", "midnight"), ("whitesand", "white")}:
        return True
    shade = re.fullmatch(r"(.+) (light|dark)", color, re.I)
    if shade and color_key(name) == color_key(f"{shade[2]} {shade[1]}"):
        return True
    # Elite records list the buckle color first, e.g. "Titanium Blue".
    if item.make.casefold() == "apple" and family.casefold() == "elite":
        buckle = re.fullmatch(r"(.+) (black|titanium) buckle", name, re.I)
        return bool(buckle and key == color_key(f"{buckle[2]} {buckle[1]}"))
    return False


def band_packing_code(product_no, variant):
    """Recognize the catalog's platform suffixes and its S/L labels for 20/22 mm bands."""
    number = re.fullmatch(r"\d+([agsu]?)", product_no, re.I)
    if not number or not variant.previous_item_code:
        return ""
    sku = variant.previous_item_code.lower()
    platform = number[1].lower()
    suffix = "s" if platform in ("", "u") else platform
    if sku.endswith(suffix) and re.search(r"\d+.$", sku):
        return sku[:-1]
    if not platform and variant.size_id and not variant.device_models.all():
        width = size_key(variant.size.name)
        if (sku[-1], width) in {("s", "20mm"), ("l", "22mm")} and re.search(r"[^\d][sl]$", sku):
            return sku[:-1] + width[:-2]
    return ""


def band_fit(item, product_no, devices, size, connectors):
    # The code specifies the source band width. The listing specifies the destination.
    millimeters = re.fullmatch(r"(\d+)mm", size_key(item.size))
    number = re.fullmatch(r"\d+([agsu]?)", product_no, re.I)
    if not number or not millimeters or item.make.casefold() not in {"samsung", "garmin"}:
        return False
    source = millimeters[1]
    if not re.search(rf"(?<!\d){source}$", item.item_no):
        return False
    platform = number[1].lower()
    if not devices:
        target = re.fullmatch(r"(\d+)mm", size_key(size))
        if platform == "g":
            return bool(target and ("quickfit", source, target[1]) in connectors)
        return platform in {"", "s"} and size_key(size) == size_key(item.size)
    if size:
        return False
    if platform in {"s", "u"} and devices == ["Samsung Galaxy Watch Ultra"]:
        return ("samsung ultra", source, "ultra") in connectors
    if platform in {"", "a"}:
        # Inventory Main names these two Apple adapter families using the older case widths.
        sockets = {"small": "38/40/41", "large": "42/44/45/49"}
        for device in devices:
            case = watch_case(device)
            if not case or ("apple watch", source, sockets[case[0]]) not in connectors:
                return False
        return True
    return False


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


def listing_review(*, prefix="", product_id=None, lock=False, review_links=()):
    parts = Prefetch("bundle_components", queryset=BundleComponent.objects.select_related("item").order_by("pk"))
    choices = ProductVariant.objects.select_related("size", "inventory_item").prefetch_related("device_models", "former_codes", parts).order_by("pk")
    products = Product.objects.filter(is_mystery_box=False).select_related("category", "inventory_item").order_by("pk" if lock else "product_no")
    if prefix:
        products = products.filter(product_no__istartswith=prefix)
    if product_id is not None:
        products = products.filter(pk=product_id)
    if lock:
        # FOR NO KEY UPDATE permits checkout to reference listings during a catalog pass.
        products = products.select_for_update(of=("self",), no_key=True)
        choices = choices.select_for_update(of=("self",), no_key=True)
    products = list(products.prefetch_related("colors", "former_codes", Prefetch("items", queryset=choices), parts))
    packing_codes = {v.pk: band_packing_code(p.product_no, v) for p in products for v in p.items.all()
                     if v.previous_item_code and (not v.inventory_item_id or ("productvariant", str(v.pk)) in review_links)}
    inventory = InventoryItem.objects.filter(historical_only=False).order_by("item_no")
    if product_id is not None:
        # A product save only needs inventory rows whose codes it could actually link.
        codes = {(v.previous_item_code or "").lower() for p in products for v in p.items.all()}
        codes.update((p.previous_item_code or "").lower() for p in products)
        codes.update(packing_codes.values())
        inventory = inventory.annotate(code=Lower("item_no")).filter(Q(code__in=codes - {""}) | Q(make__iexact="Connector"))
    by_group = defaultdict(list)
    by_code = defaultdict(list)
    by_description = defaultdict(list)
    connectors = set()
    for item in inventory:
        if item.make.casefold() == "connector" and (ends := connector_size(item.size)):
            connectors.add((item.item_type.strip().casefold(), *ends))
        by_group[item.group_no.casefold()].append(item)
        by_code[item.item_no.casefold()].append(item)
        by_description[normalized(item.item_type), normalized(item.color)].append(item)
    for product in products:
        phone = bool(re.match(r"^4[0-9]{2}", product.product_no))
        category = product.category.title if product.category_id else product.name
        title = normalized(category)
        tags = {color_key(c.name_en) for c in product.colors.all()}
        labels = [product.name, product.name.rsplit(" - ", 1)[-1], *re.findall(r'["“]([^"”]+)["”]', product.name)]
        colors = tags | {normalized(label) for label in labels}
        display_colors = {color_key(re.sub(r"\s+buckle$", "", label, flags=re.I)) for label in labels}
        variants = list(product.items.all())
        # Website group numbers can have a different meaning in Excel after renumbering.
        linked_groups = Counter(v.inventory_item.group_no.casefold() for v in variants if v.inventory_item_id)
        number = product.product_no.casefold()
        numbered = re.fullmatch(r"(\d+[a-z]?) - .+", number)
        group = re.sub(r"(?<=\d)[a-z]$", "", numbered[1] if numbered else number)
        for variant in variants or [None]:
            choice = variant or product
            sku = (variant.previous_item_code if variant else product.previous_item_code) or ""
            size = variant.size.name if variant and variant.size_id else ""
            devices = [d.name for d in variant.device_models.all()] if variant else []
            components = list(choice.bundle_components.all())
            if components:
                yield {"product": product, "variant": variant, "sku": sku, "size": variant.size if variant else None,
                       "devices": devices, "status": "Linked", "candidates": [part.item for part in components],
                       "components": components, "group_differs": False, "reason": ""}
                continue
            reason = ""
            linked = choice.inventory_item
            if linked and (choice._meta.model_name, str(choice.pk)) not in review_links:
                candidates = [linked]
                status = "Linked"
            else:
                groups = {group}
                if phone and linked_groups:
                    # A link under review cannot establish its own inventory group.
                    groups = {g for g, count in linked_groups.items()
                              if not linked or not variant or g != linked.group_no.casefold() or count > 1} or groups
                codes = by_code.get(sku.casefold(), [])
                band_code = packing_codes.get(variant.pk, "") if variant and not codes else ""
                if band_code:
                    codes = by_code.get(band_code, [])
                exact = codes[0] if len(codes) == 1 else None
                item = linked or exact
                if item:
                    reasons = []
                    if linked and exact and linked != exact:
                        reasons.append(f"The previous website code points to {exact.item_no}, while the linked item is {linked.item_no}")
                    if groups != {item.group_no.casefold()}:
                        reasons.append(f"Website Product No. differs from the inventory Product No. {item.group_no}")
                    if not color_matches(item, display_colors, tags, product.name, category):
                        reasons.append(f'Color differs from inventory “{item.color}”' if item.color else "Color is blank in inventory")
                    fits = not band_code and inventory_fit(item, devices, size, phone)
                    if not fits and not (variant and band_fit(item, product.product_no, devices, size, connectors)):
                        reasons.append("Size or compatible models differ or are missing")
                    if variants and product.inventory_item_id:
                        reasons.append("The parent product also has an Item No.")
                    if reasons:
                        reason = ". ".join(reasons) + "."
                if linked:
                    status, candidates = "Linked", [linked]
                elif exact and not reason:
                    status, candidates = "SKU match", [exact]
                else:
                    pool = [item for key in sorted(groups) for item in by_group.get(key, [])]
                    if not pool:
                        pool = [i for color in colors for i in by_description.get((title, color), [])]
                    matches = [i for i in pool if color_matches(i, display_colors, tags, product.name, category)
                               and inventory_fit(i, devices, size, phone)]
                    candidates = list(dict.fromkeys(codes + (matches or pool)))
                    if len(matches) == 1 and not codes and (not phone or linked_groups):
                        status = "Suggested"
                    else:
                        status = "Review" if candidates else "Unmatched"
                if not item:
                    if not sku:
                        reason = "Select the Item No. packed for this product or variant."
                    elif codes:
                        reason = "Several inventory codes differ only by letter case."
                    else:
                        reason = "Confirm the Item No. using the product, color and fit."
            yield {"group_differs": bool(linked and group != linked.group_no.casefold()), "reason": reason, "product": product, "variant": variant, "sku": sku, "size": variant.size if variant else None, "devices": devices,
                   "candidates": candidates, "status": status}


@transaction.atomic
def link_exact_matches(*, product_id=None, apply=False):
    """Fill empty packing links only. Review and persistence share the same exact-match rule."""
    matches = defaultdict(list)
    for row in listing_review(product_id=product_id, lock=apply):
        if row["status"] == "SKU match":
            choice = row["variant"] or row["product"]
            choice.inventory_item_id = row["candidates"][0].pk
            matches[type(choice)].append(choice)
    if not apply:
        return sum(map(len, matches.values()))
    return sum(model.objects.filter(inventory_item__isnull=True).bulk_update(choices, ["inventory_item"], batch_size=250)
               for model, choices in matches.items())
