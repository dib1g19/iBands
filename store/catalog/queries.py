from collections import defaultdict
from dataclasses import replace
from urllib.parse import urlencode

from django.db.models import BigIntegerField, Case, Count, Exists, F, OuterRef, Prefetch, Q, When, Window
from django.db.models.functions import RowNumber
from django.urls import reverse

from store.models import ColorGroup, DeviceModel, Gallery, Product, ProductVariant, Size

PLACEMENTS = Product.additional_categories.through
COLORS = Product.colors.through
ITEM_DEVICES = ProductVariant.device_models.through


def public_products(taxonomy):
    earlier = Product.objects.filter(
        status="published", category_id=OuterRef("category_id"), slug=OuterRef("slug"),
        pk__lt=OuterRef("pk"),
    )
    return (
        Product.objects.filter(status="published", category_id__in=taxonomy.paths, slug__regex=r"^[-a-zA-Z0-9_]+$")
        .filter(~Exists(earlier))
        .defer("catalog_title_tokens", "catalog_description_tokens").order_by()
    )


def scope_products(products, category_ids):
    return products.filter(
        Q(category_id__in=category_ids) | Q(Exists(PLACEMENTS.objects.filter(
            product_id=OuterRef("pk"), category_id__in=category_ids,
        )))
    )


def matching_items(state):
    matches = ProductVariant.objects.all()
    item_devices = ITEM_DEVICES.objects.filter(productvariant_id=OuterRef("pk"))
    # Match the product page's rule for a product that requires a size or model.
    if state.size:
        matches = matches.filter(size_id__in=state.size)
    else:
        sized_items = ProductVariant.objects.filter(product_id=OuterRef("product_id"), size_id__isnull=False)
        matches = matches.filter(Q(size_id__isnull=False) | ~Exists(sized_items))
    if state.device:
        matches = matches.filter(Exists(item_devices.filter(devicemodel_id__in=state.device)))
    else:
        product_devices = ITEM_DEVICES.objects.filter(productvariant__product_id=OuterRef("product_id"))
        matches = matches.filter(Exists(item_devices) | ~Exists(product_devices))
    return matches.order_by()


def filtered_products(products, state, taxonomy):
    if state.category:
        products = scope_products(products, taxonomy.descendants(*state.category))
    if state.color:
        products = products.filter(Exists(COLORS.objects.filter(
            product_id=OuterRef("pk"), color__group_id__in=state.color,
        )))
    if state.device or state.size:
        products = products.filter(Exists(matching_items(state).filter(product_id=OuterRef("pk"))))
    return products


def card_key(prefix=""):
    # Negative category IDs group colourways without colliding with individual product IDs.
    return Case(
        When(**{prefix + "category__is_color_family": True}, then=-F(prefix + "category_id")),
        default=F(prefix + "pk"), output_field=BigIntegerField(),
    )


def family_cards(products, *order):
    return products.alias(family_position=Window(
        RowNumber(), partition_by=[card_key()], order_by=list(order),
    )).filter(family_position=1).order_by(*order)


def category_counts(products, taxonomy):
    ids = products.values("pk")
    primary = products.values_list(card_key(), "category_id")
    additional = PLACEMENTS.objects.filter(
        product_id__in=ids, category_id__in=taxonomy.paths,
    ).values_list(card_key("product__"), "category_id")
    options_by_category = defaultdict(list)
    for option in taxonomy.paths:
        for category_id in taxonomy.descendants(option):
            options_by_category[category_id].append(option)
    counts = defaultdict(set)
    for product_id, category_id in primary.union(additional, all=True).iterator():
        for option in options_by_category[category_id]:
            counts[option].add(product_id)
    return {option: len(products) for option, products in counts.items()}


def color_options(products):
    return ColorGroup.objects.annotate(count=Count(
        card_key("colors__products__"), filter=Q(colors__products__in=products.values("pk")), distinct=True,
    )).values("id", "name_bg", "hex_code", "count").order_by("name_bg", "pk")


def compatibility_options(products, state, taxonomy):
    options = {}
    candidates = filtered_products(products, replace(state, device=(), size=()), taxonomy)
    for key, model, relation in (
        ("device", DeviceModel, "product_variants"), ("size", Size, "items"),
    ):
        other = replace(state, **{key: ()})
        matches = matching_items(other).filter(product_id__in=candidates.values("pk"))
        options[key] = list(model.objects.annotate(count=Count(
            card_key(f"{relation}__product__"), filter=Q(**{f"{relation}__in": matches}), distinct=True,
        )).values("id", "name", "count").order_by("sort_order", "name"))
    return options


def product_cards(products, state):
    products = products.with_catalog_price()
    orders = {
        "newest": ("-date", "pk"),
        "price-asc": (F("catalog_price").asc(nulls_last=True), "product_no", "pk"),
        "price-desc": (F("catalog_price").desc(nulls_last=True), "product_no", "pk"),
    }
    order = orders.get(state.sort, ("search_rank", "product_no", "pk") if state.q else ("product_no", "pk"))
    # Keep the best search match within each family even when sorting the cards by price or date.
    family_order = ("search_rank", *order) if state.q and state.sort else order
    return family_cards(products, *family_order).order_by(*order).defer("description").prefetch_related(Prefetch(
        "gallery_images", queryset=Gallery.objects.exclude(image="").order_by("position", "pk")[:1],
        to_attr="catalog_gallery",
    ))


def prepare_cards(cards, taxonomy, selection, state):
    query = f" {state.q.casefold()} "
    for product in cards:
        root_id = taxonomy.ancestors[product.category_id][0]
        product.catalog_root = taxonomy.categories[root_id].title
        product.category = taxonomy.categories[product.category_id]
        named_product = state.q and product.name.casefold() != product.category.title.casefold() and (
            f" {product.name.casefold()} " in query
        )
        product.show_product_photo = (
            state.color or getattr(product, "matched_colour", False) or named_product
            or getattr(product, "search_rank", None) == 0
        )
        product.catalog_url = reverse("store:product_detail", args=[taxonomy.paths[product.category_id], product.slug])
        if selection and product.category.is_color_family:
            product.catalog_url += "?" + urlencode(selection)
