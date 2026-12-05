"""Run explicitly with python manage.py test store.catalog_browser_checks."""
import os
import re
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect, sync_playwright

from store.models import BandOfTheWeek, Cart, Category, Color, ColorGroup, DeviceModel, Order, Product, ProductItem, Size, StoreThemeSettings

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

    def trace_navigation_watch(self, page):
        # Inspect the outgoing document before Playwright waits for navigation to finish.
        page.add_init_script("""
            new MutationObserver(records => {
                const watch = document.querySelector("#storefront-navigation-loader");
                if (!watch || watch.hidden || watch.hasAttribute("data-handoff")) return;
                const mark = watch.querySelector(".storefront-navigation-watch");
                if (!records.some(record => record.target === watch || record.target === mark)) return;
                const status = document.querySelector("#storefront-navigation-status");
                const motion = getComputedStyle(mark, mark.dataset.readyFaces === "0" ? "::before" : null).animationName;
                const rect = watch.getBoundingClientRect();
                const centered = Math.abs(rect.left + rect.width / 2 - innerWidth / 2) < 2
                    && Math.abs(rect.top + rect.height / 2 - innerHeight / 2) < 2;
                const logoOnly = !watch.textContent.trim() && mark.offsetWidth >= 48 && status.offsetHeight <= 1;
                const faces = Array.from(mark.querySelectorAll("img"));
                const loaded = faces.every(face => face.naturalWidth > 0);
                const animations = mark.getAnimations({subtree: true});
                for (const animation of animations) animation.pause();
                const visibility = [850, 1810, 4690].map(time => {
                    for (const animation of animations) animation.currentTime = time;
                    return faces.map(face => {
                        if (face.hidden) return "-";
                        const style = getComputedStyle(face);
                        if (mark.dataset.readyFaces === "1" && new DOMMatrixReadOnly(style.transform).m11 < 0) {
                            return "reverse";
                        }
                        return style.opacity;
                    }).join(",");
                }).join(" / ");
                console.debug(`watch shown | ${centered && logoOnly && rect.height <= 66} | ${getComputedStyle(watch).pointerEvents} | ${motion} | ${status.textContent} | ${loaded} | ${visibility}`);
            }).observe(document, {subtree: true, attributes: true, attributeFilter: ["hidden", "data-ready-faces"]});
        """)

    def test_storefront_motion_is_opt_in(self):
        Category.objects.filter(slug="bands").update(is_popular=True)
        BandOfTheWeek.objects.create(product=Product.objects.get(sku="MID-00"), week_start=timezone.localdate())
        with sync_playwright() as playwright:
            for name in self.browsers():
                with self.subTest(browser=name):
                    browser = getattr(playwright, name).launch()
                    context = self.open_context(browser, viewport={"width": 1440, "height": 900})
                    page = context.new_page()

                    def check_arrow(link, *, rolls=False):
                        letters = link.locator("[data-letter]")
                        shaft = link.locator(".button-arrow-shaft")
                        link.hover()
                        if rolls:
                            expect(letters.last).not_to_have_css("transform", "none")
                        else:
                            expect(letters).to_have_count(0)
                        expect(shaft).to_have_css("animation-name", "button-arrow-shaft")
                        expect(shaft).to_have_css("animation-duration", "1.5s")
                        expect(shaft).to_have_css("animation-iteration-count", "infinite")
                        page.mouse.move(0, 0)
                        page.keyboard.press("Tab")
                        link.focus()
                        expect(shaft).to_have_css("animation-iteration-count", "1")

                    page.goto(self.live_server_url)
                    self.assertEqual(page.locator(".button-roll-label").all_text_contents(), [
                        "Пазарувай сега", "Купи Mystery Box", "Завърти", "Виж всички намаления", "Купи сега",
                        "Купи сега", "Разгледай всички",
                    ])
                    hero = page.get_by_role("link", name="Пазарувай сега", exact=True)
                    expect(hero).to_have_css("background-color", "rgb(196, 241, 53)")
                    expect(hero).to_have_css("color", "rgb(17, 17, 17)")
                    expect(page.locator(".hero-cta .btn-promo")).to_have_count(2)
                    deal = page.locator(".card .btn-promo")
                    expect(deal).to_have_accessible_name("Купи сега")
                    expect(deal).to_have_attribute("href", reverse("store:band_of_the_week"))
                    expect(deal).to_have_css("border-radius", "999px")
                    expect(deal).to_have_css("font-weight", "700")
                    hero.scroll_into_view_if_needed()
                    bounds = hero.bounding_box()
                    hero.hover()
                    expect(hero).to_have_css("background-color", "rgb(211, 245, 103)")
                    last_letter = hero.locator("[data-letter]").last
                    expect(last_letter).to_have_css("transition-duration", "0.6s")
                    expect(last_letter).to_have_css("transition-delay", "0.26s")
                    expect(last_letter).not_to_have_css("transform", "none")
                    self.assertEqual(hero.bounding_box(), bounds)
                    page.mouse.move(0, 0)
                    page.keyboard.press("Tab")
                    hero.focus()
                    expect(hero).to_have_css("outline-width", "2px")
                    expect(last_letter).to_have_css("transform", "none")

                    category_cta = page.locator(".category-img-wrapper").get_by_role("link", name="Купи сега", exact=True)
                    category_cta.hover()
                    expect(category_cta.locator("[data-letter]").last).not_to_have_css("transform", "none")
                    for label in ("Разгледай всички", "Виж всички намаления"):
                        check_arrow(page.get_by_role("link", name=label, exact=True), rolls=True)
                    page.goto(self.live_server_url + "/missing-motion-check/")
                    check_arrow(page.get_by_role("link", name="Към магазина", exact=True))
                    page.emulate_media(reduced_motion="reduce")
                    expect(page.locator(".error-button .button-arrow-shaft")).to_have_css("animation-name", "none")
                    page.goto(self.live_server_url)
                    expect(page.locator(".button-roll-label")).to_have_count(0)
                    context.close()

                    touch = self.open_context(browser, has_touch=True, viewport={"width": 320, "height": 800})
                    page = touch.new_page()
                    page.goto(self.live_server_url)
                    expect(page.locator(".button-roll-label")).to_have_count(0)
                    page.goto(self.live_server_url + reverse("store:contact"))
                    icons = page.locator(".fa-arrow-up-right-from-square")
                    expect(icons).to_have_count(3)
                    expect(icons.locator("svg")).to_have_count(0)
                    expect(page.locator(".button-roll-label")).to_have_count(0)
                    touch.close()
                    browser.close()

    def test_navigation_highlights_open_menus_and_hovered_rows(self):
        theme = StoreThemeSettings.objects.create()
        self.addCleanup(StoreThemeSettings.invalidate_active_campaign_cache)
        with sync_playwright() as playwright:
            for name in self.browsers():
                with self.subTest(browser=name):
                    theme.active_campaign = StoreThemeSettings.CAMPAIGN_DEFAULT
                    theme.save(update_fields=["active_campaign"])
                    browser = getattr(playwright, name).launch()
                    context = self.open_context(browser, viewport={"width": 1440, "height": 900})
                    page = context.new_page()
                    page.goto(self.live_server_url)
                    menu = page.locator(".nav-menu")
                    trigger = menu.locator(":scope > li > .header-chevron-toggle").first
                    row = trigger.locator("..").locator(":scope > .nav-dropdown > li:not(.sale-in-categories) > a").first

                    page.keyboard.press("Tab")
                    trigger.focus()
                    expect(trigger).to_have_css("outline-style", "solid")
                    expect(trigger).to_have_css("outline-color", "rgb(255, 255, 255)")
                    expect(trigger).to_have_css("color", "rgb(255, 255, 255)")
                    expect(trigger).to_have_css("text-decoration-line", "none")
                    trigger.hover()
                    expect(trigger).to_have_css("color", "rgb(196, 241, 53)")
                    expect(trigger.locator(".submenu-indicator-chevron")).to_have_css("border-right-color", "rgb(196, 241, 53)")
                    expect(trigger).to_have_css("text-decoration-line", "none")
                    bounds = row.bounding_box()
                    row.hover()
                    expect(row).to_have_css("background-color", "rgb(247, 247, 242)")
                    expect(row).to_have_css("color", "rgb(17, 17, 17)")
                    self.assertEqual(row.bounding_box(), bounds)
                    self.assertEqual(row.evaluate("""row => {
                        const marker = getComputedStyle(row, '::before');
                        return [marker.width, marker.backgroundColor];
                    }"""), ["3px", "rgb(196, 241, 53)"])
                    expect(trigger.locator("..")).to_have_class(re.compile(r"\bsubmenu-open\b"))
                    expect(trigger).to_have_css("color", "rgb(196, 241, 53)")
                    page.keyboard.press("Tab")
                    row.focus()
                    expect(row).to_have_css("outline-color", "rgb(17, 17, 17)")
                    expect(row).to_have_css("outline-style", "solid")
                    page.locator(".nav-logo").focus()
                    page.mouse.move(0, 100)
                    expect(row).to_be_hidden()
                    expect(trigger).to_have_css("color", "rgb(255, 255, 255)")

                    page.emulate_media(reduced_motion="reduce")
                    trigger.hover()
                    expect(trigger).to_have_css("transition-duration", "0s")
                    expect(trigger).to_have_css("color", "rgb(196, 241, 53)")

                    for key, default, hovered in (
                        (StoreThemeSettings.CAMPAIGN_HALLOWEEN, "rgb(255, 155, 32)", "rgb(255, 106, 0)"),
                        (StoreThemeSettings.CAMPAIGN_BLACK_FRIDAY, "rgb(255, 65, 54)", "rgb(220, 53, 69)"),
                        (StoreThemeSettings.CAMPAIGN_VALENTINE, "rgb(255, 65, 54)", "rgb(220, 53, 69)"),
                    ):
                        theme.active_campaign = key
                        theme.save(update_fields=["active_campaign"])
                        page.mouse.move(0, 100)
                        page.reload()
                        campaign = menu.locator(":scope > li > .nav-seasonal")
                        expect(campaign).to_have_css("color", default)
                        campaign.hover()
                        expect(campaign).to_have_css("color", hovered)
                    context.close()

                    touch = self.open_context(browser, has_touch=True, viewport={"width": 390, "height": 844})
                    page = touch.new_page()
                    page.goto(self.live_server_url)
                    page.get_by_role("button", name="Toggle navigation").tap()
                    trigger = page.locator(".nav-menu > li > .header-chevron-toggle").first
                    dropdown = trigger.locator("..").locator(":scope > .nav-dropdown")
                    trigger.tap()
                    expect(dropdown).to_be_visible()
                    expect(trigger).to_have_css("background-color", "rgb(247, 247, 242)")
                    expect(trigger).to_have_css("color", "rgb(17, 17, 17)")
                    expect(trigger).to_have_css("text-decoration-line", "none")
                    expect(trigger.locator(".submenu-indicator-chevron")).to_have_css("border-right-color", "rgb(17, 17, 17)")
                    self.assertEqual(trigger.evaluate("""link => {
                        const marker = getComputedStyle(link, '::before');
                        return [marker.width, marker.insetInlineStart, marker.backgroundColor, marker.boxShadow];
                    }"""), ["3px", "0px", "rgb(196, 241, 53)", "none"])
                    trigger.tap()
                    expect(dropdown).to_be_hidden()
                    expect(trigger).to_have_css("background-color", "rgba(0, 0, 0, 0)")
                    self.assertEqual(trigger.evaluate("link => getComputedStyle(link, '::before').content"), "none")
                    touch.close()
                    browser.close()

    def test_navigation_keyboard_drawer_and_breakpoint(self):
        bands = Category.objects.get(slug="bands")
        Category.objects.create(title="Текстилни", slug="woven", sku="WOVEN", parent=bands)

        with sync_playwright() as playwright:
            for name in self.browsers():
                with self.subTest(browser=name):
                    browser = getattr(playwright, name).launch()
                    context = self.open_context(browser, viewport={"width": 992, "height": 844}, reduced_motion="reduce")
                    page = context.new_page()
                    page.goto(self.live_server_url)
                    drawer = page.locator("#main-nav-menu")
                    toggle = page.get_by_role("button", name="Toggle navigation", include_hidden=True)
                    categories = drawer.locator('button[aria-controls="main-nav-categories"]')
                    help_menu = drawer.get_by_role("button", name="Помощ")
                    bands_link = drawer.locator("a.header-chevron-toggle").filter(has_text="Каишки").first
                    expect(toggle).to_be_hidden()
                    expect(drawer).to_have_js_property("inert", False)

                    categories.hover()
                    expect(categories).to_have_attribute("aria-expanded", "true")
                    page.mouse.move(0, 140)
                    expect(categories).to_have_attribute("aria-expanded", "false")

                    help_menu.press("Space")
                    expect(help_menu).to_have_attribute("aria-expanded", "true")
                    help_menu.press("Escape")
                    expect(help_menu).to_have_attribute("aria-expanded", "false")
                    categories.press("Enter")
                    expect(categories).to_have_attribute("aria-expanded", "true")
                    bands_link.press("ArrowRight")
                    expect(bands_link).to_have_attribute("aria-expanded", "true")
                    expect(drawer.get_by_role("link", name="Всички Каишки", exact=True)).to_be_focused()
                    page.keyboard.press("Escape")
                    expect(bands_link).to_be_focused()
                    expect(bands_link).to_have_attribute("aria-expanded", "false")
                    page.keyboard.press("Escape")
                    expect(categories).to_be_focused()
                    expect(categories).to_have_attribute("aria-expanded", "false")

                    categories.press("Enter")
                    page.set_viewport_size({"width": 991, "height": 844})
                    expect(toggle).to_be_focused()
                    expect(toggle).to_have_attribute("aria-controls", "main-nav-menu")
                    expect(drawer).to_have_js_property("inert", True)
                    expect(categories).to_have_attribute("aria-expanded", "false")
                    toggle.press("Tab")
                    expect(page.locator(".nav-logo")).to_be_focused()
                    page.keyboard.press("Tab")
                    self.assertFalse(drawer.evaluate("nav => nav.contains(document.activeElement)"))

                    toggle.press("Enter")
                    expect(drawer).to_have_js_property("inert", False)
                    expect(toggle).to_have_attribute("aria-expanded", "true")
                    self.assertTrue(drawer.evaluate("nav => nav.contains(document.activeElement)"))
                    page.keyboard.press("Shift+Tab")
                    expect(toggle).to_be_focused()
                    page.keyboard.press("Tab")
                    self.assertTrue(drawer.evaluate("nav => nav.contains(document.activeElement)"))
                    categories.press("Space")
                    expect(bands_link).to_have_attribute("role", "button")
                    submenu_id = bands_link.get_attribute("aria-controls")
                    expect(page.locator(f"#{submenu_id}")).to_have_count(1)
                    bands_link.press("Enter")
                    expect(bands_link).to_have_attribute("aria-expanded", "true")
                    bands_link.press("Escape")
                    expect(bands_link).to_have_attribute("aria-expanded", "false")
                    page.keyboard.press("Escape")
                    expect(categories).to_be_focused()
                    page.keyboard.press("Escape")
                    expect(toggle).to_be_focused()
                    expect(drawer).to_have_js_property("inert", True)

                    toggle.press("Space")
                    categories.press("Enter")
                    bands_link.focus()
                    page.set_viewport_size({"width": 992, "height": 844})
                    expect(categories).to_be_focused()
                    expect(categories).to_have_attribute("aria-expanded", "false")
                    expect(drawer).to_have_js_property("inert", False)
                    expect(page.locator("body")).not_to_have_class(re.compile(r"\bno-scroll\b"))
                    page.mouse.move(0, 140)
                    categories.hover()
                    expect(categories).to_have_attribute("aria-expanded", "true")

                    page.set_viewport_size({"width": 320, "height": 700})
                    # The Bootstrap CDN is blocked in browser tests. Retain the header gutter and hidden sign-up action.
                    page.add_style_tag(content=".header .container-fluid { padding-inline: .75rem; } .nav-menu-social .d-none { display: none; }")
                    sign_in = page.get_by_role("link", name="Влез", exact=True)
                    expect(sign_in).to_be_in_viewport(ratio=1)
                    context.close()
                    browser.close()

    def test_sale_filters_have_readable_contrast_in_every_campaign(self):
        product = Product.objects.get(sku="MID-00")
        product.on_sale = True
        product.price = Decimal("25.00")
        product.sale_price = Decimal("20.00")
        product.save(update_fields=["on_sale", "price", "sale_price"])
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

        with sync_playwright() as playwright:
            for name in self.browsers():
                browser = getattr(playwright, name).launch()
                for campaign, _ in StoreThemeSettings.CAMPAIGN_CHOICES:
                    theme.active_campaign = campaign
                    theme.save(update_fields=["active_campaign"])
                    for width in (390, 1280):
                        with self.subTest(browser=name, campaign=campaign, width=width):
                            context = self.open_context(browser, viewport={"width": width, "height": 844})
                            try:
                                page = context.new_page()
                                page.goto(f"{self.live_server_url}/sale/?color={group.pk}")
                                price = page.locator(".catalog-grid .promo-price")
                                title = page.locator(".catalog-grid .product-card h5 a")
                                expect(title).to_have_css("color", "rgb(17, 17, 17)")
                                expect(price).to_have_css("color", "rgb(218, 52, 43)")
                                check_contrast(price)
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
                                expect(page.locator(".catalog-chips a")).to_have_css(
                                    "box-shadow", re.compile(r"(?=.*rgb\(82, 100, 0\))(?=.*\binset\b)"),
                                )
                            finally:
                                context.close()
                browser.close()

    def test_information_alerts_use_storefront_colours(self):
        buyer = get_user_model().objects.create_user(email="alerts@example.test", username="alerts")
        self.client.force_login(buyer)
        order = Order.objects.create(customer=buyer, sub_total=Decimal("20.00"), total=Decimal("20.00"))
        session_cookie = settings.SESSION_COOKIE_NAME

        with sync_playwright() as playwright:
            for name in self.browsers():
                with self.subTest(browser=name):
                    browser = getattr(playwright, name).launch()
                    context = self.open_context(browser, viewport={"width": 1440, "height": 900})
                    context.add_cookies([{
                        "name": session_cookie,
                        "value": self.client.cookies[session_cookie].value,
                        "url": self.live_server_url,
                    }])
                    page = context.new_page()
                    for path, selector in (
                        (reverse("store:checkout", args=[order.order_id]), "#payment-card-alert"),
                        (reverse("store:band_of_the_week"), ".alert-info"),
                    ):
                        page.goto(self.live_server_url + path)
                        alert = page.locator(selector)
                        expect(alert).to_have_attribute("role", "alert")
                        expect(alert).to_have_css("background-color", "rgb(230, 240, 254)")
                        expect(alert).to_have_css("color", "rgb(22, 69, 104)")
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
                    expect(page.locator("#catalog-region .button-roll-label")).to_have_count(0)
                    next_page = page.locator(".catalog-pagination a").last
                    next_page.hover()
                    expect(next_page).to_have_css("background-color", "rgb(240, 243, 246)")
                    held = []
                    page_two = re.compile(r"/shop/\?q=Midnight&page=2$")
                    page.route(page_two, lambda route: held.append(route))
                    next_page.evaluate("""link => window.scrollBy({
                        top: link.getBoundingClientRect().bottom - innerHeight + 1, behavior: 'instant',
                    })""")
                    hit = next_page.evaluate("""link => {
                        const rect = link.getBoundingClientRect();
                        return {x: rect.x + rect.width / 2, y: rect.bottom - 2};
                    }""")
                    with page.expect_request(page_two):
                        page.mouse.click(**hit)
                    pager = page.locator(".catalog-pager")
                    pager_box = pager.bounding_box()
                    scroll_y = page.evaluate("window.scrollY")
                    expect(next_page).to_have_class(re.compile(r"\bhtmx-request\b"))
                    expect(next_page).to_have_class(re.compile(r"\bcatalog-pressed\b"))
                    progress = page.locator(".catalog-page-feedback > .catalog-progress")
                    expect(progress).to_be_in_viewport(ratio=1)
                    expect(progress).to_be_empty()
                    self.assertEqual(pager.bounding_box(), pager_box)
                    self.assertEqual(page.evaluate("window.scrollY"), scroll_y)
                    page.evaluate("window.scrollBy(0, 24)")
                    buttons = page.locator(".catalog-pagination").bounding_box()
                    self.assertGreater(progress.bounding_box()["y"], buttons["y"] + buttons["height"])
                    expect(page.get_by_role("status").filter(has_text="Зареждане на страницата с продукти…")).to_have_count(1)
                    expect(next_page).not_to_have_css("color", "rgba(0, 0, 0, 0)")
                    self.assertEqual(progress.evaluate("(node) => getComputedStyle(node, '::before').animationName"),
                                     "catalog-progress-slide")
                    expect(page.locator(".catalog-search .catalog-progress")).to_have_count(0)
                    expect(page.locator(".catalog-pagination [aria-current=page]")).to_have_text("1")
                    held[0].continue_()
                    expect(page).to_have_url(re.compile(r"q=Midnight&page=2$"))
                    expect(page.locator(".catalog-pagination [aria-current=page]")).to_have_text("2")
                    expect(page.locator(".catalog-pagination a[aria-label] .button-arrow-shaft")).to_have_count(1)
                    expect(page.locator(".catalog-pagination .htmx-request")).to_have_count(0)
                    expect(page.locator(".catalog-progress")).to_have_count(0)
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
                    page.unroute(page_two)
                    page.route(page_two, lambda route: route.fulfill(status=503, body="Unavailable"))
                    page.locator(".catalog-pagination a").last.click()
                    retry = page.get_by_role("link", name="Опитай отново")
                    expect(page.locator(".catalog-pager + #catalog-error")).to_be_visible()
                    expect(retry).to_be_in_viewport()
                    expect(retry).to_have_attribute("href", page_two)
                    page.unroute(page_two)
                    with page.expect_navigation(url=page_two):
                        retry.click()
                    expect(page.locator(".catalog-pagination [aria-current=page]")).to_have_text("2")
                    expect(page.locator(".catalog-pagination .htmx-request")).to_have_count(0)
                    expect(page.locator(".catalog-progress")).to_have_count(0)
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

    def test_mobile_filter_actions_and_error_recovery(self):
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
                    apply = page.locator('[data-catalog-action="apply"]')
                    apply.scroll_into_view_if_needed()
                    footer = page.locator(".catalog-apply")
                    footer_box = footer.bounding_box()
                    label_color = apply.evaluate("button => getComputedStyle(button).color")
                    filtered_url = re.compile(r"color=\d+$")
                    held = []
                    page.route(filtered_url, lambda route: held.append(route))
                    with page.expect_request(filtered_url):
                        apply.click()
                    expect(apply.locator(".catalog-progress")).to_be_in_viewport()
                    self.assertEqual(footer.bounding_box(), footer_box)
                    expect(apply).to_have_css("color", label_color)
                    expect(page.locator(".catalog-search .catalog-progress")).to_have_count(0)
                    held.pop().continue_()
                    page.unroute(filtered_url)
                    expect(page).to_have_url(re.compile(r"color=\d+$"))
                    expect(page.locator("#catalog-results-heading")).to_have_text("22 продукта")
                    expect(page.locator(".catalog-chips")).to_contain_text("Син")
                    expect(page.locator("#catalog-filters")).not_to_have_attribute("open", "")
                    page.route("**/shop/", lambda route: held.append(route))
                    remove = page.get_by_role("link", name=re.compile("Премахни филтър.*Син"))
                    remove.scroll_into_view_if_needed()
                    chips = page.locator(".catalog-chips")
                    chips_box = chips.bounding_box()
                    with page.expect_request("**/shop/"):
                        remove.click()
                    expect(remove.locator(".catalog-progress")).to_be_visible()
                    self.assertEqual(chips.bounding_box(), chips_box)
                    expect(chips).to_contain_text("Син")
                    held.pop().continue_()
                    page.unroute("**/shop/")
                    expect(chips).to_have_count(0)
                    for path, selector in (
                        (f"/shop/?color={blue_group.pk}", '.catalog-apply [data-catalog-action="clear"]'),
                        ("/shop/?q=Midnight", '.catalog-chips [data-catalog-action="remove"]'),
                        ("/shop/?q=missing", '.catalog-empty [data-catalog-action="clear"]'),
                    ):
                        page.goto(self.live_server_url + path)
                        if selector.startswith(".catalog-apply"):
                            page.locator("#catalog-filters > summary").click()
                        clear = page.locator(selector)
                        clear.scroll_into_view_if_needed()
                        clear_box = clear.bounding_box()
                        page.route("**/shop/", lambda route: held.append(route))
                        with page.expect_request("**/shop/"):
                            clear.click()
                        expect(clear.locator(".catalog-progress")).to_be_visible()
                        self.assertEqual(clear.bounding_box(), clear_box)
                        held.pop().continue_()
                        page.unroute("**/shop/")
                        expect(page).to_have_url(self.live_server_url + "/shop/")
                        expect(page.locator(".catalog-progress")).to_have_count(0)
                    page.route("**/shop/?q=broken*", lambda route: route.fulfill(status=503, body="Unavailable"))
                    page.locator("#catalog-query").fill("broken")
                    page.locator("#catalog-query").press("Enter")
                    expect(page.locator("#catalog-error")).to_be_visible()
                    expect(page.locator(".catalog-progress")).to_have_count(0)
                    expect(page.locator("#catalog-results-heading")).to_have_text("23 продукта")
                    expect(page.locator("#catalog-error a")).to_have_attribute("href", re.compile("q=broken"))
                    context.close()
                    browser.close()

    def test_newer_search_wins_while_an_old_request_is_pending(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = self.open_context(browser)
            page = context.new_page()
            page.goto(self.live_server_url + "/shop/?q=Midnight+1")
            held = []
            page.route("**/shop/?q=Sunset", lambda route: held.append(route))
            field = page.locator("#catalog-query")
            search = page.get_by_role("button", name="Търси", exact=True)
            expect(page.locator(".catalog-progress")).to_have_count(0)
            with page.expect_request("**/shop/?q=Sunset"):
                field.fill("Sunset")
                search.click()
            expect(search.locator(".catalog-progress")).to_be_visible()
            field.fill("Midnight")
            field.press("Enter")
            expect(page).to_have_url(re.compile(r"q=Midnight$"))
            expect(page.locator("#catalog-results-heading")).to_have_text("22 продукта")
            expect(page.locator(".catalog-progress")).to_have_count(0)
            self.assertEqual(len(held), 1)
            held[0].fulfill(status=200, body='<div id="catalog-region">Old response</div>')
            expect(field).to_have_value("Midnight")
            expect(page.locator("#catalog-results-heading")).to_have_text("22 продукта")
            context.close()
            browser.close()

    def test_device_suggestion_shows_loading_until_results_arrive(self):
        device = DeviceModel.objects.create(name="Apple Watch Series 6")
        ProductItem.objects.create(product=Product.objects.get(sku="SUN")).device_models.add(device)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = self.open_context(browser, viewport={"width": 390, "height": 844}, reduced_motion="reduce")
            page = context.new_page()
            page.goto(self.live_server_url + "/shop/?q=Midnight")
            field = page.locator("#catalog-query")
            search = page.get_by_role("button", name="Търси", exact=True)
            initial_width = search.bounding_box()["width"]
            label_color = search.evaluate("button => getComputedStyle(button).color")
            results = page.locator("#catalog-results-heading")
            held = []
            device_search = re.compile(r"/shop/\?q=Apple(?:\+|%20)Watch(?:\+|%20)Series(?:\+|%20)6$")
            page.route(device_search, lambda route: held.append(route))
            field.fill("Apple Watch Ser")
            with page.expect_request(device_search):
                page.get_by_role("option", name=device.name, exact=True).click()
            progress = search.locator(".catalog-progress")
            expect(progress).to_be_visible()
            expect(search).to_have_css("color", label_color)
            self.assertEqual(search.bounding_box()["width"], initial_width)
            bar = progress.evaluate("""node => {
                const style = getComputedStyle(node, '::before');
                return {width: parseFloat(style.width), animation: style.animationName, position: style.backgroundPosition};
            }""")
            self.assertAlmostEqual(bar["width"], progress.bounding_box()["width"], places=1)
            self.assertEqual(bar["animation"], "none")
            self.assertEqual(bar["position"], "50% 50%")
            expect(progress).to_have_css("animation-name", "none")
            expect(page.locator("#catalog-status")).to_have_text("Обновяване на продуктите…")
            expect(page.locator('[aria-busy="true"] #catalog-status')).to_have_count(0)
            expect(results).to_have_text("22 продукта")
            held[0].continue_()
            expect(page).to_have_url(device_search)
            expect(results).to_have_text("1 продукт")
            expect(page.locator(".catalog-progress")).to_have_count(0)
            expect(field).to_be_focused()
            context.close()
            browser.close()

    def test_catalog_feedback_waits_450_ms_and_allows_a_slow_response(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = self.open_context(browser)
            page = context.new_page()
            page.clock.install()
            page.goto(self.live_server_url + "/shop/?q=Midnight")
            page.clock.pause_at(page.evaluate("Date.now()") + 100)
            held = []
            sunset = "**/shop/?q=Sunset"
            page.route(sunset, lambda route: held.append(route))
            field = page.locator("#catalog-query")
            button = page.get_by_role("button", name="Търси", exact=True)
            status = page.locator("#catalog-status")
            with page.expect_request(sunset):
                field.evaluate("input => { input.value = 'Sunset'; input.form.requestSubmit(); }")
            expect(button).to_have_class(re.compile(r"\bcatalog-pressed\b"))
            page.clock.run_for(449)
            expect(page.locator(".catalog-progress")).to_have_count(0)
            expect(status).to_be_empty()
            held.pop().continue_()
            expect(page).to_have_url(re.compile(r"q=Sunset$"))
            page.clock.run_for(1)
            expect(page.locator(".catalog-pressed, .catalog-progress")).to_have_count(0)
            expect(status).to_have_text("1 продукт")
            page.route("**/shop/?q=Midnight", lambda route: held.append(route))
            with page.expect_request("**/shop/?q=Midnight"):
                field.evaluate("input => { input.value = 'Midnight'; input.form.requestSubmit(); }")
            page.clock.run_for(450)
            progress = button.locator(".catalog-progress")
            expect(progress).to_be_empty()
            expect(status).to_have_text("Обновяване на продуктите…")
            self.assertEqual(progress.evaluate("""node => {
                const slide = node.getAnimations({subtree: true})
                    .find(animation => animation.animationName === 'catalog-progress-slide');
                slide.pause();
                slide.currentTime = 0;
                const position = getComputedStyle(node, '::before').backgroundPosition;
                slide.play();
                return [getComputedStyle(node).animationName, getComputedStyle(node).opacity, position];
            }"""), ["none", "1", "50% 50%"])
            # Cover both the former five-second deadline and HTMX's one-minute default.
            page.clock.fast_forward(65000)
            expect(progress).to_be_visible()
            expect(page.locator("#catalog-error")).to_be_hidden()
            expect(page.locator("#catalog-results-heading")).to_have_text("1 продукт")
            expect(page).to_have_url(re.compile(r"q=Sunset$"))
            held.pop().continue_()
            expect(page).to_have_url(re.compile(r"q=Midnight$"))
            page.clock.run_for(50)
            expect(status).to_have_text("22 продукта")
            expect(page.locator(".catalog-pressed, .catalog-progress")).to_have_count(0)
            context.close()
            browser.close()

    def test_slow_page_navigation_uses_the_watch_until_document_handoff(self):
        with sync_playwright() as playwright:
            for name in self.browsers():
                browser = getattr(playwright, name).launch()
                for width in (390, 1280):
                    with self.subTest(browser=name, width=width):
                        context = self.open_context(
                            browser, viewport={"width": width, "height": 844},
                            reduced_motion="reduce" if width == 390 else "no-preference",
                        )
                        page = context.new_page()
                        self.trace_navigation_watch(page)
                        page.goto(self.live_server_url + "/shop/?q=Sunset")
                        watch = page.locator("#storefront-navigation-loader")
                        status = page.locator("#storefront-navigation-status")
                        for selector, path in (
                            (".catalog-grid h5 a", "/products/cases/sunset/"),
                            ('.breadcrumb a[href="/categories/cases/"]', "/categories/cases/"),
                        ):
                            link = page.locator(selector).first
                            held = []
                            url = self.live_server_url + path
                            page.route(url, lambda route: held.append(route))
                            expect(watch).to_be_hidden()
                            with page.expect_console_message(lambda msg: msg.text.startswith("watch shown")) as shown, \
                                    page.expect_request(url) as requested:
                                link.press("Enter", no_wait_after=True)
                            self.assertTrue(requested.value.is_navigation_request())
                            animation = "none" if width == 390 else (
                                "storefront-navigation-windup, storefront-navigation-turn"
                            )
                            visibility = "1,0 / 1,0 / 1,0" if width == 390 else "0,1 / 1,0 / 0,1"
                            self.assertEqual(
                                shown.value.text,
                                f"watch shown | true | none | {animation} | Отваряме страницата… | true | {visibility}",
                            )
                            with page.expect_navigation(url=url):
                                held[0].continue_()
                            page.unroute(url)
                            expect(watch).to_be_hidden()
                            expect(status).to_be_empty()
                        page.go_back()
                        expect(page).to_have_url(re.compile(r"/products/cases/sunset/$"))
                        expect(watch).to_be_hidden()
                        context.close()
                browser.close()

    def test_slow_shop_sale_cart_and_checkout_links_show_the_watch(self):
        buyer = get_user_model().objects.create_user(email="buyer@example.test", username="buyer")
        self.client.force_login(buyer)
        session = self.client.session
        session["cart_id"] = "watch-loader-cart"
        session.save()
        Cart.objects.create(
            cart_id=session["cart_id"], user=buyer, product=Product.objects.get(sku="MID-00"),
            qty=1, price=Decimal("20.00"), sub_total=Decimal("20.00"),
        )
        order = Order.objects.create(customer=buyer, sub_total=Decimal("20.00"), total=Decimal("20.00"))
        session_cookie = settings.SESSION_COOKIE_NAME
        dashboard = reverse("customer:dashboard")

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = self.open_context(browser, viewport={"width": 1440, "height": 900})
            context.add_cookies([{
                "name": session_cookie,
                "value": self.client.cookies[session_cookie].value,
                "url": self.live_server_url,
            }])
            page = context.new_page()
            self.trace_navigation_watch(page)
            page.goto(self.live_server_url + dashboard)
            watch = page.locator("#storefront-navigation-loader")
            for path in ("/shop/", "/sale/", "/cart/", dashboard, reverse("store:checkout", args=[order.order_id])):
                with self.subTest(path=path):
                    url = self.live_server_url + path
                    held = []
                    page.route(url, lambda route: held.append(route))
                    with page.expect_console_message(lambda msg: msg.text.startswith("watch shown")), \
                            page.expect_request(url) as requested:
                        page.locator(f'a[href="{path}"]:visible').first.press("Enter", no_wait_after=True)
                    self.assertTrue(requested.value.is_navigation_request())
                    with page.expect_navigation(url=url) as loaded:
                        held.pop().continue_()
                    self.assertTrue(loaded.value.ok)
                    expect(watch).to_be_hidden()
                    page.unroute(url)
            expect(page.locator("#checkout-config")).to_have_count(1)
            context.close()
            browser.close()

    def test_watch_reuses_either_available_face_and_waits_visibly_for_artwork(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            shop = self.live_server_url + "/shop/?q=Sunset"
            product = self.live_server_url + "/products/cases/sunset/"
            for ready, turn in (
                ("front", "reverse,- / 1,- / reverse,-"),
                ("back", "-,reverse / -,1 / -,reverse"),
                (None, None),
            ):
                with self.subTest(ready=ready):
                    context = self.open_context(browser)
                    page = context.new_page()
                    self.trace_navigation_watch(page)
                    page.add_init_script("""
                        window.watchWasVisible = false;
                        new MutationObserver(() => {
                            const loader = document.querySelector('#storefront-navigation-loader');
                            if (loader && !loader.hidden) window.watchWasVisible = true;
                        }).observe(document, {subtree: true, attributes: true, attributeFilter: ['hidden']});
                    """)
                    assets = []
                    held = []
                    pattern = re.compile({
                        "front": r"ibands-loader-samsung\.svg$",
                        "back": r"ibands-loader\.svg$",
                        None: r"ibands-loader(?:-samsung)?\.svg$",
                    }[ready])
                    page.route(pattern, lambda route: assets.append(route))
                    page.route(product, lambda route: held.append(route))
                    page.goto(shop, wait_until="domcontentloaded")
                    if ready:
                        page.locator(f".storefront-navigation-watch-{ready}").evaluate("face => face.decode()")
                    with page.expect_console_message(lambda msg: msg.text.startswith("watch shown")) as shown:
                        page.locator(".catalog-grid h5 a").first.press("Enter", no_wait_after=True)
                    if ready:
                        self.assertTrue(shown.value.text.endswith(f" | false | {turn}"), shown.value.text)
                    else:
                        self.assertIn(" | storefront-navigation-spinner | ", shown.value.text)
                        self.assertTrue(shown.value.text.endswith(" | false | -,- / -,- / -,-"), shown.value.text)
                        original, = [route for route in assets if route.request.url.endswith("ibands-loader.svg")]
                        with page.expect_console_message(lambda msg: msg.text.endswith("reverse,- / 1,- / reverse,-")):
                            original.continue_()
                        assets.remove(original)
                    for asset in assets:
                        asset.continue_()
                    assets.clear()
                    if ready:
                        page.unroute(pattern)
                    with page.expect_navigation(url=product, wait_until="domcontentloaded"):
                        held.pop().continue_()
                    if not ready:
                        page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
                        self.assertFalse(page.evaluate("window.watchWasVisible"))
                        self.assertEqual(len(assets), 2)
                        for asset in assets:
                            asset.continue_()
                        page.wait_for_load_state("load")
                        self.assertFalse(page.evaluate("window.watchWasVisible"))
                    expect(page.locator("#storefront-navigation-loader")).to_be_hidden()
                    context.close()
            browser.close()

    def test_visible_watch_fades_over_the_loaded_product_page(self):
        with sync_playwright() as playwright:
            for name in self.browsers():
                with self.subTest(browser=name):
                    browser = getattr(playwright, name).launch()
                    context = self.open_context(browser, reduced_motion="no-preference")
                    page = context.new_page()
                    self.trace_navigation_watch(page)
                    page.add_init_script("""
                        let exiting = false;
                        new MutationObserver(() => {
                            const loader = document.querySelector("#storefront-navigation-loader");
                            if (!loader) return;
                            if (!loader.hidden && !loader.dataset.handoff) {
                                const appearance = loader.getAnimations().find(animation =>
                                    animation.animationName === "storefront-navigation-appear");
                                if (appearance) {
                                    appearance.pause();
                                    appearance.currentTime = 40;
                                    console.debug(`watch source opacity | ${getComputedStyle(loader).opacity}`);
                                }
                            }
                            if (exiting && loader.hidden) {
                                exiting = false;
                                console.debug(`watch cleared | ${document.readyState}`);
                            }
                            if (loader?.dataset.handoff !== "exit") return;
                            exiting = true;
                            const watch = loader.querySelector(".storefront-navigation-watch");
                            const elapsed = parseFloat(watch.style.getPropertyValue("--watch-offset"));
                            const heading = document.querySelector("section.middle h1");
                            const fade = getComputedStyle(loader);
                            console.debug(`watch handoff | ${heading?.textContent.trim()} | ${elapsed} | ${fade.opacity} | ${watch.dataset.readyFaces} | ${fade.animationName} | ${fade.animationDuration} | ${fade.pointerEvents}`);
                        }).observe(document, {subtree: true, attributes: true, attributeFilter: ["hidden", "data-handoff"]});
                    """)
                    page.goto(self.live_server_url + "/shop/?q=Sunset")
                    product = self.live_server_url + "/products/cases/sunset/"
                    held = []
                    photos = []
                    scripts = []
                    styles = []
                    back_faces = []
                    bootstrap = "https://cdn.jsdelivr.net/npm/bootstrap@5.1.3/dist/js/bootstrap.bundle.min.js"
                    page.route(product, lambda route: held.append(route))
                    page.route("**/media/default/default-image.avif", lambda route: photos.append(route))
                    page.route(bootstrap, lambda route: scripts.append(route))
                    # Let one image finish before the destination can paint, even with routing disabling the cache.
                    page.route("**/storefront.css?*", lambda route: styles.append(route))
                    page.route("**/ibands-loader-samsung.svg", lambda route: back_faces.append(route))
                    with page.expect_console_message(lambda msg: msg.text.startswith("watch source opacity")) as source:
                        page.locator(".catalog-grid h5 a").first.press("Enter", no_wait_after=True)
                    outgoing_opacity = float(source.value.text.split(" | ")[1])
                    self.assertGreater(outgoing_opacity, 0)
                    self.assertLess(outgoing_opacity, 0.5)
                    with page.expect_console_message(lambda msg: msg.text.startswith("watch cleared")) as cleared, \
                            page.expect_console_message(lambda msg: msg.text.startswith("watch handoff")) as handoff:
                        with page.expect_response("**/ibands-loader.svg") as front:
                            held.pop().continue_()
                        front.value.finished()
                        styles.pop().continue_()
                    _, heading, offset, opacity, ready, animation, duration, pointer_events = handoff.value.text.split(" | ")
                    self.assertIn("Sunset", heading)
                    self.assertEqual(float(offset), -4690)
                    self.assertAlmostEqual(float(opacity), outgoing_opacity, delta=0.02)
                    self.assertEqual(ready, "1")
                    self.assertEqual((animation, duration, pointer_events), ("storefront-navigation-exit", "0.2s", "none"))
                    self.assertEqual(cleared.value.text, "watch cleared | loading")
                    self.assertTrue(scripts)
                    self.assertTrue(photos)
                    for script in scripts:
                        script.abort()
                    for photo in photos:
                        photo.abort()
                    back_faces.pop().continue_()
                    expect(page.locator("#storefront-navigation-loader")).to_be_hidden()
                    context.close()
                    browser.close()

    def test_watch_clears_after_fast_cancelled_and_failed_product_opens(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = self.open_context(browser)
            page = context.new_page()
            shop = self.live_server_url + "/shop/?q=Sunset"
            product = self.live_server_url + "/products/cases/sunset/"
            self.trace_navigation_watch(page)
            shown_messages = []
            page.on("console", lambda msg: shown_messages.append(msg.text) if msg.text.startswith("watch shown") else None)
            page.goto(shop)
            held = []
            photos = []
            page.route("**/media/default/default-image.avif", lambda route: photos.append(route))
            link = page.locator(".catalog-grid h5 a").first
            watch = page.locator("#storefront-navigation-loader")
            page.route(product, lambda route: held.append(route))
            with page.expect_request(product):
                link.press("Enter", no_wait_after=True)
            page.wait_for_timeout(325)
            self.assertEqual(shown_messages, [])
            with page.expect_navigation(url=product, wait_until="domcontentloaded"):
                held.pop().continue_()
            page.unroute(product)
            expect(page.locator("section.middle h1")).to_contain_text("Sunset")
            expect(watch).to_be_hidden()
            self.assertEqual(shown_messages, [])
            self.assertTrue(photos)
            for photo in photos:
                photo.abort()
            page.unroute("**/media/default/default-image.avif")
            page.go_back()
            expect(page).to_have_url(shop)
            expect(watch).to_be_hidden()

            page.route(product, lambda route: held.append(route))
            with page.expect_console_message(lambda msg: msg.text.startswith("watch shown")), page.expect_request(product):
                link.press("Enter", no_wait_after=True)
            held.pop().abort("aborted")
            expect(page).to_have_url(shop)
            expect(watch).to_be_hidden(timeout=10500)

            with page.expect_console_message(lambda msg: msg.text.startswith("watch shown")), page.expect_request(product):
                link.press("Enter", no_wait_after=True)
            with page.expect_navigation(url=product):
                held.pop().fulfill(status=503, content_type="text/html", body="<h1>Unavailable</h1>")
            expect(page.get_by_role("heading", name="Unavailable")).to_be_visible()
            page.go_back()
            expect(page).to_have_url(shop)
            expect(watch).to_be_hidden()
            page.unroute(product)
            with context.expect_page() as new_tab:
                link.click(modifiers=["ControlOrMeta"])
            expect(new_tab.value).to_have_url(product)
            expect(watch).to_be_hidden()
            new_tab.value.close()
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
                    menu = page.locator(".catalog-sort > ul")
                    menu_box = menu.bounding_box()
                    option = page.locator('[data-catalog-action="sort"]').nth(1)
                    option_box = option.bounding_box()
                    sort_url = "**/shop/?sort=newest"
                    sort_requests = []
                    page.route(sort_url, lambda route: sort_requests.append(route))
                    with page.expect_request(sort_url):
                        option.press("Enter")
                    progress = option.locator(".catalog-progress")
                    expect(progress).to_be_visible()
                    expect(progress).to_be_empty()
                    self.assertEqual(menu.bounding_box(), menu_box)
                    self.assertEqual(option.bounding_box(), option_box)
                    self.assertEqual(progress.bounding_box()["width"], option_box["width"] - 2)
                    expect(progress).to_have_css("overflow", "hidden")
                    expect(progress).to_have_css("border-radius", option.evaluate("link => getComputedStyle(link).borderRadius"))
                    expect(page.locator("#catalog-status")).to_have_text("Обновяване на продуктите…")
                    sort_requests.pop().continue_()
                    page.unroute(sort_url)
                    expect(page).to_have_url(re.compile(r"\?sort=newest$"))
                    expect(sort).to_be_focused()
                    # Hold the actual POST while a newer catalog request is committed.
                    held = []
                    page.route("**/customer/toggle-wishlist/**", lambda route: held.append(route))
                    with page.expect_request("**/customer/toggle-wishlist/**") as post:
                        page.locator(".catalog-grid .wishlist-heart").first.click()
                    self.assertEqual(post.value.method, "POST")
                    field = page.locator("#catalog-query")
                    field.fill("Sunset")
                    field.press("Enter")
                    expect(page).to_have_url(re.compile(r"\?sort=newest$"))
                    expect(page.locator(".catalog-search .catalog-progress")).to_have_count(1)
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

    def test_wishlist_heart_keeps_focus_without_blocking_navigation(self):
        with sync_playwright() as playwright:
            for name in self.browsers():
                with self.subTest(browser=name):
                    browser = getattr(playwright, name).launch()
                    context = self.open_context(browser)
                    page = context.new_page()
                    page.add_init_script("""
                        window.wishlistErrors = [];
                        window.Swal = {mixin: () => ({fire: options => window.wishlistErrors.push(options.icon)})};
                    """)
                    page.goto(self.live_server_url + "/shop/")
                    heart = page.locator(".wishlist-heart").first
                    counter = page.locator("#wishlist-count")
                    expect(counter).to_have_css("background-color", "rgb(44, 44, 44)")
                    field = page.locator("#catalog-query")
                    url = "**/customer/toggle-wishlist/**"
                    held = []
                    page.route(url, lambda route: held.append(route))

                    with page.expect_request(url):
                        heart.press("Space")
                    expect(heart).to_have_attribute("aria-disabled", "true")
                    expect(heart).to_be_focused()
                    heart.press("Enter")
                    self.assertEqual(len(held), 1)
                    held.pop().continue_()
                    expect(heart).to_have_attribute("aria-pressed", "true")
                    expect(heart.locator(".wishlist-heart-filled")).to_have_css("color", "rgb(255, 65, 54)")
                    expect(counter).to_have_css("background-color", "rgb(196, 241, 53)")
                    expect(counter).to_have_css("color", "rgb(17, 17, 17)")
                    expect(heart).to_be_enabled()
                    expect(heart).to_be_focused()

                    with page.expect_request(url):
                        heart.press("Space")
                    expect(heart).to_be_focused()
                    held.pop().fulfill(status=503)
                    page.wait_for_function("window.wishlistErrors.includes('error')")
                    expect(heart).to_have_attribute("aria-pressed", "true")
                    expect(heart).to_be_enabled()
                    expect(heart).to_be_focused()

                    with page.expect_request(url):
                        heart.press("Space")
                    field.focus()
                    held.pop().continue_()
                    expect(heart).to_have_attribute("aria-pressed", "false")
                    expect(counter).to_have_css("background-color", "rgb(44, 44, 44)")
                    expect(field).to_be_focused()
                    context.close()
                    browser.close()

    def test_wishlist_syncs_across_catalog_history_swaps(self):
        product_id = Product.objects.get(sku="MID-00").pk
        selector = f'.wishlist-heart[data-product_id="{product_id}"]'
        url = f"**/customer/toggle-wishlist/{product_id}/"
        with sync_playwright() as playwright:
            for name in self.browsers():
                with self.subTest(browser=name):
                    browser = getattr(playwright, name).launch()
                    context = self.open_context(browser)
                    page = context.new_page()
                    page.goto(self.live_server_url + "/shop/")
                    field = page.locator("#catalog-query")
                    field.fill("Midnight")
                    field.press("Enter")
                    expect(page).to_have_url(re.compile(r"/shop/\?q=Midnight$"))
                    heart = page.locator(selector)
                    heart.evaluate("node => { window.previousHeart = node; }")
                    held = []
                    page.route(url, lambda route: held.append(route))
                    with page.expect_request(url):
                        heart.press("Space")

                    page.evaluate("history.back()")
                    expect(page).to_have_url(self.live_server_url + "/shop/")
                    page.wait_for_function("selector => !window.previousHeart.isConnected && document.querySelector(selector)", arg=selector)
                    expect(heart).to_have_attribute("aria-disabled", "true")
                    expect(heart).to_have_attribute("aria-pressed", "false")
                    expect(heart).to_be_focused()
                    heart.press("Enter")
                    self.assertEqual(len(held), 1)
                    held.pop().continue_()
                    expect(heart).to_have_attribute("aria-pressed", "true")
                    expect(heart).to_be_enabled()

                    with page.expect_request(url):
                        heart.press("Space")
                    # Keep the already-rendered history response until after the removal succeeds.
                    page.evaluate("""() => {
                        const fetchPage = window.fetch;
                        window.fetch = async (input, init) => {
                            const response = await fetchPage(input, init);
                            if (new Headers(init?.headers).get('HX-History-Restore-Request') === 'true') {
                                await new Promise(resolve => { window.releaseWishlistHistory = resolve; });
                            }
                            return response;
                        };
                    }""")
                    heart.evaluate("node => { window.previousHeart = node; }")
                    page.evaluate("history.forward()")
                    page.wait_for_function("typeof window.releaseWishlistHistory === 'function'")
                    held.pop().continue_()
                    expect(heart).to_have_attribute("aria-pressed", "false")
                    page.evaluate("window.releaseWishlistHistory()")
                    expect(page).to_have_url(re.compile(r"/shop/\?q=Midnight$"))
                    page.wait_for_function("selector => !window.previousHeart.isConnected && document.querySelector(selector)", arg=selector)
                    expect(heart).to_have_attribute("aria-pressed", "false")
                    expect(heart).to_be_enabled()
                    expect(heart).to_be_focused()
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
                    counter = page.locator(".total_cart_items")
                    expect(counter).to_have_text("0")
                    expect(counter).not_to_have_class(re.compile(r"\bis-filled\b"))
                    expect(button).to_be_disabled()
                    page.get_by_text("Large", exact=True).click()
                    page.get_by_label("Watch 6", exact=True).press("Space")
                    expect(button).to_be_disabled()
                    stock = page.locator(".stock-indicator")
                    expect(stock).to_have_text("Няма наличност")
                    expect(stock).to_have_css("background-color", "rgb(220, 53, 69)")
                    expect(stock).to_have_css("color", "rgb(255, 255, 255)")
                    size = page.get_by_text("Small", exact=True)
                    size.click()
                    expect(button).to_be_enabled()
                    expect(button).to_have_css("background-color", "rgb(17, 17, 17)")
                    expect(size).to_have_css("border-top-color", "rgb(82, 100, 0)")
                    expect(size).to_have_css("box-shadow", re.compile(r"(?=.*rgb\(82, 100, 0\))(?=.*\binset\b)"))
                    expect(stock).to_have_text("В наличност")
                    expect(stock).to_have_css("background-color", "rgb(46, 204, 64)")
                    expect(stock).to_have_css("color", "rgb(17, 17, 17)")
                    expect(page.locator(".price-regular").first).to_contain_text("29,50")
                    with page.expect_response("**/add-to-cart/") as response:
                        button.click()
                    self.assertEqual(response.value.request.method, "POST")
                    self.assertEqual(response.value.status, 200)
                    expect(counter).to_have_text("1")
                    expect(counter).to_have_css("background-color", "rgb(196, 241, 53)")
                    page.goto(self.live_server_url + "/cart/")
                    expect(counter).to_have_css("background-color", "rgb(196, 241, 53)")
                    expect(page.locator("[data-unit-price]")).to_have_attribute("data-unit-price", "29.50")
                    page.locator('.update_cart_qty[data-update_type="increase"]').click()
                    expect(page.locator('[class^="item_sub_total_"]')).to_contain_text("59,00")
                    page.locator(".delete_cart_item").click()
                    expect(counter).to_have_text("0")
                    expect(counter).not_to_have_class(re.compile(r"\bis-filled\b"))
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
