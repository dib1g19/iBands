"""Read the two named Excel tables. Only explicit posting writes purchasing history."""

import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import Sum
from django.utils import timezone
from openpyxl import load_workbook

from store.bought import CENT, create_delivery, imported_net, reverse_movements
from store.inventory_import import MAX_FILE_MB, table_bounds
from store.models import (
    BoughtHistoryRow,
    BoughtPreview,
    InventoryItem,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReceiptLine,
    StockMovement,
    Supplier,
)

HEADERS = (
    "ORDER DATE",
    "RECEIVE DATE",
    "ORDER TYPE",
    "ITEM NO",
    "MAKE",
    "TYPE",
    "COLOR",
    "SIZE",
    "COST",
    "QTY",
    "TOTAL COST",
    "CONVERT",
    "NET COST",
    "NOTES",
)
FIELDS = (
    "ordered",
    "received",
    "label",
    "item_no",
    "make",
    "type",
    "color",
    "size",
    "unit_cost",
    "quantity",
    "total",
    "factor",
    "net_eur",
    "notes",
)


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def lock_history():
    with connection.cursor() as c:
        c.execute("SELECT pg_advisory_xact_lock(hashtext('store.bought_history'))")


def raw_value(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value) if value is not None and value != "" else None


def number(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def integer(value):
    d = number(value)
    return int(d) if d is not None and d == d.to_integral_value() and abs(d) <= 2147483647 else None


def read_bought(workbook):
    size = workbook.size if hasattr(workbook, "size") else Path(workbook).stat().st_size
    if size > MAX_FILE_MB * 1024**2:
        raise ValidationError(f"Upload an .xlsx workbook under {MAX_FILE_MB} MB.")
    try:
        with ZipFile(workbook) as archive:
            if sum(e.file_size for e in archive.infolist()) > 256 * 1024**2:
                raise ValidationError("The workbook is too large to expand.")
            book = load_workbook(workbook, read_only=True, data_only=True, keep_links=False)
            try:
                sheet = book["Bought Report"]
                left, top, bottom = table_bounds(archive, sheet, "BoughtReport", len(HEADERS))
                rows = sheet.iter_rows(min_row=top, max_row=bottom, min_col=left, max_col=left + len(HEADERS) - 1)
                if tuple(cell.value for cell in next(rows)) != HEADERS:
                    raise ValidationError("The BoughtReport headers differ from Inventory Main.")
                records, duplicates = [], Counter()
                for n, cells in enumerate(rows, top + 1):
                    raw = {key: raw_value(c.value) for key, c in zip(FIELDS, cells)}
                    if not any(
                        raw[k] is not None
                        for k in ("ordered", "received", "label", "item_no", "unit_cost", "quantity", "notes")
                    ):
                        continue
                    fmt = cells[8].number_format or ""
                    raw["currency"] = (
                        "BGN" if "BGN" in fmt else "EUR" if "€" in fmt else "USD" if "$$" in fmt else ""
                    )
                    # Cosmetic changes to lookup fields must not invalidate prior reviews.
                    identity = digest({k: v for k, v in raw.items() if k not in ("make", "type", "size", "color")})
                    duplicates[identity] += 1
                    records.append((digest([identity, duplicates[identity]]), n, raw))
                sheet = book["Inventory List"]
                left, top, bottom = table_bounds(archive, sheet, minimum_columns=8)
                rows = sheet.iter_rows(
                    min_row=top, max_row=bottom, min_col=left, max_col=left + 7, values_only=True
                )
                header = next(rows)
                if header[1] != "ITEM NO" or header[7] != "BOUGHT":
                    raise ValidationError("The InventoryList table needs ITEM NO and BOUGHT.")
                inventory = {}
                for row in rows:
                    if row[1] is None:
                        continue
                    key = str(row[1]).strip().upper()
                    if key in inventory or integer(row[7]) is None:
                        raise ValidationError(
                            f"Check the Item No. and calculated BOUGHT value for {key} in Excel."
                        )
                    inventory[key] = integer(row[7])
                if not records or not inventory:
                    raise ValidationError("Both workbook tables need data.")
                return records, inventory
            finally:
                book.close()
    except (BadZipFile, KeyError, TypeError, IndexError, ValueError, OSError, EOFError, SyntaxError) as exc:
        raise ValidationError(
            "Could not read the named tables. Use a saved, calculated Inventory Main .xlsx file."
        ) from exc


def refresh_preview(workbook):
    records, inventory = read_bought(workbook)
    filename = Path(getattr(workbook, "name", workbook)).name
    with transaction.atomic():
        lock_history()
        preview, _ = BoughtPreview.objects.update_or_create(
            pk=1,
            defaults={
                "revision": uuid4(),
                "inventory_bought": inventory,
                "filename": filename,
            },
        )
        items = {
            n.upper(): pk
            for n, pk in InventoryItem.objects.filter(historical_only=False).values_list("item_no", "pk")
        }
        existing = {r.source_key: r for r in BoughtHistoryRow.objects.all()}
        inserts, updates = [], []
        for key, n, raw in records:
            row = existing.pop(key, None)
            code = (raw["item_no"] or "").strip().upper()
            item_id = items.get(code) if code in inventory else None
            if row is None:
                inserts.append(
                    BoughtHistoryRow(source_key=key, row_number=n, original=raw, inventory_item_id=item_id)
                )
            else:
                if row.review.get("item_confirmed"):
                    item_id = row.inventory_item_id
                if (row.row_number, row.original, row.present, row.inventory_item_id) != (n, raw, True, item_id):
                    row.row_number, row.original, row.present, row.inventory_item_id = n, raw, True, item_id
                    updates.append(row)
        BoughtHistoryRow.objects.bulk_create(inserts, batch_size=250)
        BoughtHistoryRow.objects.bulk_update(
            updates, ["row_number", "original", "present", "inventory_item"], batch_size=250
        )
        BoughtHistoryRow.objects.filter(pk__in=[r.pk for r in existing.values() if r.present]).update(
            present=False
        )
        return preview


def iso_date(value):
    try:
        return date.fromisoformat(value or "")
    except ValueError:
        return None


def classify(row, dates):
    raw, edits = row.original, row.review
    label = (raw["label"] or "").strip()
    qty = integer(raw["quantity"])
    ordered = iso_date(edits.get("ordered") or raw["ordered"])
    received = iso_date(edits.get("received") or raw["received"])
    correction = edits.get("kind") == "correction" or (
        not edits.get("kind") and label.casefold() in ("connectors", "protector")
    )
    ref = edits.get("reference") or label
    currency = edits.get("currency") or raw["currency"]
    issues = []
    if not row.inventory_item_id:
        issues.append("Choose the current or retired Item No.")
    if qty is None:
        issues.append("Check the original quantity in Excel.")
    if not received or received > timezone.localdate():
        issues.append("Confirm the effective receive date.")
    if correction and raw["notes"] and not edits.get("kind"):
        issues.append("Check the adjustment note and confirm Stock correction to use its signed whole quantity.")
    if not correction:
        if not ordered or (received and received < ordered):
            issues.append("Confirm order and receive dates.")
        if not edits.get("reference") and (
            not re.fullmatch(r"ali\s*baba\s+(?:[a-z]+\s+)?\d+", label, re.I) or len(dates[label]) != 1
        ):
            issues.append("Confirm the supplier order reference.")
        if len(ref) > 180:
            issues.append("Choose an order reference of 180 characters or fewer.")
        if qty is not None and qty < 0:
            issues.append("Confirm whether this is a stock correction.")
        if currency not in ("USD", "BGN", "EUR"):
            issues.append("Confirm the purchase currency.")
        for k in ("unit_cost", "factor", "net_eur"):
            value = number(raw[k])
            if raw[k] is not None and (
                value is None or value < 0 or value >= 10 ** (10 if k == "unit_cost" else 14)
            ):
                issues.append("Check the original cost figures in Excel.")
                break
    return dict(
        row=row,
        qty=qty,
        ordered=ordered,
        received=received,
        ref=ref,
        currency=currency,
        correction=correction,
        issues=issues,
    )


def history_plan():
    rows = list(
        BoughtHistoryRow.objects.filter(present=True)
        .select_related("inventory_item", "correction")
        .order_by("row_number")
    )
    dates = defaultdict(set)
    for row in rows:
        dates[(row.original["label"] or "").strip()].add(row.original["ordered"])
    entries = [classify(row, dates) for row in rows]
    groups = defaultdict(list)
    for e in entries:
        if e["ref"] and not e["correction"]:
            groups[e["ref"]].append(e)
    for ref, group in groups.items():
        if len({(e["ordered"], e["currency"]) for e in group}) != 1:
            for e in group:
                e["issues"].append("Confirm distinct order references for different dates or currencies.")
        if not any(e["issues"] for e in group):
            amounts = [imported_net(e["row"]) for e in group]
            if None not in amounts and sum(amounts).quantize(CENT, rounding=ROUND_HALF_UP) >= 10**14:
                for e in group:
                    e["issues"].append("Check the euro total for this order in Excel.")
    return entries, groups


def group_digest(group):
    return digest(sorted((e["row"].source_key, e["row"].inventory_item_id, e["row"].review) for e in group))


def ready_groups(groups):
    return {ref: group_digest(group) for ref, group in groups.items() if not any(e["issues"] for e in group)}


def apply_group(ref, group, staff, signature):
    sample = group[0]
    net = [imported_net(e["row"]) for e in group]
    total = sum(net).quantize(CENT, rounding=ROUND_HALF_UP) if None not in net else None
    label = (sample["row"].original["label"] or "").strip()
    named = re.fullmatch(r"ali\s*baba\s+([A-Za-z]+)(?:\s+\d+)?", label, re.I)
    supplier_name = named[1] if named else None
    if re.fullmatch(r"ali\s*baba\s+(?:[1-9]|10|11)", label, re.I):
        supplier_name = "Coolyep"
    supplier = Supplier.objects.get_or_create(name=supplier_name)[0] if supplier_name else None
    marketplace = (
        "Alibaba"
        if re.match(r"ali\s*baba", label, re.I)
        else "AliExpress"
        if label.casefold() == "ali express"
        else ""
    )
    order = PurchaseOrder.objects.create(
        reference=ref,
        supplier=supplier,
        order_date=sample["ordered"],
        marketplace=marketplace,
        currency=sample["currency"],
        total_paid_eur=total,
        history_group=ref,
        history_digest=signature,
    )
    lines = PurchaseOrderLine.objects.bulk_create(
        [
            PurchaseOrderLine(
                order=order,
                history_row=e["row"],
                inventory_item_id=e["row"].inventory_item_id,
                quantity=e["qty"],
                unit_cost=number(e["row"].original["unit_cost"]),
                notes=e["row"].original["notes"] or "",
            )
            for e in group
        ]
    )
    by_date = defaultdict(dict)
    for e, line in zip(group, lines):
        if line.quantity:
            by_date[e["received"]][line.pk] = line.quantity
    indexed = {line.pk: line for line in lines}
    for day, quantities in sorted(by_date.items()):
        create_delivery(order, day, staff, "Excel Bought Report", uuid4(), quantities, indexed)
    return order


@transaction.atomic
def post_preview(revision, staff):
    lock_history()
    preview = BoughtPreview.objects.get(pk=1)
    if str(preview.revision) != str(revision):
        raise ValidationError("The preview changed. Check the latest rows before posting.")
    entries, groups = history_plan()
    current = {
        o.history_group: o for o in PurchaseOrder.objects.filter(superseded=False).exclude(history_group="")
    }
    ready = ready_groups(groups)
    for ref, order in current.items():
        if ready.get(ref) == order.history_digest:
            continue
        reason = "Replaced by reviewed Excel purchase history"
        reverse_movements(StockMovement.objects.filter(receipt_line__receipt__order=order), staff, None, reason)
        order.receipts.update(reversed_at=timezone.now())
        order.superseded = True
        order.save(update_fields=["superseded"])
    for ref, signature in ready.items():
        if ref not in current or current[ref].history_digest != signature:
            apply_group(ref, groups[ref], staff, signature)
    adjustments = {e["row"].pk: e for e in entries if e["correction"] and not e["issues"] and e["qty"]}
    for row in BoughtHistoryRow.objects.exclude(correction=None).select_related("correction"):
        e = adjustments.get(row.pk)
        old = row.correction
        if e and (e["row"].inventory_item_id, e["qty"], e["received"]) == (
            old.item_id,
            old.delta,
            old.effective_date,
        ):
            del adjustments[row.pk]
        else:
            reverse_movements([old], staff, None, "Replaced Excel stock correction")
            row.correction = None
            row.save(update_fields=["correction"])
    for e in adjustments.values():
        row = e["row"]
        row.correction = StockMovement.objects.create(
            item_id=row.inventory_item_id,
            delta=e["qty"],
            kind="correction",
            effective_date=e["received"],
            staff=staff,
            reference=uuid4(),
            reason=f"Excel row {row.row_number} · {row.original['label'] or 'Correction'}"[:240],
        )
        row.save(update_fields=["correction"])
    return len(ready)


def reconciliation(preview, entries):
    totals = defaultdict(lambda: [0, 0, 0, 0])
    # Workbook BOUGHT follows the original code. Explicit aliases redirect its quantity to the confirmed item.
    for code, quantity in preview.inventory_bought.items():
        totals[code][0] = quantity
    for e in entries:
        row, q = e["row"], e["qty"] or 0
        source = (row.original["item_no"] or "(missing)").strip().upper()
        dest = row.inventory_item.item_no.upper() if row.inventory_item_id else source
        if source not in preview.inventory_bought:
            totals[dest][0] += q
        elif dest != source:
            totals[source][0] -= q
            totals[dest][0] += q
    posted = (
        PurchaseReceiptLine.objects.filter(receipt__reversed_at=None)
        .values_list("order_line__inventory_item__item_no", "receipt__order__history_group")
        .annotate(total=Sum("quantity"))
    )
    for code, group, q in posted:
        totals[code.upper()][1 if group else 3] += q
    for code, q in BoughtHistoryRow.objects.exclude(correction=None).values_list(
        "correction__item__item_no", "correction__delta"
    ):
        totals[code.upper()][2] += q
    return [(code, *v, v[0] - v[1] - v[2]) for code, v in sorted(totals.items())]
