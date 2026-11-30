from django.conf import settings
from django.contrib.sitemaps import Sitemap
from django.db.models import Q
from django.urls import reverse
from django.utils.functional import cached_property

from store.catalog.queries import category_counts, public_products
from store.catalog.taxonomy import Taxonomy
from store.models import Category


class CatalogSitemap(Sitemap):
    changefreq = "weekly"
    priority = 0.9

    @cached_property
    def taxonomy(self):
        return Taxonomy()


class ProductSitemap(CatalogSitemap):
    def items(self):
        return public_products(self.taxonomy).only("category_id", "slug").order_by("pk")

    def location(self, obj):
        return reverse("store:product_detail", args=[self.taxonomy.paths[obj.category_id], obj.slug])


class CategorySitemap(CatalogSitemap):
    def items(self):
        taxonomy = self.taxonomy
        products = public_products(taxonomy)
        primary = set(products.values_list("category_id", flat=True))
        placements = set(products.values_list("additional_categories", flat=True))
        editorial = set(Category.objects.filter(pk__in=taxonomy.paths).filter(
            ~Q(description="") | (Q(marketing_image__isnull=False) & ~Q(marketing_image="")),
        ).values_list("pk", flat=True))
        direct = [
            ("category", path) for pk, path in taxonomy.paths.items()
            if pk in primary or pk in placements or pk in editorial
            or any(child in taxonomy.paths for child in taxonomy.children.get(pk, ()))
        ]
        approved = set(settings.CATALOG_INDEXABLE_ALL_PATHS)
        if approved and "category_all_sub" in settings.CATALOG_ROUTES:
            counts = category_counts(products, taxonomy)
            direct.extend(
                ("category_all_sub", path) for pk, path in taxonomy.paths.items()
                if path in approved and counts.get(pk)
            )
        return direct

    def location(self, item):
        kind, path = item
        return reverse(f"store:{kind}", args=[path])


class StaticViewSitemap(Sitemap):
    def items(self):
        items = [
            "store:index",
            "store:about",
            "store:contact",
            "store:faqs",
            "store:privacy_policy",
            "store:returns_and_exchanges",
            "store:terms_conditions",
        ]
        if public_products(Taxonomy()).exists():
            items.insert(1, "store:shop")
        return items

    def location(self, item):
        return reverse(item)

    def priority(self, item):
        if item == "store:index":
            return 1.0
        if item == "store:shop":
            return 0.9
        return 0.5

    def changefreq(self, item):
        if item in ("store:index", "store:shop"):
            return "daily"
        return "yearly"
