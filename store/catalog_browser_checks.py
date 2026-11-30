"""Run explicitly with python manage.py test store.catalog_browser_checks."""
import os
import re
from decimal import Decimal

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from playwright.sync_api import expect, sync_playwright

from store.models import Category, Color, ColorGroup, DeviceModel, Product, ProductItem, Size, StoreThemeSettings

LOCAL_CACHE = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


@override_settings(CACHES=LOCAL_CACHE)
class CatalogBrowserChecks(StaticLiveServerTestCase):
    def setUp(self):
        category = Category.objects.create(title="Каишки", slug="bands", sku="BANDS")
        Product.objects.bulk_create([
            Product(name=f"Midnight {i}", slug=f"midnight-{i}", sku=f"MID-{i:02}",
                    category=category, description="Apple Watch", stock=1)
            for i in range(22)
        ])
        cases = Category.objects.create(title="Калъфи", slug="cases", sku="CASES")
        Product.objects.create(
            name="Sunset", sku="SUN", category=cases, description="Apple Watch", stock=0,
        )

    def browsers(self):
        return os.environ.get("CATALOG_TEST_BROWSERS", "chromium,webkit").split(",")

    def open_context(self, browser, **options):
        context = browser.new_context(**options)
        context.set_default_timeout(4500)
        context.route("**/*", lambda route: (
            route.continue_() if route.request.url.startswith(self.live_server_url + "/") else route.abort()
        ))
        return context

    def test_sale_filters_have_readable_contrast_in_every_campaign(self):
        product = Product.objects.get(sku="MID-00")
        product.on_sale = True
        product.save(update_fields=["on_sale"])
        group = ColorGroup.objects.create(name_bg="Син", name_en="Blue", hex_code="#001177")
        Color.objects.create(group=group, name_bg="Син", name_en="Blue").products.add(product)
        theme = StoreThemeSettings.objects.create()
        self.addCleanup(StoreThemeSettings.invalidate_active_campaign_cache)

        def check_contrast(text):
            for label, foreground, background in text.evaluate_all("""elements => elements.map(element => {
                let surface = element;
                let background = "rgb(255, 255, 255)";
                while (surface) {
                    const color = getComputedStyle(surface).backgroundColor;
                    if (color.startsWith("rgb(")) {
                        background = color;
                        break;
                    }
                    surface = surface.parentElement;
                }
                return [element.textContent.trim(), getComputedStyle(element).color, background];
            })"""):
                levels = []
                for color in (foreground, background):
                    channels = [int(channel) / 255 for channel in re.findall(r"\d+", color)[:3]]
                    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
                              for value in channels]
                    levels.append(sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722))))
                self.assertGreaterEqual(
                    (max(levels) + 0.05) / (min(levels) + 0.05), 4.5, (label, foreground, background),
                )

        for campaign, _ in StoreThemeSettings.CAMPAIGN_CHOICES:
            theme.active_campaign = campaign
            theme.save(update_fields=["active_campaign"])
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                for width in (390, 1280):
                    with self.subTest(campaign=campaign, width=width):
                        context = self.open_context(browser, viewport={"width": width, "height": 844})
                        try:
                            page = context.new_page()
                            page.goto(f"{self.live_server_url}/sale/?color={group.pk}")
                            page.add_style_tag(content=".header { position: static } #main-wrapper { padding-top: 0 }")
                            panel = page.locator("#catalog-filters")
                            sort = page.locator(".catalog-sort")
                            if width < 992:
                                panel.locator(":scope > summary").click()
                            panel.locator(".catalog-color > summary").click()
                            if campaign != StoreThemeSettings.CAMPAIGN_DEFAULT:
                                expect(panel).to_have_css("background-color", "rgb(255, 255, 255)")
                                expect(sort.locator("summary")).to_have_css("background-color", "rgb(255, 255, 255)")
                            expect(panel.locator(".catalog-color label")).to_be_visible()
                            check_contrast(panel.locator("summary, legend, label, small, .catalog-apply button, .catalog-apply a"))
                            sort.locator("summary").click()
                            check_contrast(sort.locator("summary, a"))
                            check_contrast(page.locator(".catalog-chips a"))
                        finally:
                            context.close()
                browser.close()

    def test_search_and_paging_restore_the_url_and_controls(self):
        with sync_playwright() as playwright:
            for name in self.browsers():
                with self.subTest(browser=name):
                    browser = getattr(playwright, name).launch()
                    context = self.open_context(browser)
                    page = context.new_page()
                    page.goto(self.live_server_url + "/shop/")
                    field = page.locator("#catalog-query")
                    page.evaluate("window.catalogDocument = true")
                    field.fill("Midnight")
                    expect(page.get_by_role("option").first).to_be_visible()
                    expect(page.locator("#catalog-results-heading")).to_have_text("23 продукта")
                    field.press("Enter")
                    expect(page).to_have_url(re.compile(r"/shop/\?q=Midnight$"))
                    expect(page.locator("#catalog-results-heading")).to_have_text("22 продукта")
                    self.assertTrue(page.evaluate("window.catalogDocument"))
                    page.locator(".catalog-pagination a").last.click()
                    expect(page).to_have_url(re.compile(r"q=Midnight&page=2$"))
                    expect(page.locator(".catalog-pagination [aria-current=page]")).to_have_text("2")
                    expect(page.locator("#catalog-results-heading")).to_be_focused()
                    page.go_back()
                    expect(page.locator(".catalog-pagination [aria-current=page]")).to_have_text("1")
                    expect(field).to_have_value("Midnight")
                    page.go_back()
                    expect(field).to_have_value("")
                    page.go_forward()
                    expect(field).to_have_value("Midnight")
                    expect(field).to_have_attribute("role", "combobox")
                    page.reload()
                    expect(field).to_have_value("Midnight")
                    context.close()
                    browser.close()

    def test_autocomplete_limits_scroll_and_submit_the_typed_query(self):
        with sync_playwright() as playwright:
            for name in self.browsers():
                with self.subTest(browser=name):
                    browser = getattr(playwright, name).launch()
                    for width, height, limit in ((1280, 1000, 10), (390, 465, 7)):
                        with self.subTest(width=width):
                            context = self.open_context(browser, viewport={"width": width, "height": height})
                            page = context.new_page()
                            page.goto(self.live_server_url + "/shop/")
                            page.add_style_tag(content=".header { position: static } #main-wrapper { padding-top: 0 }")
                            field = page.locator("#catalog-query")
                            listbox = page.get_by_role("listbox")
                            footer = page.get_by_role("button", name="Виж всички резултати")
                            field.fill("Midnight")
                            expect(listbox.get_by_role("option")).to_have_count(limit)
                            expect(footer).to_be_in_viewport()
                            self.assertEqual(listbox.evaluate("(list) => list.scrollHeight > list.clientHeight"), width < 992)
                            field.press("ArrowUp")
                            expect(field).to_have_attribute("aria-activedescendant", f"catalog-option-{limit - 1}")
                            expect(listbox.get_by_role("option").last).to_have_attribute("aria-selected", "true")
                            expect(field).to_have_value("Midnight")
                            if width < 992:
                                self.assertGreater(listbox.evaluate("(list) => list.scrollTop"), 0)
                                footer.click()
                            else:
                                field.press("ArrowDown")
                                expect(footer).to_be_focused()
                                footer.press("Enter")
                            expect(page).to_have_url(self.live_server_url + "/shop/?q=Midnight")
                            expect(field).to_be_focused()
                            expect(field).to_have_attribute("aria-expanded", "false")
                            expect(page.locator("#catalog-results-heading")).to_have_text("22 продукта")
                            context.close()
                    browser.close()

    def test_autocomplete_discards_pending_suggestions_when_query_changes(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = self.open_context(browser)
            page = context.new_page()
            page.goto(self.live_server_url + "/shop/")
            held = []
            page.route(re.compile(r"/catalog/suggestions/.*q=Midnight$"), lambda route: held.append(route))
            field = page.locator("#catalog-query")
            with page.expect_request(re.compile(r"/catalog/suggestions/.*q=Midnight$")):
                field.fill("Midnight")
            field.fill("Sunset")
            options = page.get_by_role("listbox").get_by_role("option")
            expect(options).to_have_text(["Sunset · Калъфи"])
            self.assertEqual(len(held), 1)
            held[0].fulfill(json={"suggestions": [{"label": "Stale", "query": "Stale"}]})
            expect(options).to_have_text(["Sunset · Калъфи"])
            field.press("Escape")
            expect(page.get_by_role("listbox")).to_be_hidden()
            expect(field).to_have_value("Sunset")
            context.close()
            browser.close()

    def test_mobile_apply_errors_and_no_javascript(self):
        blue_group = ColorGroup.objects.create(name_bg="Син", name_en="Blue", hex_code="#001177")
        blue = Color.objects.create(group=blue_group, name_bg="Син", name_en="Blue", hex_code="#001177")
        blue.products.add(*Product.objects.filter(category__slug="bands"))
        with sync_playwright() as playwright:
            for name in self.browsers():
                with self.subTest(browser=name):
                    browser = getattr(playwright, name).launch()
                    context = self.open_context(browser, viewport={"width": 390, "height": 844})
                    page = context.new_page()
                    page.goto(self.live_server_url + "/shop/")
                    # External Bootstrap utilities are blocked in this harness.
                    page.add_style_tag(content=".header { position: static } #main-wrapper { padding-top: 0 }")
                    page.locator("#catalog-filters summary").first.click()
                    color_section = page.locator(".catalog-color")
                    color_toggle = color_section.locator("summary")
                    blue_option = color_section.locator('input[name="color"]')
                    expect(blue_option).to_be_hidden()
                    color_toggle.click()
                    expect(blue_option).to_be_visible()
                    blue_option.check()
                    color_toggle.click()
                    expect(blue_option).to_be_hidden()
                    page.locator('[data-catalog-action="apply"]').click()
                    expect(page).to_have_url(re.compile(r"color=\d+$"))
                    expect(page.locator("#catalog-results-heading")).to_have_text("22 продукта")
                    expect(page.locator(".catalog-chips")).to_contain_text("Син")
                    expect(page.locator("#catalog-filters")).not_to_have_attribute("open", "")
                    page.route("**/shop/?q=broken*", lambda route: route.fulfill(status=503, body="Unavailable"))
                    page.locator("#catalog-query").fill("broken")
                    page.locator("#catalog-query").press("Enter")
                    expect(page.locator("#catalog-error")).to_be_visible()
                    expect(page.locator("#catalog-results-heading")).to_have_text("22 продукта")
                    expect(page.locator("#catalog-error a")).to_have_attribute("href", re.compile("q=broken"))
                    context.close()
                    context = self.open_context(browser, java_script_enabled=False)
                    page = context.new_page()
                    page.goto(self.live_server_url + "/shop/")
                    page.locator("#catalog-query").fill("Sunset")
                    page.locator("#catalog-query").press("Enter")
                    expect(page).to_have_url(re.compile(r"/shop/\?q=Sunset$"))
                    expect(page.locator("#catalog-results-heading")).to_have_text("1 продукт")
                    context.close()
                    browser.close()

    def test_newer_search_wins_while_an_old_request_is_pending(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = self.open_context(browser)
            page = context.new_page()
            page.goto(self.live_server_url + "/shop/")
            held = []
            page.route("**/shop/?q=Sunset", lambda route: held.append(route))
            field = page.locator("#catalog-query")
            with page.expect_request("**/shop/?q=Sunset"):
                field.fill("Sunset")
                field.press("Enter")
            field.fill("Midnight")
            field.press("Enter")
            expect(page).to_have_url(re.compile(r"q=Midnight$"))
            expect(page.locator("#catalog-results-heading")).to_have_text("22 продукта")
            self.assertEqual(len(held), 1)
            held[0].fulfill(status=200, body='<div id="catalog-region">Old response</div>')
            expect(field).to_have_value("Midnight")
            expect(page.locator("#catalog-results-heading")).to_have_text("22 продукта")
            context.close()
            browser.close()

    def test_expanding_category_filters_keeps_the_grid_in_place(self):
        parent = Category.objects.get(slug="bands")
        child = Category.objects.create(title="Силиконови", slug="silicone", parent=parent, sku="SIL")
        extra_categories = Category.objects.bulk_create([
            Category(title=f"Колекция {i}", slug=f"collection-{i}", parent=parent, sku=f"ZZ-{i:02}")
            for i in range(20)
        ])
        product = Product.objects.get(sku="MID-00")
        product.category = child
        product.save(update_fields=["category"])
        product.additional_categories.add(*extra_categories)
        Product.objects.exclude(sku__in=["MID-00", "SUN"]).update(status="disabled")
        with sync_playwright() as playwright:
            for name in self.browsers():
                with self.subTest(browser=name):
                    browser = getattr(playwright, name).launch()
                    for width in (320, 390, 1280):
                        with self.subTest(width=width):
                            context = self.open_context(browser, viewport={"width": width, "height": 844})
                            page = context.new_page()
                            page.goto(self.live_server_url + "/shop/")
                            page.add_style_tag(content=".header { position: static } #main-wrapper { padding-top: 0 }")
                            panel = page.locator("#catalog-filters")
                            grid = page.locator(".catalog-grid")
                            top_in_document = "(grid) => grid.getBoundingClientRect().top + window.scrollY"
                            grid_y = grid.evaluate(top_in_document)
                            if width < 992:
                                filter_control = panel.locator(":scope > summary")
                                filter_box = filter_control.bounding_box()
                                sort_box = page.locator(".catalog-sort > summary").bounding_box()
                                count_box = page.locator("#catalog-results-heading").bounding_box()
                                self.assertAlmostEqual(filter_box["y"], sort_box["y"], delta=1)
                                self.assertAlmostEqual(filter_box["width"], sort_box["width"], delta=1)
                                self.assertGreaterEqual(filter_box["height"], 44)
                                self.assertGreaterEqual(count_box["y"], filter_box["y"] + filter_box["height"])
                                self.assertAlmostEqual(count_box["x"], grid.bounding_box()["x"], delta=1)
                                filter_control.click()
                                self.assertAlmostEqual(grid.evaluate(top_in_document), grid_y, delta=1)
                            branch = panel.locator(".catalog-branch > summary")
                            expect(branch).to_have_text("")
                            expect(branch).to_have_accessible_name("Подкатегории на Каишки")
                            branch.click()
                            child_option = panel.get_by_role("checkbox", name=re.compile("Силиконови"))
                            expect(child_option).to_be_visible()
                            expect(panel.get_by_role("checkbox", name=re.compile("Каишки"))).not_to_be_checked()
                            self.assertAlmostEqual(grid.evaluate(top_in_document), grid_y, delta=1)
                            self.assertEqual(panel.locator(".catalog-filter-options").evaluate(
                                "(options) => options.scrollHeight > options.clientHeight",
                            ), width < 992)
                            child_option.check()
                            if width < 992:
                                branch.press("Escape")
                                expect(panel).not_to_have_attribute("open", "")
                                expect(panel.locator(":scope > summary")).to_be_focused()
                                panel.locator(":scope > summary").click()
                            panel.locator("button[type=submit]").click()
                            expect(page.locator("#catalog-results-heading")).to_have_text("1 продукт")
                            context.close()
                    browser.close()

    def test_sort_focus_wishlist_write_and_waiting_search(self):
        with sync_playwright() as playwright:
            for name in self.browsers():
                with self.subTest(browser=name):
                    browser = getattr(playwright, name).launch()
                    context = self.open_context(browser)
                    page = context.new_page()
                    page.goto(self.live_server_url + "/shop/")
                    sort = page.locator(".catalog-sort > summary")
                    sort.press("Enter")
                    page.locator('[data-catalog-action="sort"]').nth(1).press("Enter")
                    expect(page).to_have_url(re.compile(r"\?sort=newest$"))
                    expect(sort).to_be_focused()
                    # Hold the actual POST while a newer catalog request is committed.
                    held = []
                    page.route("**/customer/toggle-wishlist/**", lambda route: held.append(route))
                    with page.expect_request("**/customer/toggle-wishlist/**") as post:
                        page.locator(".catalog-heart").first.click()
                    self.assertEqual(post.value.method, "POST")
                    field = page.locator("#catalog-query")
                    field.fill("Sunset")
                    field.press("Enter")
                    expect(page).to_have_url(re.compile(r"\?sort=newest$"))
                    held[0].continue_()
                    expect(page).to_have_url(re.compile(r"q=Sunset&sort=newest$"))
                    expect(page.locator("#catalog-results-heading")).to_have_text("1 продукт")
                    expect(field).to_be_focused()
                    other = self.open_context(browser)
                    private_url = page.url
                    second = other.new_page()
                    second.goto(private_url)
                    expect(second.locator(".total_wishlist_items").first).to_have_text("0")
                    expect(page.locator(".total_wishlist_items").first).to_have_text("1")
                    other.close()
                    context.close()
                    browser.close()

    def test_no_javascript_catalog_journey(self):
        blue_group = ColorGroup.objects.create(name_bg="Син", name_en="Blue", hex_code="#001177")
        blue = Color.objects.create(group=blue_group, name_bg="Син", name_en="Blue", hex_code="#001177")
        bands = Product.objects.filter(sku__startswith="MID-")
        bands.update(on_sale=True)
        blue.products.add(*bands)
        watch = DeviceModel.objects.create(name="Watch 6")
        small = Size.objects.create(name="S/M")
        for item in ProductItem.objects.bulk_create([ProductItem(product=band, size=small) for band in bands]):
            item.device_models.add(watch)
        with sync_playwright() as playwright:
            for name in self.browsers():
                with self.subTest(browser=name):
                    browser = getattr(playwright, name).launch()
                    context = self.open_context(browser, java_script_enabled=False)
                    page = context.new_page()
                    for path in ("/shop/", "/sale/", "/categories/bands/", "/categories/bands/all/"):
                        with self.subTest(path=path):
                            page.goto(self.live_server_url + path)
                            page.locator("#catalog-query").fill("Midnight")
                            page.locator('[data-catalog-action="search"]').click()
                            expect(page.locator("#catalog-results-heading")).to_have_text("22 продукта")
                            filters = page.locator("#catalog-filters")
                            filters.locator(":scope > summary").click()
                            filters.locator(".catalog-color > summary").click()
                            filters.locator('input[name="color"]').check()
                            filters.locator(".catalog-device > summary").click()
                            filters.locator('input[name="device"]').check()
                            filters.locator(".catalog-size > summary").click()
                            filters.locator('input[name="size"]').check()
                            filters.locator('[data-catalog-action="apply"]').click()
                            state = f"{path}?q=Midnight&color={blue_group.pk}&device={watch.pk}&size={small.pk}"
                            expect(page).to_have_url(self.live_server_url + state)
                            page.locator(".catalog-sort > summary").click()
                            page.locator('[data-catalog-action="sort"]').nth(1).click()
                            expect(page).to_have_url(self.live_server_url + state + "&sort=newest")
                            page.locator(".catalog-pagination a").last.click()
                            expect(page.locator('.catalog-pagination [aria-current="page"]')).to_have_text("2")
                            expect(page).to_have_url(self.live_server_url + state + "&sort=newest&page=2")
                            page.locator(".catalog-grid h5 a").first.click()
                            expect(page).to_have_url(re.compile("/products/bands/midnight-"))
                            page.go_back()
                            expect(page.locator('.catalog-pagination [aria-current="page"]')).to_have_text("2")
                            expect(page.locator("#catalog-query")).to_have_value("Midnight")
                    context.close()
                    browser.close()

    def test_variant_price_and_availability_follow_through_to_the_cart(self):
        product = Product.objects.get(sku="SUN")
        product.price = Decimal("25.00")
        product.save(update_fields=["price"])
        small = Size.objects.create(name="Small")
        large = Size.objects.create(name="Large")
        watch = DeviceModel.objects.create(name="Watch 6")
        other = DeviceModel.objects.create(name="Watch 7")
        ProductItem.objects.create(product=product, size=small, quantity=0).device_models.add(watch)
        ProductItem.objects.create(
            product=product, size=small, quantity=3, price_delta=Decimal("4.50"),
        ).device_models.add(watch)
        ProductItem.objects.create(product=product, size=large, quantity=1).device_models.add(other)
        product_path = product.get_absolute_url()
        with sync_playwright() as playwright:
            for name in self.browsers():
                with self.subTest(browser=name):
                    browser = getattr(playwright, name).launch()
                    context = self.open_context(browser)
                    page = context.new_page()
                    page.goto(self.live_server_url + product_path)
                    button = page.locator("button.add_to_cart")
                    expect(button).to_be_disabled()
                    page.get_by_text("Large", exact=True).click()
                    page.get_by_label("Watch 6", exact=True).press("Space")
                    expect(button).to_be_disabled()
                    expect(page.locator(".stock-indicator")).to_have_text("Няма наличност")
                    page.get_by_text("Small", exact=True).click()
                    expect(button).to_be_enabled()
                    expect(page.locator(".stock-indicator")).to_have_text("В наличност")
                    expect(page.locator(".price-regular").first).to_contain_text("29,50")
                    with page.expect_response("**/add-to-cart/") as response:
                        button.click()
                    self.assertEqual(response.value.request.method, "POST")
                    self.assertEqual(response.value.status, 200)
                    page.goto(self.live_server_url + "/cart/")
                    expect(page.locator("[data-unit-price]")).to_have_attribute("data-unit-price", "29.50")
                    page.locator('.update_cart_qty[data-update_type="increase"]').click()
                    expect(page.locator('[class^="item_sub_total_"]')).to_contain_text("59,00")
                    context.close()
                    browser.close()

    def test_suggestions_paint_above_product_badges(self):
        Product.objects.filter(sku__startswith="MID-").update(price=20, sale_price=10)
        with sync_playwright() as playwright:
            for name in self.browsers():
                with self.subTest(browser=name):
                    browser = getattr(playwright, name).launch()
                    for width in (390, 1280):
                        with self.subTest(width=width):
                            context = self.open_context(browser, viewport={"width": width, "height": 844})
                            page = context.new_page()
                            page.goto(self.live_server_url + "/shop/")
                            # Reproduce the Bootstrap positioning utility omitted by the offline harness.
                            page.add_style_tag(content=(
                                ".header { position: static } #main-wrapper { padding-top: 0 } "
                                ".position-relative { position: relative !important }"
                            ))
                            page.locator("#catalog-query").fill("Midnight")
                            suggestions = page.get_by_role("listbox")
                            expect(suggestions).to_be_visible()
                            hits = suggestions.evaluate("""list => {
                                const bounds = list.getBoundingClientRect();
                                return [...document.querySelectorAll(".catalog-grid .discount-badge")]
                                    .map(badge => {
                                        const rect = badge.getBoundingClientRect();
                                        const left = Math.max(bounds.left, rect.left);
                                        const top = Math.max(bounds.top, rect.top);
                                        const right = Math.min(bounds.right, rect.right);
                                        const bottom = Math.min(bounds.bottom, rect.bottom);
                                        if (left >= right || top >= bottom) return null;
                                        // Hit-test paint order even though badges normally ignore the pointer.
                                        badge.style.pointerEvents = "auto";
                                        const hit = document.elementFromPoint((left + right) / 2, (top + bottom) / 2);
                                        badge.style.removeProperty("pointer-events");
                                        return list.contains(hit);
                                    }).filter(hit => hit !== null);
                            }""")
                            self.assertTrue(hits, (
                                suggestions.bounding_box(),
                                page.locator(".catalog-grid .discount-badge").count(),
                                page.locator(".catalog-grid .discount-badge").first.bounding_box(),
                            ))
                            self.assertTrue(all(hits), "Product badges must paint below the suggestions")
                            context.close()
                    browser.close()
