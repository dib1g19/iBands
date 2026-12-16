from datetime import date
from decimal import Decimal
from uuid import uuid4

from django import forms
from django.contrib import admin, messages
from django.contrib.auth.decorators import permission_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Min, Q
from django.forms import formset_factory
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_safe

from store.models import (
    InventoryItem,
    Order,
    OutgoingEntry,
    OutgoingHistoryRow,
    OutgoingPreview,
)
from store.outgoing import finish_packing, live, money, record_entry, totals
from store.outgoing_import import (
    SHEETS,
    classify,
    item_index,
    lock_preview,
    post_group,
    reconcile,
    refresh,
    withdraw_removed,
)


def page(request, template, title, **context):
    return TemplateResponse(
        request,
        "admin/outgoing/" + template + ".html",
        {**admin.site.each_context(request), "title": title, "stock_live": live(), **context},
    )


def require(request, perm):
    if not request.user.has_perm("store." + perm):
        raise PermissionDenied


def report_list(request):
    entries = OutgoingEntry.objects.order_by("-effective_date", "-pk")
    q = request.GET.get("q", "").strip()
    if q:
        entries = entries.filter(
            Q(lines__item__item_no__icontains=q)
            | Q(lines__movements__item__item_no__icontains=q)
            | Q(customer__icontains=q)
            | Q(notes__icontains=q)
            | Q(order__order_id=q)
            | Q(phone__icontains=q)
        ).distinct()
    for arg, field in [("kind", "kind"), ("channel", "channel__iexact")]:
        if request.GET.get(arg):
            entries = entries.filter(**{field: request.GET[arg]})
    for arg, field in [("from", "effective_date__gte"), ("to", "effective_date__lte")]:
        try:
            if request.GET.get(arg):
                entries = entries.filter(**{field: date.fromisoformat(request.GET[arg])})
        except ValueError:
            messages.error(request, "Enter a valid date.")
    if request.GET.get("packing"):
        entries = entries.filter(canceled=False, lines__needs_packing=True).distinct()
    return page(
        request,
        "list",
        "Outgoing",
        page=Paginator(entries, 60).get_page(request.GET.get("page")),
        kinds=OutgoingEntry.TYPES,
        channels=OutgoingEntry.objects.exclude(channel="")
        .order_by("channel")
        .values_list("channel", flat=True)
        .distinct(),
    )


class DateField(forms.DateField):
    widget = forms.DateInput(attrs={"type": "date"})


class EntryForm(forms.Form):
    key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    effective_date = DateField(initial=timezone.localdate)
    channel = forms.CharField(max_length=120, required=False)
    customer = forms.CharField(label="Customer or recipient", max_length=255, required=False)
    phone = forms.CharField(max_length=100, required=False)
    delivery_method = forms.CharField(max_length=120, required=False)
    payment_method = forms.CharField(max_length=120, required=False)
    payment_date = DateField(required=False)
    fee_percent = forms.DecimalField(
        label="Fee (%)", min_value=0, max_value=100, decimal_places=5, required=False
    )
    delivery_expense = forms.DecimalField(
        label="Delivery expense (EUR)", min_value=0, max_digits=14, decimal_places=2, required=False
    )
    notes = forms.CharField(label="Notes or reason", widget=forms.Textarea(attrs={"rows": 2}), required=False)


class ItemNo(forms.CharField):
    def clean(self, value):
        code = super().clean(value)
        if not code:
            return None
        try:
            return InventoryItem.objects.get(item_no__iexact=code)
        except (InventoryItem.DoesNotExist, InventoryItem.MultipleObjectsReturned):
            raise ValidationError("Select an exact, unique Inventory List Item No.")


@require_safe
def item_search(request):
    if not any(
        request.user.has_perm("store." + p)
        for p in ("add_outgoingentry", "change_outgoingentry", "change_outgoinghistoryrow")
    ):
        raise PermissionDenied
    term = request.GET.get("q", "").strip()[:100]
    if not term:
        return JsonResponse({"items": []})
    matches = InventoryItem.objects.filter(
        Q(item_no__istartswith=term) | Q(description__icontains=term)
    ).order_by("item_no")
    return JsonResponse({"items": list(matches.values("item_no", "description")[:20])})


class LineForm(forms.Form):
    item_no = ItemNo(
        label="Item No.",
        max_length=64,
        required=False,
        widget=forms.TextInput(attrs={"list": "item-suggestions", "autocomplete": "off"}),
    )
    quantity = forms.IntegerField(min_value=-2147483647, max_value=2147483647)
    price = forms.DecimalField(
        label="Unit price (EUR)", min_value=0, max_digits=16, decimal_places=2, required=False
    )


def line_forms(data, kind):
    class TypedLine(LineForm):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if kind == "return":
                self.fields["price"].label = "Refund amount (EUR)"
                self.fields["quantity"].label = "Sellable units returned"
            elif kind in ("sample", "correction", "pack"):
                self.fields.pop("price")
                if kind == "correction":
                    self.fields["quantity"].label = "Signed change (+/−)"

    return formset_factory(TypedLine, extra=2, max_num=250, validate_max=True)(data)


@permission_required("store.add_outgoingentry", raise_exception=True)
@require_http_methods(["GET", "POST"])
def new(request, original_id=None):
    require(request, "view_outgoingentry")
    original = (
        get_object_or_404(OutgoingEntry, pk=original_id, kind__in=["sale", "b2b"]) if original_id else None
    )
    kind = "return" if original else request.GET.get("kind", "sale")
    if kind not in dict(OutgoingEntry.TYPES) or (kind == "return" and not original):
        raise Http404
    form = EntryForm(request.POST if request.method == "POST" else None)
    if original:
        kinds = []
    else:
        kinds = OutgoingEntry.TYPES[:-1]
    if kind not in ("sale", "b2b"):
        for field in (
            "channel",
            "phone",
            "delivery_method",
            "payment_method",
            "payment_date",
            "fee_percent",
            "delivery_expense",
        ):
            form.fields.pop(field)
        if kind != "sample":
            form.fields.pop("customer")
    lines = line_forms(form.data if form.is_bound else None, kind)
    if form.is_bound and form.is_valid() and lines.is_valid():
        values = form.cleaned_data.copy()
        key = values.pop("key")
        for field in ("fee_percent", "delivery_expense"):
            values[field] = values.get(field) or Decimal(0)
        rows = [(d.get("item_no"), d["quantity"], d.get("price")) for d in lines.cleaned_data if d]
        try:
            entry = record_entry(kind, values, rows, key, request.user, original)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            return redirect("outgoing-detail", pk=entry.pk)
    return page(
        request,
        "form",
        "New " + dict(OutgoingEntry.TYPES)[kind].lower(),
        form=form,
        lines=lines,
        kind=kind,
        original=original,
        kinds=kinds,
    )


@permission_required("store.view_outgoingentry", raise_exception=True)
@require_http_methods(["GET", "POST"])
def detail(request, pk):
    entry = get_object_or_404(OutgoingEntry.objects.select_related("order", "original_sale"), pk=pk)
    if request.method == "POST":
        require(request, "change_outgoingentry")
        try:
            with transaction.atomic():
                entry = OutgoingEntry.objects.select_for_update().get(pk=pk)
                if (
                    request.POST.get("action") == "paid"
                    and entry.kind in ("sale", "b2b")
                    and not entry.canceled
                ):
                    day = DateField().clean(request.POST.get("payment_date"))
                    if not entry.effective_date <= day <= timezone.localdate():
                        raise ValidationError("Choose a payment date between the sale date and today.")
                    if entry.payment_date and entry.payment_date != day:
                        raise ValidationError("A different payment date was already recorded.")
                    entry.payment_date = day
                    entry.save(update_fields=["payment_date"])
                elif (
                    request.POST.get("action") == "expenses"
                    and entry.kind in ("sale", "b2b")
                    and not entry.canceled
                    and not entry.lines.filter(source__isnull=False).exists()
                ):
                    form = EntryForm()
                    fee = form.fields["fee_percent"].clean(request.POST.get("fee_percent")) or Decimal(0)
                    delivery = form.fields["delivery_expense"].clean(
                        request.POST.get("delivery_expense")
                    ) or Decimal(0)
                    if str(entry.fee_percent) != request.POST.get("previous_fee") or str(
                        entry.delivery_expense
                    ) != request.POST.get("previous_delivery"):
                        raise ValidationError("The expenses changed. Check the current values.")
                    lines = list(entry.lines.all())
                    for line in lines:
                        line.fee = line.goods - money(line.goods * (1 - fee / Decimal(100)))
                    entry.lines.bulk_update(lines, ["fee"])
                    entry.fee_percent, entry.delivery_expense = fee, delivery
                    entry.save(update_fields=["fee_percent", "delivery_expense"])
                elif (
                    request.POST.get("action") == "link"
                    and entry.channel.casefold() == "website"
                    and entry.lines.filter(source__isnull=False).exists()
                ):
                    link = historical_order(request.POST.get("order"))
                    if (
                        not link
                        or (entry.order_id and entry.order_id != link.pk)
                        or OutgoingEntry.objects.exclude(pk=pk).filter(order=link).exists()
                    ):
                        raise ValidationError("Confirm a website order that is not already linked.")
                    entry.order = link
                    entry.save(update_fields=["order"])
                else:
                    raise ValidationError("This action is unavailable for this entry.")
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        return redirect("outgoing-detail", pk=pk)
    lines = (
        entry.lines.select_related("item", "source", "order_line__product")
        .prefetch_related("movements__item")
        .order_by("pk")
    )
    return page(
        request,
        "detail",
        str(entry),
        entry=entry,
        lines=lines,
        amounts=totals(entry),
        today=timezone.localdate(),
        is_history=entry.lines.filter(source__isnull=False).exists(),
    )


def historical_order(value):
    if not value:
        return None
    orders = list(Order.objects.select_for_update().filter(order_id=value)[:2])
    if len(orders) != 1:
        raise ValidationError("Enter the unique website order number.")
    return orders[0]


@permission_required("store.change_outgoingentry", raise_exception=True)
@require_http_methods(["GET", "POST"])
def pack(request, pk, line_id):
    require(request, "view_outgoingentry")
    entry = get_object_or_404(OutgoingEntry, pk=pk)
    line = get_object_or_404(entry.lines, pk=line_id)
    forms_ = line_forms(request.POST if request.method == "POST" else None, "pack")
    if forms_.is_bound and forms_.is_valid():
        try:
            finish_packing(
                pk, line.pk, [(d["item_no"], d["quantity"]) for d in forms_.cleaned_data if d], request.user
            )
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            return redirect("outgoing-detail", pk=pk)
    return page(request, "form", "Record packed contents", lines=forms_, original=entry)


@permission_required("store.view_outgoinghistoryrow", raise_exception=True)
@require_http_methods(["GET", "POST"])
def history(request):
    if request.method == "POST":
        require(request, "change_outgoinghistoryrow")
        if live():
            raise PermissionDenied
        try:
            if request.POST.get("action") == "singles":
                require(request, "add_outgoingentry")
                keys = set(request.POST.getlist("groups"))
                if not 1 <= len(keys) <= 60:
                    raise ValidationError("Select up to one page of single-row groups.")
                with transaction.atomic():
                    lock_preview()
                    selected = OutgoingHistoryRow.objects.filter(present=True, group_key__in=keys)
                    singles = list(selected.values("group_key").annotate(n=Count("pk"), row=Min("pk")))
                    if len(singles) != len(keys) or any(g["n"] != 1 for g in singles):
                        raise ValidationError(
                            "A selected group contains multiple rows. Open the group to review it."
                        )
                    for g in singles:
                        post_group(g["group_key"], [g["row"]], request.POST.get("revision"), request.user)
                messages.success(request, f"{len(singles)} single-row groups posted.")
            else:
                if "workbook" not in request.FILES:
                    raise ValidationError("Select Inventory Main.xlsx.")
                refresh(request.FILES["workbook"])
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        return redirect("outgoing-history")
    rows = OutgoingHistoryRow.objects.filter(present=True)
    total = rows.count()
    posted = rows.filter(line__isnull=False).count()
    sheet = request.GET.get("sheet")
    if sheet in SHEETS:
        rows = rows.filter(sheet=sheet)
    status = request.GET.get("status", "open")
    if status in ("open", "issues", "groups", "singles"):
        rows = rows.filter(line=None)
    if status == "issues":
        items = item_index()
        ids = [r.pk for r in rows.iterator(chunk_size=500) if classify(r, items)["issues"]]
        rows = rows.filter(pk__in=ids)
    if q := request.GET.get("q", "").strip():
        rows = rows.filter(**{"original__ITEM NO__icontains": q})
    groups = (
        rows.values("group_key", "sheet")
        .annotate(first=Min("row_number"), count=Count("pk"))
        .order_by("sheet", "first")
    )
    if status in ("groups", "singles"):
        groups = groups.filter(count__gt=1) if status == "groups" else groups.filter(count=1)
    group_page = Paginator(groups, 60).get_page(request.GET.get("page"))
    keys = {(g["sheet"], g["first"]) for g in group_page}
    first_rows = OutgoingHistoryRow.objects.filter(
        present=True, group_key__in=[g["group_key"] for g in group_page], row_number__in=[n for _, n in keys]
    )
    first_by_key = {(r.sheet, r.row_number): r.original for r in first_rows}
    for group_info in group_page:
        raw = first_by_key.get((group_info["sheet"], group_info["first"]), {})
        group_info.update(
            day=raw.get("ORDER DATE"),
            customer=raw.get("NAME"),
            channel=raw.get("ORDER TYPE"),
            code=raw.get("ITEM NO"),
        )
    return page(
        request,
        "history",
        "Outgoing Excel history",
        page=group_page,
        preview=OutgoingPreview.objects.first(),
        sheets=SHEETS,
        total=total,
        posted=posted,
        stale=OutgoingHistoryRow.objects.filter(present=False, line__isnull=False).order_by(
            "sheet", "row_number"
        ),
    )


@permission_required("store.view_outgoinghistoryrow", raise_exception=True)
@require_http_methods(["GET", "POST"])
def group(request, key):
    preview = get_object_or_404(OutgoingPreview, pk=1)
    if request.method == "POST":
        require(request, "change_outgoinghistoryrow")
        try:
            with transaction.atomic():
                lock_preview()
                if str(OutgoingPreview.objects.get(pk=1).revision) != request.POST.get("revision"):
                    raise ValidationError("The Excel preview changed. Refresh the group.")
                if request.POST.get("action") == "withdraw":
                    require(request, "add_outgoingentry")
                    row = get_object_or_404(OutgoingHistoryRow, pk=request.POST.get("row"), group_key=key)
                    withdraw_removed(row, request.user, request.POST.get("reason", ""))
                elif request.POST.get("action") == "review":
                    row = get_object_or_404(
                        OutgoingHistoryRow.objects.select_for_update(),
                        pk=request.POST.get("row"),
                        group_key=key,
                        present=True,
                        line=None,
                    )
                    old_withdrawals = row.review.get("withdrawn_entries")
                    row.review = {
                        k: request.POST[k].strip()
                        for k in ("reason", "code", "date", "kind")
                        if request.POST.get(k)
                    }
                    if old_withdrawals:
                        row.review["withdrawn_entries"] = old_withdrawals
                    if row.review.get("kind") not in (None, "sample", "correction"):
                        raise ValidationError("Choose Free sample or Stock correction.")
                    row.save(update_fields=["review"])
                    OutgoingPreview.objects.filter(pk=1).update(revision=uuid4())
                else:
                    require(request, "add_outgoingentry")
                    post_group(
                        key,
                        request.POST.getlist("rows"),
                        request.POST.get("revision"),
                        request.user,
                        request.POST.get("action") == "split",
                        historical_order(request.POST.get("order")),
                    )
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        return redirect("outgoing-group", key=key)
    rows = OutgoingHistoryRow.objects.filter(group_key=key).select_related("line").order_by("row_number")
    items = item_index(rows)
    return page(
        request, "group", "Review Excel rows", entries=[classify(row, items) for row in rows], preview=preview
    )


@permission_required("store.view_outgoinghistoryrow", raise_exception=True)
@require_safe
def comparison(request):
    preview = get_object_or_404(OutgoingPreview, pk=1)
    diffs, months, pending = reconcile(preview)
    return page(
        request,
        "reconcile",
        "Reconcile outgoing by Item No.",
        months=months,
        pending=pending,
        count=len(diffs),
        page=Paginator([r for r in diffs if request.GET.get("q", "").upper() in r[0]], 75).get_page(
            request.GET.get("page")
        ),
    )
