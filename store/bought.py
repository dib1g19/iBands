"""Supplier deliveries are recorded in the ledger. Checkout is still on temporary stock."""

from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from store.models import (
    PurchaseOrder,
    PurchaseReceipt,
    PurchaseReceiptLine,
    StockMovement,
)

CENT = Decimal("0.01")


def allocated_costs(lines, total_paid):
    """Allocate cents by largest remainder; line PK breaks ties consistently."""
    if total_paid is None or any(line.unit_cost is None for line in lines):
        return {}
    weights = {line.pk: line.goods_value for line in lines}
    goods = sum(weights.values())
    if not goods:
        if total_paid:
            raise ValidationError("A positive euro total needs at least one priced item.")
        return dict.fromkeys(weights, Decimal("0.00"))
    exact = {key: value * total_paid / goods for key, value in weights.items()}
    rounded = {key: value.quantize(CENT, rounding=ROUND_DOWN) for key, value in exact.items()}
    remaining = int((total_paid - sum(rounded.values())) / CENT)
    for key in sorted(weights, key=lambda k: (rounded[k] - exact[k], k))[:remaining]:
        rounded[key] += CENT
    return rounded


def received_quantities(order):
    return dict(
        PurchaseReceiptLine.objects.filter(receipt__order=order, receipt__reversed_at=None)
        .values_list("order_line_id")
        .annotate(total=Sum("quantity"))
    )


def create_delivery(order, date, staff, notes, key, quantities, lines):
    receipt = PurchaseReceipt.objects.create(
        order=order, received_on=date, staff=staff, notes=notes, request_key=key
    )
    parts = PurchaseReceiptLine.objects.bulk_create(
        [PurchaseReceiptLine(receipt=receipt, order_line_id=pk, quantity=q) for pk, q in quantities.items()]
    )
    StockMovement.objects.bulk_create(
        [
            StockMovement(
                item_id=lines[p.order_line_id].inventory_item_id,
                kind="receipt",
                delta=p.quantity,
                receipt_line=p,
                reference=uuid4(),
                reason=f"Delivery · {order.reference}",
                staff=staff,
                effective_date=date,
            )
            for p in parts
        ]
    )
    return receipt


@transaction.atomic
def receive(order_id, date, staff, notes, key, quantities):
    order = PurchaseOrder.objects.select_for_update().get(pk=order_id)
    existing = PurchaseReceipt.objects.filter(request_key=key).first()
    if existing:
        if (
            existing.order_id != order_id
            or existing.received_on != date
            or existing.notes != notes
            or dict(existing.lines.values_list("order_line_id", "quantity")) != quantities
        ):
            raise ValidationError("This delivery form was already saved with different details.")
        return existing
    if order.history_group:
        raise ValidationError("Deliveries from Excel are managed through the workbook preview.")
    if date < order.order_date or date > timezone.localdate():
        raise ValidationError("Use a receive date between the order date and today.")
    lines = order.lines.in_bulk()
    previous = received_quantities(order)
    if not quantities:
        raise ValidationError("Enter at least one received quantity.")
    for pk, q in quantities.items():
        if pk not in lines or type(q) is not int or q <= 0 or q > lines[pk].quantity - previous.get(pk, 0):
            raise ValidationError(
                "A received quantity exceeds the outstanding quantity or belongs to another order."
            )
    return create_delivery(order, date, staff, notes, key, quantities, lines)


def reverse_movements(movements, staff, date, reason):
    StockMovement.objects.bulk_create(
        [
            StockMovement(
                item_id=m.item_id,
                kind="correction",
                delta=-m.delta,
                staff=staff,
                reason=reason,
                reference=uuid4(),
                reversal_of=m,
                effective_date=date or m.effective_date,
            )
            for m in movements
        ]
    )


@transaction.atomic
def reverse_receipt(order_id, receipt_id, staff, reason, date):
    order = PurchaseOrder.objects.select_for_update().get(pk=order_id)
    receipt = order.receipts.get(pk=receipt_id)
    if order.history_group or not reason.strip() or date < receipt.received_on or date > timezone.localdate():
        raise ValidationError("A manual receipt reversal needs a reason and a valid effective date.")
    if not receipt.reversed_at:
        reverse_movements(StockMovement.objects.filter(receipt_line__receipt=receipt), staff, date, reason.strip())
        receipt.reversed_at = timezone.now()
        receipt.save(update_fields=["reversed_at"])
    return receipt


def imported_net(row):
    raw = row.original
    try:
        if raw["unit_cost"] is None or (raw["factor"] is None and Decimal(raw["unit_cost"]) != 0):
            return None
        amount = Decimal(raw["net_eur"]) if raw["net_eur"] is not None else None
        return amount if amount is not None and amount.is_finite() else None
    except InvalidOperation:
        return None


def order_costs(lines, order):
    if not order.history_group:
        return allocated_costs(lines, order.total_paid_eur)
    # Excel's recorded euro results are authoritative, including old BGN-formatted cells.
    weights = {line.pk: imported_net(line.history_row) for line in lines}
    if not weights or any(value is None for value in weights.values()):
        return {
            key: value.quantize(CENT, rounding=ROUND_HALF_UP)
            for key, value in weights.items()
            if value is not None
        }
    rounded = {key: value.quantize(CENT, rounding=ROUND_DOWN) for key, value in weights.items()}
    cents = int((order.total_paid_eur - sum(rounded.values())) / CENT)
    for key in sorted(weights, key=lambda k: (rounded[k] - weights[k], k))[:cents]:
        rounded[key] += CENT
    return rounded
