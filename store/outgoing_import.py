"""Review the workbook before writing any outgoing transaction."""

import re
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5
from zipfile import BadZipFile, ZipFile

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import Sum
from django.db.models.functions import Upper
from django.utils import timezone
from openpyxl import load_workbook

from store.bought_import import digest, integer, number, raw_value
from store.inventory_import import MAX_FILE_MB, table_bounds
from store.models import (
    InventoryItem,
    OutgoingEntry,
    OutgoingHistoryRow,
    OutgoingPreview,
    StockMovement,
)
from store.outgoing import cutover, money, movement

SHEETS = {"Sales Report": "SalesReport", "B2B Report": "B2BReport", "Free Sample Report": "FreeSampleReport"}
STOCK = ["STOCK", "BOUGHT", "SOLD", "B2B", "FREE"]
FINANCIAL = ["ITEM COST", "QTY", "TOTAL COST", "PAYMENT DATE", "NOTES"]
BASE = ["ORDER DATE", "NAME", "ORDER TYPE", "ITEM NO", "QTY"]


def source_identity(name, raw):
    numbers = {
        "ITEM COST",
        "QTY",
        "TAX",
        "TOTAL COST",
        "DELIVERY",
        "NET COST",
        "ITEM COST BGN",
        "TOTAL COST BGN",
        "DELIVERY BGN",
        "NET COST BGN",
    }
    values = {}
    for key, value in raw.items():
        if key in ("MAKE", "TYPE", "COLOR", "SIZE"):
            continue
        if key in numbers and number(value) is not None:
            value = format(number(value), ".14g")
            value = str(Decimal(value).normalize())
        values[key] = value
    return digest([name, values])


def read_book(path):
    if (path.size if hasattr(path, "size") else Path(path).stat().st_size) > MAX_FILE_MB * 1024**2:
        raise ValidationError("Upload an Inventory Main workbook under 32 MB.")
    records, inventory = [], {}
    with ZipFile(path) as archive:
        if sum(x.file_size for x in archive.infolist()) > 256 * 1024**2:
            raise ValidationError("This workbook is too large to expand.")
        book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
        try:
            for name, table in {**SHEETS, "Inventory List": "InventoryList"}.items():
                sheet = book[name]
                left, top, right, bottom = table_bounds(archive, sheet, table, 5, include_right=True)
                rows = sheet.iter_rows(
                    min_col=left, max_col=right, min_row=top, max_row=bottom, values_only=True
                )
                header = [str(v or "").upper().strip() for v in next(rows)]
                required = set(["ITEM NO", *STOCK] if name == "Inventory List" else BASE)
                if name in ("Sales Report", "B2B Report"):
                    required.update(FINANCIAL + ["SEND TYPE", "PHONE"])
                if name == "Sales Report":
                    required.update(["NET COST", "DELIVERY", "TAX"])
                if required - set(header):
                    raise ValidationError(f"{name} is missing {', '.join(sorted(required - set(header)))}.")
                occurrences = Counter()
                for n, values in enumerate(rows, top + 1):
                    raw = {h: raw_value(v) for h, v in zip(header, values) if h}
                    code = (raw["ITEM NO"] or "").strip().upper()
                    if name == "Inventory List":
                        if not code:
                            continue
                        quantities = [integer(raw[k]) for k in STOCK]
                        if code in inventory or None in quantities:
                            raise ValidationError(f"Check the saved Inventory List quantities for {code}.")
                        inventory[code] = quantities
                        continue
                    if not any(raw.get(k) is not None for k in [*BASE, "NOTES", "PHONE", "PAYMENT DATE"]):
                        continue
                    identity = source_identity(name, raw)
                    occurrences[identity] += 1
                    key = digest([identity, occurrences[identity]])
                    contact = (raw.get("PHONE") or raw["NAME"] or "").strip().casefold()
                    grouping = [
                        name,
                        raw["ORDER DATE"],
                        contact,
                        (raw["ORDER TYPE"] or "").casefold(),
                        (raw.get("SEND TYPE") or "").casefold(),
                    ]
                    group = (
                        digest(grouping)
                        if contact and raw["ORDER DATE"] and name != "Free Sample Report"
                        else key
                    )
                    records.append((key, name, n, raw, group))
        finally:
            book.close()
    if not records or not inventory:
        raise ValidationError("The workbook needs outgoing rows and inventory quantities.")
    return records, inventory


def lock_preview():
    with connection.cursor() as c:
        c.execute("SELECT pg_advisory_xact_lock(hashtext('store.outgoing_history'))")


def refresh(path):
    try:
        records, inventory = read_book(path)
    except (BadZipFile, KeyError, ValueError, OSError) as exc:
        raise ValidationError(
            "Choose a saved Inventory Main .xlsx file with the three outgoing reports."
        ) from exc
    with transaction.atomic():
        lock_preview()
        known = OutgoingHistoryRow.objects.in_bulk(field_name="source_key")
        added, changed = [], []
        for key, sheet, n, raw, group in records:
            row = known.pop(key, None)
            if row is None:
                added.append(
                    OutgoingHistoryRow(
                        source_key=key, sheet=sheet, row_number=n, original=raw, group_key=group
                    )
                )
            elif not row.present or row.row_number != n or row.original != raw:
                row.present, row.row_number, row.original = True, n, raw
                changed.append(row)
        OutgoingHistoryRow.objects.bulk_create(added, batch_size=250)
        OutgoingHistoryRow.objects.bulk_update(changed, ["row_number", "present", "original"], batch_size=200)
        OutgoingHistoryRow.objects.filter(pk__in=[r.pk for r in known.values() if r.present]).update(
            present=False
        )
        link_recorded_corrections()
        return OutgoingPreview.objects.update_or_create(
            pk=1,
            defaults={
                "filename": Path(getattr(path, "name", str(path))).name,
                "revision": uuid4(),
                "inventory": inventory,
            },
        )[0]


def valid_date(value):
    try:
        return date.fromisoformat(value or "")
    except (TypeError, ValueError):
        return None


def classify(row, items):
    raw = row.original
    code = (row.review.get("code") or raw["ITEM NO"] or "").strip().upper()
    item = items.get(code)
    qty = integer(raw["QTY"])
    day = valid_date(row.review.get("date") or raw["ORDER DATE"])
    label = (raw["ORDER TYPE"] or "").strip().casefold()
    reason = (raw["NAME"] or "").strip().casefold()
    kind = "sale" if row.sheet == "Sales Report" else "b2b"
    if row.sheet == "Free Sample Report":
        kind = (
            "correction"
            if reason.startswith("stock correction")
            or label in ("defect", "use", "fail", "check", "connectors", "protector")
            else "sample"
        )
    issues = []
    if not day or day > timezone.localdate():
        issues.append("Confirm the effective date.")
    if qty is None:
        issues.append("Check the Excel quantity.")
    if qty and not item:
        issues.append("Select the inventory Item No.")
    if (
        row.sheet == "Free Sample Report"
        and kind == "sample"
        and label != "free sample"
        and not row.review.get("reason")
    ):
        issues.append("Confirm the sample or correction and explain it.")
    if row.sheet == "Free Sample Report":
        kind = row.review.get("kind") or kind
    if kind == "sample" and not any((raw.get("NAME"), raw.get("NOTES"), row.review.get("reason"))):
        issues.append("Confirm the sample recipient or reason.")
    financial = row.sheet != "Free Sample Report"
    delivery = number(raw.get("DELIVERY")) or Decimal(0)
    unit = number(raw.get("ITEM COST"))
    gross = unit * qty if unit is not None and qty is not None else Decimal(0)
    after_fee = number(raw.get("TOTAL COST"))
    proceeds = number(raw.get("NET COST")) if row.sheet == "Sales Report" else after_fee
    if financial:
        if (
            len(raw.get("PHONE") or "") > 100
            or len(raw.get("NAME") or "") > 255
            or len(raw.get("ORDER TYPE") or "") > 120
            or len(raw.get("SEND TYPE") or "") > 120
        ):
            issues.append("Shorten the contact or channel field in Excel.")
        if unit is not None and abs(unit) >= 10**10:
            issues.append("The Excel unit price exceeds the supported range.")
        if any(abs(v) >= 10**14 for v in (gross, after_fee or 0, proceeds or 0, delivery)):
            issues.append("Check the amount on this Excel row.")
        if after_fee is None or proceeds is None:
            issues.append("Excel has a missing or invalid amount. Check the source.")
        elif abs(after_fee - delivery - proceeds) > Decimal("0.005"):
            issues.append("Net cost differs from the total less delivery. Check the source.")
        elif (
            not qty
            and (after_fee or proceeds or delivery)
            and not (
                row.review.get("reason")
                or (
                    after_fee == 0
                    and delivery
                    and re.search(r"return|refund|непотър|върна|отказ", raw.get("NOTES") or "", re.IGNORECASE)
                )
            )
        ):
            issues.append("Explain the money-only entry.")
        if qty and unit is None:
            issues.append("Check the unit price in Excel.")
    if not raw.get("ORDER TYPE") and not row.review.get("reason"):
        issues.append("Explain the missing entry type.")
    paid = valid_date(raw.get("PAYMENT DATE"))
    if raw.get("PAYMENT DATE") and not paid and not row.review.get("reason"):
        issues.append("Explain the original payment date.")
    return dict(
        row=row,
        kind=kind,
        item=item,
        qty=qty,
        day=day,
        price=unit,
        goods=gross,
        paid=paid,
        fee=gross - (after_fee or 0) if financial else Decimal(0),
        delivery=delivery if financial else Decimal(0),
        source_delivery=delivery,
        net=proceeds or 0,
        issues=issues,
    )


def item_index(rows=None):
    query = InventoryItem.objects.only("pk", "item_no")
    if rows is not None:
        codes = {(r.review.get("code") or r.original["ITEM NO"] or "").strip().upper() for r in rows}
        query = query.alias(normalized=Upper("item_no")).filter(normalized__in=codes)
    return {i.item_no.upper(): i for i in query}


def correction_ref(e):
    raw = e["row"].original
    return uuid5(
        NAMESPACE_URL,
        f"ibands/FreeSampleReport/Stock Correction/{e['day']}/{raw['ORDER TYPE']}/{raw['ITEM NO']}",
    )


def link_recorded_corrections():
    """Recognize transfers already in the ledger. Refresh never creates a movement."""
    sources = OutgoingHistoryRow.objects.filter(present=True, line=None, sheet="Free Sample Report")
    candidates = defaultdict(list)
    for row in sources:
        name = (row.original.get("NAME") or "").strip().casefold()
        qty = integer(row.original.get("QTY"))
        day = valid_date(row.original.get("ORDER DATE"))
        code = (row.original.get("ITEM NO") or "").strip().upper()
        if name.startswith("stock correction") and qty and day:
            candidates[(day, code, -qty)].append(row)
    existing = defaultdict(list)
    recorded = StockMovement.objects.filter(
        kind="correction",
        reversal__isnull=True,
        reversal_of__isnull=True,
        reason__startswith="Free Sample Report",
        outgoing_line__isnull=False,
        outgoing_line__source__isnull=True,
    ).select_related("item")
    for m in recorded:
        existing[(m.effective_date, m.item.item_no.upper(), m.delta)].append(m)
    links = []
    for key, rows in candidates.items():
        matches = existing.get(key, [])
        if len(rows) == len(matches) == 1:
            row = rows[0]
            m = matches[0]
            if (
                m.reference == correction_ref({"row": row, "day": key[0]})
                or ("row " + str(row.row_number) + " ·") in m.reason
            ):
                row.line_id = m.outgoing_line_id
                links.append(row)
    OutgoingHistoryRow.objects.bulk_update(links, ["line"])


@transaction.atomic
def withdraw_removed(row, staff, reason):
    """Withdraw the old sale together so its money and quantities stay traceable."""
    if row.present or not row.line_id or not reason.strip():
        raise ValidationError("Select a removed, posted row and give a reason.")
    entry = OutgoingEntry.objects.select_for_update().get(pk=row.line.entry_id)
    if entry.order_id or entry.returns.exists():
        raise ValidationError(
            "This sale has a linked order or return. Restore the original Excel row and use an adjustment."
        )
    lines = list(entry.lines.all())
    for line in lines:
        for m in line.movements.filter(reversal__isnull=True):
            movement(line, m.item_id, -m.delta, staff, entry.effective_date, reason, m)
    entry.canceled = True
    entry.save(update_fields=["canceled"])
    for source in OutgoingHistoryRow.objects.filter(line__in=lines):
        source.review = {
            **source.review,
            "withdrawn_entries": [*source.review.get("withdrawn_entries", []), entry.pk],
        }
        source.line = None
        source.save(update_fields=["line", "review"])


@transaction.atomic
def post_group(group, ids, revision, staff, split=False, order=None):
    lock_preview()
    preview = OutgoingPreview.objects.get(pk=1)
    if str(preview.revision) != str(revision):
        raise ValidationError("The workbook changed. Review the refreshed group.")
    rows = list(
        OutgoingHistoryRow.objects.select_for_update()
        .filter(present=True, group_key=group, pk__in=ids)
        .order_by("row_number")
    )
    if not rows or len(rows) != len(set(ids)):
        raise ValidationError("Select current rows from one suggested group.")
    if all(r.line_id for r in rows):
        return
    if any(r.line_id for r in rows):
        raise ValidationError("Some selected rows were already posted. Select only open rows.")
    if OutgoingHistoryRow.objects.filter(present=False, line__isnull=False).exists():
        raise ValidationError("Resolve removed or replaced posted rows before posting new history.")
    items = item_index(rows)
    entries = [classify(r, items) for r in rows]
    if order and (
        split
        and len(rows) > 1
        or OutgoingEntry.objects.filter(order=order).exists()
        or any(
            e["kind"] != "sale" or str(e["row"].original["ORDER TYPE"]).strip().casefold() != "website"
            for e in entries
        )
    ):
        raise ValidationError("Link one historical Website sale to an unused website order.")
    for e in entries:
        if e["issues"]:
            raise ValidationError(f"Row {e['row'].row_number}: {' '.join(e['issues'])}")
        at = cutover()
        if at and e["day"] >= timezone.localtime(at).date():
            raise ValidationError("This date overlaps automatic posting. Review the cutoff.")
    for batch in [[e] for e in entries] if split else [entries]:
        first = batch[0]
        if len({(e["day"], e["kind"], e["paid"]) for e in batch}) > 1:
            raise ValidationError("Selected rows have different dates, types or payments. Split the group.")
        raw = first["row"].original
        entry = None
        for e in batch:
            row = e["row"]
            delta = -(e["qty"] or 0)
            existing = None
            if row.sheet == "Free Sample Report" and e["kind"] == "correction" and delta:
                existing = (
                    StockMovement.objects.select_for_update(of=("self",))
                    .filter(reference=correction_ref(e), reversal__isnull=True)
                    .first()
                )
                if not existing and (raw["NAME"] or "").lower().startswith("stock correction"):
                    candidates = list(
                        StockMovement.objects.select_for_update(of=("self",)).filter(
                            reason__startswith="Free Sample Report",
                            effective_date=e["day"],
                            item=e["item"],
                            delta=delta,
                            reversal__isnull=True,
                            reversal_of__isnull=True,
                        )[:2]
                    )
                    if len(candidates) > 1:
                        raise ValidationError(f"Multiple existing corrections match row {row.row_number}.")
                    existing = next(iter(candidates), None)
                if existing and (
                    existing.item_id != e["item"].pk
                    or existing.delta != delta
                    or existing.effective_date != e["day"]
                ):
                    raise ValidationError(f"Row {row.row_number} conflicts with its existing correction.")
                if existing and existing.outgoing_line_id:
                    if OutgoingHistoryRow.objects.filter(line_id=existing.outgoing_line_id).exists():
                        raise ValidationError(
                            "The original stock correction is already linked to another row."
                        )
                    row.line_id = existing.outgoing_line_id
                    row.save(update_fields=["line"])
                    continue
            if entry is None:
                entry = OutgoingEntry.objects.create(
                    kind=e["kind"],
                    effective_date=e["day"],
                    staff=staff,
                    channel=(raw["ORDER TYPE"] or "") if e["kind"] in ("sale", "b2b") else "",
                    customer=(raw["NAME"] or "") if e["kind"] != "correction" else "",
                    phone=raw.get("PHONE") or "",
                    delivery_method=raw.get("SEND TYPE") or "",
                    payment_date=e["paid"],
                    request_key=uuid4(),
                    order=order,
                    notes=row.review.get("reason")
                    or raw.get("NOTES")
                    or ((raw["ORDER TYPE"] or "") if e["kind"] == "correction" else ""),
                    delivery_expense=sum(x["delivery"] for x in batch),
                )
            line = entry.lines.create(
                item=e["item"],
                quantity=delta if e["kind"] == "correction" else e["qty"],
                unit_price=e["price"],
                goods=e["goods"],
                fee=e["fee"],
                notes=row.review.get("reason") or row.original.get("NOTES") or "",
            )
            if existing:
                existing.outgoing_line = line
                existing.save(update_fields=["outgoing_line"])
            elif delta:
                movement(line, e["item"].pk, delta, staff)
            row.line = line
            row.save(update_fields=["line"])


def reconcile(preview):
    items = item_index()
    expected = preview.inventory
    actual = defaultdict(Counter)
    periods = defaultdict(lambda: [Counter(), Counter()])
    pending = 0
    moved = dict(
        StockMovement.objects.filter(outgoing_line__source__isnull=False)
        .values_list("outgoing_line_id")
        .annotate(Sum("delta"))
    )
    rows = OutgoingHistoryRow.objects.filter(present=True).select_related("line__entry", "line__item")
    for row in rows.iterator(chunk_size=1000):
        e = classify(row, items)
        month = str(e["day"] or "Undated")[:7]
        planned, posted = periods[month]
        for k in ("goods", "fee", "delivery", "net"):
            planned[k] += e["source_delivery"] if k == "delivery" else e[k]
        if not row.line_id:
            pending += 1
            continue
        line = row.line
        if line.item_id:
            actual[line.item.item_no.upper()][row.sheet] -= moved.get(line.pk, 0)
        posted["goods"] += line.goods
        posted["fee"] += line.fee
        # Delivery belongs to the sale, so add it once per entry below.
    for _, day, cost in (
        OutgoingEntry.objects.filter(lines__source__present=True)
        .values_list("pk", "effective_date", "delivery_expense")
        .distinct()
    ):
        periods[day.isoformat()[:7]][1]["delivery"] += cost
    for _, posted in periods.values():
        posted["net"] = posted["goods"] - posted["fee"] - posted["delivery"]
    balances = dict(StockMovement.objects.values_list("item__item_no").annotate(total=Sum("delta")))
    differences = []
    for code in sorted(set(expected) | set(actual) | set(balances)):
        stock, bought, sold, b2b, free = expected.get(code, [0] * 5)
        observed = [actual[code][sheet] for sheet in SHEETS]
        current = balances.get(code, 0)
        if observed != [sold, b2b, free] or stock != current:
            differences.append((code, sold, observed[0], b2b, observed[1], free, observed[2], stock, current))
    months = [
        (m, k, money(a[k]), money(b[k]), money(a[k]) - money(b[k]))
        for m, (a, b) in sorted(periods.items())
        for k in ("goods", "fee", "delivery", "net")
    ]
    return differences, months, pending
