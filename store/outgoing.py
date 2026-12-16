"""Outgoing transactions and their physical stock movements."""

from collections import Counter
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from uuid import NAMESPACE_URL, uuid4, uuid5

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from store.bought import CENT
from store.bought_import import digest
from store.models import (
    InventoryItem,
    OrderStockAllocation,
    OutgoingEntry,
    StockMovement,
)


def cutover():
    value = settings.OUTGOING_CUTOVER_AT
    if not value:
        return None
    at = datetime.fromisoformat(value)
    if timezone.is_naive(at):
        raise ImproperlyConfigured("OUTGOING_CUTOVER_AT requires a UTC offset.")
    return at


def live():
    at = cutover()
    return bool(at and timezone.now() >= at)


def money(amount):
    return Decimal(amount).quantize(CENT, rounding=ROUND_HALF_UP)


def totals(entry):
    lines = list(entry.lines.all())
    goods = sum((line.goods for line in lines), Decimal(0))
    fee = sum((line.fee for line in lines), Decimal(0))
    return dict(
        goods=goods, fee=fee, delivery=entry.delivery_expense, net=goods - fee - entry.delivery_expense
    )


def available(ids, *, lock=False, exclude_order=None):
    ids = set(ids)
    if lock:
        list(
            InventoryItem.objects.select_for_update()
            .filter(pk__in=ids)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
    balance = Counter(
        dict(StockMovement.objects.filter(item_id__in=ids).values_list("item_id").annotate(Sum("delta")))
    )
    holds = OrderStockAllocation.objects.filter(item_id__in=ids)
    if exclude_order:
        holds = holds.exclude(order_id=exclude_order)
    balance.subtract(dict(holds.values_list("item_id").annotate(Sum("quantity"))))
    return balance


def validate_reopening(order):
    entry = OutgoingEntry.objects.filter(order=order, canceled=True).first()
    if not entry:
        return
    releases = StockMovement.objects.filter(
        outgoing_line__entry=entry, delta__gt=0, reversal_of__isnull=False, reversal__isnull=True
    )
    demand = dict(releases.values_list("item_id").annotate(Sum("delta")))
    balance = available(demand, exclude_order=order.pk)
    if any(n > balance[i] for i, n in demand.items()):
        raise ValidationError({"order_status": "Insufficient stock to reopen this order."})


def check_available(demand, exclude_order=None):
    balances = available(demand, lock=True, exclude_order=exclude_order)
    for item_id, qty in demand.items():
        if qty > 0 and qty > balances[item_id]:
            item = InventoryItem.objects.get(pk=item_id)
            raise ValidationError(f"Insufficient stock for {item.item_no}. Available: {balances[item_id]}.")


def movement(line, item_id, delta, staff, date=None, reason=None, reversal=None):
    entry = line.entry
    return StockMovement.objects.create(
        item_id=item_id,
        outgoing_line=line,
        delta=delta,
        kind="correction" if reversal else ("sale" if entry.kind == "return" else entry.kind),
        staff=staff,
        effective_date=date or entry.effective_date,
        reason=(reason or entry.notes or str(entry))[:240],
        reference=uuid4(),
        reversal_of=reversal,
    )


@transaction.atomic
def record_entry(kind, fields, rows, key, staff, original=None):
    signature = digest(
        [
            kind,
            {k: str(v) for k, v in sorted(fields.items())},
            [[item.pk if item else None, qty, str(price)] for item, qty, price in rows],
            original.pk if original else None,
            staff.pk,
        ]
    )
    if original:
        original = OutgoingEntry.objects.select_for_update().get(pk=original.pk)
    if fields["effective_date"] > timezone.localdate():
        raise ValidationError("Use today or an earlier date.")
    if not rows or kind not in dict(OutgoingEntry.TYPES):
        raise ValidationError("Choose an entry type and add at least one line.")
    entry, created = OutgoingEntry.objects.get_or_create(
        request_key=key,
        defaults={
            **fields,
            "kind": kind,
            "staff": staff,
            "request_digest": signature,
            "original_sale": original,
        },
    )
    if not created:
        if entry.request_digest != signature:
            raise ValidationError("This form was already saved with different details.")
        return entry
    financial = kind in ("sale", "b2b")
    if financial and not entry.channel.strip():
        raise ValidationError("Enter the sales channel.")
    if kind == "b2b" and not entry.customer.strip():
        raise ValidationError("Enter the B2B customer.")
    if kind == "sample" and not (entry.customer.strip() or entry.notes.strip()):
        raise ValidationError("Enter the sample recipient or reason.")
    if kind == "correction" and not entry.notes.strip():
        raise ValidationError("Enter a reason for the stock correction.")
    if not financial and (entry.delivery_expense or entry.fee_percent):
        raise ValidationError("Fees and delivery expenses belong on sales.")
    if not 0 <= entry.fee_percent <= 100 or entry.delivery_expense < 0:
        raise ValidationError("Check the fee percentage and delivery expense.")
    if entry.payment_date and not entry.effective_date <= entry.payment_date <= timezone.localdate():
        raise ValidationError("Check the payment date.")
    if kind == "return" and (
        not original
        or original.kind not in ("sale", "b2b")
        or original.canceled
        or entry.effective_date < original.effective_date
    ):
        raise ValidationError("Choose a current sale and a return date on or after the sale.")
    demand = Counter()
    refund = Decimal(0)
    for item, qty, price in rows:
        if not isinstance(qty, int) or abs(qty) > 2147483647 or (price is not None and price < 0):
            raise ValidationError("Check the quantity and amount.")
        if price is not None and (price >= 10**10 or price * max(1, abs(qty)) >= 10**14):
            raise ValidationError("The amount exceeds the supported range.")
        if kind == "return":
            if qty < 0 or (qty and not item) or not (qty or price):
                raise ValidationError("Enter a refund amount, a sellable quantity returned, or both.")
            refund += price or 0
            if qty:
                demand[item.pk] -= qty
        elif financial and qty == 0:
            if item or not price or not entry.notes.strip():
                raise ValidationError(
                    "For a charge without stock, leave the Item No. empty and provide an amount and reason."
                )
        else:
            if not item or not qty or (kind != "correction" and qty < 0) or (financial and price is None):
                raise ValidationError("Each item needs a valid quantity and sales lines need a unit price.")
            if not financial and price is not None:
                raise ValidationError("Only sales and refunds have prices.")
            demand[item.pk] += -qty if kind == "correction" else qty
    if kind == "return":
        sold = Counter()
        for item_id, delta in StockMovement.objects.filter(outgoing_line__entry=original).values_list(
            "item_id", "delta"
        ):
            sold[item_id] -= delta
        returned = original.returns.exclude(pk=entry.pk)
        for item_id, qty in (
            StockMovement.objects.filter(outgoing_line__entry__in=returned)
            .values_list("item_id")
            .annotate(Sum("delta"))
        ):
            sold[item_id] -= qty
        if any(-qty > sold[item_id] for item_id, qty in demand.items()):
            raise ValidationError("Returned quantity exceeds the quantity sold and still outstanding.")
        previous = returned.aggregate(value=Sum("lines__goods"))["value"] or 0
        if refund > totals(original)["goods"] + previous + (
            original.order.shipping if original.order_id else 0
        ):
            raise ValidationError("Refund exceeds the unrefunded sale amount.")
    if live():
        check_available(demand)
    for item, qty, price in rows:
        goods = -money(price or 0) if kind == "return" else money((price or 0) * (qty or 1))
        fee = goods - money(goods * (1 - entry.fee_percent / Decimal(100))) if financial else 0
        line = entry.lines.create(
            item=item, quantity=qty, unit_price=price if financial else None, goods=goods, fee=fee
        )
        if qty:
            movement(line, item.pk, qty if kind in ("correction", "return") else -qty, staff)
    return entry


def order_contents(order):
    result = []
    for line in order.order_items.select_related("product"):
        parts = line.packed_components or ({line.packed_item_no: 1} if line.packed_item_no else {})
        result.append((line, {code: units * line.qty for code, units in parts.items()}))
    return result


@transaction.atomic
def hold_order(order):
    from store.inventory import UnavailableSelection
    from store.models import Order

    Order.objects.select_for_update().only("pk").get(pk=order.pk)
    packs = order_contents(order)
    codes = {code for _, parts in packs for code in parts}
    items = InventoryItem.objects.in_bulk(codes, field_name="item_no")
    if codes - items.keys():
        raise UnavailableSelection("A packing Item No. is missing from inventory.")
    demand = Counter()
    for _, parts in packs:
        for code, units in parts.items():
            demand[items[code].pk] += units
    old = dict(order.stock_allocations.values_list("item_id", "quantity"))
    try:
        check_available({**dict.fromkeys(old, 0), **demand}, order.pk)
    except ValidationError as exc:
        raise UnavailableSelection(exc.messages[0]) from exc
    if old != demand:
        order.stock_allocations.all().delete()
        OrderStockAllocation.objects.bulk_create(
            [OrderStockAllocation(order=order, item_id=i, quantity=q) for i, q in demand.items()]
        )
    return packs, items


@transaction.atomic
def sync_order(order, previous):
    from store.views import econt_item_prices

    confirmed = order.order_status in ("received", "ready", "shipped", "completed")
    if not confirmed and order.order_status != "canceled":
        return
    entry = OutgoingEntry.objects.select_for_update().filter(order=order).first()
    if not entry:
        if not confirmed or previous not in ("initiated", "shipping_review", "awaiting_card_payment"):
            return
        packs, items = hold_order(order)
        amounts = econt_item_prices(order)
        address = order.address
        entry = OutgoingEntry.objects.create(
            kind="sale",
            effective_date=timezone.localdate(),
            order=order,
            customer=address.name if address else "",
            phone=address.phone if address else "",
            channel="Website",
            delivery_method=order.shipping_service or "",
            payment_method=order.payment_method or "",
            payment_date=timezone.localdate() if order.payment_status == "paid" else None,
            request_key=uuid5(NAMESPACE_URL, f"ibands/website-sale/{order.pk}"),
        )
        for order_line, parts in packs:
            line = entry.lines.create(
                order_line=order_line,
                quantity=order_line.qty,
                unit_price=order_line.price,
                item=items.get(order_line.packed_item_no),
                goods=amounts[order_line.pk],
                needs_packing=not parts,
            )
            for code, qty in parts.items():
                movement(line, items[code].pk, -qty, None)
        order.stock_allocations.all().delete()
    elif entry.lines.filter(source__isnull=False).exists():
        # Excel owns transactions before the cutoff, including historical links confirmed by staff.
        return
    elif order.order_status == "canceled" and not entry.canceled and not entry.handed_over:
        originals = (
            StockMovement.objects.filter(outgoing_line__entry=entry, delta__lt=0, reversal__isnull=True)
            .select_related("outgoing_line__entry")
            .order_by("pk")
        )
        balances = (
            StockMovement.objects.filter(
                Q(outgoing_line__entry=entry) | Q(outgoing_line__entry__original_sale=entry)
            )
            .values_list("item_id")
            .annotate(Sum("delta"))
        )
        outstanding = {item_id: -delta for item_id, delta in balances}
        for m in originals:
            remaining = min(-m.delta, outstanding.get(m.item_id, 0))
            if remaining > 0:
                movement(
                    m.outgoing_line,
                    m.item_id,
                    remaining,
                    None,
                    timezone.localdate(),
                    "Website order canceled",
                    m,
                )
                outstanding[m.item_id] -= remaining
        entry.canceled = True
    elif confirmed and entry.canceled:
        releases = StockMovement.objects.filter(
            outgoing_line__entry=entry, delta__gt=0, reversal_of__isnull=False, reversal__isnull=True
        ).select_related("outgoing_line__entry")
        demand = Counter()
        for m in releases:
            demand[m.item_id] += m.delta
        check_available(demand, order.pk)
        for m in releases:
            movement(
                m.outgoing_line, m.item_id, -m.delta, None, timezone.localdate(), "Website order reopened", m
            )
        order.stock_allocations.all().delete()
        entry.canceled = False
    if order.order_status in ("shipped", "completed"):
        entry.handed_over = True
    entry.save(update_fields=["handed_over", "canceled"])


@transaction.atomic
def finish_packing(entry_id, line_id, rows, staff):
    entry = OutgoingEntry.objects.select_for_update().get(pk=entry_id)
    line = entry.lines.get(pk=line_id)
    if not entry.order_id or entry.canceled or not rows:
        raise ValidationError("Select the contents of an active website sale.")
    demand = Counter()
    for item, qty in rows:
        if not item or qty <= 0:
            raise ValidationError("Enter positive quantities for the packed items.")
        demand[item.pk] += qty
    if not line.needs_packing:
        saved = Counter()
        for i, d in line.movements.filter(reversal_of=None).values_list("item_id", "delta"):
            saved[i] -= d
        if saved != demand:
            raise ValidationError("The contents were already recorded for this line.")
        return
    if live():
        check_available(demand)
    for i, qty in demand.items():
        movement(line, i, -qty, staff, timezone.localdate(), "Staff confirmed packed contents")
    line.needs_packing = False
    line.save(update_fields=["needs_packing"])
