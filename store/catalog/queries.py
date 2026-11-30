from collections import defaultdict
from dataclasses import replace

from django.conf import settings
from django.db.models import Count, Exists, F, OuterRef, Prefetch, Q
from django.urls import reverse

from store.models import ColorGroup, DeviceModel, Gallery, Product, ProductItem, Size

PLACEMENTS = Product.additional_categories.through
COLORS = Product.colors.through


def public_products(taxonomy):
    earlier = Product.objects.filter(
        status="published", category_id=OuterRef("category_id"), slug=OuterRef("slug"),
        sku__lt=OuterRef("sku"),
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


def compatibility_enabled(state, taxonomy, scope):
    selected = taxonomy.descendants(*state.category) if state.category else scope
    approved = taxonomy.descendants(*settings.CATALOG_COMPATIBILITY_ROOTS)
    return bool(selected and selected <= approved)


def matching_items(state):
    items = ProductItem.objects.filter(product_id=OuterRef("product_id"))
    matches = ProductItem.objects.alias(
        requires_size=Exists(items.filter(size_id__isnull=False)),
        requires_model=Exists(items.filter(device_models__isnull=False)),
    ).filter(
        Q(requires_size=False) | Q(size_id__isnull=False),
        Q(requires_model=False) | Q(device_models__isnull=False),
    )
    if state.size:
        matches = matches.filter(size_id__in=state.size)
    if state.device:
        matches = matches.filter(device_models__in=state.device)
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


def category_counts(products, taxonomy):
    ids = products.values("pk")
    primary = products.values_list("pk", "category_id")
    additional = PLACEMENTS.objects.filter(
        product_id__in=ids, category_id__in=taxonomy.paths,
    ).values_list("product_id", "category_id")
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
        "colors__products", filter=Q(colors__products__in=products.values("pk")), distinct=True,
    )).values("id", "name_bg", "hex_code", "count").order_by("name_bg", "pk")


def compatibility_options(products, state, taxonomy):
    options = {}
    for key, model, relation in (
        ("device", DeviceModel, "product_items"), ("size", Size, "items"),
    ):
        other = replace(state, **{key: ()})
        candidates = filtered_products(products, other, taxonomy)
        matches = matching_items(other).filter(product_id__in=candidates.values("pk"))
        options[key] = list(model.objects.annotate(count=Count(
            f"{relation}__product_id", filter=Q(**{f"{relation}__in": matches}), distinct=True,
        )).values("id", "name", "count").order_by("sort_order", "name"))
    return options


def product_cards(products, state):
    products = products.with_catalog_price()
    orders = {
        "newest": ("-date", "pk"),
        "price-asc": (F("catalog_price").asc(nulls_last=True), "sku", "pk"),
        "price-desc": (F("catalog_price").desc(nulls_last=True), "sku", "pk"),
    }
    order = orders.get(state.sort, ("search_rank", "sku", "pk") if state.q else ("sku", "pk"))
    return products.order_by(*order).defer("description").prefetch_related(Prefetch(
        "gallery_images", queryset=Gallery.objects.exclude(image="").order_by("position", "pk")[:1],
        to_attr="catalog_gallery",
    ))


def prepare_cards(cards, taxonomy):
    for product in cards:
        branch = taxonomy.ancestors[product.category_id]
        product.catalog_category = taxonomy.categories[product.category_id].title
        product.catalog_root = taxonomy.categories[branch[0]].title if len(branch) > 1 else ""
        product.catalog_url = reverse("store:product_detail", args=[taxonomy.paths[product.category_id], product.slug])
