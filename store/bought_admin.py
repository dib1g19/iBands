from decimal import Decimal
from uuid import uuid4

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.forms.models import BaseInlineFormSet
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone

from store.bought import order_costs, receive, received_quantities, reverse_receipt
from store.bought_import import (
    FIELDS,
    HEADERS,
    history_plan,
    integer,
    lock_history,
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
    StockMovement,
    Supplier,
)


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
        fields = ["supplier", "reference", "order_date", "marketplace", "currency", "total_paid_eur", "notes"]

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


class OrderVersionFilter(admin.SimpleListFilter):
    title = "Order version"
    parameter_name = "version"

    def lookups(self, request, model_admin):
        return [("replaced", "Replaced Excel orders"), ("all", "Include replaced orders")]

    def queryset(self, request, queryset):
        if self.value() == "all":
            return queryset
        return queryset.filter(superseded=self.value() == "replaced")

    def choices(self, changelist):
        for index, choice in enumerate(super().choices(changelist)):
            yield {**choice, "display": "Current orders" if index == 0 else choice["display"]}


@admin.register(PurchaseOrder)
class PurchaseOrderAdmin(admin.ModelAdmin):
    form = PurchaseForm
    fields = PurchaseForm.Meta.fields
    inlines = [PurchaseLineInline]
    list_display = ["reference", "supplier", "order_date", "currency", "total_paid_eur", "source"]
    list_select_related = ["supplier"]
    list_filter = [OrderVersionFilter, "supplier", "marketplace", "currency"]
    search_fields = ["reference", "supplier__name", "lines__inventory_item__item_no"]
    autocomplete_fields = ["supplier"]
    change_list_template = "admin/bought/orders.html"
    change_form_template = "admin/bought/order_form.html"

    @admin.display(description="Source")
    def source(self, obj):
        return "Replaced Excel order" if obj.superseded else "Excel" if obj.history_group else "Staff entry"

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

    def changelist_view(self, request, extra_context=None):
        return super().changelist_view(request, {"title": "Bought Report", **(extra_context or {})})

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if obj:
            lines = list(obj.lines.select_related("inventory_item", "history_row").order_by("pk"))
            received = received_quantities(obj)
            costs = order_costs(lines, obj)
            context["purchase_lines"] = [
                (l, received.get(l.pk, 0), l.quantity - received.get(l.pk, 0), costs.get(l.pk)) for l in lines
            ]
            context["deliveries"] = obj.receipts.select_related("staff").order_by("received_on", "pk")
        return super().render_change_form(request, context, add, change, form_url, obj)

    def get_urls(self):
        custom = [
            ("history-preview/", preview_page, "bought_preview"),
            ("history-preview/<int:pk>/", review_row, "bought_review"),
            ("reconciliation/", reconcile_page, "bought_reconcile"),
            ("movements/", movement_page, "bought_movements"),
            ("<int:pk>/receive/", receive_page, "bought_receive"),
            ("<int:pk>/delivery/<int:receipt_id>/", receipt_page, "bought_receipt"),
        ]
        return [
            path(route, self.admin_site.admin_view(view), name=name) for route, view, name in custom
        ] + super().get_urls()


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


class CorrectionForm(forms.Form):
    effective_date = forms.DateField(initial=timezone.localdate, widget=forms.DateInput(attrs={"type": "date"}))
    reason = forms.CharField(max_length=240)

    def clean_effective_date(self):
        value = self.cleaned_data["effective_date"]
        if value > timezone.localdate():
            raise ValidationError("Use today or an earlier date.")
        return value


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


class MovementForm(CorrectionForm):
    item_no = forms.CharField(max_length=64)
    quantity_change = forms.IntegerField(min_value=-2147483647, max_value=2147483647)
    key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)

    def clean_quantity_change(self):
        value = self.cleaned_data["quantity_change"]
        if not value:
            raise ValidationError("Enter a positive or negative change.")
        return value


def movement_page(request):
    require(request.user, "view_stockmovement")
    form = MovementForm(request.POST if request.method == "POST" else None)
    if request.method == "POST":
        require(request.user, "add_stockmovement")
        if form.is_valid():
            data = form.cleaned_data
            item = InventoryItem.objects.filter(item_no__iexact=data["item_no"]).first()
            if item is None:
                form.add_error("item_no", "Item No. is missing from Inventory List.")
            else:
                values = dict(
                    item=item,
                    delta=data["quantity_change"],
                    reason=data["reason"],
                    kind="correction",
                    effective_date=data["effective_date"],
                    staff=request.user,
                )
                m, created = StockMovement.objects.get_or_create(reference=data["key"], defaults=values)
                if created or all(getattr(m, k) == v for k, v in values.items()):
                    return redirect("admin:bought_movements")
                form.add_error(None, "This form was already saved with different details.")
    rows = StockMovement.objects.select_related("item", "staff", "receipt_line__receipt").order_by(
        "-effective_date", "-pk"
    )
    q = request.GET.get("q", "").strip()
    if q:
        rows = rows.filter(item__item_no__icontains=q)
    return report_page(
        request,
        "movements",
        "Stock history",
        form=form,
        page=Paginator(rows, 75).get_page(request.GET.get("page")),
        q=q,
    )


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
        row = e["row"]
        if e["issues"]:
            status = "review"
        elif e["correction"]:
            m = row.correction if row.correction_id else None
            matches = m and (m.item_id, m.delta, m.effective_date) == (
                row.inventory_item_id,
                e["qty"],
                e["received"],
            )
            status = "posted" if matches or (not e["qty"] and not m) else "ready"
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
    obsolete_corrections = BoughtHistoryRow.objects.filter(present=False, correction__isnull=False).count()
    correction_ids = {
        e["row"].pk
        for e in entries
        if e["row"].correction_id and (not e["correction"] or e["issues"] or not e["qty"])
    }
    obsolete_corrections += len(correction_ids)
    replacing = [ref for ref, sig in current.items() if ready.get(ref) != sig]
    return report_page(
        request,
        "preview",
        "Bought Report · Excel history",
        preview=preview,
        page=Paginator(shown, 60).get_page(request.GET.get("page")),
        counts=counts,
        total=len(entries),
        replacing=replacing,
        obsolete_corrections=obsolete_corrections,
        can_post=request.user.has_perm("store.change_boughtpreview")
        and bool(counts["ready"] or replacing or obsolete_corrections),
        status=status,
        q=q,
    )


class ReviewForm(forms.Form):
    item_no = forms.CharField(label="Confirmed Item No.", max_length=64, required=False)
    retired = forms.BooleanField(label="Use the original code as a retired inventory-only item", required=False)
    kind = forms.ChoiceField(
        choices=[
            ("", "Use source classification"),
            ("purchase", "Supplier purchase"),
            ("correction", "Stock correction"),
        ],
        required=False,
    )
    reference = forms.CharField(label="Confirmed supplier order reference", max_length=180, required=False)
    ordered = forms.DateField(
        label="Confirmed order date", required=False, widget=forms.DateInput(attrs={"type": "date"})
    )
    received = forms.DateField(
        label="Confirmed receive or correction date",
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
    row.review = {k: str(data[k]) for k in ("kind", "reference", "currency", "ordered", "received") if data[k]}
    if data["item_no"] or data["retired"]:
        row.review["item_confirmed"] = True
    row.save(update_fields=["inventory_item", "review"])
    preview.revision = uuid4()
    preview.save(update_fields=["revision"])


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
        "Review Excel row",
        row=row,
        form=form,
        original_cells=[(label, row.original[key]) for label, key in zip(HEADERS, FIELDS)],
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
        "Bought reconciliation",
        q=q,
        show_all=show_all,
        differences=differences,
        page=Paginator(rows, 75).get_page(request.GET.get("page")),
    )
