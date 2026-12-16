from decimal import Decimal

from django.contrib import admin, messages
from django.contrib.admin.widgets import AutocompleteSelect, RelatedFieldWidgetWrapper
from django.db import connection, models, transaction
from django.db.models import Prefetch
from django import forms
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.template.defaultfilters import linebreaksbr
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.http import content_disposition_header
from django.utils.safestring import mark_safe
from ibands_site.admin import iBandsModelAdmin
from store import bought_admin  # Registers supplier orders and their report views.
from store import models as store_models
from store.admin_forms import CategoryAdminForm, DuplicateProductForm
from store.inventory_admin import inventory_list, inventory_snapshots
from store.inventory_review import link_exact_matches
from store.admin_helpers import order_product_label, product_path_label
from customer.models import OFFICE_DELIVERY_METHODS
from store.emails import send_card_payment_link
from store.inventory import PurchaseOptions, UnavailableSelection, order_packing, product_variants, record_packing_codes
from store import views as checkout_views
from store.prizes import apply_quoted_shipping
from store.location import STORE_HOURS
from store.order_labels import LabelUnavailable, staff_label, staff_label_url
from itertools import product as cartesian_product


class ColorSwatchMixin:
    @admin.display(description="Цвят")
    def color_swatch(self, obj):
        return format_html(
            '<span style="display:inline-block;width:32px;height:32px;border-radius:50%;background:{};border:1px solid #bbb;box-shadow:0 1px 4px rgba(0,0,0,0.08);"></span>',
            obj.hex_code or "#fff"
        )


class MultiFileInput(forms.FileInput):
    allow_multiple_selected = True


class MultiFileField(forms.FileField):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", MultiFileInput(attrs={"multiple": True, "accept": "image/*"}))
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        if not data:
            return []
        if not isinstance(data, (list, tuple)):
            data = [data]
        return [super().clean(item, initial) for item in data if item]


class StockMappingForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "inventory_item" in self.fields:
            # Accept a product or inline form opened before the field rename.
            old_key = self.add_prefix("physical_item")
            new_key = self.add_prefix("inventory_item")
            if self.is_bound and old_key in self.data and new_key not in self.data:
                self.data = self.data.copy()
                self.data[new_key] = self.data[old_key]
            self.fields["inventory_item"].help_text = (
                "For one physical item, select its Item No. here. For variants, select it on each variant. "
                "For bundles, see the Items in this bundle tab."
                if isinstance(self.instance, store_models.Product) else
                "For a bundle, open the variant and enter its component Item Nos under Items in this bundle."
            )


def match_after_catalog_save(product_id):
    # Inline variants, colors and compatible models must all be saved before matching.
    transaction.on_commit(lambda: link_exact_matches(product_id=product_id, apply=True))


class ProductAdminForm(StockMappingForm):
    extra_images = MultiFileField(
        required=False,
        label="Extra photos",
        help_text="Може да се изберат няколко файла наведнъж. Първият получава най-малката позиция, която е втора снимка и при задържане. В таб Gallerys могат да се редактират и преподреждат.",
    )

    class Meta:
        model = store_models.Product
        fields = "__all__"
        help_texts = {
            "h1_override": "Colour families use the heading set on their category. For other products, this replaces the product heading.",
            "is_mystery_box": "For mystery products and gift boxes whose contents staff choose when packing. Leave the Item No. and bundle contents empty.",
        }


def add_gallery_uploads(product, files):
    if not files:
        return
    last = product.gallery_images.order_by("-position").values_list("position", flat=True).first()
    start = 0 if last is None else last + 1
    for offset, uploaded in enumerate(files):
        store_models.Gallery.objects.create(
            product=product,
            image=uploaded,
            position=start + offset,
        )


class GalleryInline(admin.TabularInline):
    model = store_models.Gallery
    extra = 0
    fields = ["image", "position"]


@admin.register(store_models.Product)
class ProductAdmin(iBandsModelAdmin):
    list_display = ["category", "product_no", "name", "view_on_site_link", "image", "price", "sale_price", "on_sale", "featured"]
    list_editable = ["product_no", "name", "image", "price", "sale_price", "on_sale", "featured"]
    list_filter = ["status", "featured", "on_sale", "promo_type", "category"]
    search_fields = ["name", "product_no", "former_codes__code", "items__former_codes__code", "inventory_item__item_no", "items__inventory_item__item_no", "category__title"]
    list_select_related = ["category", "category__parent", "category__parent__parent"]
    readonly_fields = ["view_on_site_link", "base_listing", "temporary_stock"]

    autocomplete_fields = ["inventory_item"]
    form = ProductAdminForm
    inlines = [GalleryInline]
    prepopulated_fields = {"slug": ("name",)}
    filter_horizontal = ["additional_categories", "variants", "colors", "model_groups"]

    fieldsets = (
        (None, {
            "fields": ("view_on_site_link", "base_listing", "category", "product_no", "inventory_item", "name", "slug", "image", "extra_images", "description", "price", "sale_price", "temporary_stock", "shipping", "on_sale", "featured", "is_mystery_box", "status", "date")
        }),
        ("Promotion", {
            "fields": ("promo_type", "promo_buy_qty", "promo_get_qty", "promo_label_override"),
        }),
        ("SEO", {
            "fields": ("h1_override", "meta_description",)
        }),
        ("Relations", {
            "fields": ("additional_categories", "variants", "colors", "size_group", "model_groups")
        }),
    )
    
    action_form = DuplicateProductForm
    actions = ["duplicate_product", "generate_product_variants_from_groups"]

    def get_urls(self):
        return [
            path("inventory/", self.admin_site.admin_view(self.inventory_list), name="store_inventory_list"),
            path("inventory/snapshots/", self.admin_site.admin_view(self.inventory_snapshots), name="store_inventory_snapshots"),
            path("listing-match-review/", self.admin_site.admin_view(self.inventory_list),
                 {"review": True}, name="store_listing_match_review"),
            *super().get_urls(),
        ]

    def inventory_list(self, request, *, review=False):
        return inventory_list(self.admin_site, request, review=review)

    def inventory_snapshots(self, request):
        return inventory_snapshots(self.admin_site, request)

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if obj and obj.pk and self.admin_site.get_model_admin(store_models.ProductVariant).has_view_or_change_permission(request):
            context["variant_bundles"] = (
                obj.items.filter(bundle_components__isnull=False).distinct().order_by("pk")
                .select_related("size").prefetch_related("device_models", Prefetch(
                    "bundle_components", queryset=store_models.BundleComponent.objects.select_related("item").order_by("pk"),
                ))
            )
        return super().render_change_form(request, context, add, change, form_url, obj)

    def _create_formsets(self, request, obj, change):
        formsets, inlines = super()._create_formsets(request, obj, change)
        by_model = {fs.model: fs for fs in formsets}
        if store_models.BundleComponent in by_model:
            by_model[store_models.BundleComponent].variant_forms = by_model.get(store_models.ProductVariant)
        return formsets, inlines

    @admin.display(description="Base listing")
    def base_listing(self, obj):
        number = obj.product_no if obj else ""
        if number and number[-1].isalpha() and number[:-1].isdigit():
            base = store_models.Product.objects.filter(product_no=number[:-1]).first()
            if base:
                return format_html('<a href="{}">{} — {}</a>', reverse("admin:store_product_change", args=[base.pk]), base.product_no, base.name)
        return "—"

    def _storefront_path(self, obj):
        if not obj or not obj.pk or not obj.category_id or not obj.slug:
            return None
        try:
            return obj.get_absolute_url()
        except Exception:
            return None

    def view_on_site(self, obj):
        return self._storefront_path(obj)

    @admin.display(description="Site")
    def view_on_site_link(self, obj):
        url = self._storefront_path(obj)
        if not url:
            return "—"
        return format_html(
            '<a href="{}" target="_blank" rel="noopener noreferrer">View</a>',
            url,
        )

    def duplicate_product(self, request, queryset):
        def clipped(value, suffix, limit):
            suffix = suffix[-limit:]
            return f"{(value or '')[: limit - len(suffix)]}{suffix}"

        def copy_number(source):
            n = 1
            while True:
                number = clipped(source, f"-copy-{n}", 50)
                if not store_models.Product.objects.filter(product_no=number).exists():
                    return number, n
                n += 1

        number = int(request.POST.get("number_of_copies") or 1)
        copied = (
            "category", "description", "h1_override", "meta_description", "image",
            "price", "sale_price", "shipping", "featured", "on_sale", "is_mystery_box",
            "promo_type", "promo_buy_qty", "promo_get_qty", "promo_label_override", "size_group",
        )
        qs = queryset.select_related("category", "size_group").prefetch_related(
            "variants", "colors", "model_groups", "additional_categories",
            "gallery_images", "items__device_models",
        )
        count = 0

        for product in qs:
            for _ in range(number):
                new_number, n = copy_number(product.product_no)
                new_product = store_models.Product(
                    product_no=new_number,
                    name=clipped(product.name, f" (Copy {n})", 255),
                    status="disabled",
                    stock=0,
                    **{field: getattr(product, field) for field in copied},
                )
                new_product.save()
                new_product.variants.set(product.variants.all())
                new_product.colors.set(product.colors.all())
                new_product.model_groups.set(product.model_groups.all())
                new_product.additional_categories.set(product.additional_categories.all())
                for shot in product.gallery_images.all():
                    store_models.Gallery.objects.create(
                        product=new_product, image=shot.image, position=shot.position,
                    )
                for item in product.items.all():
                    copy = store_models.ProductVariant.objects.create(
                        product=new_product,
                        size=item.size,
                        quantity=0,
                        price_delta=item.price_delta,
                        wrist_fit=item.wrist_fit,
                    )
                    copy.device_models.set(item.device_models.all())
                count += 1

        self.message_user(
            request,
            f"{count} product copies created. They stay disabled until you publish them.",
        )

    duplicate_product.short_description = "Duplicate selected Products"

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        add_gallery_uploads(form.instance, form.cleaned_data.get("extra_images"))
        if (not change or {"name", "category", "colors"}.intersection(form.changed_data)
                or any({"size", "device_models", "DELETE"}.intersection(inline.changed_data)
                       for fs in formsets if fs.model is store_models.ProductVariant for inline in fs.forms)):
            match_after_catalog_save(form.instance.pk)

    def generate_product_variants_from_groups(self, request, queryset):
        created_total = 0
        for product in queryset.prefetch_related("model_groups__device_models", "size_group__sizes"):
            if product.inventory_item_id or product.bundle_components.exists():
                self.message_user(request, f"{product.product_no}: clear the product’s packing items before generating variants.", messages.WARNING)
                continue
            sizes_qs = getattr(product.size_group, "sizes", None)
            sizes = list(sizes_qs.all()) if sizes_qs else []

            # Separate model groups that should collapse into a single SKU per size
            collapsing_groups = [mg for mg in product.model_groups.all() if getattr(mg, "generate_as_single_sku", False)]
            regular_groups = [mg for mg in product.model_groups.all() if not getattr(mg, "generate_as_single_sku", False)]

            # Regular models → individual SKU per (size, model)
            regular_models = set()
            for mg in regular_groups:
                regular_models.update(list(mg.device_models.all()))
            regular_models = list(regular_models)

            # Collapsing models → attach all models of that group to the same SKU per size
            collapsing_models_by_group = {mg.id: list(mg.device_models.all()) for mg in collapsing_groups}

            # Create one SKU per unique (size, model) combination for regular models
            if sizes and regular_models:
                for size_obj, model_obj in cartesian_product(sizes, regular_models):
                    existing = (
                        store_models.ProductVariant.objects
                        .filter(product=product, size=size_obj, device_models=model_obj)
                        .first()
                    )
                    if existing:
                        continue
                    sku_obj = store_models.ProductVariant.objects.create(product=product, size=size_obj)
                    sku_obj.device_models.add(model_obj)
                    created_total += 1
                # continue processing collapsing groups below

            # Only sizes defined and no regular models → create one SKU per size (no model)
            if sizes:
                if not regular_models and not collapsing_groups:
                    for size_obj in sizes:
                        _, created = store_models.ProductVariant.objects.get_or_create(product=product, size=size_obj)
                        if created:
                            created_total += 1

            # Only models defined (no sizes): regular models → one SKU per model with size=None
            if not sizes and regular_models:
                for model_obj in regular_models:
                    existing = (
                        store_models.ProductVariant.objects
                        .filter(product=product, size=None, device_models=model_obj)
                        .first()
                    )
                    if existing:
                        continue
                    sku_obj = store_models.ProductVariant.objects.create(product=product, size=None)
                    sku_obj.device_models.add(model_obj)
                    created_total += 1

            # Handle collapsing groups: per size, one SKU attaching all models in that group
            if sizes and collapsing_groups:
                for size_obj in sizes:
                    for mg in collapsing_groups:
                        models_in_group = collapsing_models_by_group.get(mg.id, [])
                        if not models_in_group:
                            continue
                        # If any SKU already exists with this size and any of these models, skip creating new one
                        existing = (
                            store_models.ProductVariant.objects
                            .filter(product=product, size=size_obj, device_models__in=models_in_group)
                            .distinct()
                            .first()
                        )
                        if existing:
                            # Ensure it has all models in the group
                            existing.device_models.add(*models_in_group)
                            continue
                        sku_obj = store_models.ProductVariant.objects.create(product=product, size=size_obj)
                        sku_obj.device_models.add(*models_in_group)
                        created_total += 1

            # Collapsing groups without sizes → one SKU per group with size=None
            if not sizes and collapsing_groups:
                for mg in collapsing_groups:
                    models_in_group = collapsing_models_by_group.get(mg.id, [])
                    if not models_in_group:
                        continue
                    existing = (
                        store_models.ProductVariant.objects
                        .filter(product=product, size=None, device_models__in=models_in_group)
                        .distinct()
                        .first()
                    )
                    if existing:
                        existing.device_models.add(*models_in_group)
                        continue
                    sku_obj = store_models.ProductVariant.objects.create(product=product, size=None)
                    sku_obj.device_models.add(*models_in_group)
                    created_total += 1

        self.message_user(request, f"Generated {created_total} variants.")

    generate_product_variants_from_groups.short_description = "Generate variants from size and device groups"

    class Media:
        js = ('assets/js/admin_char_count.js',)


@admin.register(store_models.Category)
class CategoryAdmin(iBandsModelAdmin):
    form = CategoryAdminForm
    list_display = ["title", "view_on_site_link", "sku", "marketing_image", "hover_image", "is_popular", "parent"]
    list_editable = ["sku", "marketing_image", "hover_image", "is_popular"]
    list_filter = ["status", "parent", "is_popular"]
    search_fields = ["title", "sku"]
    list_select_related = ["parent", "parent__parent"]
    readonly_fields = ["view_on_site_link", "base_listing"]
    fields = (
        "view_on_site_link",
        "title",
        "description",
        "sku",
        "parent",
        "marketing_image",
        "hover_image",
        "show_banner",
        "is_color_family",
        "family_option_label",
        "family_option_display",
        "product_heading",
        "product_subtitle",
        "slug",
        "meta_title",
        "meta_description",
        "is_popular",
        "status",
    )

    prepopulated_fields = {"slug": ("title",)}

    def get_form(self, request, obj=None, **kwargs):
        if (
            obj and obj.marketing_image and obj.hover_image
            and self.has_change_permission(request, obj) and "_popup" not in request.GET
        ):
            # Keep Enter in a text field bound to an ordinary save.
            kwargs["help_texts"] = {"hover_image": format_html(
                '<button type="submit" name="_save" hidden></button>'
                '<button type="submit" class="btn btn-sm btn-outline-primary mt-2" '
                'name="_swap_photos" value="{}">Запази и размени снимките</button>',
                obj.marketing_image.name,
            )}
        return super().get_form(request, obj, **kwargs)

    class Media:
        js = ('assets/js/admin_char_count.js',)

    @admin.display(description="Base listing")
    def base_listing(self, obj):
        number = obj.product_no if obj else ""
        if number and number[-1].isalpha() and number[:-1].isdigit():
            base = store_models.Product.objects.filter(product_no=number[:-1]).first()
            if base:
                return format_html('<a href="{}">{} — {}</a>', reverse("admin:store_product_change", args=[base.pk]), base.product_no, base.name)
        return "—"

    def _storefront_path(self, obj):
        if not obj or not obj.pk or not obj.slug:
            return None
        try:
            return obj.get_absolute_url()
        except Exception:
            return None

    def view_on_site(self, obj):
        return self._storefront_path(obj)

    @admin.display(description="Site")
    def view_on_site_link(self, obj):
        url = self._storefront_path(obj)
        if not url:
            return "—"
        return format_html(
            '<a href="{}" target="_blank" rel="noopener noreferrer">View</a>',
            url,
        )


@admin.register(store_models.CategoryLink)
class CategoryLinkAdmin(iBandsModelAdmin):
    list_display = ["parent", "child"]
    list_select_related = ["parent", "child"]
    search_fields = ["parent__title", "child__title", "parent__sku", "child__sku"]


@admin.register(store_models.Cart)
class CartAdmin(iBandsModelAdmin):
    list_display = ["cart_id", "product_path", "model", "size", "qty", "price", "sub_total", "user", "date"]
    list_filter = ["date"]
    search_fields = ["cart_id", "product__name", "user__username"]
    list_select_related = ["user", "product__category__parent__parent"]

    @admin.display(description="Product")
    def product_path(self, obj):
        return product_path_label(obj.product, link=True)


class CachedProductAutocompleteSelect(AutocompleteSelect):
    """Use the product already loaded on the order line."""

    cached_obj = None

    def optgroups(self, name, value, attr=None):
        cached = self.cached_obj
        selected_choices = {
            str(v) for v in value if str(v) not in self.choices.field.empty_values
        }
        if cached is not None and selected_choices == {str(cached.pk)}:
            label = self.choices.field.label_from_instance(cached)
            option = self.create_option(name, cached.pk, label, selected_choices, 0)
            return [(None, [option], 0)]
        return super().optgroups(name, value, attr)

    def render(self, name, value, attrs=None, renderer=None):
        rendered = super().render(name, value, attrs, renderer)
        if self.cached_obj is None:
            return rendered
        return format_html(
            '<div class="order-line-product">{}{}</div>',
            order_product_label(self.cached_obj, link=True),
            rendered,
        )


class OrderItemPackingForm(forms.ModelForm):
    def save(self, commit=True):
        line = super().save(commit=False)
        if line.product_id and {"product", "model", "size"}.intersection(self.changed_data):
            options = PurchaseOptions(line.product, list(product_variants().filter(product_id=line.product_id)))
            key = (line.size or None, line.model or None) if options.has_skus else (None, None)
            choice = options.choices.get(key)
            for field, value in order_packing([(line, line.product, choice)])[line.pk].items():
                setattr(line, field, value)
        if commit:
            line.save()
            self.save_m2m()
        return line


class OrderItemInlineForm(OrderItemPackingForm):
    class Meta:
        model = store_models.OrderItem
        fields = ("product", "model", "size", "qty", "price", "sub_total")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        product_field = self.fields.get("product")
        widget = getattr(product_field, "widget", None)
        if not isinstance(widget, CachedProductAutocompleteSelect):
            return
        if not getattr(self.instance, "product_id", None):
            return
        try:
            widget.cached_obj = self.instance._meta.get_field("product").get_cached_value(self.instance)
        except KeyError:
            return

    def save(self, commit=True):
        changed = set(self.changed_data)
        instance = super().save(commit=False)
        if instance.product_id and "product" in changed and "price" not in changed:
            instance.price = Decimal(str(instance.product.effective_price or 0))
        if "sub_total" not in changed and changed.intersection({"product", "price", "qty"}):
            instance.sub_total = Decimal(str(instance.price or 0)) * Decimal(instance.qty or 0)
        if commit:
            instance.save()
            self.save_m2m()
        return instance


def order_contents_locked(order):
    return order.stock_allocations.exists() or hasattr(order, "outgoing_entry")


class OrderItemInline(admin.TabularInline):
    model = store_models.OrderItem
    form = OrderItemInlineForm
    readonly_fields = ("listing_no", "packing_list")
    fields = (*OrderItemInlineForm.Meta.fields, *readonly_fields)
    autocomplete_fields = ["product"]
    extra = 0

    def get_readonly_fields(self, request, obj=None):
        if obj and (obj.order_status == "canceled" or order_contents_locked(obj)):
            return (*self.readonly_fields, "product", "model", "size", "qty", "price", "sub_total")
        return self.readonly_fields

    def has_add_permission(self, request, obj):
        return super().has_add_permission(request, obj) and not (obj and (obj.order_status == "canceled" or order_contents_locked(obj)))

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and not (obj and (obj.order_status == "canceled" or order_contents_locked(obj)))

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("product__category").prefetch_related("product__colors")

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "product":
            kwargs["widget"] = CachedProductAutocompleteSelect(
                db_field, self.admin_site, using=kwargs.get("using")
            )
        elif db_field.name in ("model", "size"):
            kwargs["widget"] = forms.Textarea(attrs={"rows": 2})
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if isinstance(getattr(formfield, "widget", None), RelatedFieldWidgetWrapper):
            formfield.widget = formfield.widget.widget
        return formfield


@admin.register(store_models.Order)
class OrderAdmin(iBandsModelAdmin):
    list_display = ["order_id", "view_on_site_link", "items_summary", "recipient_name", "total", "order_status", "payment_method", "shipping_service", "tracking_id", "date"]
    list_editable = [ "order_status", "shipping_service", "tracking_id"]
    list_filter = ["payment_status", "order_status"]
    search_fields = ["order_id", "customer__username", "customer__email", "order_items__product__name", "order_items__product__product_no", "order_items__product__former_codes__code", "order_items__listing_no", "order_items__packed_item_no"]
    list_select_related = ["address"]

    inlines = [OrderItemInline]
    readonly_fields = ["view_on_site_link", "address_display", "stripe_attempts"]
    fields = [
        "view_on_site_link",
        "customer",
        "address_display",
        "order_status",
        "shipping_service",
        "tracking_id",
        "total",
        "sub_total",
        "shipping",
        "saved",
        "payment_status",
        "payment_method",
        "coupons",
        "order_id",
        "payment_id",
        "stripe_attempts",
        "date",
    ]

    def changeform_view(self, request, *args, **kwargs):
        try:
            return super().changeform_view(request, *args, **kwargs)
        except UnavailableSelection as exc:
            self.message_user(request, str(exc), messages.ERROR)
            return HttpResponseRedirect(request.path)

    def changelist_view(self, request, *args, **kwargs):
        try:
            return super().changelist_view(request, *args, **kwargs)
        except UnavailableSelection as exc:
            self.message_user(request, str(exc), messages.ERROR)
            return HttpResponseRedirect(request.path)

    def get_fields(self, request, obj=None):
        if obj and obj.order_status in store_models.DELIVERY_REVIEW_STATES:
            fields = ["order_id", "order_status", "address_display", "items_summary", "payment_method",
                      "sub_total", "saved", "shipping", "total"]
            if obj.order_status == "shipping_review" and self.has_change_permission(request, obj):
                fields.append("complete_delivery_review")
            return fields
        return super().get_fields(request, obj)

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.order_status in store_models.DELIVERY_REVIEW_STATES:
            editable = {"shipping"} if obj.order_status == "shipping_review" else set()
            return [field for field in self.get_fields(request, obj) if field not in editable]
        return super().get_readonly_fields(request, obj)

    def get_inlines(self, request, obj):
        if obj and obj.order_status in store_models.DELIVERY_REVIEW_STATES:
            return []
        return super().get_inlines(request, obj)

    @admin.display(description="Обработка на заявката")
    def complete_delivery_review(self, obj):
        label = "Изпрати връзка за плащане" if obj.payment_method == "card" else "Завърши поръчката"
        return format_html('<button class="btn btn-primary" type="submit" name="_complete_delivery" value="1">{}</button>', label)

    def save_model(self, request, obj, form, change):
        if change and obj.order_status == "shipping_review":
            apply_quoted_shipping(obj, obj.customer, obj.shipping, obj.address.delivery_method in OFFICE_DELIVERY_METHODS)
            obj.total = obj.totals_for_merchandise(obj.sub_total, obj.saved)[2]
            if "_complete_delivery" in request.POST:
                self._complete_delivery(request, obj)
        super().save_model(request, obj, form, change)

    def _complete_delivery(self, request, order):
        if not checkout_views._order_ready_for_payment(order):
            self.message_user(request, "Проверете данните за доставка.", messages.ERROR)
            return
        try:
            record_packing_codes(order, reserve=order.payment_method != "card")
        except UnavailableSelection as exc:
            self.message_user(request, str(exc), messages.ERROR)
            return
        if order.payment_method == "card":
            if send_card_payment_link(request, order):
                order.order_status = "awaiting_card_payment"
                self.message_user(request, "Връзката за плащане е изпратена.")
            else:
                self.message_user(request, "Имейлът не е изпратен. Цената е запазена. Опитайте отново.", messages.ERROR)
        elif order.payment_method == "cash_on_delivery":
            order.order_status = "received"
            order.payment_status = order.payment_method
            transaction.on_commit(lambda: checkout_views._finish_checkout(None, order, clear_basket=False))
            self.message_user(request, "Поръчката е получена.")

    def response_change(self, request, obj):
        if "_complete_delivery" in request.POST:
            return HttpResponseRedirect(request.path)
        return super().response_change(request, obj)

    @admin.display(description="Stripe checkout attempts")
    def stripe_attempts(self, order):
        if not order or not order.pk:
            return "—"
        rows = []
        for attempt in order.stripe_checkout_attempts.order_by("-pk"):
            if order.payment_status == "paid" and attempt.payment_intent_id and attempt.payment_intent_id == order.payment_id:
                status = "Paid"
            elif attempt.last_failed_at:
                status = "Failed"
            else:
                status = "Started"
            rows.append((
                timezone.localtime(attempt.created_at).strftime("%Y-%m-%d %H:%M"),
                status,
                f"{Decimal(attempt.amount_minor) / 100:.2f} {attempt.currency.upper()}",
                attempt.session_id,
                attempt.payment_intent_id or "—",
                timezone.localtime(attempt.last_failed_at).strftime("%Y-%m-%d %H:%M") if attempt.last_failed_at else "—",
                attempt.failure_code or "—",
            ))
        if not rows:
            return "—"
        return format_html(
            '<div class="table-responsive"><table class="table table-sm"><thead><tr>'
            '<th>Started</th><th>Status</th><th>Amount</th><th>Stripe session</th>'
            '<th>Payment intent</th><th>Last failure</th><th>Failure code</th>'
            '</tr></thead><tbody>{}</tbody></table></div>',
            format_html_join(
                "",
                "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>",
                rows,
            ),
        )

    def view_on_site(self, obj):
        if not obj or not obj.order_id:
            return None
        return reverse("customer:order_detail", args=[obj.order_id])

    def get_urls(self):
        return [
            path("<int:object_id>/pickup-label.pdf", self.admin_site.admin_view(self.order_label),
                 name="store_order_pickup_label"),
            path("<int:object_id>/courier-label.pdf", self.admin_site.admin_view(self.order_label),
                 {"courier": True}, name="store_order_courier_label"),
        ] + super().get_urls()

    def order_label(self, request, object_id, courier=False):
        order = self.get_object(request, object_id)
        if not self.has_view_permission(request, order):
            raise PermissionDenied
        if order is None or not (order.has_courier_label if courier else order.has_pickup_label):
            raise Http404
        try:
            filename, pdf = staff_label(order)
        except LabelUnavailable:
            return HttpResponse("Куриерският етикет не е достъпен. Опитайте отново или проверете товарителницата в портала на куриера.",
                                status=503, content_type="text/plain; charset=utf-8")
        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = content_disposition_header(False, filename)
        return response

    @admin.display(description="Site")
    def view_on_site_link(self, obj):
        url = self.view_on_site(obj)
        if not url:
            return "—"
        link = format_html(
            '<a href="{}" target="_blank" rel="noopener noreferrer">View</a>',
            url,
        )
        label_url = staff_label_url(obj)
        if label_url:
            return format_html(
                '{}<br><a href="{}" target="_blank" rel="noopener">Печат на етикет</a>',
                link, label_url,
            )
        return link

    def address_display(self, obj):
        if obj.address:
            addr = obj.address
            address = None
            if getattr(addr, "office_name", None):
                address = addr.office_name
            elif getattr(addr, "address", None):
                address = addr.address
            if not address:
                address = "-"
            details = format_html(
                "<b>Име:</b> {}<br>"
                "<b>Лице за контакт:</b> {}<br>"
                "<b>Телефон:</b> {}<br>"
                "<b>Email:</b> {}<br>"
                "<b>Доставка:</b> {}<br>"
                "<b>Населено място:</b> {}<br>"
                "<b>Адрес:</b> {}",
                addr.name or "-",
                addr.face or "-",
                addr.phone or "-",
                addr.email or "-",
                addr.get_delivery_method_display() if hasattr(addr, "get_delivery_method_display") else addr.delivery_method or "-",
                addr.city or "-",
                address
            )
            if obj.is_pickup:
                return format_html("{}<br><b>Работно време</b><br>{}", details, linebreaksbr(STORE_HOURS))
            return details
        return "-"
    address_display.short_description = "Address"

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if request.method == "POST" and connection.in_atomic_block:
            qs = qs.select_for_update(of=("self",))
        match = getattr(request, "resolver_match", None)
        if match and match.url_name == "store_order_changelist":
            qs = qs.prefetch_related(
                Prefetch(
                    "order_items",
                    queryset=store_models.OrderItem.objects.select_related("product__category").prefetch_related("product__colors"),
                )
            )
        return qs

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        items_changed = any(
            formset.model is store_models.OrderItem
            and (formset.new_objects or formset.changed_objects or formset.deleted_objects)
            for formset in formsets
        )
        if items_changed:
            form.instance.refresh_totals_from_items()

    @admin.display(description="Name")
    def recipient_name(self, obj):
        address = obj.address
        if address is None:
            return "-"
        name = (address.name or "").strip()
        phone = (address.phone or "").strip()
        if name and phone:
            return format_html(
                '{}<br><span class="order-product-meta">{}</span>',
                name,
                phone,
            )
        return name or phone or "-"

    @admin.display(description="Items")
    def items_summary(self, obj):
        lines = []
        for item in obj.order_items.all():
            variant = " ".join(part for part in (item.model or "", item.size or "") if part)
            qty = f"×{item.qty}" if item.qty else ""
            extra = " ".join(part for part in (variant, qty, item.packing_list) if part)
            lines.append((order_product_label(item.product, link=True), extra))
        if not lines:
            return "-"
        return format_html_join(
            mark_safe("<br>"),
            '{} <span class="order-product-meta">{}</span>',
            lines,
        )


@admin.register(store_models.OrderItem)
class OrderItemAdmin(iBandsModelAdmin):
    form = OrderItemPackingForm
    readonly_fields = ["listing_no", "packing_list"]
    list_display = ["order", "listing_no", "packing_list", "product_label", "model", "size" ,"qty", "price", "sub_total", "note"]
    list_filter = ["order__date"]
    search_fields = ["order__order_id", "product__name", "product__product_no", "product__former_codes__code", "listing_no", "packed_item_no"]
    list_select_related = ["order", "product__category"]

    def get_readonly_fields(self, request, obj=None):
        if obj and order_contents_locked(obj.order):
            return [*self.readonly_fields, "order", "product", "model", "size", "qty", "price", "sub_total"]
        return self.readonly_fields

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "order":
            kwargs["queryset"] = store_models.Order.objects.filter(stock_allocations__isnull=True, outgoing_entry__isnull=True)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and not (obj and order_contents_locked(obj.order))

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("product__colors")

    @admin.display(description="Product")
    def product_label(self, obj):
        return order_product_label(obj.product, link=True)


class VariantItemInline(admin.TabularInline):
    model = store_models.VariantItem
    extra = 0


@admin.register(store_models.Variant)
class VariantAdmin(iBandsModelAdmin):
    list_display = ["name", "variant_type", "products_path"]
    list_filter = ["variant_type"]
    search_fields = ["products__name", "name"]
    inlines = [VariantItemInline]

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .prefetch_related("products__category__parent__parent")
        )

    @admin.display(description="Products")
    def products_path(self, obj):
        return format_html("<br>".join(
            product_path_label(product, link=True) 
            for product in obj.products.all()
        ))


@admin.register(store_models.VariantItem)
class VariantItemAdmin(iBandsModelAdmin):
    list_display = ["variant", "title", "content"]
    search_fields = ["variant__name", "title"]


@admin.register(store_models.Gallery)
class GalleryAdmin(iBandsModelAdmin):
    list_display = ["product", "position", "gallery_id"]
    list_editable = ["position"]
    search_fields = ["product__name", "gallery_id"]
    list_select_related = ["product"]


@admin.register(store_models.Coupon)
class CouponAdmin(iBandsModelAdmin):
    list_display = [
        "code",
        "discount",
        "active",
        "min_subtotal",
        "usage_limit",
        "per_customer_limit",
        "valid_from",
        "valid_until",
        "owner",
        "redemption_count",
    ]
    list_filter = ["active"]
    search_fields = ["code", "owner__email"]
    autocomplete_fields = ["owner"]
    list_select_related = ["owner"]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_redemptions=models.Count("redemptions"))

    @admin.display(description="Redeemed")
    def redemption_count(self, obj):
        return obj._redemptions


@admin.register(store_models.CouponRedemption)
class CouponRedemptionAdmin(iBandsModelAdmin):
    list_display = ["coupon", "order", "user", "created_at"]
    search_fields = ["coupon__code", "order__order_id", "user__email"]
    list_select_related = ["coupon", "order", "user"]


@admin.register(store_models.SpinEntry)
class SpinEntryAdmin(iBandsModelAdmin):
    list_display = ["user", "date", "result_label", "prize_type", "coupon_discount_percent", "min_order_total", "free_shipping", "redeemed_order", "created_at"]
    list_filter = ["date", "prize_type"]
    search_fields = ["user__email", "result_label"]


@admin.register(store_models.SpinPrize)
class SpinPrizeAdmin(iBandsModelAdmin):
    list_display = ["label", "prize_type", "discount_percent", "min_order_total", "weight", "active", "sort_order", "color"]
    list_editable = ["weight", "active", "sort_order", "color", "discount_percent", "min_order_total"]
    list_filter = ["prize_type", "active"]
    search_fields = ["label"]


@admin.register(store_models.SpinMilestone)
class SpinMilestoneAdmin(iBandsModelAdmin):
    list_display = ["counts", "threshold_spins", "label", "prize_type", "discount_percent", "min_order_total", "active"]
    list_editable = ["label", "prize_type", "discount_percent", "min_order_total", "active"]
    list_filter = ["counts", "active", "prize_type"]
    search_fields = ["label"]


@admin.register(store_models.SpinMilestoneAward)
class SpinMilestoneAwardAdmin(iBandsModelAdmin):
    list_display = ["user", "milestone", "label", "min_order_total", "coupon_code", "earned_order", "redeemed_order", "awarded_at"]
    list_filter = ["milestone__counts", "awarded_at", "milestone__threshold_spins"]
    search_fields = ["user__email", "coupon_code", "label"]


@admin.register(store_models.ColorGroup)
class ColorGroupAdmin(ColorSwatchMixin, iBandsModelAdmin):
    list_display = ["name_en", "name_bg", "hex_code", "color_swatch"]
    list_editable = ["name_bg", "hex_code"]


@admin.register(store_models.Color)
class ColorAdmin(ColorSwatchMixin, iBandsModelAdmin):
    list_display = ["group", "name_en", "name_bg", "hex_code", "color_swatch"]
    list_editable = ["name_en", "name_bg", "hex_code"]


@admin.register(store_models.StaffUpdate)
class StaffUpdateAdmin(iBandsModelAdmin):
    list_display = ["summary", "created_by", "created_at"]
    search_fields = ["summary", "details", "created_by__email"]
    list_select_related = ["created_by"]
    readonly_fields = ["created_by", "created_at"]

    def get_fields(self, request, obj=None):
        if obj:
            return ["summary", "details", "created_by", "created_at"]
        return ["summary", "details"]

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)


@admin.register(store_models.StoreThemeSettings)
class StoreThemeSettingsAdmin(iBandsModelAdmin):
    list_display = ["active_campaign"]
    radio_fields = {"active_campaign": admin.VERTICAL}

    def has_add_permission(self, request):
        # Allow adding only if no settings row exists
        exists = store_models.StoreThemeSettings.objects.exists()
        return not exists

    def changelist_view(self, request, extra_context=None):
        # Redirect the changelist to the single settings object's change form for convenience
        obj = store_models.StoreThemeSettings.objects.first()
        if obj:
            return HttpResponseRedirect(f"./{obj.pk}/change/")
        return super().changelist_view(request, extra_context=extra_context)


@admin.register(store_models.BandOfTheWeek)
class BandOfTheWeekAdmin(iBandsModelAdmin):
    list_display = ["week_start", "product_path"]
    list_filter = ["week_start"]
    search_fields = ["product__name", "product__product_no", "product__former_codes__code"]
    list_select_related = ["product__category__parent__parent"]
    

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "product":
            kwargs["queryset"] = store_models.Product.objects.select_related(
                "category", "category__parent", "category__parent__parent"
            )
            formfield = super().formfield_for_foreignkey(db_field, request, **kwargs)

            def label_from_instance(obj):
                try:
                    category_path = obj.category.get_full_name_path()
                except Exception:
                    category_path = getattr(obj.category, "title", "")
                return f"{category_path} — {obj.name}"

            formfield.label_from_instance = label_from_instance
            return formfield
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @admin.display(description="Product")
    def product_path(self, obj):
        return product_path_label(obj.product, link=True)


class InventoryInlineFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        has_items = any(
            form.cleaned_data and not form.cleaned_data.get("DELETE") and (form.instance.pk or form.has_changed())
            for form in self.forms
        )
        if has_items and self.instance.inventory_item_id:
            raise forms.ValidationError("Select the Item No. on each variant and clear it on the product.")
        changed_links = [f.instance.pk for f in self.forms if f.instance.pk and f.instance.inventory_item_id
                         and "inventory_item" in f.changed_data and not f.cleaned_data.get("DELETE")]
        if store_models.BundleComponent.objects.filter(variant_id__in=changed_links).exists():
            raise forms.ValidationError("Edit the variant to replace its bundle with a single Item No.")


class StandaloneVariantForm(StockMappingForm):
    def clean_product(self):
        product = self.cleaned_data["product"]
        if product.inventory_item_id:
            raise forms.ValidationError("Edit the product to move its Item No. to a variant.")
        if product.bundle_components.exists():
            raise forms.ValidationError("This product is packed as a bundle.")
        return product


class ProductVariantInline(admin.TabularInline):
    show_change_link = True
    form = StockMappingForm
    formset = InventoryInlineFormSet
    model = store_models.ProductVariant
    extra = 0
    readonly_fields = ["temporary_stock"]
    fields = ["inventory_item", "temporary_stock", "price_delta", "device_models", "size", "wrist_fit"]
    autocomplete_fields = ["inventory_item", "size", "device_models"]


class BundleFormSet(forms.BaseInlineFormSet):
    variant_forms = None

    def clean(self):
        super().clean()
        if not any(f.cleaned_data.get("item") and not f.cleaned_data.get("DELETE") for f in self.forms):
            return
        if self.instance.inventory_item_id:
            label = "variant" if isinstance(self.instance, store_models.ProductVariant) else "product"
            raise forms.ValidationError(f"Clear the {label}’s single Item No. to use bundle components.")
        if isinstance(self.instance, store_models.ProductVariant):
            return
        variants = self.variant_forms
        if variants is None:
            has_variants = self.instance.pk and self.instance.items.exists()
        else:
            variants.is_valid()
            has_variants = any(f.cleaned_data and not f.cleaned_data.get("DELETE") for f in variants.forms)
        if has_variants:
            raise forms.ValidationError("Use product-level bundle components only on a product without variants. Edit each variant to set its own components.")


class BundleComponentInline(admin.TabularInline):
    model = store_models.BundleComponent
    fk_name = "product"
    fields = ["item", "quantity"]
    verbose_name = "item in this bundle"
    verbose_name_plural = "Items in this bundle"
    formset = BundleFormSet
    autocomplete_fields = ["item"]
    extra = 0


class VariantBundleComponentInline(BundleComponentInline):
    fk_name = "variant"


class ProductBundleComponentInline(BundleComponentInline):
    template = "admin/store/product/bundle_inline.html"


ProductAdmin.inlines = [GalleryInline, ProductVariantInline, ProductBundleComponentInline]


@admin.register(store_models.DeviceModel)
class DeviceModelAdmin(iBandsModelAdmin):
    list_display = ["name", "sort_order"]
    list_editable = ["sort_order"]
    search_fields = ["name"]


@admin.register(store_models.Size)
class SizeAdmin(iBandsModelAdmin):
    list_display = ["name", "sort_order"]
    list_editable = ["sort_order"]
    search_fields = ["name"]


@admin.register(store_models.SizeGroup)
class SizeGroupAdmin(iBandsModelAdmin):
    list_display = ["name"]
    search_fields = ["name"]
    filter_horizontal = ["sizes"]


@admin.register(store_models.ModelGroup)
class ModelGroupAdmin(iBandsModelAdmin):
    list_display = ["name", "sort_order", "generate_as_single_sku"]
    list_editable = ["sort_order", "generate_as_single_sku"]
    search_fields = ["name"]
    filter_horizontal = ["device_models"]


@admin.register(store_models.ProductVariant)
class ProductVariantAdmin(iBandsModelAdmin):
    form = StandaloneVariantForm
    inlines = [VariantBundleComponentInline]
    list_display = ["product", "product_number", "size", "device_models_display", "inventory_item", "temporary_stock", "price_delta"]
    list_editable = ["price_delta"]
    exclude = ["quantity"]
    list_filter = ["product", "size"]
    search_fields = ["product__name", "product__product_no", "product__former_codes__code", "former_codes__code", "inventory_item__item_no"]
    readonly_fields = ["product_number", "temporary_stock"]
    list_select_related = ["product", "size", "inventory_item"]
    autocomplete_fields = ["product", "size", "device_models", "inventory_item"]

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        if not change or {"product", "size", "device_models"}.intersection(form.changed_data):
            match_after_catalog_save(form.instance.product_id)

    @admin.display(description="Product No.", ordering="product__product_no")
    def product_number(self, obj):
        return obj.product.product_no if obj and obj.product_id else None

    @admin.display(description="Device models")
    def device_models_display(self, obj):
        names = [dm.name for dm in obj.device_models.all()]
        return ", ".join(names) if names else "-"


@admin.register(store_models.ServerErrorLog)
class ServerErrorLogAdmin(iBandsModelAdmin):
    list_display = ["created_at", "exception_type", "short_message", "path", "user_label", "is_staff", "is_bot"]
    list_filter = ["is_staff", "is_bot", "exception_type", "created_at"]
    search_fields = ["exception_type", "message", "path", "user_label", "user__email"]
    date_hierarchy = "created_at"
    list_select_related = ["user"]
    readonly_fields = [
        "created_at", "exception_type", "message", "traceback_display", "method", "path",
        "query_string", "user", "user_label", "is_staff", "is_bot", "ip_address", "user_agent",
    ]
    fields = readonly_fields

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return True

    @admin.display(description="Message")
    def short_message(self, obj):
        text = obj.message or ""
        return text if len(text) <= 80 else f"{text[:77]}..."

    @admin.display(description="Traceback")
    def traceback_display(self, obj):
        return format_html("<pre style='white-space:pre-wrap;margin:0'>{}</pre>", obj.traceback or "")
