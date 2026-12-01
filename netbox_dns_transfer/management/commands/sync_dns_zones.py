import logging

from django.core.management.base import BaseCommand, CommandError

from ...sync import synchronize


class Command(BaseCommand):
    help = "Transfer and reconcile all configured NetBox DNS zones"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Roll back database writes")

    def handle(self, *args, **options):
        logger = logging.Logger("netbox_dns_transfer")
        handler = logging.StreamHandler(self.stdout)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        if options["dry_run"]:
            logger.info("Dry run. DNS and IPAM changes will be rolled back.")
        if synchronize(logger, dry_run=options["dry_run"]):
            raise CommandError("One or more DNS zones failed to synchronize")
