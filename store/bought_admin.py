from decimal import ROUND_HALF_UP, Decimal
from uuid import uuid4

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.views.main import ChangeList
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, F, Max, OuterRef, Q, Subquery, Sum
from django.forms.models import BaseInlineFormSet
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.views.generic import RedirectView

from store.bought import (
    CENT,
    imported_net,
    order_costs,
    receive,
    received_quantities,
    reverse_receipt,
)
from store.bought_import import (
    history_plan,
    integer,
    lock_history,
    number,
    post_preview,
    ready_groups,
    reconciliation,
    refresh_preview,
)
from store.models import (
    BoughtHistoryRow,
    BoughtPreview,
    InventoryItem,
    PurchaseOrder,
    PurchaseOrderLine,
    Supplier,
)
from store.stock_admin import CorrectionForm, legacy_movement_page


def require(user, perm):
    if not user.has_perm("store." + perm):
        raise PermissionDenied


def report_page(request, template, title, **context):
    return TemplateResponse(
        request,
        "admin/bought/" + template + ".html",
        {
            **admin.site.each_context(request),
            "title": title,
            **context,
        },
    )


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    search_fields = ["name"]


class PurchaseForm(forms.ModelForm):
    class Meta:
        model = PurchaseOrder
        fields = ["supplier", "reference", "order_date", "currency", "total_paid_eur", "notes"]
        labels = {"notes": "Order notes (optional)"}

    def clean_currency(self):
        value = self.cleaned_data["currency"].upper()
        if len(value) != 3 or not value.isascii() or not value.isalpha():
            raise ValidationError("Enter a three-letter currency such as EUR, USD or BGN.")
        return value

    def clean_total_paid_eur(self):
        value = self.cleaned_data["total_paid_eur"]
        if value is not None and value < 0:
            raise ValidationError("Enter zero or a positive euro total.")
        return value


class PurchaseLinesFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        count, goods = 0, Decimal(0)
        for form in self.forms:
            data = getattr(form, "cleaned_data", {})
            if not data or data.get("DELETE") or not data.get("inventory_item"):
                continue
            qty, cost = data.get("quantity"), data.get("unit_cost")
            if not qty or cost is None or cost < 0 or data["inventory_item"].historical_only:
                raise ValidationError(
                    "Each line needs a current item, a positive quantity and a unit cost. Use zero for a free item."
                )
            count += 1
            goods += qty * cost
        if not count:
            raise ValidationError("Add at least one purchase order line.")
        if not goods and self.instance.total_paid_eur:
            raise ValidationError("A positive euro total needs at least one priced item.")


class PurchaseLineInline(admin.TabularInline):
    model = PurchaseOrderLine
    fields = ["inventory_item", "quantity", "unit_cost", "notes"]
    extra = 1
    formset = PurchaseLinesFormSet
    autocomplete_fields = ["inventory_item"]


class PurchaseOrderList(ChangeList):
    def get_results(self, request):
        self.queryset = self.queryset.filter(superseded=False)
        if not self.is_popup and not self.query and not self.get_filters_params():
            aliexpress = {"supplier__name__iexact": "AliExpress"}
            self.aliexpress_count = self.queryset.filter(**aliexpress).count()
            self.queryset = self.queryset.exclude(**aliexpress)
        super().get_results(request)
        # Sum every line of the order, even when an Item No. search only matches one.
        totals = (
            PurchaseOrderLine.objects.filter(order_id=OuterRef("pk"))
            .values("order_id")
            .alias(line_count=Count("pk"), priced_count=Count("unit_cost"))
            .filter(priced_count=F("line_count"))
            .annotate(amount=Sum(F("quantity") * F("unit_cost")))
        )
        self.result_list = self.result_list.annotate(goods_amount=Subquery(totals.values("amount")))


def display_goods_total(amount, currency):
    if amount is None:
        return "Unknown"
    total = amount.quantize(CENT, rounding=ROUND_HALF_UP)
    return f"{total:,.2f} {currency}"


@admin.register(PurchaseOrder)
class PurchaseOrderAdmin(admin.ModelAdmin):
    form = PurchaseForm
    fields = PurchaseForm.Meta.fields
    inlines = [PurchaseLineInline]
    list_display = ["reference", "supplier", "order_date", "goods_total", "total_paid_eur", "source"]
    list_select_related = ["supplier"]
    list_filter = ["supplier"]
    show_full_result_count = False
    search_fields = ["reference", "supplier__name", "lines__inventory_item__item_no"]
    autocomplete_fields = ["supplier"]
    change_list_template = "admin/bought/orders.html"
    change_form_template = "admin/bought/order_form.html"

    @admin.display(description="Source")
    def source(self, obj):
        return "Excel" if obj.history_group else "Staff entry"

    @admin.display(description="Goods total")
    def goods_total(self, obj):
        return display_goods_total(obj.goods_amount, obj.currency)

    def get_fields(self, request, obj=None):
        fields = super().get_fields(request, obj)
        if obj and not self.has_change_permission(request, obj):
            hidden = {"currency", "total_paid_eur"}
            if not obj.notes:
                hidden.add("notes")
            return [field for field in fields if field not in hidden]
        return fields

    def get_inline_instances(self, request, obj=None):
        if obj and (obj.history_group or obj.receipts.exists()):
            return []
        return super().get_inline_instances(request, obj)

    def has_add_permission(self, request):
        return super().has_add_permission(request) and request.user.has_perm("store.add_purchaseorderline")

    def has_change_permission(self, request, obj=None):
        if obj and (obj.history_group or obj.receipts.exists()):
            return False
        return super().has_change_permission(request, obj) and request.user.has_perm(
            "store.change_purchaseorderline"
        )

    def has_delete_permission(self, request, obj=None):
        return False

    def _changeform_view(self, request, object_id, form_url, extra_context):
        if request.method == "POST" and object_id and str(object_id).isdigit():
            # Django's changeform_view wraps this call in an atomic transaction.
            PurchaseOrder.objects.select_for_update().filter(pk=object_id).first()
        return super()._changeform_view(request, object_id, form_url, extra_context)

    def get_changelist(self, request, **kwargs):
        return PurchaseOrderList

    def changelist_view(self, request, extra_context=None):
        if "version" in request.GET:
            query = request.GET.copy()
            del query["version"]
            return redirect(reverse("admin:store_purchaseorder_changelist", query=query))
        return super().changelist_view(request, {"title": "Bought Report", **(extra_context or {})})

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if obj:
            if obj.superseded and obj.history_group and request.method in ("GET", "HEAD"):
                current = PurchaseOrder.objects.filter(history_group=obj.history_group, superseded=False).first()
                if current:
                    return redirect("admin:store_purchaseorder_change", current.pk)
            lines = list(obj.lines.select_related("inventory_item", "history_row").order_by("pk"))
            received = received_quantities(obj)
            costs = order_costs(lines, obj)
            amounts = [line.goods_value for line in lines]
            goods_amount = sum(amounts) if amounts and None not in amounts else None
            context["goods_total"] = display_goods_total(goods_amount, obj.currency)
            context["purchase_lines"] = [
                (l, received.get(l.pk, 0), l.quantity - received.get(l.pk, 0), costs.get(l.pk)) for l in lines
            ]
            context["deliveries"] = obj.receipts.select_related("staff").order_by("received_on", "pk")
        return super().render_change_form(request, context, add, change, form_url, obj)

    def get_urls(self):
        custom = [
            ("aliexpress-items/", self.aliexpress_items, "bought_aliexpress_items"),
            ("history-preview/", preview_page, "bought_preview"),
            ("history-preview/<int:pk>/", review_row, "bought_review"),
            ("reconcile-by-item-no/", reconcile_page, "bought_reconcile"),
            ("reconciliation/", RedirectView.as_view(
                pattern_name="admin:bought_reconcile", permanent=True, query_string=True,
            ), None),
            ("movements/", legacy_movement_page, "bought_movements"),
            ("<int:pk>/receive/", receive_page, "bought_receive"),
            ("<int:pk>/delivery/<int:receipt_id>/", receipt_page, "bought_receipt"),
        ]
        return [
            path(route, self.admin_site.admin_view(view), name=name) for route, view, name in custom
        ] + super().get_urls()

    def aliexpress_items(self, request):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        orders = self.get_queryset(request).filter(superseded=False, supplier__name__iexact="AliExpress")
        lines = PurchaseOrderLine.objects.filter(order__in=orders).select_related("inventory_item", "order")
        q = request.GET.get("q", "").strip()
        if q:
            lines = lines.filter(
                Q(inventory_item__item_no__icontains=q) | Q(inventory_item__description__icontains=q)
            )
        lines = lines.annotate(
            last_received=Max("deliveries__receipt__received_on", filter=Q(deliveries__receipt__reversed_at=None))
        ).order_by("-order__order_date", "-order_id", "pk")
        return report_page(
            request, "aliexpress_items", "AliExpress purchases",
            q=q, page=Paginator(lines, 60).get_page(request.GET.get("page")),
        )


class ReceiveForm(forms.Form):
    received_on = forms.DateField(initial=timezone.localdate, widget=forms.DateInput(attrs={"type": "date"}))
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}))
    key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)


def receive_page(request, pk):
    require(request.user, "view_purchaseorder")
    require(request.user, "add_purchasereceipt")
    order = get_object_or_404(PurchaseOrder, pk=pk, history_group="")
    form = ReceiveForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        try:
            quantities = {}
            for name in request.POST:
                if name.startswith("qty_") and request.POST[name].strip():
                    pk_text = name[4:]
                    q = integer(request.POST[name])
                    if not pk_text.isdigit() or q is None or q < 0:
                        raise ValidationError("Enter received quantities as whole positive units.")
                    if q:
                        quantities[int(pk_text)] = q
            receipt = receive(
                pk,
                form.cleaned_data["received_on"],
                request.user,
                form.cleaned_data["notes"],
                form.cleaned_data["key"],
                quantities,
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            return redirect("admin:bought_receipt", pk, receipt.pk)
    previous = received_quantities(order)
    rows = [
        (l, l.quantity - previous.get(l.pk, 0), request.POST.get(f"qty_{l.pk}", ""))
        for l in order.lines.select_related("inventory_item").order_by("pk")
    ]
    return report_page(request, "receive", "Receive delivery", order=order, form=form, rows=rows)


def receipt_page(request, pk, receipt_id):
    require(request.user, "view_purchaseorder")
    order = get_object_or_404(PurchaseOrder, pk=pk)
    receipt = get_object_or_404(order.receipts.select_related("staff"), pk=receipt_id)
    form = CorrectionForm(request.POST if request.method == "POST" else None)
    if request.method == "POST":
        require(request.user, "change_purchasereceipt")
        if form.is_valid():
            try:
                reverse_receipt(
                    pk, receipt_id, request.user, form.cleaned_data["reason"], form.cleaned_data["effective_date"]
                )
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                return redirect("admin:bought_receipt", pk, receipt_id)
    lines = receipt.lines.select_related("order_line__inventory_item").order_by("pk")
    return report_page(request, "receipt", "Delivery", order=order, receipt=receipt, lines=lines, form=form)


def preview_page(request):
    require(request.user, "view_boughtpreview")
    preview = BoughtPreview.objects.filter(pk=1).first()
    if request.method == "POST":
        require(request.user, "change_boughtpreview")
        try:
            action = request.POST.get("action")
            if action == "refresh" and "workbook" in request.FILES:
                refresh_preview(request.FILES["workbook"])
                messages.success(request, "Bought Report preview refreshed.")
            elif action == "post" and preview:
                count = post_preview(request.POST.get("revision"), request.user)
                messages.success(
                    request, f"{count} supplier order groups are posted. Review rows remain in the preview."
                )
            else:
                raise ValidationError("Choose a saved Inventory Main .xlsx file.")
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            return redirect("admin:bought_preview")
    entries, groups = history_plan()
    current = dict(
        PurchaseOrder.objects.filter(superseded=False)
        .exclude(history_group="")
        .values_list("history_group", "history_digest")
    )
    ready = ready_groups(groups)
    counts = {"posted": 0, "ready": 0, "review": 0}
    for e in entries:
        if e["issues"]:
            status = "review"
        elif e["ref"] not in ready:
            status = "review"
            e["issues"] = ["Another row in this order needs review before its costs and receipts can be posted."]
        else:
            status = "posted" if current.get(e["ref"]) == ready[e["ref"]] else "ready"
        e["status"] = status
        counts[status] += 1
    status, q = request.GET.get("status", ""), request.GET.get("q", "").strip()
    shown = [
        e
        for e in entries
        if (not status or status == e["status"])
        and (
            not q
            or q.casefold()
            in " ".join((e["ref"], e["row"].original["item_no"] or "", str(e["row"].row_number))).casefold()
        )
    ]
    page = Paginator(shown, 60).get_page(request.GET.get("page"))
    for entry in page:
        entry["net_eur"] = imported_net(entry["row"])
    updating = [ref for ref, sig in current.items() if ref in ready and ready[ref] != sig]
    removing = [ref for ref in current if ref not in groups] if not counts["review"] else []
    return report_page(
        request,
        "preview",
        "Bought Report · Excel history",
        preview=preview,
        page=page,
        counts=counts,
        total=len(entries),
        updating=updating,
        removing=removing,
        can_post=request.user.has_perm("store.change_boughtpreview")
        and bool(counts["ready"] or removing),
        status=status,
        q=q,
    )


class ReviewForm(forms.Form):
    item_no = forms.CharField(label="Confirmed Item No.", max_length=64, required=False)
    retired = forms.BooleanField(label="Use the original code as a retired inventory-only item", required=False)
    reference = forms.CharField(label="Confirmed supplier order reference", max_length=180, required=False)
    ordered = forms.DateField(
        label="Confirmed order date", required=False, widget=forms.DateInput(attrs={"type": "date"})
    )
    received = forms.DateField(
        label="Confirmed receive date",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    currency = forms.ChoiceField(
        choices=[("", "Use original currency"), ("USD", "USD"), ("BGN", "BGN"), ("EUR", "EUR")], required=False
    )
    revision = forms.UUIDField(widget=forms.HiddenInput)


@transaction.atomic
def save_review(pk, data, user):
    lock_history()
    preview = BoughtPreview.objects.get(pk=1)
    if data["revision"] != preview.revision:
        raise ValidationError("The preview changed. Reload this row before saving.")
    row = get_object_or_404(BoughtHistoryRow, pk=pk, present=True)
    raw = row.original
    item = row.inventory_item
    if data["retired"]:
        require(user, "add_inventoryitem")
        code = (raw["item_no"] or "").strip()
        if not code or len(code) > 64 or (data["item_no"] and data["item_no"].casefold() != code.casefold()):
            raise ValidationError("Use the original Item No. for a retired item.")
        item = InventoryItem.objects.filter(item_no__iexact=code).first()
        if item and not item.historical_only:
            raise ValidationError("That code already exists. Select its existing Item No. to confirm the mapping.")
        if not item:
            item = InventoryItem.objects.create(
                item_no=code, historical_only=True, description=f"Retired · {code}"
            )
    elif data["item_no"]:
        item = InventoryItem.objects.filter(item_no__iexact=data["item_no"]).first()
        if not item:
            raise ValidationError("Choose an existing Item No. or mark the original as retired.")
    row.inventory_item = item
    row.review = {k: str(data[k]) for k in ("reference", "currency", "ordered", "received") if data[k]}
    if data["item_no"] or data["retired"]:
        row.review["item_confirmed"] = True
    row.save(update_fields=["inventory_item", "review"])
    preview.revision = uuid4()
    preview.save(update_fields=["revision"])


def display_number(raw, places):
    value = number(raw)
    if value is None or value.adjusted() > 14:
        return raw if raw is not None else "Unknown"
    return f"{value:.{places}f}".rstrip("0").rstrip(".")


def review_row(request, pk):
    require(request.user, "view_boughtpreview")
    row = get_object_or_404(BoughtHistoryRow.objects.select_related("inventory_item"), pk=pk, present=True)
    preview = get_object_or_404(BoughtPreview, pk=1)
    form = ReviewForm(
        request.POST if request.method == "POST" else None,
        initial={
            **row.review,
            "revision": preview.revision,
            "item_no": row.inventory_item.item_no if row.inventory_item_id else "",
        },
    )
    if request.method == "POST":
        require(request.user, "change_boughtpreview")
        if form.is_valid():
            try:
                save_review(pk, form.cleaned_data, request.user)
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                return redirect(reverse("admin:bought_preview") + "?status=review")
    return report_page(
        request,
        "review",
        f"Excel row {row.row_number}",
        row=row,
        form=form,
        cells=row.original,
        currency=row.review.get("currency") or row.original["currency"],
        unit_cost=display_number(row.original["unit_cost"], 8),
        conversion_factor=display_number(row.original["factor"], 6),
        net_eur=imported_net(row),
    )


def reconcile_page(request):
    require(request.user, "view_boughtpreview")
    preview = BoughtPreview.objects.filter(pk=1).first()
    rows = reconciliation(preview, history_plan()[0]) if preview else []
    q = request.GET.get("q", "").strip()
    differences = sum(bool(r[-1]) for r in rows)
    show_all = request.GET.get("all") == "1"
    rows = [r for r in rows if (show_all or r[-1]) and q.casefold() in r[0].casefold()]
    return report_page(
        request,
        "reconcile",
        "Reconcile by Item No.",
        q=q,
        show_all=show_all,
        differences=differences,
        page=Paginator(rows, 75).get_page(request.GET.get("page")),
    )
