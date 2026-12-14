from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from store.inventory import PurchaseOptions, product_variants
from store.inventory_setup import suggested_models
from store.models import BundleComponent, DeviceModel, InventoryItem, Product, ProductVariant, Size


class InventorySetupTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_superuser(username="catalog", email="catalog@example.com")
        cls.adapter = InventoryItem.objects.create(group_no="90919", item_no="AP5V", description="Philips adapter", quantity=8)
        cls.service = InventoryItem.objects.create(group_no="90920", item_no="SIPA")
        cls.url = reverse("admin:store_inventory_list")

    def setUp(self):
        self.client.force_login(self.staff)

    def start(self, group):
        return self.client.post(self.url, {"group": group})

    def preview(self, group, **fields):
        config = self.start(group)
        post = {"group": group, "stage": "preview", "state": config.context["state"], **fields}
        response = self.client.post(self.url, post)
        if response.context and response.context.get("approval"):
            post.update(stage="save", approval=response.context["approval"])
        return response, post

    def save(self, data, group):
        response = self.client.post(self.url, data)
        product = Product.objects.get(product_no=group)
        self.assertRedirects(response, reverse("admin:store_product_change", args=[product.pk]))
        return product

    def test_create_simple_draft_then_reopen_without_duplicate(self):
        self.assertContains(self.client.get(self.url), "Set up product")
        page, save = self.preview("90919", title="Adapter")
        self.assertContains(page, "Link to product")
        self.assertFalse(Product.objects.exists())
        product = self.save(save, "90919")
        self.assertEqual((product.status, product.inventory_item, product.items.count()), ("disabled", self.adapter, 0))
        self.assertContains(self.client.post(self.url, save), "already linked")
        self.assertEqual(Product.objects.count(), 1)
        self.assertFalse(Product.objects.filter(inventory_item=self.service).exists())
        self.adapter.refresh_from_db()
        self.assertEqual(self.adapter.quantity, 8)

    def test_entire_nine_row_group_suggests_every_compatible_model(self):
        fits = ["16", "16 e", "16 plus", "16 pro", "16 pro max", "17", "17 air", "17 pro| 18 pro", "17 pro max | 18 pro max"]
        items = [InventoryItem.objects.create(group_no="45303", item_no=f"ILB{n}", make="iPhone", item_type="Leather",
                                             color="Black", size=fit) for n, fit in enumerate(fits)]
        devices = {part.strip(): DeviceModel.objects.create(name="iPhone " + part.strip())
                   for fit in fits for part in fit.split("|")}
        start = self.start("45303")
        form = start.context["form"]
        fields = {}
        for item, fit in zip(items, fits):
            selected = form[f"models_{item.pk}"].value()
            self.assertCountEqual(selected, [devices[part.strip()].pk for part in fit.split("|")])
            fields[f"models_{item.pk}"] = selected
        self.assertEqual(form["title"].value(), "iPhone Leather Black")
        page, save = self.preview("45303", title="Leather case", **fields)
        self.assertContains(page, "Create variant", count=9)
        product = self.save(save, "45303")
        self.assertEqual((product.status, product.inventory_item_id, product.items.count()), ("disabled", None, 9))
        options = PurchaseOptions(product, product_variants().filter(product=product))
        for model in ["iPhone 17 pro", "iPhone 18 pro"]:
            self.assertEqual(options.resolve("", model).item_no, items[-2].item_no)

    def test_unknown_or_ambiguous_model_group_left_for_confirmation(self):
        item = InventoryItem(make="iPhone", size="17 Pro | 18 Pro")
        devices = [(1, "iPhone 17 pro")]
        self.assertEqual(suggested_models(item, devices), [])
        devices.extend([(2, "iPhone 18Pro"), (3, "iPhone 18 Pro")])
        self.assertEqual(suggested_models(item, devices), [])
        self.assertEqual(suggested_models(InventoryItem(make="Samsung", size="S25 Ultra"), [(4, "Samsung Galaxy S25 Ultra")]), [4])

    def test_convert_simple_then_add_only_new_rows_and_retain_shared_links(self):
        first = InventoryItem.objects.create(group_no="20402", item_no="SHBL20", size="20mm")
        second = InventoryItem.objects.create(group_no="20402", item_no="SHBL22", size="22mm")
        p = Product.objects.create(product_no="20402", name="Band", inventory_item=first, stock=15)
        other = Product.objects.create(product_no="20402A", name="Apple")
        other.items.create(inventory_item=second)
        small, large = (Size.objects.create(name=n) for n in ["20 mm", "22 mm"])
        start = self.start("20402")
        self.assertContains(start, "will become a variant")
        self.assertEqual(start.context["form"][f"size_{second.pk}"].value(), large.pk)
        page, save = self.preview("20402", **{f"size_{first.pk}": small.pk, f"size_{second.pk}": large.pk})
        self.assertContains(page, "Create variant", count=2)
        p = self.save(save, "20402")
        self.assertEqual((p.stock, p.inventory_item_id, p.status), (15, None, "published"))
        self.assertCountEqual(p.items.values_list("size_id", "inventory_item_id"), [(small.pk, first.pk), (large.pk, second.pk)])
        self.assertEqual(other.items.get().inventory_item_id, second.pk)
        extra = InventoryItem.objects.create(group_no="20402", item_no="SHBL24", size="24mm")
        bigger = Size.objects.create(name="24 mm")
        start = self.start("20402")
        self.assertEqual([i for i, _ in start.context["rows"]], [extra])
        self.assertEqual(len(start.context["linked"]), 2)
        _, save = self.preview("20402", **{f"size_{extra.pk}": bigger.pk})
        self.save(save, "20402")
        self.assertContains(self.client.post(self.url, save), "already linked")
        self.assertEqual(p.items.count(), 3)

    def test_existing_unlinked_variant_is_reused_and_partial_overlap_blocked(self):
        p = Product.objects.create(product_no="90919", name="Adapter")
        one = DeviceModel.objects.create(name="Phone")
        two = DeviceModel.objects.create(name="Another phone")
        variant = p.items.create(price_delta=2)
        variant.device_models.set([one, two])
        page, _ = self.preview("90919", **{f"models_{self.adapter.pk}": [one.pk]})
        self.assertContains(page, "overlaps an existing variant")
        page, save = self.preview("90919", **{f"models_{self.adapter.pk}": [one.pk, two.pk]})
        self.assertContains(page, "Link existing variant")
        self.save(save, "90919")
        variant.refresh_from_db()
        self.assertEqual((p.items.count(), variant.inventory_item, variant.price_delta), (1, self.adapter, 2))

    def test_stale_group_target_and_tampered_save(self):
        page, save = self.preview("90919", title="Adapter")
        self.assertContains(self.client.post(self.url, {**save, "title": "Changed"}, follow=True), "differ from the preview")
        extra = InventoryItem.objects.create(group_no="90919", item_no="NEW")
        self.assertContains(self.client.post(self.url, save, follow=True), "Item NEW changed")
        self.assertFalse(Product.objects.exists())
        extra.delete()
        p = Product.objects.create(product_no="90919", name="Existing")
        self.assertContains(self.client.post(self.url, save, follow=True), "Product 90919 changed")
        _, save = self.preview("90919")
        self.save(save, p.product_no)
        p.refresh_from_db()
        self.assertEqual(p.inventory_item_id, self.adapter.pk)

    def test_duplicate_models_legacy_number_bundles_and_permissions(self):
        other = InventoryItem.objects.create(group_no="90919", item_no="ANOTHER")
        model = DeviceModel.objects.create(name="Model")
        page, _ = self.preview("90919", title="Adapter", **{f"models_{self.adapter.pk}": [model.pk], f"models_{other.pk}": [model.pk]})
        self.assertContains(page, "overlaps with AP5V")
        conflict = Product.objects.create(product_no="B", name="Another product")
        conflict.former_codes.create(code="90919", was_item_no=False)
        self.assertNotContains(self.start("90919"), reverse("admin:store_product_change", args=[conflict.pk]))
        p = Product.objects.create(product_no="90920", name="Bundle")
        BundleComponent.objects.create(variant=p.items.create(), item=self.service, quantity=2)
        self.assertContains(self.start("90920"), "Manage the packing instructions")
        self.staff.is_superuser = False
        self.staff.save()
        self.staff.user_permissions.set(Permission.objects.filter(content_type__app_label="store", codename__in=["view_product", "view_productvariant"]))
        self.assertNotContains(self.client.get(self.url), "Set up product")
        self.assertEqual(self.start("90919").status_code, 403)
        self.assertEqual(self.start("90920").status_code, 403)
