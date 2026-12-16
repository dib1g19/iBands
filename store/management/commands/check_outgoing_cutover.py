"""Read-only acceptance checks for moving transaction entry from Excel."""

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from store.bought_import import history_plan, ready_groups, reconciliation
from store.models import (
    BoughtPreview,
    Order,
    OrderStockAllocation,
    OutgoingHistoryRow,
    OutgoingPreview,
    PurchaseOrder,
)
from store.outgoing_import import reconcile


class Command(BaseCommand):
    help = "Check Bought, Outgoing and outstanding website orders before agreeing a stock cutoff."

    def handle(self, *args, **options):
        bought = BoughtPreview.objects.first()
        outgoing = OutgoingPreview.objects.first()
        if not bought or not outgoing:
            raise CommandError("Stage the final Bought and Outgoing workbook before cutover.")
        entries, groups = history_plan()
        ready = ready_groups(groups)
        current = dict(
            PurchaseOrder.objects.filter(superseded=False)
            .exclude(history_group="")
            .values_list("history_group", "history_digest")
        )
        diffs, months, pending = reconcile(outgoing)
        outstanding = Order.objects.filter(
            order_status__in=["received", "shipped", "ready"], outgoing_entry__isnull=True
        )
        checks = {
            "Bought groups awaiting posting or review": len(set(current.items()) ^ set(ready.items()))
            + sum(bool(e["issues"]) for e in entries),
            "Bought Item No. differences": sum(bool(r[-1]) for r in reconciliation(bought, entries)),
            "Outgoing rows awaiting posting": pending,
            "Posted Excel rows removed from the current workbook": OutgoingHistoryRow.objects.filter(
                present=False, line__isnull=False
            ).count(),
            "Outgoing Item No. or closing balance differences": len(diffs),
            "Monthly money differences": sum(bool(r[-1]) for r in months),
            "Outstanding confirmed website orders without a historical sale link": outstanding.count(),
            "Unreviewed open or pending card reservations": OrderStockAllocation.objects.values("order_id")
            .distinct()
            .count(),
            "Unexpired pre-cutoff card attempts": Order.objects.filter(
                order_status__in=["initiated", "awaiting_card_payment"],
                stripe_checkout_attempts__expired=False,
                stripe_checkout_attempts__created_at__date__gte=timezone.localdate() - timedelta(days=1),
            )
            .distinct()
            .count(),
        }
        for label, count in checks.items():
            self.stdout.write(f"{label}: {count}")
        if any(checks.values()):
            raise CommandError("Resolve the differences and outstanding orders before switching stock.")
        self.stdout.write(
            "Reconciled. Schedule the agreed cutoff in Europe/Sofia and verify again immediately before switching."
        )
