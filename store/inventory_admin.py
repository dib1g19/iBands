from collections import defaultdict

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.models import CHANGE, LogEntry
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Max, Q
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html

from ibands_site.admin import iBandsModelAdmin
from store.inventory_import import MAX_FILE_MB, refresh_inventory
from store.inventory_setup import product_setup, variant_label
from store.inventory_navigation import browse_inventory
from store.inventory_review import listing_review
from store.models import TEMPORARY_STOCK, BundleComponent, InventorySnapshot, InventoryItem, Product, ProductItem


CATALOG_VIEW_PERMISSIONS = ("store.view_product", "store.view_productitem")
SNAPSHOT_PERMISSIONS = ("store.change_inventoryitem", "store.change_product", "store.change_productitem")
REVIEW_PAGE_SIZE = 50
LINK_CONFLICT = "The inventory link conflicts with another record. Check the selected product or variant and try again."
MANUAL_LINK_PREFIX = "Linked listing SKU "
MANUAL_LINK_TARGET = " to inventory Item No. "
REVIEW_NOTE = "\nBefore linking: "

REVIEW_STATUSES = {
    "Linked": "Linked",
    "number": "Product No. differs from Excel",
    "manual": "Manually linked",
    "SKU match": "Matching Item No.",
    "Suggested": "Suggested",
    "Review": "Choose a match",
    "Unmatched": "No suggestion",
}


def review_signer(key, sku):
    return signing.Signer(salt=f"store.listing_review.{key}:{sku}")


@transaction.atomic
def link_review_item(site, request, data):
    variant_id = data.get("variant")
    model = ProductItem if variant_id else Product
    editor = site.get_model_admin(model)
    if not editor.has_change_permission(request):
        raise PermissionDenied
    identifier = forms.IntegerField(min_value=1, max_value=2**63 - 1)
    parent_id = identifier.clean(data.get("product"))
    if variant_id:
        variant_id = identifier.clean(variant_id)
    parent = Product.objects.select_for_update().filter(pk=parent_id).first()
    if parent is None:
        raise ValidationError("This product no longer exists.")
    if parent.is_mystery_box:
        raise ValidationError("Staff choose the contents when packing this product.")
    if parent.bundle_components.exists():
        raise ValidationError("Edit the items in this bundle on the product.")
    if variant_id:
        choice = ProductItem.objects.select_for_update().filter(pk=variant_id, product=parent).first()
        if choice is None or parent.inventory_item_id:
            raise ValidationError("This variant has changed. Refresh the review.")
        if choice.bundle_components.exists():
            raise ValidationError("Edit the items in this bundle on the variant.")
    else:
        if parent.items.exists():
            raise ValidationError("Choose the specific variant for this product.")
        choice = parent
    if not editor.has_change_permission(request, choice):
        raise PermissionDenied
    number = data.get("item_no", "").strip()
    if not number:
        raise ValidationError("Choose or enter the Item No. that staff pack.")
    items = list(InventoryItem.objects.select_for_update().filter(item_no__iexact=number).order_by("pk")[:2])
    if len(items) != 1:
        raise ValidationError(f"Could not identify one inventory item for {number}. Check the Item No. in Inventory List.")
    item = items[0]
    sku = choice.previous_item_code or ""
    if choice.inventory_item_id and choice.inventory_item_id != item.pk:
        raise ValidationError("This product or variant already has a different inventory link. Refresh the review.")
    if not choice.inventory_item_id:
        if sku != data.get("original_sku", ""):
            raise ValidationError("The selected product or variant changed. Refresh the review.")
        note = ""
        if data.get("warning"):
            try:
                reason = review_signer(f"{parent_id}:{variant_id or ''}", sku).unsign(data["warning"])
            except signing.BadSignature:
                raise ValidationError("Refresh the review before saving this link.")
            if reason:
                note = REVIEW_NOTE + reason
        model.objects.filter(pk=choice.pk).update(inventory_item=item)
        editor.log_change(request, choice, f"Linked product {parent.product_no}{MANUAL_LINK_TARGET}{item.item_no}.{note}")
    url = reverse("admin:store_listing_match_review", query={"status": "Linked", "q": item.item_no})
    return format_html('Linked product {} to {}. <a href="{}">View inventory link</a>', parent.product_no, item.item_no, url)


def link_selected_items(site, request):
    keys = request.POST.getlist("row")
    if len(keys) > REVIEW_PAGE_SIZE or len(set(keys)) != len(keys):
        raise ValidationError("Refresh the review and submit one page of links at a time.")
    errors = {}
    saved = 0
    for key in keys:
        selected = request.POST.get(f"selected-{key}", "")
        manual = request.POST.get(f"manual-{key}", "").strip()
        if not (manual or selected):
            continue
        product, _, variant = key.partition(":")
        original_sku = request.POST.get(f"original-{key}", "")
        try:
            link_review_item(site, request, {
                "product": product, "variant": variant, "original_sku": original_sku,
                "item_no": manual or selected, "warning": request.POST.get(f"warning-{key}"),
            })
        except ValidationError as exc:
            error = " ".join(exc.messages)
        except IntegrityError:
            error = LINK_CONFLICT
        else:
            saved += 1
            continue
        errors[key] = {"selected": selected, "manual": manual, "error": error}
        messages.error(request, f"{original_sku or 'Product ' + product} → {manual or selected}: {error}")
    if saved:
        noun = "link" if saved == 1 else "links"
        messages.success(request, f"Saved {saved} inventory {noun}.")
    elif not errors:
        messages.info(request, "Select an item before saving.")
    return errors


def latest_review_links():
    # The original row buttons and the page save record the same per-choice admin history.
    entries = LogEntry.objects.filter(
        Q(change_message__startswith=MANUAL_LINK_PREFIX) | Q(change_message__startswith="Linked product "),
        action_flag=CHANGE, content_type__app_label="store", content_type__model__in=("product", "productitem"),
    ).order_by("content_type_id", "object_id", "-pk").distinct("content_type_id", "object_id")
    return {(entry["content_type__model"], entry["object_id"]): entry for entry in entries.values(
        "content_type__model", "object_id", "change_message", "user_id", "user__username", "action_time",
    )}


class SnapshotUploadForm(forms.Form):
    workbook = forms.FileField(label="Inventory Main workbook", widget=forms.ClearableFileInput(attrs={"accept": ".xlsx"}))
    snapshot_date = forms.DateField(label="Snapshot date", initial=timezone.localdate,
                                    widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))

    def clean_workbook(self):
        workbook = self.cleaned_data["workbook"]
        if not workbook.name.lower().endswith(".xlsx"):
            raise forms.ValidationError("Choose an Excel workbook saved as .xlsx.")
        if workbook.size > MAX_FILE_MB * 1024**2:
            raise forms.ValidationError(f"The upload limit is {MAX_FILE_MB} MB.")
        return workbook

    def clean_snapshot_date(self):
        date = self.cleaned_data["snapshot_date"]
        if date > timezone.localdate():
            raise forms.ValidationError("Choose today or an earlier date for the inventory figures.")
        return date


def inventory_snapshots(site, request):
    if not request.user.has_perms(CATALOG_VIEW_PERMISSIONS):
        raise PermissionDenied
    can_upload = request.user.has_perms(SNAPSHOT_PERMISSIONS)
    form = SnapshotUploadForm()
    if request.method == "POST":
        if not can_upload:
            raise PermissionDenied
        form = SnapshotUploadForm(request.POST, request.FILES)
        if form.is_valid():
            try:
                result = refresh_inventory(form.cleaned_data["workbook"], form.cleaned_data["snapshot_date"],
                                           imported_by=request.user.get_username())
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                messages.success(request, f"Snapshot refreshed. {result.item_count} items read, {result.added} added, "
                                          f"{result.updated} updated, {result.links} new product links.")
                return HttpResponseRedirect(reverse("admin:store_inventory_snapshots"))
    return TemplateResponse(request, "admin/inventory_snapshots.html", {
        **site.each_context(request), "title": "Inventory snapshots", "can_upload": can_upload, "form": form,
        "latest_date": InventoryItem.objects.aggregate(latest=Max("snapshot_date"))["latest"],
        "history": Paginator(InventorySnapshot.objects.all(), 20).get_page(request.GET.get("page")),
    })


def attach_linked_products(items, *, show_products=True, show_variants=True):
    item_ids = [item.pk for item in items]
    links = defaultdict(dict)

    def add(item_id, product, variant=None):
        if show_products or variant is not None:
            choices = links[item_id].setdefault(product, [])
            if variant is not None and show_variants:
                choices.append((variant.pk, variant_label(variant)))

    if show_products:
        for product in Product.objects.filter(inventory_item_id__in=item_ids).only("name", "product_no", "inventory_item_id"):
            add(product.inventory_item_id, product)
    variants = (ProductItem.objects.filter(inventory_item_id__in=item_ids).select_related("product", "size")
                .only("inventory_item_id", "product__name", "product__product_no", "size__name"))
    for variant in variants.prefetch_related("device_models").order_by("product_id", "pk"):
        add(variant.inventory_item_id, variant.product, variant)
    components = (BundleComponent.objects.filter(item_id__in=item_ids)
                  .select_related("product", "variant__product", "variant__size")
                  .only("item_id", "product__name", "product__product_no", "variant__product__name",
                        "variant__product__product_no", "variant__size__name"))
    for component in components.prefetch_related("variant__device_models").order_by("pk"):
        product = component.product if component.product_id else component.variant.product
        add(component.item_id, product, component.variant)

    for item in items:
        item.linked_products = links[item.pk].items()


def inventory_list(site, request, *, review=False):
    if not request.user.has_perms(CATALOG_VIEW_PERMISSIONS):
        raise PermissionDenied
    return_url = request.get_full_path()
    if not review and request.GET.get("view") == "review":
        # Preserve old bookmarks and already-open forms, including the former All statuses default.
        filters = request.GET.copy()
        del filters["view"]
        filters.setdefault("status", "")
        return_url = reverse("admin:store_listing_match_review", query=filters)
        if request.method != "POST":
            return HttpResponseRedirect(return_url)
        review = True
    query = request.GET.get("q", "").strip()
    status = request.GET.get("status", "pending" if review else "")
    only_mine = status == "mine" or request.GET.get("only_mine") == "1"
    if status == "mine":  # Preserve earlier personal review bookmarks.
        status = "manual"
    if status in ("Approved for staging", "Active"):
        status = "Linked"
    # Existing bookmarks used series=400 for all product numbers starting with 4.
    prefix = request.GET.get("prefix", "4" if request.GET.get("series") == "400" else "").strip()
    errors = {}
    if request.method == "POST":
        if not review:
            return product_setup(site, request)
        try:
            if request.POST.get("action") == "link_selected":
                errors = link_selected_items(site, request)
            else:
                # Accept individual submissions from already-open review pages.
                messages.success(request, link_review_item(site, request, request.POST))
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        except IntegrityError:
            messages.error(request, LINK_CONFLICT)
        if not errors:
            return HttpResponseRedirect(return_url)
    navigation = {}
    show_reviewer_filter = False
    if review:
        rows = []
        manual_links = latest_review_links() if status in ("manual", "Linked", "") else {}
        if status == "manual":
            show_reviewer_filter = only_mine or any(e["user_id"] != request.user.pk for e in manual_links.values())
        for row in listing_review(prefix=prefix, review_links=manual_links):
            if manual_links and row["status"] == "Linked" and not row.get("components"):
                choice = row["variant"] or row["product"]
                entry = manual_links.get((choice._meta.model_name, str(choice.pk)))
                if entry:
                    link, _, warning = entry["change_message"].partition(REVIEW_NOTE)
                    if link.endswith(f"{MANUAL_LINK_TARGET}{choice.inventory_item.item_no}."):
                        row.update(linked_at=entry["action_time"], linked_by=entry["user__username"],
                                   own_link=entry["user_id"] == request.user.pk, approval_warning=warning)
                    else:
                        row["reason"] = ""
            if status == "manual":
                if not row.get("linked_at") or (only_mine and not row["own_link"]):
                    continue
            elif status == "number":
                if not row["group_differs"]:
                    continue
            elif status == "pending":
                if row["status"] == "Linked":
                    continue
            elif status and row["status"] != status:
                continue
            if query:
                product = row["product"]
                fields = [product.name, product.product_no, product.category.title if product.category_id else "",
                          row["sku"], str(row["size"] or ""), *row["devices"], *(i.item_no for i in row["candidates"])]
                if query.casefold() not in " ".join(fields).casefold():
                    continue
            rows.append(row)
    else:
        rows, navigation = browse_inventory(request.GET)
    page = Paginator(rows, REVIEW_PAGE_SIZE).get_page(request.GET.get("page"))
    can_link_page = False
    if review:
        for row in page:
            row["status_label"] = REVIEW_STATUSES[row["status"]]
            choice = row["variant"] or row["product"]
            row["item"] = choice.inventory_item
            row["can_link"] = (not choice.inventory_item_id and not row.get("components") and
                               site.get_model_admin(type(choice)).has_change_permission(request, choice))
            if row["can_link"]:
                can_link_page = True
                key = f'{row["product"].pk}:{row["variant"].pk if row["variant"] else ""}'
                row["key"], row["draft"] = key, errors.get(key)
                row["signed_warning"] = review_signer(key, row["sku"]).sign(row["reason"])
                exact = [i for i in row["candidates"] if i.item_no.casefold() == row["sku"].casefold()]
                if len(exact) == 1:
                    row["suggestion"] = exact[0]
                elif row["status"] in ("SKU match", "Suggested") and len(row["candidates"]) == 1:
                    row["suggestion"] = row["candidates"][0]
    else:
        items = list(page)
        attach_linked_products(items)
        page.object_list = items
    return TemplateResponse(request, "admin/inventory_list.html", {
        "navigation": navigation,
        "can_upload": not review and request.user.has_perms(SNAPSHOT_PERMISSIONS),
        "can_setup": not review and (request.user.has_perm("store.add_product") or request.user.has_perm("store.change_product")),
        **site.each_context(request), "title": "Review inventory links" if review else "Inventory List",
        "page": page, "q": query, "can_link_page": can_link_page,
        "show_reviewer_filter": show_reviewer_filter, "only_mine": only_mine,
        "temporary_stock": TEMPORARY_STOCK, "review": review, "prefix": prefix, "status": status, "statuses": REVIEW_STATUSES.items(),
    })


@admin.register(InventoryItem)
class InventoryItemAdmin(iBandsModelAdmin):
    search_fields = ["item_no", "description", "group_no", "make", "item_type", "color", "size"]
    list_display = ["item_no", "description", "group_no", "temporary_stock"]
    readonly_fields = ["item_no", "group_no", "make", "item_type", "color", "size", "excel_balance",
                       "snapshot_date", "temporary_stock"]
    exclude = ["quantity", "active"]

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if obj:
            context["title"] = f"Inventory item · {obj.item_no}"
            products = self.admin_site.get_model_admin(Product).has_view_permission(request)
            variants = self.admin_site.get_model_admin(ProductItem).has_view_permission(request)
            context["show_product_links"] = products
            context["show_linked_products"] = products or variants
            if products or variants:
                attach_linked_products([obj], show_products=products, show_variants=variants)
        return super().render_change_form(request, context, add, change, form_url, obj)

    def has_module_permission(self, request):
        # Catalog staff use Inventory List. Item-only staff retain their model list.
        return not request.user.has_perms(CATALOG_VIEW_PERMISSIONS) and super().has_module_permission(request)

    def changelist_view(self, request, extra_context=None):
        if (request.method == "GET" and request.GET.keys() <= {"q"}
                and request.user.has_perms(CATALOG_VIEW_PERMISSIONS)):
            return HttpResponseRedirect(reverse("admin:store_inventory_list", query=request.GET))
        return super().changelist_view(request, extra_context)

    def save_model(self, request, obj, form, change):
        obj.save(update_fields=["description"])

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
