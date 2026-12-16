"""Read the InventoryList table from the saved workbook, then apply one atomic refresh."""
from pathlib import Path
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from openpyxl import load_workbook
from openpyxl.packaging.relationship import get_dependents, get_rels_path
from openpyxl.utils.cell import range_boundaries
from openpyxl.worksheet.table import Table

from store.inventory_navigation import excel_shortcuts, save_shortcuts
from store.inventory_review import link_exact_matches
from store.models import InventoryShortcut, InventorySnapshot, InventoryItem


HEADERS = ("NO", "ITEM NO", "MAKE", "TYPE", "COLOR", "SIZE", "STOCK")
TEXT_FIELDS = ("group_no", "item_no", "make", "item_type", "color", "size")
SNAPSHOT_FIELDS = ("group_no", "make", "item_type", "color", "size", "excel_balance", "description")
MAX_FILE_MB = 32


def inventory_description(make, kind, color, size):
    return " ".join(filter(None, (make, kind, color, size)))[:180]


def table_bounds(archive, sheet, name="InventoryList", minimum_columns=len(HEADERS), *, include_right=False):
    # Streaming worksheets omit table metadata. Read just this sheet's Excel table definition.
    rels_path = get_rels_path(sheet._worksheet_path)
    if rels_path in archive.namelist():
        for rel in get_dependents(archive, rels_path).find(Table._rel_type):
            if rel.TargetMode == "External":
                continue
            table = ElementTree.fromstring(archive.read(rel.target))
            if table.get("displayName") == name:
                left, top, right, bottom = range_boundaries(table.attrib["ref"])
                bottom -= int(table.get("totalsRowCount", 0))
                if right - left + 1 < minimum_columns or bottom < top:
                    raise ValidationError(f"The {name} table is incomplete.")
                return (left, top, right, bottom) if include_right else (left, top, bottom)
    raise ValidationError(f"The {sheet.title} worksheet needs a table named {name}.")


def read_rows(sheet, left, top, bottom, snapshot_date):
    rows = sheet.iter_rows(min_row=top, max_row=bottom, min_col=left, max_col=left + len(HEADERS) - 1, values_only=True)
    if next(rows, ()) != HEADERS:
        raise ValidationError("The InventoryList table must begin with NO, ITEM NO, MAKE, TYPE, COLOR, SIZE and STOCK.")
    records = []
    seen = set()
    limits = [InventoryItem._meta.get_field(field).max_length for field in TEXT_FIELDS]
    for row_no, values in enumerate(rows, top + 1):
        if all(value is None for value in values):
            continue
        fields = [str(v).strip() if v is not None else "" for v in values[:-1]]
        group, number, make, kind, color, size = fields
        if not group or not number:
            raise ValidationError(f"Row {row_no} needs a NO and an ITEM NO.")
        if number.casefold() in seen:
            raise ValidationError(f"Row {row_no} repeats Item No. {number}. Each physical item needs a unique Item No.")
        for header, value, limit in zip(HEADERS, fields, limits):
            if len(value) > limit:
                raise ValidationError(f"Row {row_no}: {header} exceeds {limit} characters.")
        balance = values[-1]
        if (type(balance) not in (int, float) or not -(2**31) <= balance < 2**31
                or int(balance) != balance):
            raise ValidationError(f"Row {row_no}: STOCK needs a saved whole-number result. Recalculate and save in Excel.")
        seen.add(number.casefold())
        records.append(InventoryItem(item_no=number, group_no=group, make=make, item_type=kind,
                                    color=color, size=size, excel_balance=int(balance), snapshot_date=snapshot_date,
                                    description=inventory_description(make, kind, color, size)))
    if not records:
        raise ValidationError("The InventoryList table is empty.")
    return records


def read_inventory(workbook, snapshot_date):
    try:
        # Keep Sales and Bought Report worksheets out of memory when processing the full workbook.
        with ZipFile(workbook) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > 256 * 1024**2:
                raise ValidationError("This workbook is too large to expand. Upload a smaller saved copy of Inventory Main.")
            book = load_workbook(workbook, read_only=True, data_only=True, keep_links=False)
            try:
                if "Inventory List" not in book.sheetnames:
                    raise ValidationError("The workbook needs a worksheet named Inventory List.")
                sheet = book["Inventory List"]
                left, top, bottom = table_bounds(archive, sheet)
                shortcuts = {}
                if top > 1:
                    # Excel can format columns far beyond the index. Stream only cells present in each row.
                    sheet.reset_dimensions()
                    grid = list(sheet.iter_rows(min_row=1, max_row=top - 1, values_only=True))
                    shortcuts = excel_shortcuts(grid)
                    limit = InventoryShortcut._meta.get_field("label").max_length
                    if any(len(label) > limit for label in shortcuts.values()):
                        raise ValidationError(f"Section and family names in the Excel index must fit within {limit} characters.")
                return read_rows(sheet, left, top, bottom, snapshot_date), shortcuts
            finally:
                book.close()
    except (BadZipFile, SyntaxError, EOFError, OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError, OverflowError) as exc:
        raise ValidationError("Could not read the Excel workbook. Save an unencrypted .xlsx copy in Excel and try again.") from exc


def refresh_inventory(workbook, snapshot_date, *, imported_by="", dry_run=False):
    rows, shortcuts = read_inventory(workbook, snapshot_date)
    filename = Path(workbook if isinstance(workbook, (str, Path)) else workbook.name).name
    with transaction.atomic():
        # Serialize uploads and CLI imports even when the inventory table starts empty.
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_xact_lock(hashtext('store.import_inventory'))")
            if not cursor.fetchone()[0]:
                raise ValidationError("Another inventory refresh is in progress. Try again when it finishes.")
        existing = {i.item_no.casefold(): i for i in InventoryItem.objects.select_for_update(no_key=True).order_by("pk")}
        if any(i.snapshot_date and i.snapshot_date > snapshot_date for i in existing.values()):
            raise ValidationError("A newer snapshot has already been imported.")
        changes = []
        added = updated = 0
        for row in rows:
            previous = existing.get(row.item_no.casefold())
            if previous:
                row.item_no = previous.item_no
                if previous.description != inventory_description(previous.make, previous.item_type, previous.color, previous.size):
                    row.description = previous.description
                if any(getattr(row, field) != getattr(previous, field) for field in SNAPSHOT_FIELDS):
                    updated += 1
                elif previous.snapshot_date == snapshot_date:
                    continue
            else:
                added += 1
            changes.append(row)
        InventoryItem.objects.bulk_create(changes, update_conflicts=True, unique_fields=["item_no"],
                                         update_fields=(*SNAPSHOT_FIELDS, "snapshot_date"), batch_size=250)
        save_shortcuts(shortcuts)
        links = link_exact_matches(apply=not dry_run)
        snapshot = InventorySnapshot(snapshot_date=snapshot_date, filename=filename, imported_by=imported_by,
                                     item_count=len(rows), added=added, updated=updated, links=links)
        if dry_run:
            transaction.set_rollback(True)
        else:
            snapshot.save()
        return snapshot
