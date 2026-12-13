from datetime import date

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from store.inventory_import import refresh_inventory


class Command(BaseCommand):
    help = "Import inventory descriptions and dated Excel balances from the InventoryList table."

    def add_arguments(self, parser):
        parser.add_argument("workbook")
        parser.add_argument("--snapshot-date", type=date.fromisoformat, required=True)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, workbook, snapshot_date, dry_run, **kwargs):
        try:
            result = refresh_inventory(workbook, snapshot_date, dry_run=dry_run)
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from exc
        self.stdout.write(f"{result.item_count} distinct inventory rows verified" + (" (dry run)." if dry_run else " and imported."))
        self.stdout.write(f"{result.links} exact listing links " + ("available." if dry_run else "saved."))
