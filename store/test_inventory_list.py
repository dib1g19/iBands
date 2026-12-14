from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.urls import reverse

from store.models import BundleComponent, DeviceModel, InventoryItem, Product, ProductVariant, Size


class InventoryListTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_superuser(
            email="inventory@example.com", username="inventory", password="secret",
        )
        cls.single = Product.objects.create(name="Cable", product_no="0010", stock=4)
        cls.single.former_codes.create(code="0010-A", was_item_no=True)
        cls.group = Product.objects.create(name="Band", product_no="0020", stock=99)
        cls.group.former_codes.create(code="legacy", was_item_no=False)
        cls.small = ProductVariant.objects.create(product=cls.group, quantity=2)
        cls.small.former_codes.create(code="0020-S", was_item_no=True)
        cls.large = ProductVariant.objects.create(product=cls.group, quantity=3)

    def setUp(self):
        self.client.force_login(self.staff)

    def test_products_list_edits_the_number_and_keeps_the_inventory_link(self):
        item = InventoryItem.objects.create(group_no="0010", item_no="CABLE")
        Product.objects.filter(pk=self.single.pk).update(inventory_item=item)
        url = reverse("admin:store_product_changelist")
        response = self.client.get(url)
        forms = response.context["cl"].formset
        self.assertEqual([form.instance.pk for form in forms], [self.single.pk, self.group.pk])
        data = {"_save": "Save", "form-TOTAL_FORMS": "2", "form-INITIAL_FORMS": "2"}
        for n, form in enumerate(forms):
            product = form.instance
            data.update({f"form-{n}-id": product.pk, f"form-{n}-name": product.name,
                         f"form-{n}-product_no": product.product_no})
        data["form-0-product_no"] = self.group.product_no
        duplicate = self.client.post(url, data)
        self.assertEqual(duplicate.status_code, 200)
        self.assertTrue(any(duplicate.context["cl"].formset.errors))
        data["form-0-product_no"] = "0030"
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.single.refresh_from_db()
        self.assertEqual((self.single.product_no, self.single.inventory_item_id), ("0030", item.pk))
        self.assertEqual(InventoryItem.objects.get(pk=item.pk).group_no, "0010")

    def test_review_includes_unmatched_listing_choices_and_requires_permission(self):
        url = reverse("admin:store_listing_match_review")
        page = self.client.get(url, {"status": "Unmatched"})
        self.assertEqual(len(page.context["page"]), 3)
        self.assertContains(page, "Link selected items")
        self.staff.is_superuser = False
        self.staff.save()
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_bulk_links_selected_rows_once_and_retains_failed_choices(self):
        url = reverse("admin:store_listing_match_review", query={"status": "pending", "page": 1})
        item = InventoryItem.objects.create(item_no="CABLE", quantity=5)
        single = f"{self.single.pk}:"
        small = f"{self.group.pk}:{self.small.pk}"
        large = f"{self.group.pk}:{self.large.pk}"
        selection = {
            "action": "link_selected", "row": [single, small, large],
            f"original-{single}": self.single.previous_item_code, f"manual-{single}": item.item_no,
            f"original-{small}": self.small.previous_item_code, f"selected-{small}": item.item_no,
        }
        response = self.client.post(url, {**selection, f"manual-{large}": "TYPO", f"sku-{large}": "NEW"})
        self.assertContains(response, "Saved 2 inventory links.")
        self.assertContains(response, "Could not identify one inventory item for TYPO")
        self.assertContains(response, 'value="TYPO"')
        self.assertNotContains(response, "Listing SKU")
        self.assertRedirects(self.client.post(url, selection), url)
        self.single.refresh_from_db()
        self.small.refresh_from_db()
        self.large.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual((self.single.inventory_item_id, self.small.inventory_item_id, self.large.inventory_item_id),
                         (item.pk, item.pk, None))
        self.assertEqual((self.single.stock, self.small.quantity, self.large.quantity, item.quantity), (4, 2, 3, 5))

    def test_shortcut_requires_one_matching_item_number(self):
        url = reverse("admin:store_listing_match_review")
        item = InventoryItem.objects.create(item_no=self.small.previous_item_code, group_no="OTHER")
        response = self.client.get(url)
        self.assertContains(response, f'data-pick="{item.item_no}"', count=1)
        self.assertContains(response, "differs from the inventory Product No. OTHER")
        self.assertNotContains(response, f'value="{item.item_no}" selected')
        key = f"{self.group.pk}:{self.small.pk}"
        blank = {"action": "link_selected", "row": [key], f"original-{key}": self.small.previous_item_code}
        self.assertContains(self.client.post(url, blank, follow=True), "Select an item before saving.")
        self.small.refresh_from_db()
        self.assertIsNone(self.small.inventory_item_id)
        InventoryItem.objects.create(item_no="0020-s", group_no="other")
        self.assertNotContains(self.client.get(url), f'data-pick="{item.item_no}"')

    def test_bulk_keeps_existing_link_and_checks_change_permission(self):
        first = InventoryItem.objects.create(item_no="FIRST")
        second = InventoryItem.objects.create(item_no="SECOND")
        url = reverse("admin:store_listing_match_review")
        key = f"{self.single.pk}:"
        post = {"action": "link_selected", "row": [key], f"original-{key}": self.single.previous_item_code,
                f"selected-{key}": second.item_no}
        Product.objects.filter(pk=self.single.pk).update(inventory_item=first)
        self.assertContains(self.client.post(url, post), "already has a different inventory link")
        self.single.refresh_from_db()
        self.assertEqual(self.single.inventory_item_id, first.pk)
        self.staff.is_superuser = False
        self.staff.save()
        self.staff.user_permissions.set(Permission.objects.filter(content_type__app_label="store",
                                                                 codename__in=["view_product", "view_productvariant"]))
        self.assertEqual(self.client.post(url, post).status_code, 403)
        self.assertNotContains(self.client.get(url), "Link selected items")

    def test_manual_review_includes_old_and_new_saves_and_excludes_automatic_or_replaced_links(self):
        url = reverse("admin:store_listing_match_review")
        first = InventoryItem.objects.create(item_no="PACK")
        other = InventoryItem.objects.create(item_no="OTHER")
        self.client.post(url, {"product": self.single.pk, "original_sku": self.single.previous_item_code, "item_no": first.item_no})
        second_user = get_user_model().objects.create_superuser(username="second", email="second@example.com")
        self.client.force_login(second_user)
        key = f"{self.group.pk}:{self.small.pk}"
        self.client.post(url, {"action": "link_selected", "row": [key], f"original-{key}": self.small.previous_item_code,
                               f"selected-{key}": first.item_no})
        ProductVariant.objects.filter(pk=self.large.pk).update(inventory_item=first)
        self.small.former_codes.update(code="REVISED")
        all_manual = self.client.get(url, {"status": "manual"})
        self.assertEqual(all_manual.context["page"].paginator.count, 2)
        self.assertNotContains(all_manual, "Manually linked by me")
        self.assertContains(all_manual, "Only my links")
        self.assertNotContains(all_manual, "Listing SKU")
        self.assertNotContains(all_manual, "Before linking")
        self.assertContains(all_manual, reverse("admin:store_product_change", args=[self.single.pk]))
        self.assertContains(all_manual, reverse("admin:store_product_change", args=[self.group.pk]))
        self.assertContains(all_manual, reverse("admin:store_productvariant_change", args=[self.small.pk]))
        self.assertNotContains(all_manual, reverse("admin:store_productvariant_change", args=[self.large.pk]))
        mine = self.client.get(url, {"status": "mine"})
        self.assertEqual([r["sku"] for r in mine.context["page"]], ["REVISED"])
        personal = self.client.get(url, {"status": "manual", "only_mine": "1"})
        self.assertEqual([r["sku"] for r in personal.context["page"]], ["REVISED"])
        differences = self.client.get(url, {"status": "number"})
        self.assertEqual(differences.context["page"].paginator.count, 3)
        self.assertContains(differences, "Product No. (inventory)")
        self.assertEqual(self.client.get(url, {"status": "mine", "q": "missing"}).context["page"].paginator.count, 0)
        ProductVariant.objects.filter(pk=self.small.pk).update(inventory_item=other)
        self.assertEqual(self.client.get(url, {"status": "mine"}).context["page"].paginator.count, 0)

    def test_manual_warning_survives_link_and_catalog_correction(self):
        url = reverse("admin:store_listing_match_review")
        item = InventoryItem.objects.create(item_no=self.small.previous_item_code, group_no=self.group.product_no, color="Green")
        row = next(r for r in self.client.get(url).context["page"] if r["variant"] == self.small)
        self.assertEqual(row["reason"], "Color differs from inventory “Green”.")
        key = row["key"]
        post = {"action": "link_selected", "row": [key], f"original-{key}": self.small.previous_item_code,
                f"selected-{key}": item.item_no, f"warning-{key}": row["signed_warning"]}
        self.client.post(url, post)
        response = self.client.get(url, {"status": "manual"})
        self.assertContains(response, "Before linking and today")
        self.assertNotContains(response, "Only my links")
        self.assertEqual(response.context["page"][0]["reason"], row["reason"])
        Product.objects.filter(pk=self.group.pk).update(name="Green")
        for status in ("manual", "Linked", ""):
            page = self.client.get(url, {"status": status})
            saved = next(r for r in page.context["page"] if r["variant"] == self.small)
            self.assertEqual((saved["status"], saved["approval_warning"], saved["reason"]),
                             ("Linked", row["reason"], ""))
            self.assertContains(page, "No differences found.")
        self.assertNotIn(self.small, [r["variant"] for r in self.client.get(url).context["page"]])

    def test_catalog_menu_and_item_details_use_one_inventory_list(self):
        master = reverse("admin:store_inventory_list")
        review = reverse("admin:store_listing_match_review")
        native = reverse("admin:store_inventoryitem_changelist")
        for url, title in [(master, "Inventory List"), (review, "Review inventory links")]:
            page = self.client.get(url)
            self.assertContains(page, f'<h3 class="mb-0">{title}</h3>', html=True)
            self.assertContains(page, f'href="{master}"', count=1)
            self.assertNotContains(page, f'href="{review}"')
            self.assertNotContains(page, f'href="{native}"')
        self.assertRedirects(self.client.get(native, {"q": "BAND"}), master + "?q=BAND")

        item = InventoryItem.objects.create(item_no="BAND", description="Band")
        edit = reverse("admin:store_inventoryitem_change", args=[item.pk])
        old_url = f"/admin/store/physicalitem/{item.pk}/change/?_popup=1"
        self.assertRedirects(self.client.post(old_url), edit + "?_popup=1", status_code=308,
                             fetch_redirect_response=False)
        page = self.client.get(edit)
        self.assertContains(page, '<h3 class="mb-0">Inventory item</h3>', html=True)
        self.assertContains(page, "BAND · Band")
        self.assertNotContains(page, "Linked products and variants")
        self.assertContains(page, f'<a href="{master}">Inventory List</a>', html=True)
        self.assertRedirects(self.client.post(edit, {"description": "Revised"}, follow=True), master)
        lookup = reverse("admin:autocomplete")
        params = {"app_label": "store", "model_name": "productvariant", "field_name": "inventory_item", "term": "BAND"}
        self.assertEqual(self.client.get(lookup, params).json()["results"][0]["id"], str(item.pk))

        self.staff.is_superuser = False
        self.staff.save()
        self.staff.user_permissions.set(Permission.objects.filter(content_type__app_label="store", codename="view_inventoryitem"))
        self.assertContains(self.client.get(native), "BAND")
        self.assertNotContains(self.client.get(edit), "Linked products and variants")
        self.assertEqual(self.client.get(review).status_code, 403)

    def test_old_review_bookmarks_and_open_forms_keep_their_filters(self):
        master = reverse("admin:store_inventory_list")
        review = reverse("admin:store_listing_match_review")
        item = InventoryItem.objects.create(item_no="CABLE")
        self.assertRedirects(self.client.get(master, {"view": "review", "prefix": "001", "page": "1"}),
                             review + "?prefix=001&page=1&status=")
        old = master + "?view=review&q=Cable&status=pending"
        response = self.client.post(old, {"product": self.single.pk, "original_sku": self.single.previous_item_code,
                                          "item_no": item.item_no}, follow=True)
        self.assertEqual(response.redirect_chain, [(review + "?q=Cable&status=pending", 302)])
        self.assertContains(response, "View inventory link")
        self.single.refresh_from_db()
        self.assertEqual(self.single.inventory_item_id, item.pk)
        self.assertEqual(self.client.get(review).context["page"].paginator.count, 2)
        self.assertEqual(self.client.get(review, {"status": ""}).context["page"].paginator.count, 3)

    def test_database_guards_parent_mapping_but_allows_shared_items_and_legacy_codes(self):
        item = InventoryItem.objects.create(item_no="PACK")
        Product.objects.filter(pk=self.single.pk).update(inventory_item=item)
        ProductVariant.objects.filter(pk=self.small.pk).update(inventory_item=item)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Product.objects.filter(pk=self.group.pk).update(inventory_item=item)
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        for product in (self.single, self.group):
            with self.assertRaises(IntegrityError), transaction.atomic():
                product.bundle_components.create(item=item)
                with connection.cursor() as cursor:
                    cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

    def test_product_admin_uses_one_item_field_on_simple_products_and_variants(self):
        item = InventoryItem.objects.create(item_no="PACK")
        url = reverse("admin:store_product_add")
        data = {
            "product_no": "0030", "name": "New cable", "description": "Cable", "status": "published",
            "promo_type": "none", "promo_buy_qty": 0, "promo_get_qty": 0, "date_0": "2026-12-09",
            "date_1": "12:00", "gallery_images-TOTAL_FORMS": 0, "gallery_images-INITIAL_FORMS": 0,
            "bundle_components-TOTAL_FORMS": 0, "bundle_components-INITIAL_FORMS": 0,
            "items-TOTAL_FORMS": 0, "items-INITIAL_FORMS": 0,
        }
        self.assertNotContains(self.client.get(url), "Listing SKU")
        self.assertEqual(self.client.post(url, {**data, "inventory_item": item.pk}).status_code, 302)
        single = Product.objects.get(product_no="0030")
        self.assertEqual((single.inventory_item_id, single.previous_item_code), (item.pk, None))
        edit = reverse("admin:store_product_change", args=[single.pk])
        inline = {**data, "items-TOTAL_FORMS": 1, "items-0-inventory_item": item.pk}
        self.assertContains(self.client.post(edit, {**inline, "inventory_item": item.pk}), "clear it on the product")
        single.former_codes.create(code="ARCHIVED", was_item_no=True)
        self.assertEqual(self.client.post(edit, inline).status_code, 302)
        single.refresh_from_db()
        self.assertEqual((single.inventory_item_id, single.previous_item_code), (None, "ARCHIVED"))
        variant = single.items.get()
        self.assertEqual((variant.inventory_item_id, variant.previous_item_code), (item.pk, None))
        remove = {**inline, "items-INITIAL_FORMS": 1, "items-0-id": variant.pk, "items-0-DELETE": "on"}
        self.assertEqual(self.client.post(edit, {**remove, "inventory_item": item.pk}).status_code, 302)
        single.refresh_from_db()
        self.assertEqual(single.inventory_item_id, item.pk)
        self.assertFalse(single.items.exists())
        bundle = {**data, "bundle_components-TOTAL_FORMS": 1, "bundle_components-0-item": item.pk,
                  "bundle_components-0-quantity": 2}
        self.assertContains(self.client.post(edit, {**bundle, "inventory_item": item.pk}), "Clear the product’s single Item No.")
        self.assertContains(self.client.post(edit, {**inline, **bundle, "items-TOTAL_FORMS": 1}), "without variants")
        self.assertEqual(self.client.post(edit, bundle).status_code, 302)
        single.refresh_from_db()
        self.assertIsNone(single.inventory_item_id)
        self.assertEqual(single.bundle_components.get().quantity, 2)

    def test_variant_bundle_admin_and_review_protect_the_packing_list(self):
        item = InventoryItem.objects.create(item_no="GLASS")
        variant = self.small
        url = reverse("admin:store_productvariant_change", args=[variant.pk])
        data = {"product": variant.product_id, "bundle_components-TOTAL_FORMS": 1, "bundle_components-INITIAL_FORMS": 0,
                "bundle_components-0-item": item.pk, "bundle_components-0-quantity": 2}
        self.assertContains(self.client.post(url, {**data, "inventory_item": item.pk}), "Clear the variant’s single Item No.")
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(variant.bundle_components.get().quantity, 2)
        review = reverse("admin:store_listing_match_review")
        self.assertContains(self.client.get(review, {"status": "Linked", "q": "GLASS"}), "2 × GLASS")
        response = self.client.post(review, {"product": variant.product_id, "variant": variant.pk, "item_no": item.item_no}, follow=True)
        self.assertContains(response, "Edit the items in this bundle on the variant.")
        self.assertContains(self.client.get(reverse("admin:store_inventory_list"), {"q": "GLASS"}), url)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductVariant.objects.filter(pk=variant.pk).update(inventory_item=item)
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

    def test_product_bundle_tab_groups_saved_components_by_variant(self):
        glass = InventoryItem.objects.create(item_no="GLASS")
        case = InventoryItem.objects.create(item_no="CASE")
        self.small.device_models.create(name="iPhone 17")
        self.large.device_models.create(name="iPhone 17 Pro")
        self.small.bundle_components.create(item=glass, quantity=2)
        self.large.bundle_components.create(item=case, quantity=1)
        url = reverse("admin:store_product_change", args=[self.group.pk])
        page = self.client.get(url)
        for variant, name, part in [(self.small, "iPhone 17", "2 × GLASS"), (self.large, "iPhone 17 Pro", "1 × CASE")]:
            edit = reverse("admin:store_productvariant_change", args=[variant.pk]) + "#items-in-this-bundle-tab"
            self.assertContains(page, f'<tr><th scope="row"><a href="{edit}">{name}</a></th>'
                                      f'<td><div><strong>{part}</strong></div></td></tr>', html=True)
        self.assertNotContains(self.client.get(reverse("admin:store_product_change", args=[self.single.pk])),
                               "Items to pack per bundle")

    def test_inventory_links_shared_quantity_and_preserves_listing_code(self):
        band = InventoryItem.objects.create(item_no="SHBL20", description="Blue 20 mm", quantity=3, active=True)
        ProductVariant.objects.filter(pk=self.small.pk).update(inventory_item=band)
        Product.objects.filter(pk=self.single.pk).update(inventory_item=band)
        page = self.client.get(reverse("admin:store_inventory_list"), {"q": "SHBL20"})
        self.assertEqual([(r.item_no, r.quantity) for r in page.context["page"]], [("SHBL20", 3)])
        self.assertContains(page, reverse("admin:store_inventoryitem_change", args=[band.pk]), count=1)
        self.assertContains(page, reverse("admin:store_productvariant_change", args=[self.small.pk]))
        self.assertEqual(self.client.get(reverse("admin:store_productvariant_changelist")).status_code, 200)

    def test_inventory_list_links_the_product_and_each_matching_variant(self):
        item = InventoryItem.objects.create(item_no="PACK")
        Product.objects.filter(pk=self.single.pk).update(inventory_item=item)
        ProductVariant.objects.filter(product=self.group).update(inventory_item=item)
        self.small.device_models.add(DeviceModel.objects.create(name="iPhone 17 Pro"),
                                     DeviceModel.objects.create(name="iPhone 18 Pro"))
        self.small.size = Size.objects.create(name="S/M")
        self.small.save(update_fields=["size"])
        self.large.size = Size.objects.create(name="Large")
        self.large.save(update_fields=["size"])
        bundle = Product.objects.create(product_no="0030", name="Two-pack")
        bundle_variant = bundle.items.create()
        BundleComponent.objects.create(variant=bundle_variant, item=item, quantity=2)
        urls = [
            ("store_product", self.group.pk, "0020 · Band"),
            ("store_productvariant", self.small.pk, "S/M · iPhone 17 Pro · iPhone 18 Pro"),
            ("store_productvariant", self.large.pk, "Large"),
            ("store_product", self.single.pk, "0010 · Cable"),
            ("store_product", bundle.pk, "0030 · Two-pack"),
            ("store_productvariant", bundle_variant.pk, f"Variant #{bundle_variant.pk}"),
        ]
        page = self.client.get(reverse("admin:store_inventory_list"), {"q": "PACK"})
        detail = self.client.get(reverse("admin:store_inventoryitem_change", args=[item.pk]))
        for model, pk, label in urls:
            target = reverse(f"admin:{model}_change", args=[pk])
            self.assertContains(page, f'<a href="{target}">{label}</a>', html=True, count=1)
            self.assertNotContains(detail, f'href="{target}"')

    def test_variant_links_to_its_saved_product_when_staff_can_open_it(self):
        edit = reverse("admin:store_productvariant_change", args=[self.small.pk])
        target = reverse("admin:store_product_change", args=[self.group.pk])
        link = (f'<a href="{target}" target="_blank" rel="noopener" '
                'title="Open product in a new tab">0020 · Band</a>')
        self.assertContains(self.client.get(edit), link, html=True)
        self.assertNotContains(self.client.get(reverse("admin:store_productvariant_add")), link, html=True)
        self.staff.is_superuser = False
        self.staff.save()
        permissions = Permission.objects.filter(content_type__app_label="store")
        self.staff.user_permissions.set(permissions.filter(codename="view_productvariant"))
        self.assertNotContains(self.client.get(edit), link, html=True)
        for permission in ["view_product", "change_product"]:
            self.staff.user_permissions.set(permissions.filter(codename__in=["view_productvariant", permission]))
            self.assertContains(self.client.get(edit), link, html=True)

    def test_old_variant_bookmarks_and_forms_keep_the_target_and_filters(self):
        for suffix in ["", "add/", f"{self.small.pk}/change/", f"{self.small.pk}/history/"]:
            suffix += "?_changelist_filters=product%3D20"
            for method in [self.client.get, self.client.post]:
                result = method(f"/admin/store/productitem/{suffix}")
                self.assertRedirects(result, f"/admin/store/productvariant/{suffix}", status_code=308,
                                     fetch_redirect_response=False)
