from collections import defaultdict

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.html import format_html

from ibands_site.admin import iBandsModelAdmin
from store.inventory_review import listing_review
from store.models import TEMPORARY_STOCK, PhysicalItem, Product, ProductItem


CATALOG_VIEW_PERMISSIONS = ("store.view_product", "store.view_productitem")

REVIEW_STATUSES = {
    "Linked": "Linked",
    "SKU match": "SKU match",
    "Suggested": "Suggested",
    "Review": "Choose a match",
    "Unmatched": "No suggestion",
}


@transaction.atomic
def link_review_item(site, request):
    variant_id = request.POST.get("variant")
    model = ProductItem if variant_id else Product
    editor = site.get_model_admin(model)
    if not editor.has_change_permission(request):
        raise PermissionDenied
    identifier = forms.IntegerField(min_value=1, max_value=2**63 - 1)
    parent_id = identifier.clean(request.POST.get("product"))
    if variant_id:
        variant_id = identifier.clean(variant_id)
    parent = Product.objects.select_for_update().filter(pk=parent_id).first()
    if parent is None:
        raise ValidationError("This listing no longer exists.")
    if variant_id:
        choice = ProductItem.objects.select_for_update().filter(pk=variant_id, product=parent).first()
        if choice is None or parent.physical_item_id or parent.item_no:
            raise ValidationError("This variant has changed. Refresh the review.")
        sku_field = "sku"
    else:
        if parent.items.exists():
            raise ValidationError("Choose the specific variant for this listing.")
        choice, sku_field = parent, "item_no"
    if not editor.has_change_permission(request, choice):
        raise PermissionDenied
    number = request.POST.get("item_no", "").strip()
    if not number:
        raise ValidationError("Choose or enter the Inventory Item No. that staff pack.")
    items = list(PhysicalItem.objects.select_for_update().filter(item_no__iexact=number).order_by("pk")[:2])
    if len(items) != 1:
        raise ValidationError(f"Could not identify one inventory item for {number}. Check the Item No. in Inventory List.")
    item = items[0]
    sku = getattr(choice, sku_field) or ""
    if choice.physical_item_id and choice.physical_item_id != item.pk:
        raise ValidationError("This choice already has a different inventory link. Refresh the review.")
    if not choice.physical_item_id:
        if sku != request.POST.get("original_sku", ""):
            raise ValidationError("The listing SKU changed. Refresh the review.")
        changes = {"physical_item": item}
        if not sku:
            sku = choice._meta.get_field(sku_field).clean(request.POST.get("listing_sku", "").strip(), choice)
            if not sku:
                raise ValidationError("Enter a unique Listing SKU for this choice.")
            changes[sku_field] = sku
        model.objects.filter(pk=choice.pk).update(**changes)
        editor.log_change(request, choice, f"Linked listing SKU {sku} to inventory Item No. {item.item_no}.")
    url = reverse("admin:store_listing_match_review", query={"status": "Linked", "q": sku})
    return format_html('Linked {} to {}. <a href="{}">View linked choice</a>', sku, item.item_no, url)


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
    if status in ("Approved for staging", "Active"):
        status = "Linked"
    # Existing bookmarks used series=400 for all product numbers starting with 4.
    prefix = request.GET.get("prefix", "4" if request.GET.get("series") == "400" else "").strip()
    if request.method == "POST":
        if not review:
            raise PermissionDenied
        try:
            result = link_review_item(site, request)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        except IntegrityError:
            messages.error(request, "The listing SKU or mapping conflicts with another record. Check the choice and try again.")
        else:
            messages.success(request, result)
        return HttpResponseRedirect(return_url)
    if review:
        rows = []
        for row in listing_review(prefix=prefix):
            if status == "pending":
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
        rows = PhysicalItem.objects.order_by("group_no", "item_no")
        if query:
            rows = rows.filter(Q(item_no__icontains=query) | Q(group_no__icontains=query) |
                               Q(description__icontains=query) | Q(make__icontains=query) |
                               Q(color__icontains=query) | Q(item_type__icontains=query) | Q(size__icontains=query))
    page = Paginator(rows, 50).get_page(request.GET.get("page"))
    if review:
        for row in page:
            row["status_label"] = REVIEW_STATUSES[row["status"]]
            choice = row["variant"] or row["product"]
            row["can_link"] = (not choice.physical_item_id and
                               site.get_model_admin(type(choice)).has_change_permission(request, choice))
            if row["status"] in ("SKU match", "Suggested") and len(row["candidates"]) == 1:
                row["suggestion"] = row["candidates"][0]
    else:
        items = list(page)
        ids = [i.pk for i in items]
        links = defaultdict(list)
        for p in Product.objects.filter(physical_item_id__in=ids):
            links[p.physical_item_id].append((p, None))
        for v in ProductItem.objects.filter(physical_item_id__in=ids).select_related("product", "size"):
            links[v.physical_item_id].append((v.product, v))
        for item in items:
            item.listings = links[item.pk]
        page.object_list = items
    return TemplateResponse(request, "admin/inventory_list.html", {
        **site.each_context(request), "title": "Listing Match Review" if review else "Inventory List",
        "page": page, "q": query,
        "temporary_stock": TEMPORARY_STOCK, "review": review, "prefix": prefix, "status": status, "statuses": REVIEW_STATUSES.items(),
    })


@admin.register(PhysicalItem)
class PhysicalItemAdmin(iBandsModelAdmin):
    search_fields = ["item_no", "description", "group_no", "make", "item_type", "color", "size"]
    list_display = ["item_no", "description", "group_no", "temporary_stock"]
    readonly_fields = ["item_no", "group_no", "make", "item_type", "color", "size", "excel_balance",
                       "snapshot_date", "temporary_stock"]
    exclude = ["quantity", "active"]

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
