from uuid import uuid4

from django import forms
from django.contrib import admin
from django.contrib.auth.decorators import permission_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_safe

from store.models import InventoryItem, StockMovement


class CorrectionForm(forms.Form):
    effective_date = forms.DateField(initial=timezone.localdate, widget=forms.DateInput(attrs={"type": "date"}))
    reason = forms.CharField(max_length=240)

    def clean_effective_date(self):
        value = self.cleaned_data["effective_date"]
        if value > timezone.localdate():
            raise ValidationError("Use today or an earlier date.")
        return value


class MovementForm(CorrectionForm):
    item_no = forms.CharField(max_length=64)
    quantity_change = forms.IntegerField(min_value=-2147483647, max_value=2147483647)
    key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)

    def clean_quantity_change(self):
        value = self.cleaned_data["quantity_change"]
        if not value:
            raise ValidationError("Enter a positive or negative change.")
        return value


@permission_required("store.view_stockmovement", raise_exception=True)
def outgoing(request):
    form = MovementForm(request.POST if request.method == "POST" else None)
    if request.method == "POST":
        if not request.user.has_perm("store.add_stockmovement"):
            raise PermissionDenied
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
                    return redirect("admin-outgoing")
                form.add_error(None, "This form was already saved with different details.")
    return movement_list(request, form=form)


@require_safe
@permission_required("store.view_stockmovement", raise_exception=True)
def stock_history(request):
    return movement_list(request)


def legacy_movement_page(request):
    # Already-open correction forms can still submit with their original retry key.
    name = "admin-outgoing" if request.method == "POST" else "admin-stock-history"
    return redirect(reverse(name, query=request.GET), preserve_request=True)


def movement_list(request, *, form=None):
    rows = StockMovement.objects.select_related("item", "staff", "receipt_line__receipt").order_by(
        "-effective_date", "-pk"
    )
    if form is not None:
        rows = rows.filter(kind="correction")
    q = request.GET.get("q", "").strip()
    if q:
        rows = rows.filter(item__item_no__icontains=q)
    return TemplateResponse(
        request,
        "admin/reports/movements.html",
        {
            **admin.site.each_context(request),
            "title": "Outgoing · Stock corrections" if form is not None else "Stock history",
            "form": form,
            "page": Paginator(rows, 75).get_page(request.GET.get("page")),
            "q": q,
        },
    )
