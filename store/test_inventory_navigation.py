from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from store.inventory_navigation import excel_shortcuts, save_shortcuts
from store.models import BundleComponent, InventoryItem, Product, ProductVariant


class InventoryNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_superuser(username="browser", email="browser@example.com")
        grid = [
            ["", "400 - iPhone", "", "700- iPad & Mac", "LEGEND", "100 - New"],
            ["", "453 - Leather", "454 - Shockproof", "701 - iPad Protector", "", "453 - Other"],
        ]
        labels = excel_shortcuts(grid)
        assert labels == {"4": "iPhone", "453": "Leather", "454": "Shockproof", "7": "iPad & Mac", "701": "iPad Protector"}
        save_shortcuts(labels)
        cls.case = InventoryItem.objects.create(group_no="45303", item_no="ILB17P", make="iPhone", item_type="Leather", color="Black", size="17 Pro")
        cls.other = InventoryItem.objects.create(group_no="45302", item_no="ILK", make="iPhone", item_type="Leather", color="Khaki")
        cls.glass = InventoryItem.objects.create(group_no="70101", item_no="GLASS", make="iPad", item_type="Protector")
        cls.new = InventoryItem.objects.create(group_no="79901", item_no="NEW")
        product = Product.objects.create(product_no="P", name="Case")
        ProductVariant.objects.create(product=product, inventory_item=cls.case)
        bundle = Product.objects.create(product_no="B", name="Bundle")
        BundleComponent.objects.create(product=bundle, item=cls.glass, quantity=2)
        Product.objects.create(product_no="N", name="Sample", inventory_item=cls.new)

    def setUp(self):
        self.client.force_login(self.staff)
        self.url = reverse("admin:store_inventory_list")

    def test_shortcuts_and_filters_use_live_rows(self):
        root = self.client.get(self.url)
        self.assertContains(root, "400 · iPhone")
        self.assertNotContains(root, "100 · New")
        section = self.client.get(self.url, {"section": "7"})
        self.assertContains(section, "701 · iPad Protector")
        self.assertContains(section, "?section=7&amp;family=799")
        self.assertNotContains(section, "?section=4&amp;family=453")
        page = self.client.get(self.url, {"family": "453", "make": "iPhone", "item_type": "Leather",
                                         "color": "Black", "size": "17 Pro", "q": "ILB"})
        self.assertEqual(list(page.context["page"]), [self.case])
        self.assertEqual(page.context["navigation"]["section"], "4")

    def test_rename_or_add_family_in_excel_index(self):
        save_shortcuts(excel_shortcuts([["700 - iPad & Mac"], ["701 - Tablet protectors"], ["799 - Sleeves"]]))
        page = self.client.get(self.url, {"section": "7"})
        self.assertContains(page, "701 · Tablet protectors")
        self.assertContains(page, "799 · Sleeves")
        self.assertContains(page, "How to add or rename a family")

    def test_link_filter_includes_simple_products_variants_and_bundle_components(self):
        linked = self.client.get(self.url, {"linked": "yes"})
        self.assertCountEqual(linked.context["page"], [self.case, self.new, self.glass])
        self.assertEqual(list(self.client.get(self.url, {"linked": "no"}).context["page"]), [self.other])
        missing = self.client.get(self.url, {"family": "453", "color": "Missing"})
        self.assertContains(missing, "No matching inventory items")
        self.assertContains(missing, '<option value="Missing" selected>Missing</option>', html=True)

    def test_inventory_links_to_all_product_choices_missing_an_item_number(self):
        simple = Product.objects.create(product_no="S", name="Unlinked simple")
        variant = ProductVariant.objects.create(product=Product.objects.get(product_no="P"))
        Product.objects.create(product_no="M", name="Mystery", is_mystery_box=True)
        inventory = self.client.get(self.url)
        upload = reverse("admin:store_inventory_snapshots")
        review = reverse("admin:store_listing_match_review", query={"status": "pending"})
        self.assertContains(inventory, f'href="{upload}"', count=1)
        self.assertNotContains(inventory, f'href="{upload}#history"')
        self.assertContains(inventory, f'href="{review}">Review inventory links</a>')
        self.assertContains(inventory, "<th>Product No.</th><th>Item No.</th>")
        response = self.client.get(review)
        self.assertCountEqual([(r["product"].pk, r["variant"]) for r in response.context["page"]],
                              [(simple.pk, None), (variant.product_id, variant)])
        self.assertContains(self.client.get(upload), 'id="history"')

    def test_pagination_keeps_filters_and_empty_setup_returns_to_filtered_table(self):
        InventoryItem.objects.bulk_create([InventoryItem(group_no="45303", item_no=f"TEST{i}", color="Black") for i in range(52)])
        url = self.url + "?family=453&color=Black&page=2"
        page = self.client.get(url)
        self.assertContains(page, "?family=453&amp;color=Black&amp;page=1")
        self.assertEqual(page.context["page"].paginator.count, 53)
        response = self.client.post(url, {"group": ""})
        self.assertRedirects(response, url)
