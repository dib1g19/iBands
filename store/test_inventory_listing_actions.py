from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from store.inventory import PurchaseOptions, product_items
from store.models import BundleComponent, DeviceModel, PhysicalItem, Product, ProductItem, Size


class InventoryListingActionsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_superuser(username="catalog", email="catalog@example.com")
        cls.adapter = PhysicalItem.objects.create(group_no="90919", item_no="AP5V", description="Philips adapter", quantity=8)
        cls.service = PhysicalItem.objects.create(group_no="90920", item_no="SIPA")
        cls.url = reverse("admin:store_inventory_list")

    def setUp(self):
        self.client.force_login(self.staff)

    def preview(self, action, items, *, product=None, **fields):
        post = {"action": action, "inventory": [i.pk for i in items]}
        if product:
            post["listing"] = product.product_no
        config = self.client.post(self.url, post)
        self.assertEqual(config.status_code, 200)
        post.update(fields, state=config.context["state"], stage="preview")
        preview = self.client.post(self.url, post)
        if preview.context and preview.context.get("approval"):
            post.update(approval=preview.context["approval"], stage="save")
        return preview, post

    def test_adapter_draft_service_and_conflicting_product_no(self):
        self.assertContains(self.client.get(self.url), "Create draft product")
        page, save = self.preview("draft", [self.adapter], number="90919", title="Adapter")
        self.assertContains(page, "Standard")
        self.assertFalse(Product.objects.exists())
        self.assertRedirects(self.client.post(self.url, save), self.url)
        product = Product.objects.get()
        self.assertEqual((product.status, product.physical_item, product.product_no), ("disabled", self.adapter, "90919"))
        self.assertEqual(self.client.get(reverse("admin:store_product_change", args=[product.pk])).status_code, 200)
        conflict = self.client.post(self.url, save)
        self.assertContains(conflict, reverse("admin:store_product_change", args=[product.pk]))
        self.assertEqual(Product.objects.count(), 1)
        self.assertFalse(Product.objects.filter(physical_item=self.service).exists())
        self.adapter.refresh_from_db()
        self.assertEqual(self.adapter.quantity, 8)
        page, alternate = self.preview("draft", [self.adapter], number="90919A", title="Second listing")
        self.assertRedirects(self.client.post(self.url, alternate), self.url)
        self.assertEqual(Product.objects.filter(physical_item=self.adapter).count(), 2)

    def test_nine_row_draft_with_shared_models_and_no_implicit_publish(self):
        items = [PhysicalItem.objects.create(item_no=f"ILB{n}", group_no="45303") for n in range(9)]
        models = [DeviceModel.objects.create(name=f"Phone {n}") for n in range(10)]
        fields = {f"models_{item.pk}": [m.pk] for item, m in zip(items, models)}
        fields[f"models_{items[-1].pk}"].append(models[-1].pk)
        page, save = self.preview("draft", items, number="45303", title="Leather case", **fields)
        self.assertContains(page, "Phone 8 · Phone 9")
        self.assertContains(page, f'name="models_{items[-1].pk}"', count=2)
        self.assertRedirects(self.client.post(self.url, save), self.url)
        p = Product.objects.get()
        self.assertEqual((p.status, p.physical_item_id, p.items.count()), ("disabled", None, 9))
        self.assertEqual(p.items.get(physical_item=items[-1]).device_models.count(), 2)
        options = PurchaseOptions(p, product_items().filter(product=p))
        for model in models[-2:]:
            self.assertEqual(options.resolve("", model.name).item_no, items[-1].item_no)

    def test_new_sizes_retain_original_item_and_reject_duplicate_submission(self):
        p = Product.objects.create(product_no="20402", name="Band", physical_item=self.adapter, stock=15)
        small, large = (Size.objects.create(name=n) for n in ["20 mm", "22 mm"])
        band = PhysicalItem.objects.create(item_no="SHBL22")
        page, save = self.preview("add", [band], product=p, **{f"size_{self.adapter.pk}": small.pk, f"size_{band.pk}": large.pk})
        self.assertContains(page, "will become a variant")
        self.assertRedirects(self.client.post(self.url, save), self.url)
        self.client.post(self.url, save, follow=True)
        p.refresh_from_db()
        self.assertEqual((p.stock, p.physical_item_id), (15, None))
        self.assertCountEqual(p.items.values_list("size_id", "physical_item_id"), [(small.pk, self.adapter.pk),(large.pk, band.pk)])
        other = Product.objects.create(product_no="20402A", name="Apple band")
        v = other.items.create(size=large)
        _, save = self.preview("link", [band], product=other, **{f"variant_{band.pk}": v.pk})
        self.assertRedirects(self.client.post(self.url, save), self.url)
        self.assertEqual(ProductItem.objects.filter(physical_item=band).count(), 2)

    def test_batch_overlap_and_stale_target_save_nothing(self):
        p = Product.objects.create(product_no="CASE", name="Case")
        one = DeviceModel.objects.create(name="Phone")
        p.items.create().device_models.add(one)
        two = DeviceModel.objects.create(name="Another phone")
        fields = {f"models_{self.adapter.pk}": [two.pk], f"models_{self.service.pk}": [one.pk]}
        page, _ = self.preview("add", [self.adapter, self.service], product=p, **fields)
        self.assertContains(page, "SIPA: this size and model overlaps")
        self.assertEqual(p.items.count(), 1)
        _, save = self.preview("add", [self.adapter], product=p, **{f"models_{self.adapter.pk}": [two.pk]})
        p.items.get().device_models.set([two])
        self.assertContains(self.client.post(self.url, save, follow=True), "changed.")
        self.assertEqual(p.items.count(), 1)

    def test_bundle_mystery_permissions_and_tampered_preview(self):
        p = Product.objects.create(product_no="P", name="Protector")
        _, save = self.preview("link", [self.adapter], product=p)
        self.assertContains(self.client.post(self.url, {**save, "approval": "invalid"}, follow=True), "Reopen the action")
        self.client.post(self.url, save)
        p.refresh_from_db()
        self.assertEqual(p.physical_item_id, self.adapter.pk)
        bundle = Product.objects.create(product_no="B", name="Bundle")
        BundleComponent.objects.create(product=bundle, item=self.adapter, quantity=2)
        for obj in [bundle, Product.objects.create(product_no="M", name="Mystery", is_mystery_box=True)]:
            response = self.client.post(self.url, {"action": "link", "inventory": [self.adapter.pk], "listing": obj.product_no}, follow=True)
            self.assertContains(response, "manage the packing instructions")
        self.assertEqual(bundle.bundle_components.get().quantity, 2)
        self.staff.is_superuser = False
        self.staff.save()
        self.staff.user_permissions.set(Permission.objects.filter(content_type__app_label="store", codename__in=["view_product", "view_productitem"]))
        self.assertNotContains(self.client.get(self.url), "Create draft product")
        self.assertEqual(self.client.post(self.url, save).status_code, 403)
