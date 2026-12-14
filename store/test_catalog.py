from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from customer.models import Wishlist
from store.models import (
    BandOfTheWeek, Category, CategoryLink, Color, ColorGroup, DeviceModel,
    Gallery, Product, ProductVariant, Size, StoreThemeSettings,
)
from store.sitemaps import ProductSitemap

LOCAL_CACHE = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


@override_settings(CACHES=LOCAL_CACHE)
class CatalogTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bands = Category.objects.create(title="Каишки Apple Watch", slug="bands", sku="CAT-BANDS")
        cls.silicone = Category.objects.create(title="Silicone", slug="silicone", parent=cls.bands, sku="CAT-SIL")
        cls.cases = Category.objects.create(title="Калъфи", slug="cases", sku="CAT-CASES")
        cls.band = Product.objects.create(
            name="Midnight", product_no="SKU-BAND", description="Каишка за Apple Watch 45 мм",
            category=cls.silicone, price=Decimal("20"), sale_price=Decimal("0"), stock=1, on_sale=True,
        )
        cls.case = Product.objects.create(
            name="Case iPhone 15 Pro", product_no="SKU-CASE", description="<span title='tagword'>Case</span>",
            category=cls.cases, price=Decimal("30"), sale_price=Decimal("10"), stock=1,
        )
        cls.max_case = Product.objects.create(
            name="Case iPhone 15 Pro Max", product_no="SKU-MAX", description="Case", category=cls.cases,
            price=Decimal("25"), sale_price=None, stock=0,
        )
        cls.blue = ColorGroup.objects.create(name_bg="Син", name_en="Blue", hex_code="#001177")
        blue = Color.objects.create(group=cls.blue, name_bg="Син", name_en="Blue", hex_code="#001177")
        cls.band.colors.add(blue)
        cls.case.colors.add(blue)

    def test_family_cards_and_old_links_use_the_matching_colour(self):
        self.silicone.is_color_family = True
        self.silicone.save(update_fields=["is_color_family"])
        silver = ColorGroup.objects.create(name_bg="Сребърен", name_en="Silver", hex_code="#aaaaaa")
        silver_colour = Color.objects.create(group=silver, name_bg="Сребърна", name_en="Silver", hex_code="#aaaaaa")
        colour = Product.objects.create(name="Long legacy product title - Silver", h1_override="Legacy heading",
                                        category=self.silicone, product_no="ZZ-SILVER", on_sale=True)
        colour.colors.add(silver_colour)
        watch = DeviceModel.objects.create(name="Series 7/8/9 45mm")
        size = Size.objects.create(name="Large")
        for product in (self.band, colour):
            ProductVariant.objects.create(product=product, size=size, quantity=2).device_models.add(watch)
        filters = {"color": silver.pk, "device": watch.pk}
        for url in ("/shop/", "/sale/", "/categories/bands/", "/categories/bands/all/"):
            page = self.client.get(url, filters)
            self.assertEqual(page.context["cards"], [colour])
            card = page.context["cards"][0]
            self.assertEqual(card.catalog_url, colour.get_absolute_url() + "?model=Series+7%2F8%2F9+45mm")
            self.assertContains(page, f'href="{card.catalog_url}">Silicone</a>')
        page = self.client.get("/shop/")
        self.assertEqual(page.context["products"].paginator.count, 3)
        self.assertIn(self.band, page.context["cards"])
        category_options = next(group["options"] for group in page.context["groups"] if group["key"] == "category")
        self.assertEqual(next(value["count"] for value in category_options if value["id"] == self.bands.pk), 1)
        for group in page.context["groups"]:
            if group["key"] in ("device", "size"):
                self.assertEqual(group["options"][0]["count"], 1)
        self.assertRedirects(self.client.get(self.silicone.get_absolute_url()), self.band.get_absolute_url())
        self.assertRedirects(self.client.get(self.silicone.get_absolute_url(), filters), card.catalog_url)
        hx = self.client.get(self.silicone.get_absolute_url(), filters, headers={"HX-Request": "true"})
        self.assertEqual(hx["HX-Redirect"], card.catalog_url)
        detail = self.client.get(card.catalog_url)
        self.assertContains(detail, "<title>Silicone – сребърна | iBands</title>", html=True)
        self.assertContains(detail, "<h1>Silicone</h1>", html=True)
        self.assertContains(detail, "<h2>Цвят <span>Сребърна</span></h2>", html=True)
        self.assertEqual(detail.context["chosen_model"], watch.name)
        self.assertFalse(detail.context["can_purchase"])
        self.assertIsNone(detail.context["chosen_size"])
        self.assertTrue(self.client.get(colour.get_absolute_url(), {"model": watch.name, "size": size.name}).context["can_purchase"])
        colour.items.update(quantity=0)
        detail = self.client.get(colour.get_absolute_url(), {"model": watch.name, "size": size.name})
        self.assertEqual(detail.context["selected"]["qty"], 10)
        self.assertTrue(detail.context["can_purchase"])

    def test_header_skips_families_under_their_primary_and_linked_parents(self):
        Category.objects.filter(pk=self.silicone.pk).update(is_color_family=True)
        CategoryLink.objects.create(parent=self.cases, child=self.silicone)
        leather = Category.objects.create(title="Leather", slug="leather", parent=self.bands)
        for parent in (self.bands, self.cases):
            page = self.client.get(parent.get_absolute_url())
            menu = {entry["url"]: entry["children"] for entry in page.context["category_tree"]}
            self.assertEqual([child["url"] for child in menu[self.bands.get_absolute_url()]], [leather.get_absolute_url()])
            self.assertEqual(menu[self.cases.get_absolute_url()], [])
            self.assertIn(self.band, page.context["cards"])

    def test_category_banner_requires_opt_in(self):
        category = Category.objects.filter(pk=self.silicone.pk)
        category.update(marketing_image="silicone-banner.jpg")
        url = self.silicone.get_absolute_url()
        self.assertNotContains(self.client.get(url), "silicone-banner.jpg")
        category.update(show_banner=True)
        self.assertContains(self.client.get(url), "silicone-banner.jpg")

    def test_family_cover_and_matching_colour_photos(self):
        family = Category.objects.filter(pk=self.silicone.pk)
        family.update(is_color_family=True, marketing_image="family-cover.jpg", hover_image="family-hover.jpg")
        Product.objects.filter(pk=self.band.pk).update(image="midnight.jpg", description="Also comes in Blush and Rose Quartz")
        Gallery.objects.create(product=self.band, image="midnight-hover.jpg")
        group = ColorGroup.objects.create(name_bg="Розов", name_en="Pink", hex_code="#ffdddd")
        shade = Color.objects.create(group=group, name_bg="Розов кварц", name_en="Rose Quartz", hex_code="#ffdddd")
        pink = Product.objects.create(name="Blush", product_no="ZZ-BLUSH", category=self.silicone, price=30)
        pink.colors.add(shade)
        Product.objects.filter(pk=pink.pk).update(image="blush.jpg")
        Gallery.objects.create(product=pink, image="blush-hover.jpg")

        def listing(**params):
            return self.client.get("/shop/", {"category": self.silicone.pk, **params}, headers={"HX-Request": "true"})

        for params in ({}, {"q": "Silicone"}):
            page = listing(**params)
            self.assertContains(page, "family-cover.jpg")
            self.assertContains(page, "family-hover.jpg")
            self.assertNotContains(page, "midnight.jpg")
        for params in ({"color": group.pk}, {"q": "Silicone розов кварц"}, {"q": "pink"}, {"q": "Blush"},
                       {"q": "Silicone Blush", "sort": "price-asc"}, {"q": "rose quartz", "sort": "price-asc"}):
            with self.subTest(params=params):
                page = listing(**params)
                self.assertEqual(page.context["cards"], [pink])
                self.assertContains(page, f'href="{pink.get_absolute_url()}"')
                self.assertContains(page, "blush.jpg")
                self.assertContains(page, "blush-hover.jpg")
                self.assertNotContains(page, "family-cover.jpg")
                self.assertNotContains(page, "family-hover.jpg")

        family.update(hover_image="")
        cover_only = listing()
        self.assertContains(cover_only, "family-cover.jpg")
        self.assertNotContains(cover_only, "midnight-hover.jpg")
        family.update(marketing_image="", hover_image="family-hover.jpg")
        fallback = listing()
        self.assertContains(fallback, "midnight.jpg")
        self.assertContains(fallback, "midnight-hover.jpg")
        self.assertNotContains(fallback, "family-hover.jpg")

    def test_family_grouping_precedes_pagination_and_respects_sort(self):
        Category.objects.filter(pk=self.silicone.pk).update(is_color_family=True)
        for i in range(22):
            Product.objects.create(name=f"Band {i}", product_no=f"AA-{i:02}", category=self.silicone, price=i + 1)
        page = self.client.get("/shop/", {"sort": "price-desc"})
        self.assertEqual(page.context["products"].paginator.count, 3)
        self.assertEqual([p.catalog_price for p in page.context["cards"]], [25, 22, 10])
        self.assertEqual(page.context["cards"][1].name, "Band 21")
        self.assertFalse(page.context["products"].has_next())

    def test_scopes_counts_and_cycles(self):
        self.band.additional_categories.add(self.bands)
        CategoryLink.objects.create(parent=self.bands, child=self.cases)
        CategoryLink.objects.create(parent=self.cases, child=self.bands)
        response = self.client.get("/shop/", {"category": [self.bands.pk, self.silicone.pk], "color": self.blue.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual({item.pk for item in response.context["cards"]}, {self.band.pk, self.case.pk})
        options = response.context["groups"][0]["options"]
        self.assertEqual(next(value["count"] for value in options if value["id"] == self.bands.pk), 2)
        self.assertEqual([p.pk for p in self.client.get("/categories/bands/").context["cards"]], [self.band.pk])
        self.assertEqual(len(self.client.get("/categories/bands/all/").context["cards"]), 3)
        self.assertEqual([p.pk for p in self.client.get("/sale/").context["cards"]], [self.band.pk])

    def test_relevance_case_units_aliases_sku_and_exact_generation(self):
        cases = {
            "КАИШКА Apple Watch 45mm": [self.band],
            "kaishka aple watch": [self.band],
            "strap": [self.band],
            "silic": [self.band],
            "SKU-CASE": [self.case],
            "iPhone 15 Pro": [self.case],
            "iPhone 15 Pro Max": [self.max_case],
            "Apple Watch 4": [],
            "SE": [],
            "tagword": [],
        }
        for query, products in cases.items():
            with self.subTest(query=query):
                response = self.client.get("/shop/", {"q": query})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["cards"], products)
                self.assertEqual(response["X-Robots-Tag"], "noindex, follow")

    def test_bilingual_product_material_and_colour_aliases_work_in_both_endpoints(self):
        accessories = Category.objects.create(title="Аксесоари", sku="CAT-ACC", slug="accessories")
        nylon = Category.objects.create(title="Nylon Loop", sku="CAT-NYLON", slug="nylon", parent=self.bands)
        steel = Category.objects.create(title="Неръждаема стомана", sku="CAT-STEEL", slug="steel", parent=self.bands)
        examples = (
            ("Безжично зарядно MagSafe", accessories, "wireless chargers MagSafe"),
            ("100W кабел USB C", accessories, "kabel 100W"),
            ("Стъклен протектор за екран", accessories, "glass screen protectors"),
            ("Кожен портфейл - Pink", accessories, "розови leather wallets"),
            ("Storm Grey", nylon, "сива naylonova kaishka"),
            ("Silver Milanese", steel, "сребриста stainless steel strap"),
            ("Black Silicone", self.silicone, "cherna silikonovi kaishki"),
        )
        for i, (name, category, query) in enumerate(examples):
            product = Product.objects.create(name=name, category=category, product_no=f"ALIAS-{i}")
            with self.subTest(query=query):
                result = self.client.get("/shop/", {"q": query})
                self.assertEqual(result.context["cards"], [product])
                suggestions = self.client.get("/catalog/suggestions/", {"q": query}).json()["suggestions"]
                self.assertEqual([item["label"] for item in suggestions], [f"{name} · {category.title}"])

    def test_bilingual_aliases_preserve_model_suffixes_and_exact_sku_priority(self):
        Product.objects.filter(pk=self.case.pk).update(name="Black Case iPhone 15 Pro", product_no="KAISHKI")
        Product.objects.filter(pk=self.max_case.pk).update(name="Black Case iPhone 15 Pro Max")
        result = self.client.get("/shop/", {"q": "черен kalaf iPhone 15 Pro"})
        self.assertEqual(result.context["cards"], [self.case])
        result = self.client.get("/shop/", {"q": "черен kalaf iPhone 15"})
        self.assertEqual(result.context["cards"], [])
        suggestions = self.client.get("/catalog/suggestions/", {"q": "черен kalaf iPhone 15 Pro Max"})
        self.assertEqual(suggestions.json()["suggestions"][0]["label"], "Black Case iPhone 15 Pro Max · Калъфи")
        exact = self.client.get("/shop/", {"q": "kaishki"})
        self.assertEqual(exact.context["cards"], [self.case, self.band])
        suggestions = self.client.get("/catalog/suggestions/", {"q": "kaishki"})
        self.assertEqual(suggestions.json()["suggestions"][0]["label"], "Black Case iPhone 15 Pro · Калъфи")

    def test_cards_and_price_share_positive_sale_rule(self):
        response = self.client.get("/shop/?sort=price-asc")
        self.assertEqual([p.catalog_price for p in response.context["cards"]], [10, 20, 25])
        self.assertEqual([p.catalog_sale for p in response.context["cards"]], [True, False, False])

    def test_compatibility_counts_distinct_products_and_requires_one_matching_variant(self):
        small = Size.objects.create(name="S/M")
        large = Size.objects.create(name="M/L")
        incomplete = Size.objects.create(name="XL")
        watch = DeviceModel.objects.create(name="Watch 6")
        other = DeviceModel.objects.create(name="Watch 7")
        phone = DeviceModel.objects.create(name="iPhone 15 Pro")
        ProductVariant.objects.create(product=self.band, size=small, quantity=0).device_models.add(watch)
        ProductVariant.objects.create(product=self.band, size=small, quantity=4).device_models.add(other)
        for _ in range(2):
            ProductVariant.objects.create(product=self.band, size=large, quantity=2).device_models.add(watch)
        ProductVariant.objects.create(product=self.band, size=incomplete)
        ProductVariant.objects.create(product=self.case).device_models.add(phone)

        def counts(response, key):
            return {
                option["name"]: option["count"]
                for group in response.context["groups"] if group["key"] == key
                for option in group["options"]
            }

        path = self.silicone.get_absolute_url()
        scoped = self.client.get(path)
        self.assertEqual(counts(scoped, "device"), {watch.name: 1, other.name: 1})
        self.assertEqual(counts(scoped, "size"), {small.name: 1, large.name: 1})
        shop = self.client.get("/shop/")
        self.assertEqual(counts(shop, "device"), {watch.name: 1, other.name: 1, phone.name: 1})
        self.assertEqual(counts(self.client.get("/shop/", {"q": "Midnight"}), "device"), counts(scoped, "device"))
        self.assertEqual(counts(self.client.get("/shop/", {"size": large.pk}), "device"), {watch.name: 1})
        self.assertEqual(counts(self.client.get("/shop/", {"device": other.pk}), "size"), {small.name: 1})
        self.assertEqual(
            self.client.get("/shop/", {"device": [watch.pk, other.pk], "size": large.pk}).context["cards"],
            [self.band],
        )
        incompatible = self.client.get("/shop/", {"device": other.pk, "size": large.pk})
        self.assertEqual(incompatible.context["cards"], [])
        self.assertEqual(counts(incompatible, "device"), {other.name: 0, watch.name: 1})

        params = {"size": small.pk, "device": watch.pk, "in_stock": 1}
        response = self.client.get("/shop/", params)
        self.assertEqual(response.context["cards"], [self.band])
        self.assertEqual(response["X-Robots-Tag"], "noindex, follow")
        self.assertNotContains(response, 'name="in_stock"')
        self.assertNotContains(response, "Изчерпан")
        self.assertNotIn("in_stock", response.context["catalog_url"])

    def test_clearing_category_preserves_device_selection(self):
        watch = DeviceModel.objects.create(name="Watch 6")
        ProductVariant.objects.create(product=self.band).device_models.add(watch)
        url = "/shop/"
        params = {"category": self.bands.pk, "device": watch.pk}
        response = self.client.get(url, params)
        self.assertEqual(response.context["chips"][0]["url"], f"{url}?device={watch.pk}")
        self.assertEqual(self.client.get(url, {"device": watch.pk}).context["cards"], [self.band])

    def test_fragments_history_indexing_and_suggestions_query_budgets(self):
        with CaptureQueriesContext(connection) as full_queries:
            full = self.client.get("/shop/?page=01&utm_source=test")
        self.assertLessEqual(len(full_queries), 12)
        self.assertContains(full, '<link rel="canonical" href="https://ibands.online/shop/">')
        with CaptureQueriesContext(connection) as fragment_queries:
            fragment = self.client.get("/shop/?q=midnight", headers={"HX-Request": "true"})
        self.assertLessEqual(len(fragment_queries), 10)
        self.assertContains(fragment, 'id="catalog-region"')
        self.assertNotContains(fragment, '<!DOCTYPE html>')
        self.assertEqual(fragment["HX-Push-Url"], "/shop/?q=midnight")
        self.assertEqual(fragment["Cache-Control"], "private, no-store")
        self.assertIn("HX-Request", fragment["Vary"])
        restored = self.client.get("/shop/?q=midnight", headers={
            "HX-Request": "true", "HX-History-Restore-Request": "true",
        })
        self.assertContains(restored, "<!DOCTYPE html>")
        with CaptureQueriesContext(connection) as suggestion_queries:
            suggestions = self.client.get("/catalog/suggestions/?q=midn").json()["suggestions"]
        self.assertLessEqual(len(suggestion_queries), 3)
        self.assertEqual(suggestions, [{"label": "Midnight · Silicone", "query": "Midnight Silicone"}])
        for query in ("page=99", "page=0", "color=99999", "device=99999", "size=99999", "q=a&q=b"):
            self.assertContains(self.client.get(f"/shop/?{query}"), "Към продуктите", status_code=404)

    def test_gallery_is_batched_across_many_cards_and_pagination_is_stable(self):
        for i in range(23):
            product = Product.objects.create(name=f"Midnight {i}", category=self.silicone,
                                            product_no=f"MORE-{i:02}", description="", stock=1)
            Gallery.objects.create(product=product, image="test.avif")
        with CaptureQueriesContext(connection) as captured:
            first = self.client.get("/shop/?q=Midnight", headers={"HX-Request": "true"})
        self.assertLessEqual(len(captured), 10)
        self.assertEqual(sum('FROM "store_gallery"' in item["sql"] for item in captured), 1)
        self.assertLessEqual(len(first.content), 96 * 1024)
        second = self.client.get("/shop/?q=Midnight&page=2")
        self.assertEqual(len(first.context["cards"]), 20)
        self.assertEqual(len(second.context["cards"]), 4)
        self.assertFalse(set(first.context["cards"]) & set(second.context["cards"]))

    def test_fragment_budget_with_production_scale_facet_options(self):
        branches = Category.objects.bulk_create([
            Category(title=f"Колекция аксесоари {i}", sku=f"BRANCH-{i}", slug=f"branch-{i}", parent=self.bands)
            for i in range(20)
        ])
        leaves = Category.objects.bulk_create([
            Category(title=f"Текстилни и силиконови каишки {i}", sku=f"LEAF-{i}", slug=f"leaf-{i}",
                     parent=branches[i % len(branches)])
            for i in range(120)
        ])
        self.band.additional_categories.add(*leaves)
        devices = DeviceModel.objects.bulk_create([
            DeviceModel(name=f"Модел смарт часовник Series {i} 45 mm") for i in range(147)
        ])
        sizes = Size.objects.bulk_create([Size(name=f"Размер {i}") for i in range(16)])
        items = ProductVariant.objects.bulk_create([ProductVariant(product=self.band, size=size) for size in sizes])
        items[0].device_models.add(*devices)
        for item in items[1:]:
            item.device_models.add(devices[0])
        Product.objects.bulk_create([
            Product(name=f"Дълго име на продукт {i}", category=leaves[i], product_no=f"BUDGET-{i}", slug=f"budget-{i}")
            for i in range(20)
        ])
        fragment = self.client.get("/shop/", headers={"HX-Request": "true"})
        self.assertIn(b'name="device"', fragment.content)
        self.assertEqual(fragment.content.count(b'name="device"'), len(devices))
        self.assertEqual(fragment.content.count(b'name="size"'), len(sizes))
        self.assertLessEqual(len(fragment.content), 96 * 1024)

    def test_broken_primary_path_is_excluded_from_catalog_and_sitemap(self):
        Category.objects.filter(pk=self.bands.pk).update(status="disabled")
        Product.objects.filter(pk=self.band.pk).update(featured=True)
        self.band.additional_categories.add(self.cases)
        self.assertNotIn(self.band, self.client.get("/shop/").context["cards"])
        self.assertNotContains(self.client.get("/"), self.band.name)
        self.assertNotIn(self.band, ProductSitemap().items())
        self.assertEqual(self.client.get(self.band.get_absolute_url()).status_code, 404)

    def test_wishlist_writes_are_csrf_protected_and_idempotent_per_owner(self):
        user = get_user_model().objects.create_user(email="catalog@example.com", username="catalog")
        private = Wishlist.objects.create(product=self.band, user=user, wishlist_id="shared")
        old_guest = Wishlist.objects.create(product=self.band, wishlist_id="shared")
        guest = Client(enforce_csrf_checks=True)
        session = guest.session
        session["cart_id"] = "shared"
        session.save()
        self.assertNotContains(guest.get("/shop/"), 'aria-pressed="true"')
        url = reverse("customer:toggle_wishlist", args=[self.band.pk])
        self.assertEqual(guest.get(url).status_code, 405)
        self.assertEqual(guest.post(url, {"action": "add"}).status_code, 403)
        headers = {"X-CSRFToken": guest.cookies["csrftoken"].value}
        for _ in range(2):
            self.assertEqual(guest.post(url, {"action": "add"}, headers=headers).json()["status"], "added")
        wishlist_id = guest.session["guest_wishlist_id"]
        entry = Wishlist.objects.get(product=self.band, user=None, wishlist_id=wishlist_id)
        self.assertNotEqual(wishlist_id, "shared")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Wishlist.objects.create(product=self.band, wishlist_id=wishlist_id)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Wishlist.objects.create(product=self.band, user=user)

        other = Client()
        other_session = other.session
        other_session["cart_id"] = wishlist_id
        other_session.save()
        self.assertNotContains(other.get("/shop/"), 'aria-pressed="true"')
        self.assertContains(guest.get("/shop/"), 'aria-pressed="true"')
        remove = reverse("customer:remove_from_wishlist", args=[entry.pk])
        self.assertEqual(guest.get(remove).status_code, 405)
        self.assertEqual(guest.post(remove).status_code, 403)
        other.post(remove)
        self.assertTrue(Wishlist.objects.filter(pk=entry.pk).exists())
        guest.post(remove, headers=headers)
        self.assertFalse(Wishlist.objects.filter(pk=entry.pk).exists())
        self.assertTrue(Wishlist.objects.filter(pk=private.pk, user=user).exists())
        self.assertTrue(Wishlist.objects.filter(pk=old_guest.pk, user=None).exists())

    def test_wishlist_json_removal_refreshes_the_owners_grid(self):
        for product in (self.band, self.case):
            self.client.post(reverse("customer:toggle_wishlist", args=[product.pk]), {"action": "add"})
        entries = Wishlist.objects.filter(wishlist_id=self.client.session["guest_wishlist_id"])
        removed = entries.get(product=self.band)
        remaining = entries.get(product=self.case)
        url = reverse("customer:remove_from_wishlist", args=[removed.pk]) + "?page=2"
        headers = {"Accept": "application/json"}

        self.assertEqual(Client().post(url, headers=headers).status_code, 404)
        self.assertTrue(entries.filter(pk=removed.pk).exists())
        update = self.client.post(url, headers=headers).json()
        self.assertEqual(update["status"], "removed")
        self.assertEqual(update["total_wishlist_items"], 1)
        self.assertEqual(update["page"], 1)
        self.assertIn(f'data-wishlist-entry="{remaining.pk}"', update["html"])
        self.assertNotIn(f'data-wishlist-entry="{removed.pk}"', update["html"])
        self.assertFalse(entries.filter(pk=removed.pk).exists())

    def test_first_theme_read_does_not_create_settings_or_invalidate_redis(self):
        from unittest.mock import patch

        with patch.object(StoreThemeSettings, "_local_active_campaign", None), patch(
            "store.models.cache.get", return_value=None,
        ), patch("store.models.cache.set"), patch("store.models.cache.delete") as delete:
            self.assertEqual(StoreThemeSettings.get_active_campaign(), StoreThemeSettings.CAMPAIGN_DEFAULT)
            self.assertFalse(StoreThemeSettings.objects.exists())
            delete.assert_not_called()

    def test_redis_connections_have_short_timeouts_and_fail_open(self):
        from ibands_site.settings import base

        options = base.CACHES["default"]["OPTIONS"]
        self.assertTrue(options["IGNORE_EXCEPTIONS"])
        self.assertLessEqual(options["SOCKET_CONNECT_TIMEOUT"], 0.25)
        self.assertLessEqual(options["SOCKET_TIMEOUT"], 0.25)

    def test_device_suggestions_match_the_current_size_and_category(self):
        watch = DeviceModel.objects.create(name="Apple Watch Series 6")
        other = DeviceModel.objects.create(name="Apple Watch Series 7")
        small = Size.objects.create(name="S/M")
        large = Size.objects.create(name="M/L")
        ProductVariant.objects.create(product=self.band, size=small).device_models.add(watch)
        ProductVariant.objects.create(product=self.band, size=large).device_models.add(other)
        for scope in ("shop", f"category_all_sub:{self.bands.pk}"):
            for filters, models in (({}, [watch, other]), ({"size": large.pk}, [other])):
                with self.subTest(scope=scope, filters=filters):
                    response = self.client.get("/catalog/suggestions/", {
                        "scope": scope, "q": "Apple Watch Ser", **filters,
                    })
                    self.assertEqual(response.json()["suggestions"], [
                        {"label": model.name, "query": model.name} for model in models
                    ])

    def test_suggestions_deduplicate_before_limiting_and_prioritize_exact_sku(self):
        products = [Product(name="Cover", category=self.cases, product_no=f"A-{i:02}", slug=f"cover-{i}")
                    for i in range(45)]
        products.extend(
            Product(name=f"Cover {i}", category=self.cases, product_no=f"B-{i:02}", slug=f"other-cover-{i}")
            for i in range(11)
        )
        products.append(Product(name="Exact match", category=self.cases, product_no="COVER", slug="exact-cover"))
        Product.objects.bulk_create(products)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get("/catalog/suggestions/", {"q": "Cover"})
        self.assertLessEqual(len(captured), 3)
        self.assertLessEqual(len(response.content), 4 * 1024)
        suggestions = response.json()["suggestions"]
        self.assertEqual(len(suggestions), 10)
        self.assertEqual(suggestions[0]["label"], "Exact match · Калъфи")
        self.assertEqual(len({item["query"] for item in suggestions}), 10)

    def test_suggestions_fit_the_byte_budget_with_long_multibyte_names(self):
        category = Category.objects.create(title="Колекция " + "к" * 70, sku="LONG-CAT", slug="long-cat")
        Product.objects.bulk_create([
            Product(name=f"Аксесоар {'ч' * 80} {i}", category=category, product_no=f"LONG-{i}", slug=f"long-{i}")
            for i in range(10)
        ])
        response = self.client.get("/catalog/suggestions/", {"q": "Аксесоар"})
        self.assertLessEqual(len(response.content), 4 * 1024)
        suggestions = response.json()["suggestions"]
        self.assertGreaterEqual(len(suggestions), 6)
        self.assertLess(len(suggestions), 10)
        self.assertTrue(all(item["query"].startswith("Аксесоар") for item in suggestions))

    def test_search_tokens_follow_bulk_product_updates(self):
        Product.objects.filter(pk=self.band.pk).update(description="ТЕКСТ умален", name="Ocean")
        self.assertEqual(self.client.get("/shop/", {"q": "текст"}).context["cards"], [self.band])
        self.assertEqual(self.client.get("/shop/", {"q": "Midnight"}).context["cards"], [])
        self.assertEqual(self.client.get("/catalog/suggestions/", {"q": "Oce"}).json()["suggestions"][0]["label"],
                         "Ocean · Silicone")

    def test_tokenless_search_and_exact_item_codes(self):
        self.band.former_codes.create(code="for", was_item_no=False)
        variant = ProductVariant.objects.create(product=self.case)
        variant.former_codes.create(code="CA-45.M", was_item_no=True)
        self.assertEqual(self.client.get("/shop/?q=за+на").context["cards"], [])
        self.assertEqual(self.client.get("/shop/?q=!!!").context["cards"], [])
        self.assertEqual(self.client.get("/shop/?q=FOR").context["cards"], [self.band])
        self.assertEqual(self.client.get("/shop/?q=ca-45.m").context["cards"], [self.case])
        self.assertEqual(self.client.get("/catalog/suggestions/?q=FOR").json()["suggestions"][0]["label"],
                         "Midnight · Silicone")

    def test_search_treats_dimensions_and_visible_model_phrases_correctly(self):
        Product.objects.filter(pk=self.band.pk).update(description="Apple Watch Series 6 45&nbsp;мм")
        Product.objects.filter(pk=self.case.pk).update(
            name="Case", description='<p title="iPhone 16 Pro > hidden">iPhone <strong>15 Pro</strong></p>',
        )
        self.assertIn(self.band, self.client.get("/shop/?q=Apple+Watch+45+mm").context["cards"])
        self.assertEqual(self.client.get("/shop/?q=iPhone+15+Pro").context["cards"], [self.case])
        self.assertEqual(self.client.get("/shop/?q=iPhone+16+Pro").context["cards"], [])

    def test_watch_generation_and_case_size_match_the_same_verified_device(self):
        series_10 = DeviceModel.objects.create(name="Series 10 46mm")
        series_7_to_9 = DeviceModel.objects.create(name="Series 7/8/9 45mm")
        ProductVariant.objects.create(product=self.band).device_models.add(series_10, series_7_to_9)
        for text, expected in (
            ("Apple Watch Series 10 46mm", [self.band]),
            ("Apple Watch Series 9 45 мм", [self.band]),
            ("Apple Watch Series 10 45 mm", []),
            ("Apple Watch Series 1 46mm", []),
            ("silikonova kaishka Apple Watch Series 10 46mm", [self.band]),
            ("silikonova kaishka Apple Watch Series 10 45mm", []),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.client.get("/shop/", {"q": text}).context["cards"], expected)

    def test_grouped_device_label_matches_linked_variants_and_product_text(self):
        label = "Series 4/5/6/SE/SE2/SE3 40mm"
        device = DeviceModel.objects.create(name=label)
        larger = DeviceModel.objects.create(name="Series 4/5/6/SE/SE2/SE3 44mm")
        for _ in range(2):
            ProductVariant.objects.create(product=self.band).device_models.add(device)
        ProductVariant.objects.create(product=self.case).device_models.add(larger)
        Product.objects.filter(pk=self.max_case.pk).update(description="Series 4 5 6 SE SE2 SE3 40mm")
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get("/shop/", {"q": label}, headers={"HX-Request": "true"})
        self.assertSetEqual(set(response.context["cards"]), {self.band, self.max_case})
        self.assertEqual(response.context["products"].paginator.count, 2)
        self.assertLessEqual(len(captured), 10)

    def test_v_series_model_preserves_plus_and_pro_max_suffix(self):
        watch = Product.objects.create(
            name="V9+ Pro Max", description="V9+ Pro Max е модерен умен часовник",
            product_no="SMART-908", category=self.bands,
        )
        self.assertEqual(self.client.get("/shop/", {"q": "V9 Pro"}).context["cards"], [])
        self.assertEqual(self.client.get("/shop/", {"q": "V9+ Pro Max"}).context["cards"], [watch])

    def test_suggestion_commit_accepts_state_word_limit(self):
        self.band.name = "One two three four five six seven eight nine ten eleven twelve thirteen"
        self.band.save(update_fields=["name"])
        suggestions = self.client.get("/catalog/suggestions/?q=One").json()["suggestions"]
        self.assertTrue(suggestions)
        self.assertContains(self.client.get("/shop/", {"q": suggestions[0]["query"]}), self.band.name)

    def test_sitemap_excludes_empty_routes_and_includes_approved_all(self):
        empty = Category.objects.create(title="Empty", sku="ZZ-EMPTY", slug="empty")
        self.assertEqual(self.client.get(empty.get_absolute_url())["X-Robots-Tag"], "noindex, follow")
        index = self.client.get("/sitemap.xml")
        self.assertContains(index, "<sitemapindex")
        self.assertContains(index, "/sitemap-categories.xml")
        with override_settings(CATALOG_INDEXABLE_ALL_PATHS=[]):
            self.assertNotContains(self.client.get("/sitemap-categories.xml"), "/categories/bands/all/")
            self.assertEqual(self.client.get("/categories/bands/all/")["X-Robots-Tag"], "noindex, follow")
        with override_settings(CATALOG_INDEXABLE_ALL_PATHS=["bands", "empty"]):
            entries = self.client.get("/sitemap-categories.xml")
            self.assertContains(entries, "/categories/bands/all/")
            self.assertNotContains(entries, "/categories/empty/")
            self.assertNotIn("X-Robots-Tag", self.client.get("/categories/bands/all/"))

    def test_ambiguous_routes_have_one_public_winner(self):
        root_loser = Category.objects.create(title="Duplicate root", sku="ZZ-ROOT", slug=self.cases.slug)
        product_loser = Product.objects.create(
            name="Duplicate product", product_no="ZZ-PROD", category=self.cases, slug=self.case.slug,
        )
        response = self.client.get(self.case.get_absolute_url())
        self.assertEqual(response.context["product"], self.case)
        self.assertNotIn(product_loser, self.client.get("/shop/").context["cards"])
        self.assertNotIn(product_loser, ProductSitemap().items())
        self.assertEqual(self.client.get(root_loser.get_absolute_url()).context["category"], self.cases)
        with self.assertRaisesMessage(ValidationError, "A product with this URL"):
            product_loser.full_clean()
        with self.assertRaisesMessage(ValidationError, "A category with this URL"):
            root_loser.full_clean()

    def test_staff_preview_includes_published_products_and_linked_children(self):
        CategoryLink.objects.create(parent=self.bands, child=self.cases)
        Category.objects.filter(pk=self.bands.pk).update(status="disabled")
        linked_child = self.cases.get_absolute_url()
        url = self.bands.get_absolute_url()
        self.assertEqual(self.client.get(url).status_code, 404)
        staff = get_user_model().objects.create_user(email="staff@example.test", username="staff", is_staff=True)
        self.client.force_login(staff)
        response = self.client.get(url)
        self.assertContains(response, linked_child)
        self.assertEqual(response["X-Robots-Tag"], "noindex, follow")
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertIn(self.band, self.client.get(f"{url}all/").context["cards"])
        self.assertNotIn(self.band, self.client.get("/shop/").context["cards"])

    def test_all_listings_render_and_enhance_their_scoped_results_by_default(self):
        self.band.additional_categories.add(self.bands)
        watch = DeviceModel.objects.create(name="Watch 6")
        small = Size.objects.create(name="S/M")
        ProductVariant.objects.create(product=self.band, size=small, quantity=1).device_models.add(watch)
        for path, scope in (
            ("/shop/", "shop"),
            ("/sale/", "sale"),
            ("/categories/bands/", f"category:{self.bands.pk}"),
            ("/categories/bands/all/", f"category_all_sub:{self.bands.pk}"),
        ):
            with self.subTest(path=path):
                full = self.client.get(path)
                self.assertContains(full, "htmx-4.0.2.min.js")
                self.assertContains(full, f'data-scope="{scope}"')
                self.assertContains(full, 'hx-boost="true"')
                self.assertContains(full, f'name="device" value="{watch.pk}"')
                self.assertContains(full, f'name="size" value="{small.pk}"')
                fragment = self.client.get(path, {"q": "Midnight"}, headers={"HX-Request": "true"})
                self.assertContains(fragment, 'id="catalog-region"')
                self.assertNotContains(fragment, "<!DOCTYPE html>")
                self.assertEqual(fragment.context["cards"], [self.band])
                suggestions = self.client.get("/catalog/suggestions/", {"scope": scope, "q": "midn"})
                self.assertEqual(suggestions.status_code, 200)
                self.assertEqual(suggestions.json()["suggestions"][0]["label"], "Midnight · Silicone")

    def test_sale_price_weekly_priority_and_sort_use_the_purchase_price(self):
        Product.objects.filter(pk=self.band.pk).update(price=Decimal("20.01"), sale_price=-1)
        self.band.refresh_from_db()
        self.assertEqual(self.band.effective_price, Decimal("20.01"))
        BandOfTheWeek.objects.create(product=self.case, week_start=timezone.localdate())
        response = self.client.get("/shop/?sort=price-asc")
        case = response.context["cards"][0]
        self.assertEqual(case, self.case)
        self.assertEqual(case.catalog_price, Decimal("15.00"))
        self.assertEqual(case.catalog_price, case.effective_price)
        self.assertContains(response, "-50%")

    def test_login_claims_only_the_server_issued_guest_wishlist(self):
        from unittest.mock import patch

        user = get_user_model().objects.create_user(
            email="claim@example.test", username="claim", password="wish-password",
        )
        Wishlist.objects.create(user=user, product=self.band)
        guest = Client()
        for product in (self.band, self.case):
            guest.post(reverse("customer:toggle_wishlist", args=[product.pk]), {"action": "add"})
        owned_token = guest.session["guest_wishlist_id"]
        session = guest.session
        session["cart_id"] = "old-cart"
        session.save()
        unrelated = Wishlist.objects.create(wishlist_id="old-cart", product=self.max_case)
        with patch("django_recaptcha.fields.client.submit") as captcha:
            captcha.return_value.is_valid = True
            response = guest.post(reverse("userauths:sign-in"), {
                "email": user.email, "password": "wish-password", "g-recaptcha-response": "test",
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(set(Wishlist.objects.filter(user=user).values_list("product_id", flat=True)),
                         {self.band.pk, self.case.pk})
        self.assertFalse(Wishlist.objects.filter(wishlist_id=owned_token).exists())
        self.assertNotIn("guest_wishlist_id", guest.session)
        self.assertTrue(Wishlist.objects.filter(pk=unrelated.pk, user=None).exists())


class ConcurrentWishlistTests(TransactionTestCase):
    def test_repeated_adds_from_two_tabs_leave_one_wishlist_row(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from django.db import connections

        category = Category.objects.create(title="Accessories", slug="accessories", sku="ACCESSORIES")
        product = Product.objects.create(name="Band", product_no="BAND", category=category)
        guest = Client()
        session = guest.session
        session["cart_id"] = "one-established-browser"
        session.save()
        url = reverse("customer:toggle_wishlist", args=[product.pk])
        ready = Barrier(2)

        def add():
            try:
                tab = Client()
                tab.cookies.update(guest.cookies)
                ready.wait(timeout=5)
                return tab.post(url, {"action": "add"}).json()["status"]
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(lambda _: add(), range(2))), ["added", "added"])
        self.assertEqual(Wishlist.objects.filter(user=None, product=product).count(), 1)
