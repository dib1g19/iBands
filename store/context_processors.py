import time

from django.core.cache import cache
from django.conf import settings
from django.db.models import Sum
from customer.utils import wishlist_owner
from store.catalog.taxonomy import Taxonomy
from store.utils import session_cart
from .models import StoreThemeSettings

_CATEGORY_CACHE_KEY = "category-tree:v3:bg:BG"
_category_tree_local = {"tree": None, "expires_at": 0.0}


def invalidate_category_tree_cache():
    _category_tree_local.update(tree=None, expires_at=0.0)
    cache.delete(_CATEGORY_CACHE_KEY)


def get_category_tree():
    now = time.monotonic()
    if _category_tree_local["tree"] is not None and now < _category_tree_local["expires_at"]:
        return _category_tree_local["tree"]
    tree = cache.get(_CATEGORY_CACHE_KEY)
    if tree is None:
        tree = Taxonomy().menu()
        cache.set(_CATEGORY_CACHE_KEY, tree, timeout=60)
    _category_tree_local.update(tree=tree, expires_at=now + 30)
    return tree


def navigation_context(request):
    category_tree = getattr(request, "catalog_menu", None)
    if category_tree is None:
        category_tree = get_category_tree()
    return {
        "category_tree": category_tree,
        "total_cart_items": session_cart(request).aggregate(units=Sum("qty", default=0))["units"],
        "wishlist_count": wishlist_owner(request).filter(product__status="published").count(),
    }


def pixel_settings(request):
    """Expose pixel-related settings to templates."""
    return {
        "FACEBOOK_PIXEL_ID": getattr(settings, "FACEBOOK_PIXEL_ID", None),
    }


def theme_settings(request):
    """Expose the active seasonal campaign for manual admin-controlled theming.

    Returns a small dict with label/icon/classes and titles used across templates.
    """
    active_key = StoreThemeSettings.get_active_campaign()

    campaigns = {
        "default": {
            "key": "default",
            "nav_label": "Разпродажба",
            "nav_icon": "fas fa-tags",
            "nav_icon_class": "",
            "nav_text_class": "",
            "section_class": "",
            "home_sale_title": "Разпродажба",
            "sale_title": "Разпродажба",
        },
        "halloween": {
            "key": "halloween",
            "nav_label": "Halloween",
            "nav_icon": "fas fa-spider",
            "nav_icon_class": "text-warning",
            "nav_text_class": "text-warning",
            "section_class": "halloween-section",
            "home_sale_title": "Halloween Разпродажба",
            "sale_title": "Halloween Разпродажба – Намалени продукти",
        },
        # Prepared for future toggle without code changes
        "black-friday": {
            "key": "black-friday",
            "nav_label": "Black Friday",
            "nav_icon": "fas fa-tag",
            "nav_icon_class": "text-danger",
            "nav_text_class": "text-danger",
            "section_class": "bf-section",
            "home_sale_title": "Black Friday",
            "sale_title": "Black Friday Разпродажба – Намалени продукти",
        },
        "valentine": {
            "key": "valentine",
            "nav_label": "Valentine",
            "nav_icon": "fas fa-heart",
            "nav_icon_class": "text-danger",
            "nav_text_class": "text-danger",
            "section_class": "valentine-section",
            "home_sale_title": "Valentine",
            "sale_title": "Valentine Разпродажба – Намалени продукти",
        },
    }

    campaign = campaigns.get(active_key) or campaigns["default"]
    return {"campaign": campaign}

