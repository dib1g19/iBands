from django.core.management.base import BaseCommand

from store.inventory_review import link_exact_matches


class Command(BaseCommand):
    help = "Preview or apply exact inventory links for the existing catalog."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Save the matching packing links.")

    def handle(self, apply, **options):
        count = link_exact_matches(apply=apply)
        self.stdout.write(f"{count} exact listing links " + ("saved." if apply else "available."))
