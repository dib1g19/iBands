from collections import defaultdict
from datetime import timedelta
from uuid import uuid4

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html

from ibands_site.admin import iBandsModelAdmin
from store.inventory_review import listing_review
from store.models import PhysicalItem, Product, ProductItem, StockMovement, StripeCheckoutAttempt


REVIEW_STATUSES = {
    "Active": "Linked · live inventory",
    "Approved for staging": "Linked · listing stock",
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
    stock_source = "Checkout uses live inventory." if item.active else "Checkout still uses listing stock."
    url = reverse("admin:store_inventory_list", query={"view": "review", "q": sku})
    return format_html('Linked {} to {}. {} <a href="{}">View linked choice</a>', sku, item.item_no, stock_source, url)


def inventory_list(site, request):
    if not request.user.has_perms(["store.view_product", "store.view_productitem"]):
        raise PermissionDenied
    query = request.GET.get("q", "").strip()
    review = request.GET.get("view") == "review"
    status = request.GET.get("status", "")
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
        return HttpResponseRedirect(request.get_full_path())
    if review:
        rows = []
        for row in listing_review(prefix=prefix):
            if status == "pending":
                if row["status"] in ("Active", "Approved for staging"):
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
        **site.each_context(request), "title": "Inventory List", "page": page, "q": query,
        "review": review, "prefix": prefix, "status": status, "statuses": REVIEW_STATUSES.items(),
    })


@admin.register(PhysicalItem)
class PhysicalItemAdmin(iBandsModelAdmin):
    search_fields = ["item_no", "description", "group_no", "make", "item_type", "color", "size"]
    list_display = ["item_no", "description", "group_no", "snapshot_date", "excel_balance", "active", "available"]
    readonly_fields = ["item_no", "group_no", "make", "item_type", "color", "size", "excel_balance",
                       "snapshot_date", "active", "available"]
    exclude = ["quantity"]

    @admin.display(description="Live available")
    def available(self, obj):
        return obj.quantity if obj.active else None

    def save_model(self, request, obj, form, change):
        obj.save(update_fields=["description"])

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class MovementForm(forms.ModelForm):
    reference = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)
    reconciled = forms.BooleanField(required=False, label="Opening balance only",
        help_text="I checked every listing that shares this item and deducted outstanding orders from the physical count.")

    class Meta:
        model = StockMovement
        fields = ["item", "kind", "delta", "reason", "reference"]
        help_texts = {"delta": "Positive for receipts, negative for sales or samples. Corrections can use either sign."}

    def clean(self):
        data = super().clean()
        item, kind, delta = (data.get(key) for key in ("item", "kind", "delta"))
        if item is None or delta is None or not kind:
            return data
        # The admin holds one transaction through validation and save.
        item = PhysicalItem.objects.select_for_update().get(pk=item.pk)
        if kind == "opening":
            if item.active or not data.get("reconciled") or delta < 0:
                raise forms.ValidationError("An opening balance requires a staged item and a reconciled available count.")
            products = Product.objects.filter(Q(physical_item=item) | Q(items__physical_item=item)).distinct()
            if not products.exists():
                raise forms.ValidationError("An eligible approved listing is required before activation.")
            if StripeCheckoutAttempt.objects.filter(
                order__order_items__product__in=products, order__order_status__in=["initiated", "awaiting_card_payment"],
                expired=False, created_at__gte=timezone.now() - timedelta(days=1),
            ).exists():
                raise forms.ValidationError("An open card checkout uses these listings. Reconcile it before activation.")
        elif not item.active:
            raise forms.ValidationError("This item is staged. Reconcile its opening balance first.")
        elif (delta == 0 or (kind == "receipt" and delta < 0)
              or (kind in ("sale", "b2b", "sample") and delta > 0) or item.quantity + delta < 0):
            raise forms.ValidationError("Check the movement sign and available quantity.")
        data["item"] = item
        return data


@admin.register(StockMovement)
class StockMovementAdmin(iBandsModelAdmin):
    form = MovementForm
    list_display = ["created_at", "item", "kind", "delta", "reason", "staff"]
    list_select_related = ["item", "staff"]
    search_fields = ["item__item_no", "reason"]
    list_filter = ["kind"]
    ordering = ["-pk"]
    autocomplete_fields = ["item"]

    def get_fields(self, request, obj=None):
        return ["item", "kind", "delta", "reason", "staff", "created_at"] if obj else [
            "item", "kind", "delta", "reason", "reconciled", "reference"]

    def save_model(self, request, obj, form, change):
        obj.staff = request.user
        obj.save(force_insert=True)
        item = form.cleaned_data["item"]
        if obj.kind == "opening":
            item.active = True
            item.quantity = obj.delta
        else:
            item.quantity += obj.delta
        item.save(update_fields=["active", "quantity"])

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
