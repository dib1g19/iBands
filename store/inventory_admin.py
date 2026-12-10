from collections import defaultdict
from datetime import timedelta
from uuid import uuid4

from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.utils import timezone
from django.template.response import TemplateResponse

from ibands_site.admin import iBandsModelAdmin
from store.inventory_review import excluded, listing_excluded, listing_review
from store.models import PhysicalItem, Product, ProductItem, StockMovement, StripeCheckoutAttempt


def inventory_list(site, request):
    if not request.user.has_perms(["store.view_product", "store.view_productitem"]):
        raise PermissionDenied
    query = request.GET.get("q", "").strip()
    review = request.GET.get("view") == "review"
    status = request.GET.get("status", "")
    if review:
        rows = [r for r in listing_review() if (not status or r["status"] == status) and
                (not query or query.casefold() in " ".join((r["product"].name, r["product"].product_no,
                 r["sku"], *(i.item_no for i in r["candidates"]))).casefold())]
    else:
        rows = PhysicalItem.objects.order_by("group_no", "item_no")
        if query:
            rows = rows.filter(Q(item_no__icontains=query) | Q(group_no__icontains=query) |
                               Q(description__icontains=query) | Q(make__icontains=query) |
                               Q(color__icontains=query) | Q(item_type__icontains=query) | Q(size__icontains=query))
    page = Paginator(rows, 50).get_page(request.GET.get("page"))
    if not review:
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
        "review": review, "status": status, "statuses": ("Active", "Approved for staging", "SKU match",
                                                         "Suggested", "Review", "Unmatched"),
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
            if (excluded(item.group_no, item.make, item.item_type) or not products or
                    any(listing_excluded(p) for p in products)):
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
