"""Plan due scheduled newsletters and dispatch pending delivery batches."""

import logging

from django.core.management.base import BaseCommand, CommandError
from django.db import router, transaction
from django.utils import timezone

from escalated.models import Newsletter
from escalated.newsletter_conf import newsletters_enabled
from escalated.services.newsletter.dispatcher import NewsletterDispatcher
from escalated.services.newsletter.planner import NewsletterPlanner

logger = logging.getLogger("escalated")


class Command(BaseCommand):
    help = "Plan scheduled newsletters whose time has come and dispatch a batch of pending deliveries."

    def handle(self, *args, **options):
        if not newsletters_enabled():
            self.stdout.write("Newsletter feature disabled — skipping.")
            return

        planner = NewsletterPlanner()
        failed = []
        due = Newsletter.objects.filter(status="scheduled", scheduled_at__lte=timezone.now())
        for pk in list(due.values_list("pk", flat=True)):
            # One conditional update, so two runs cannot both start it, and one
            # an admin has just changed is read as it is now or left alone.
            try:
                db = router.db_for_write(Newsletter)
                with transaction.atomic(using=db):
                    if due.filter(pk=pk).update(status="sending"):
                        # A read replica may still have it as it was before.
                        planner.plan(Newsletter.objects.using(db).get(pk=pk))
            except Exception:  # noqa: BLE001 - one newsletter must not hold up the others
                logger.exception(f"Could not start newsletter {pk}; it stays scheduled")
                failed.append(str(pk))

        NewsletterDispatcher().dispatch_batch()
        if failed:
            raise CommandError(f"Could not start newsletter(s) {', '.join(failed)}. See the log.")
        self.stdout.write(self.style.SUCCESS("Newsletter dispatch complete."))
