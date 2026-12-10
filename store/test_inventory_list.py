from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.urls import reverse

from store.models import PhysicalItem, Product, ProductItem


class InventoryListTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_superuser(
            email="inventory@example.com", username="inventory", password="secret",
        )
        cls.single = Product.objects.create(name="Cable", product_no="0010", item_no="0010-A", stock=4)
        cls.group = Product.objects.create(name="Band", sku="legacy", product_no="0020", stock=99)
        cls.small = ProductItem.objects.create(product=cls.group, sku="0020-S", quantity=2)
        cls.large = ProductItem.objects.create(product=cls.group, quantity=3)

    def setUp(self):
        self.client.force_login(self.staff)

    def test_review_includes_unmatched_listing_choices_and_requires_permission(self):
        url = reverse("admin:store_listing_match_review")
        page = self.client.get(url, {"status": "Unmatched"})
        self.assertEqual(len(page.context["page"]), 3)
        self.assertContains(page, "Link item")
        self.staff.is_superuser = False
        self.staff.save()
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_catalog_menu_and_item_details_use_one_inventory_list(self):
        master = reverse("admin:store_inventory_list")
        review = reverse("admin:store_listing_match_review")
        native = reverse("admin:store_physicalitem_changelist")
        for url, title in [(master, "Inventory List"), (review, "Listing Match Review")]:
            page = self.client.get(url)
            self.assertContains(page, f'<h3 class="mb-0">{title}</h3>', html=True)
            self.assertContains(page, f'href="{master}"', count=1)
            self.assertContains(page, f'href="{review}"', count=1)
            self.assertNotContains(page, f'href="{native}"')
        self.assertRedirects(self.client.get(native, {"q": "BAND"}), master + "?q=BAND")

        item = PhysicalItem.objects.create(item_no="BAND", description="Band")
        edit = reverse("admin:store_physicalitem_change", args=[item.pk])
        page = self.client.get(edit)
        self.assertContains(page, f'<a href="{master}">Inventory List</a>', html=True)
        self.assertRedirects(self.client.post(edit, {"description": "Revised"}, follow=True), master)
        lookup = reverse("admin:autocomplete")
        params = {"app_label": "store", "model_name": "productitem", "field_name": "physical_item", "term": "BAND"}
        self.assertEqual(self.client.get(lookup, params).json()["results"][0]["id"], str(item.pk))

        self.staff.is_superuser = False
        self.staff.save()
        self.staff.user_permissions.set(Permission.objects.filter(content_type__app_label="store", codename="view_physicalitem"))
        self.assertContains(self.client.get(native), "BAND")
        self.assertEqual(self.client.get(review).status_code, 403)

    def test_old_review_bookmarks_and_open_forms_keep_their_filters(self):
        master = reverse("admin:store_inventory_list")
        review = reverse("admin:store_listing_match_review")
        item = PhysicalItem.objects.create(item_no="CABLE")
        self.assertRedirects(self.client.get(master, {"view": "review", "prefix": "001", "page": "1"}),
                             review + "?prefix=001&page=1&status=")
        old = master + "?view=review&q=Cable&status=pending"
        response = self.client.post(old, {"product": self.single.pk, "original_sku": self.single.item_no,
                                          "item_no": item.item_no}, follow=True)
        self.assertEqual(response.redirect_chain, [(review + "?q=Cable&status=pending", 302)])
        self.assertContains(response, "View linked choice")
        self.single.refresh_from_db()
        self.assertEqual(self.single.physical_item_id, item.pk)
        self.assertEqual(self.client.get(review).context["page"].paginator.count, 2)
        self.assertEqual(self.client.get(review, {"status": ""}).context["page"].paginator.count, 3)

    def test_database_guards_ownership_and_duplicate_item_numbers(self):
        for parent, number in [(self.single, "third"), (self.group, self.single.item_no)]:
            with self.assertRaises(IntegrityError), transaction.atomic():
                ProductItem.objects.create(product=parent, sku=number)
                with connection.cursor() as cursor:
                    cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

    def test_product_admin_adds_a_standalone_or_variant_product(self):
        url = reverse("admin:store_product_add")
        data = {
            "product_no": "0030", "name": "New cable", "description": "Cable", "status": "published",
            "promo_type": "none", "promo_buy_qty": 0, "promo_get_qty": 0, "date_0": "2026-12-09",
            "date_1": "12:00", "gallery_images-TOTAL_FORMS": 0, "gallery_images-INITIAL_FORMS": 0,
            "items-TOTAL_FORMS": 0, "items-INITIAL_FORMS": 0,
        }
        missing = self.client.post(url, data)
        self.assertContains(missing, "Enter a Listing SKU on the product")
        saved = self.client.post(url, {**data, "item_no": "0030-A"})
        self.assertEqual(saved.status_code, 302)
        single = Product.objects.get(product_no="0030")
        self.assertEqual((single.sku, single.item_no), ("0030", "0030-A"))
        edit = reverse("admin:store_product_change", args=[single.pk])
        inline = {**data, "items-TOTAL_FORMS": 1, "items-0-sku": "0030-A", "items-0-quantity": 0}
        self.assertContains(self.client.post(edit, {**inline, "item_no": "0030-A"}), "clear it on the product")
        self.assertEqual(self.client.post(edit, inline).status_code, 302)
        single.refresh_from_db()
        self.assertIsNone(single.item_no)
        self.assertEqual(single.items.get().sku, "0030-A")
        only_variant = single.items.get()
        remove = {**inline, "items-INITIAL_FORMS": 1, "items-0-id": only_variant.pk, "items-0-DELETE": "on"}
        self.assertContains(self.client.post(edit, remove), "Enter a Listing SKU on the product")
        self.assertEqual(self.client.post(edit, {**remove, "item_no": "0030-A"}).status_code, 302)
        single.refresh_from_db()
        self.assertEqual(single.item_no, "0030-A")
        self.assertFalse(single.items.exists())

    def test_inventory_links_shared_quantity_and_preserves_listing_code(self):
        band = PhysicalItem.objects.create(item_no="SHBL20", description="Blue 20 mm", quantity=3, active=True)
        ProductItem.objects.filter(pk=self.small.pk).update(physical_item=band)
        Product.objects.filter(pk=self.single.pk).update(physical_item=band)
        page = self.client.get(reverse("admin:store_inventory_list"), {"q": "SHBL20"})
        self.assertEqual([(r.item_no, r.quantity) for r in page.context["page"]], [("SHBL20", 3)])
        self.assertContains(page, reverse("admin:store_physicalitem_change", args=[band.pk]), count=1)
        self.assertContains(page, reverse("admin:store_productitem_change", args=[self.small.pk]))
        self.assertEqual(self.client.get(reverse("admin:store_productitem_changelist")).status_code, 200)
