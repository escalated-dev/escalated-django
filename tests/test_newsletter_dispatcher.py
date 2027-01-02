from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.db import connection
from django.utils import timezone

from escalated.models import Contact, Newsletter, NewsletterDelivery, NewsletterList
from escalated.services.newsletter.bounce_suppression_store import BounceSuppressionStore
from escalated.services.newsletter.dispatcher import NewsletterDispatcher


@pytest.fixture
def newsletter(db):
    lst = NewsletterList.objects.create(name="Main", kind="static", created_by="1")
    return Newsletter.objects.create(
        subject="Hi",
        from_email="sender@example.com",
        target_list_id=lst.id,
        status="sending",
    )


@pytest.fixture(autouse=True)
def _newsletter_escalated(settings):
    settings.ESCALATED = {
        **settings.ESCALATED,
        "enable_newsletters": True,
        "newsletter_batch_size": 50,
        "newsletter_rate_limit_per_minute": 60,
        "app_url": "http://localhost",
    }
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"


@pytest.mark.django_db
class TestNewsletterDispatcher:
    def test_claims_pending_and_marks_sent(self, newsletter):
        contact = Contact.objects.create(email="a@example.com")
        delivery = NewsletterDelivery.objects.create(
            newsletter_id=newsletter.id,
            contact_id=contact.id,
            email_at_send=contact.email,
            status="pending",
            tracking_token="tok1" + "a" * 35,
        )
        NewsletterDispatcher().dispatch_batch()
        delivery.refresh_from_db()
        newsletter.refresh_from_db()
        assert delivery.status == "sent"
        assert delivery.sent_at is not None
        assert newsletter.summary_sent == 1
        assert len(mail.outbox) == 1

    def test_respects_batch_size(self, newsletter, settings):
        contacts = [Contact.objects.create(email=f"u{i}@example.com") for i in range(5)]
        for i, c in enumerate(contacts):
            NewsletterDelivery.objects.create(
                newsletter_id=newsletter.id,
                contact_id=c.id,
                email_at_send=c.email,
                status="pending",
                tracking_token=f"batch{i}" + "x" * 34,
            )
        settings.ESCALATED["newsletter_batch_size"] = 2
        NewsletterDispatcher().dispatch_batch()
        assert NewsletterDelivery.objects.filter(status="sent").count() == 2
        assert NewsletterDelivery.objects.filter(status="pending").count() == 3

    def test_finalizes_newsletter_when_all_terminal(self, newsletter):
        contact = Contact.objects.create(email="done@example.com")
        NewsletterDelivery.objects.create(
            newsletter_id=newsletter.id,
            contact_id=contact.id,
            email_at_send=contact.email,
            status="pending",
            tracking_token="fin1" + "a" * 35,
        )
        NewsletterDispatcher().dispatch_batch()
        newsletter.refresh_from_db()
        assert newsletter.status == "sent"
        assert newsletter.sent_at is not None

    def test_disabled_does_nothing(self, newsletter, settings):
        settings.ESCALATED["enable_newsletters"] = False
        contact = Contact.objects.create(email="idle@example.com")
        delivery = NewsletterDelivery.objects.create(
            newsletter_id=newsletter.id,
            contact_id=contact.id,
            email_at_send=contact.email,
            status="pending",
            tracking_token="idle" + "a" * 35,
        )
        NewsletterDispatcher().dispatch_batch()
        delivery.refresh_from_db()
        newsletter.refresh_from_db()
        assert delivery.status == "pending"
        assert newsletter.summary_sent == 0
        assert len(mail.outbox) == 0

    def test_rate_limit_across_ticks(self, newsletter, settings):
        from django.core.cache import cache

        cache.clear()
        contacts = [Contact.objects.create(email=f"r{i}@example.com") for i in range(5)]
        for i, c in enumerate(contacts):
            NewsletterDelivery.objects.create(
                newsletter_id=newsletter.id,
                contact_id=c.id,
                email_at_send=c.email,
                status="pending",
                tracking_token=f"rate{i}" + "y" * 34,
            )
        settings.ESCALATED["newsletter_rate_limit_per_minute"] = 2
        dispatcher = NewsletterDispatcher()
        dispatcher.dispatch_batch()
        dispatcher.dispatch_batch()
        assert len(mail.outbox) == 2

    def test_skips_future_next_attempt_at(self, newsletter):
        contact = Contact.objects.create(email="later@example.com")
        NewsletterDelivery.objects.create(
            newsletter_id=newsletter.id,
            contact_id=contact.id,
            email_at_send=contact.email,
            status="pending",
            tracking_token="later" + "a" * 34,
            attempt_count=1,
            next_attempt_at=timezone.now() + timedelta(minutes=30),
        )
        NewsletterDispatcher().dispatch_batch()
        assert len(mail.outbox) == 0

    def test_auto_pause_first_n_sample(self, newsletter, settings):
        settings.ESCALATED["newsletter_auto_pause_threshold"] = 4
        settings.ESCALATED["newsletter_auto_pause_bounce_rate"] = 0.05
        contact = Contact.objects.create(email="b@example.com")
        for i, status in enumerate(["bounced", "sent", "sent", "sent"]):
            NewsletterDelivery.objects.create(
                newsletter_id=newsletter.id,
                contact_id=contact.id,
                email_at_send=f"{i}@example.com",
                status=status,
                tracking_token=f"ap{i}" + "z" * 34,
            )
        NewsletterDispatcher().dispatch_batch()
        newsletter.refresh_from_db()
        assert newsletter.status == "paused"

    def test_paused_newsletters_are_not_mailed_and_a_claim_goes_to_one_run(self, newsletter):
        paused = Newsletter.objects.create(
            subject="Paused", from_email="s@example.com", target_list_id=newsletter.target_list_id, status="paused"
        )
        contact = Contact.objects.create(email="c@example.com")
        for nl, address in ((paused, "p@example.com"), (newsletter, "a@example.com"), (newsletter, "b@example.com")):
            NewsletterDelivery.objects.create(
                newsletter_id=nl.id,
                contact_id=contact.id,
                email_at_send=address,
                status="pending",
                tracking_token=address.ljust(39, "p"),
            )
        send = NewsletterDispatcher._dispatch_one

        def overlapped(dispatcher, delivery):
            # While this run sends its first message, its other claims expire
            # and a second run sends them.
            if delivery.email_at_send == "a@example.com":
                NewsletterDelivery.objects.filter(status="queued").exclude(id=delivery.id).update(
                    claimed_at=timezone.now() - timedelta(hours=1)
                )
                with patch.object(NewsletterDispatcher, "_dispatch_one", send):
                    NewsletterDispatcher().dispatch_batch()
            send(dispatcher, delivery)

        with patch.object(NewsletterDispatcher, "_dispatch_one", overlapped):
            NewsletterDispatcher().dispatch_batch()

        assert sorted(message.to[0] for message in mail.outbox) == ["a@example.com", "b@example.com"]
        assert NewsletterDelivery.objects.get(newsletter_id=paused.id).status == "pending"

    def test_a_retry_that_was_put_off_meanwhile_is_not_claimed(self, newsletter):
        contact = Contact.objects.create(email="r@example.com")
        delivery = NewsletterDelivery.objects.create(
            newsletter_id=newsletter.id,
            contact_id=contact.id,
            email_at_send=contact.email,
            status="pending",
            tracking_token="retry".ljust(39, "r"),
        )
        put_off = []

        def fail_elsewhere(execute, sql, params, many, context):
            # Another run tries it, and fails, just before this one claims it.
            if not put_off and sql.startswith("UPDATE") and "queued" in params and "pending" in params:
                if params.index("queued") < params.index("pending"):
                    put_off.append(True)
                    NewsletterDelivery.objects.filter(id=delivery.id).update(
                        attempt_count=1, next_attempt_at=timezone.now() + timedelta(minutes=1)
                    )
            return execute(sql, params, many, context)

        with connection.execute_wrapper(fail_elsewhere):
            NewsletterDispatcher().dispatch_batch()

        assert put_off
        assert mail.outbox == []

    def test_failure_backoff(self, newsletter):
        contact = Contact.objects.create(email="fail@example.com")
        delivery = NewsletterDelivery.objects.create(
            newsletter_id=newsletter.id,
            contact_id=contact.id,
            email_at_send=contact.email,
            status="pending",
            tracking_token="fail" + "b" * 35,
        )
        with patch(
            "escalated.services.newsletter.dispatcher.EmailMultiAlternatives.send",
            side_effect=Exception("temporary"),
        ):
            NewsletterDispatcher().dispatch_batch()
        delivery.refresh_from_db()
        assert delivery.status == "pending"
        assert delivery.next_attempt_at is not None

    @pytest.mark.parametrize("change", ["opt out", "delete", "bounce"])
    def test_a_recipient_who_may_no_longer_be_mailed_is_skipped(self, newsletter, change):
        contacts = [Contact.objects.create(email=f"{name}@example.com") for name in ("gone", "stays")]
        for i, contact in enumerate(contacts):
            NewsletterDelivery.objects.create(
                newsletter_id=newsletter.id,
                contact_id=contact.id,
                email_at_send=contact.email,
                status="pending",
                tracking_token=f"skip{i}" + "a" * 35,
            )
        if change == "opt out":
            Contact.objects.filter(id=contacts[0].id).update(marketing_opt_out_at=timezone.now())
        elif change == "delete":
            contacts[0].delete()
        else:
            BounceSuppressionStore().mark_bounced("Gone@example.com")

        NewsletterDispatcher().dispatch_batch()

        assert [message.to for message in mail.outbox] == [["stays@example.com"]]
        deliveries = NewsletterDelivery.objects.order_by("id")
        assert list(deliveries.values_list("status", flat=True)) == ["suppressed", "sent"]
        newsletter.refresh_from_db()
        assert (newsletter.status, newsletter.summary_sent) == ("sent", 1)
