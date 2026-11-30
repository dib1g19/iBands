from dataclasses import replace
import logging
import re
from time import perf_counter

from django.conf import settings
from django.core.paginator import EmptyPage, Paginator
from django.db.models import Value
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.cache import patch_vary_headers
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_safe

from customer.utils import get_user_wishlist_products
from store.catalog import queries
from store.catalog.search import folded, search_products, sku_lookup
from store.catalog.state import CatalogState, FACETS, SORTS, positive_int, valid_query
from store.catalog.taxonomy import Taxonomy
from store.models import Category, StoreThemeSettings

logger = logging.getLogger(__name__)
LISTINGS = {"shop", "sale", "category", "category_all_sub"}
LABELS = {
    "category": _("Категории"),
    "color": _("Цвят"),
    "device": _("Модел на устройство"),
    "size": _("Размер на продукта"),
}


def is_fragment(request):
    return (request.headers.get("HX-Request") == "true"
            and request.headers.get("HX-History-Restore-Request") != "true")


def compatible_state(state, taxonomy, scope):
    if (state.device or state.size) and not queries.compatibility_enabled(state, taxonomy, scope):
        return replace(state, device=(), size=(), page=1)
    return state


def catalog_response(response, *, indexable=False):
    response["Cache-Control"] = "private, no-store"
    if not indexable:
        response["X-Robots-Tag"] = "noindex, follow"
    patch_vary_headers(response, ("HX-Request", "HX-History-Restore-Request"))
    return response


def scoped_products(taxonomy, kind, category):
    products = queries.public_products(taxonomy)
    if kind == "sale":
        return products.filter(on_sale=True), set()
    if category is not None:
        ids = taxonomy.descendants(category.pk) if kind == "category_all_sub" else {category.pk}
        return queries.scope_products(products, ids or {category.pk}), ids
    return products, set()


def check_category_choices(state, taxonomy, scope, category):
    allowed = taxonomy.descendants(category.pk) if category else set(taxonomy.paths)
    if not set(state.category) <= allowed:
        raise Http404
    if (state.device or state.size) and not queries.compatibility_enabled(state, taxonomy, scope):
        raise Http404


def facet_context(products, state, taxonomy, scope, category, path):
    counts = queries.category_counts(
        queries.filtered_products(products, replace(state, category=()), taxonomy), taxonomy,
    )

    rendered_categories = set()
    visible_children = taxonomy.children if category else taxonomy.physical

    def category_options(parent):
        options = []
        for pk in visible_children.get(parent, ()):
            if pk not in taxonomy.paths or pk in rendered_categories:
                continue
            rendered_categories.add(pk)
            children = category_options(pk)
            if counts.get(pk) or pk in state.category or children:
                options.append({
                    "id": pk, "name": taxonomy.categories[pk].title,
                    "count": counts.get(pk, 0), "checked": pk in state.category,
                    "children": children, "open": bool(set(state.category) & set(
                        item for item, branch in taxonomy.ancestors.items() if pk in branch
                    )),
                })
        return options

    colors = [{
        **color, "name": color["name_bg"], "checked": color["id"] in state.color,
        "hex": color["hex_code"] if re.fullmatch(r"#[0-9a-fA-F]{6}", color["hex_code"]) else "",
    } for color in queries.color_options(
        queries.filtered_products(products, replace(state, color=()), taxonomy),
    )]
    options = {
        "category": category_options(category.pk if category else None),
        "color": colors,
    }
    if category and category.pk in taxonomy.paths and category.pk in state.category:
        options["category"].insert(0, {
            "id": category.pk, "name": category.title, "count": counts.get(category.pk, 0),
            "checked": True,
        })
    if queries.compatibility_enabled(state, taxonomy, scope):
        options.update(queries.compatibility_options(products, state, taxonomy))
    names = {
        "category": {pk: item.title for pk, item in taxonomy.categories.items() if pk in taxonomy.paths},
        "color": {item["id"]: item["name"] for item in colors},
    }
    groups = []
    chips = []
    for key in FACETS:
        selected = getattr(state, key)
        values = options.get(key, [])
        if key not in names:
            names[key] = {item["id"]: item["name"] for item in values}
        if not set(selected) <= names[key].keys():
            raise Http404
        if key != "category":
            values = [
                {**item, "checked": item["id"] in selected}
                for item in values if item["count"] or item["id"] in selected
            ]
        if values:
            groups.append({"key": key, "label": LABELS[key], "options": values})
        for pk in selected:
            remaining = replace(state, page=1, **{key: tuple(value for value in selected if value != pk)})
            chips.append({
                "label": names[key][pk],
                "url": compatible_state(remaining, taxonomy, scope).url(path),
            })
    return groups, chips


@require_safe
def listing(request, kind="shop", category_path=None):
    started = perf_counter()
    path = reverse(f"store:{kind}", args=[category_path] if category_path else None)
    enabled = kind in settings.CATALOG_ROUTES
    enhanced = enabled and settings.CATALOG_ENHANCED
    history = request.headers.get("HX-History-Restore-Request") == "true"
    if not enhanced and not history and request.headers.get("HX-Request") == "true":
        try:
            destination = CatalogState.parse(request.GET).url(path)
        except Http404:
            destination = path
        return catalog_response(HttpResponse(headers={"HX-Redirect": destination}))
    if not enabled:
        from store import views

        legacy = getattr(views, f"legacy_{kind}")
        return legacy(request, category_path) if category_path else legacy(request)
    taxonomy = Taxonomy()
    fragment = enhanced and is_fragment(request)
    category = None
    preview = False
    try:
        if category_path:
            category = taxonomy.by_path.get(category_path)
            if category is None:
                if not request.user.is_staff:
                    raise Http404
                from store.views import category_from_path

                category = category_from_path(request, category_path)
                preview = True
                taxonomy = Taxonomy(preview_category=category)
        state = CatalogState.parse(request.GET)
        products, scope = scoped_products(taxonomy, kind, category)
        normalized = compatible_state(state, taxonomy, scope)
        if normalized != state:
            if fragment:
                return catalog_response(HttpResponse(headers={"HX-Redirect": normalized.url(path)}))
            return catalog_response(redirect(normalized.url(path)))
        check_category_choices(state, taxonomy, scope, category)
        if state.q:
            exact = products.filter(sku_lookup(state.q))
            # Formatted item codes can skip the broad text search when they match this scope.
            if (re.fullmatch(r"[-\w.]+", state.q) and not state.q.isalpha()
                    and queries.filtered_products(exact, state, taxonomy).exists()):
                products = exact.annotate(search_rank=Value(0))
            else:
                products = search_products(products, state.q, taxonomy, rank=True)
        matching = queries.filtered_products(products, state, taxonomy)
        paginator = Paginator(queries.product_cards(matching, state), 12 if category else 20)
        page = paginator.page(state.page)
        cards = list(page.object_list)
        if state.page > 1 and not cards:
            raise Http404
        queries.prepare_cards(cards, taxonomy)
        groups, chips = facet_context(products, state, taxonomy, scope, category, path)
    except (EmptyPage, Http404):
        request.catalog_menu = taxonomy.menu()
        return catalog_response(render(request, "store/catalog/invalid.html", {
            "recovery_url": path if not category_path or category is not None else reverse("store:shop"),
        }, status=404))

    page_links = [
        {"label": number, "current": number == page.number, "url": state.url(path, page=number)}
        if isinstance(number, int) else {"label": number}
        for number in paginator.get_elided_page_range(page.number, on_each_side=1, on_ends=1)
    ] if page.has_other_pages() else []
    sorts = [
        {"label": _("Най-подходящи") if not key and state.q else label,
         "current": key == state.sort, "url": state.url(path, sort=key, page=1)}
        for key, label in SORTS.items()
    ]
    url = state.url(path)
    scope_key = f"{kind}:{category.pk}" if category else kind
    context = {
        "products": page, "cards": cards, "state": state, "sorts": sorts,
        "groups": groups, "chips": chips, "page_links": page_links,
        "prev_url": state.url(path, page=page.previous_page_number()) if page.has_previous() else "",
        "next_url": state.url(path, page=page.next_page_number()) if page.has_next() else "",
        "catalog_path": path,
        "catalog_url": url,
        "catalog_share_url": settings.SITE_URL.rstrip("/") + url,
        "clear_filters_url": CatalogState(q=state.q, sort=state.sort).url(path),
        "clear_search_url": state.url(path, q="", page=1),
        "catalog_enhanced": enhanced,
        "scope_key": scope_key,
        "suggestion_params": state.url("", q="", sort="", page=1),
        "user_wishlist_products": get_user_wishlist_products(request, [p.pk for p in cards]),
    }
    if fragment:
        response = render(None, "store/catalog/_region.html", context)
        response["HX-Push-Url"] = "false" if request.headers.get("HX-Current-URL", "").removeprefix(
            request.build_absolute_uri("/")[:-1],
        ) == url else url
        response = catalog_response(response)
    else:
        response = full_listing(request, kind, category, taxonomy, context, preview)
    logger.info("catalog_listing scope=%s fragment=%s search=%s results=%s elapsed_ms=%.1f",
                kind, fragment, bool(state.q), paginator.count, (perf_counter() - started) * 1000)
    return response


def full_listing(request, kind, category, taxonomy, context, preview):
    request.catalog_menu = taxonomy.menu()
    breadcrumbs = [{"label": _("Начална страница"), "url": reverse("store:index")}]
    template = f"store/{kind}.html"
    meaningful = bool(context["products"].paginator.count)
    if category:
        template = "store/category.html"
        editor = Category.objects.get(pk=category.pk)
        all_sub = kind == "category_all_sub"
        branch = taxonomy.ancestors.get(category.pk, ())
        for pk in branch[:-1]:
            breadcrumbs.append({
                "label": taxonomy.categories[pk].title,
                "url": reverse("store:category", args=[taxonomy.paths[pk]]),
            })
        breadcrumbs.append({"label": editor.title, "url": editor.get_absolute_url() if all_sub and preview else (
            reverse("store:category", args=[taxonomy.paths[category.pk]]) if all_sub else ""
        )})
        if all_sub:
            breadcrumbs.append({"label": _("Всички %(category)s") % {"category": editor.title}, "url": ""})
        children = [{
            "title": child.title, "marketing_image": child.marketing_image, "hover_image": child.hover_image,
            "url": reverse("store:category", args=[taxonomy.paths[pk]]),
        } for pk in taxonomy.children.get(category.pk, ()) if pk in taxonomy.paths
          for child in (taxonomy.categories[pk],)]
        if children:
            children.insert(0, {
                "title": _("Всички %(category)s") % {"category": editor.title},
                "marketing_image": editor.marketing_image, "hover_image": editor.hover_image,
                "url": reverse("store:category_all_sub", args=[taxonomy.paths[category.pk]]),
            })
        if not all_sub:
            meaningful |= bool(children or editor.description or editor.marketing_image)
        context.update(
            category=editor, category_title_path=" - ".join(taxonomy.categories[pk].title for pk in branch) or editor.title,
            all_sub_mode=all_sub, subcategories=children,
        )
    elif kind == "sale":
        from store.views import _generate_halloween_bats, _generate_valentine_hearts

        breadcrumbs.append({"label": _("Разпродажба"), "url": ""})
        campaign = StoreThemeSettings.get_active_campaign()
        for position in ("top", "bottom"):
            if campaign == "halloween":
                context[f"halloween_bats_{position}"] = _generate_halloween_bats(5)
            if campaign == "valentine":
                context[f"valentine_hearts_{position}"] = _generate_valentine_hearts(6)
    else:
        breadcrumbs.append({"label": _("Магазин"), "url": ""})
    state = context["state"]
    all_indexable = kind != "category_all_sub" or taxonomy.paths.get(category.pk) in settings.CATALOG_INDEXABLE_ALL_PATHS
    indexable = meaningful and not (state.q or state.filtered or state.sort or preview) and all_indexable
    context.update(breadcrumbs=breadcrumbs, catalog_indexable=indexable)
    return catalog_response(render(request, template, context), indexable=indexable)


@require_safe
def suggestions(request):
    started = perf_counter()
    response = []

    def finish(status=200):
        logger.info("catalog_suggestions status=%s results=%s elapsed_ms=%.1f",
                    status, len(response), (perf_counter() - started) * 1000)
        return catalog_response(JsonResponse({"suggestions": response}, status=status))

    if not settings.CATALOG_ENHANCED:
        return finish(404)
    try:
        state = CatalogState.parse(request.GET)
        scope_key = request.GET.get("scope", "shop")
        kind, separator, category_id = scope_key.partition(":")
        if kind not in LISTINGS or kind not in settings.CATALOG_ROUTES or bool(separator) != kind.startswith("category"):
            raise Http404
        if len(state.q) < 2:
            return finish()
        taxonomy = Taxonomy()
        category = taxonomy.categories.get(positive_int(category_id)) if separator else None
        if separator and (category is None or category.pk not in taxonomy.paths):
            raise Http404
        products, scope = scoped_products(taxonomy, kind, category)
        check_category_choices(state, taxonomy, scope, category)
        products = queries.filtered_products(products, state, taxonomy)
        results = search_products(
            products, state.q, taxonomy, prefix=True, rank=True,
            suggest_devices=queries.compatibility_enabled(state, taxonomy, scope),
        ).order_by("search_rank", "sku", "pk").values_list("name", "category_id", "suggested_device")[:24]
        seen = set()
        for title, pk, device in results:
            category_label = taxonomy.categories[pk].title
            label = device or f"{title} · {category_label}"
            query = device or f"{title} {category_label}"
            if not valid_query(query):
                query = title if valid_query(title) else state.q
            key = folded(query)
            if key not in seen:
                seen.add(key)
                response.append({"label": label[:150], "query": query})
                if len(response) == 6:
                    break
    except Http404:
        return finish(404)
    return finish()
