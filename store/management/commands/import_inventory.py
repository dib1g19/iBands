from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from openpyxl import load_workbook
from openpyxl.utils.cell import range_boundaries

from store.inventory_navigation import excel_shortcuts, save_shortcuts
from store.inventory_review import link_exact_matches
from store.models import PhysicalItem


HEADERS = ("NO", "ITEM NO", "MAKE", "TYPE", "COLOR", "SIZE", "STOCK")
SNAPSHOT_FIELDS = ("group_no", "make", "item_type", "color", "size", "excel_balance", "snapshot_date")


def inventory_description(make, kind, color, size):
    return " ".join(filter(None, (make, kind, color, size)))[:180]


def read_inventory(path, snapshot, *, shortcuts=None):
    book = load_workbook(path, data_only=True, keep_links=False)
    try:
        sheet = book["Inventory List"]
        left, top, right, bottom = range_boundaries(sheet.tables["InventoryList"].ref)
        if right - left + 1 < len(HEADERS):
            raise CommandError("Incomplete InventoryList table.")
        rows = sheet.iter_rows(min_row=top, max_row=bottom, min_col=left, max_col=left + 6, values_only=True)
        if tuple(next(rows)) != HEADERS:
            raise CommandError("InventoryList headers do not match the inventory master.")
        records = []
        seen = set()
        for row_no, values in enumerate(rows, top + 1):
            if all(value is None for value in values):
                continue
            group, number, make, kind, color, size = (str(v).strip() if v is not None else "" for v in values[:6])
            balance = values[-1]
            if not group or not number or number.casefold() in seen:
                raise CommandError(f"Missing identifier or duplicate Item No. on row {row_no}.")
            if type(balance) not in (int, float) or int(balance) != balance:
                raise CommandError(f"Invalid cached STOCK on row {row_no}. Recalculate and save in Excel.")
            seen.add(number.casefold())
            records.append(PhysicalItem(item_no=number, group_no=group, make=make, item_type=kind,
                                        color=color, size=size, excel_balance=int(balance), snapshot_date=snapshot,
                                        description=inventory_description(make, kind, color, size)))
        if not records:
            raise CommandError("InventoryList is empty.")
        if shortcuts is not None and top > 1:
            grid = list(sheet.iter_rows(min_row=1, max_row=top - 1, values_only=True))
            shortcuts.update(excel_shortcuts(grid))
        return records
    finally:
        book.close()


class Command(BaseCommand):
    help = "Import inventory descriptions and dated Excel balances from the InventoryList table."

    def add_arguments(self, parser):
        parser.add_argument("workbook")
        parser.add_argument("--snapshot-date", type=date.fromisoformat, required=True)
        parser.add_argument("--dry-run", action="store_true")

    @transaction.atomic
    def handle(self, workbook, snapshot_date, dry_run, **kwargs):
        shortcuts = {}
        rows = read_inventory(workbook, snapshot_date, shortcuts=shortcuts)
        existing = {i.item_no.casefold(): i for i in PhysicalItem.objects.select_for_update(no_key=True).order_by("pk")}
        changes = []
        for row in rows:
            previous = existing.get(row.item_no.casefold())
            if previous:
                row.item_no = previous.item_no
                if previous.description != inventory_description(previous.make, previous.item_type, previous.color, previous.size):
                    row.description = previous.description
                if all(getattr(row, field) == getattr(previous, field) for field in (*SNAPSHOT_FIELDS, "description")):
                    continue
            changes.append(row)
        if PhysicalItem.objects.filter(snapshot_date__gt=snapshot_date).exists():
            raise CommandError("A newer snapshot has already been imported.")
        PhysicalItem.objects.bulk_create(changes, update_conflicts=True, unique_fields=["item_no"],
                                         update_fields=(*SNAPSHOT_FIELDS, "description"), batch_size=250)
        save_shortcuts(shortcuts)
        links = link_exact_matches(apply=not dry_run)
        if dry_run:
            transaction.set_rollback(True)
        self.stdout.write(f"{len(rows)} distinct inventory rows verified" + (" (dry run)." if dry_run else " and imported."))
        self.stdout.write(f"{links} exact listing links " + ("available." if dry_run else "saved."))
