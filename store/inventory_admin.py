from collections import defaultdict

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.models import CHANGE, LogEntry
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.html import format_html

from ibands_site.admin import iBandsModelAdmin
from store.inventory_listing_actions import ACTIONS, allowed_actions, listing_action
from store.inventory_review import listing_review
from store.models import TEMPORARY_STOCK, BundleComponent, PhysicalItem, Product, ProductItem


CATALOG_VIEW_PERMISSIONS = ("store.view_product", "store.view_productitem")
REVIEW_PAGE_SIZE = 50
LINK_CONFLICT = "The inventory link conflicts with another record. Check the choice and try again."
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
        raise ValidationError("This listing no longer exists.")
    if parent.is_mystery_box:
        raise ValidationError("Staff choose the contents when packing this listing.")
    if parent.bundle_components.exists():
        raise ValidationError("Edit the items in this bundle on the product.")
    if variant_id:
        choice = ProductItem.objects.select_for_update().filter(pk=variant_id, product=parent).first()
        if choice is None or parent.physical_item_id:
            raise ValidationError("This variant has changed. Refresh the review.")
        if choice.bundle_components.exists():
            raise ValidationError("Edit the items in this bundle on the variant.")
        sku_field = "sku"
    else:
        if parent.items.exists():
            raise ValidationError("Choose the specific variant for this listing.")
        choice, sku_field = parent, "item_no"
    if not editor.has_change_permission(request, choice):
        raise PermissionDenied
    number = data.get("item_no", "").strip()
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
        if sku != data.get("original_sku", ""):
            raise ValidationError("The website choice changed. Refresh the review.")
        note = ""
        if data.get("warning"):
            try:
                reason = review_signer(f"{parent_id}:{variant_id or ''}", sku).unsign(data["warning"])
            except signing.BadSignature:
                raise ValidationError("Refresh the review before saving this choice.")
            if reason:
                note = REVIEW_NOTE + reason
        model.objects.filter(pk=choice.pk).update(physical_item=item)
        editor.log_change(request, choice, f"Linked product {parent.product_no}{MANUAL_LINK_TARGET}{item.item_no}.{note}")
    url = reverse("admin:store_listing_match_review", query={"status": "Linked", "q": item.item_no})
    return format_html('Linked product {} to {}. <a href="{}">View linked choice</a>', parent.product_no, item.item_no, url)


def link_selected_items(site, request):
    keys = request.POST.getlist("row")
    if len(keys) > REVIEW_PAGE_SIZE or len(set(keys)) != len(keys):
        raise ValidationError("Refresh the review and submit one page of choices at a time.")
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
        noun = "choice" if saved == 1 else "choices"
        messages.success(request, f"Linked {saved} selected {noun}.")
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
            return listing_action(site, request)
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
                    if link.endswith(f"{MANUAL_LINK_TARGET}{choice.physical_item.item_no}."):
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
        rows = PhysicalItem.objects.order_by("group_no", "item_no")
        if query:
            rows = rows.filter(Q(item_no__icontains=query) | Q(group_no__icontains=query) |
                               Q(description__icontains=query) | Q(make__icontains=query) |
                               Q(color__icontains=query) | Q(item_type__icontains=query) | Q(size__icontains=query))
    page = Paginator(rows, REVIEW_PAGE_SIZE).get_page(request.GET.get("page"))
    can_link_page = False
    if review:
        for row in page:
            row["status_label"] = REVIEW_STATUSES[row["status"]]
            choice = row["variant"] or row["product"]
            row["item"] = choice.physical_item
            row["can_link"] = (not choice.physical_item_id and not row.get("components") and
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
        ids = [i.pk for i in items]
        links = defaultdict(list)
        for p in Product.objects.filter(physical_item_id__in=ids):
            links[p.physical_item_id].append((p, None))
        for v in ProductItem.objects.filter(physical_item_id__in=ids).select_related("product", "size"):
            links[v.physical_item_id].append((v.product, v))
        for component in BundleComponent.objects.filter(item_id__in=ids).select_related("product", "variant__product", "variant__size"):
            listing = component.product if component.product_id else component.variant.product
            links[component.item_id].append((listing, component.variant))
        for item in items:
            item.listings = links[item.pk]
        page.object_list = items
    permissions = allowed_actions(request.user) if not review else {}
    return TemplateResponse(request, "admin/inventory_list.html", {
        "inventory_actions": [(key, label) for key, label in ACTIONS.items() if permissions.get(key)],
        **site.each_context(request), "title": "Listing Match Review" if review else "Inventory List",
        "page": page, "q": query, "can_link_page": can_link_page,
        "show_reviewer_filter": show_reviewer_filter, "only_mine": only_mine,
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
