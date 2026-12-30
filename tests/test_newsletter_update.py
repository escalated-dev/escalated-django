"""Changing a newsletter that is scheduled or going out, and its click links."""

import base64
import html
import json
import re
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from escalated.models import Contact, Newsletter, NewsletterDelivery, NewsletterList, Permission, Role
from escalated.services.newsletter.dispatcher import NewsletterDispatcher
from escalated.services.newsletter.planner import NewsletterPlanner
from escalated.services.newsletter.renderer import NewsletterRenderer
from tests.factories import UserFactory

pytestmark = pytest.mark.django_db

TARGET = "https://landing.example/?a=1&b=2"


@pytest.fixture(autouse=True)
def newsletters_on():
    with override_settings(
        ESCALATED={
            "enable_newsletters": True,
            "UI_ENABLED": True,
            "app_url": "http://testserver",
            "ACCESS": {"roles_permissions": True},
            "newsletter_markdown_renderer": lambda md: md,
        }
    ):
        yield


@pytest.fixture
def target_list():
    lst = NewsletterList.objects.create(name="L", kind="static")
    return lst


@pytest.fixture
def newsletter(target_list):
    def make(status, **fields):
        return Newsletter.objects.create(
            subject="Before",
            from_email="f@example.com",
            target_list_id=target_list.id,
            body_markdown=f'<a href="{html.escape(TARGET)}">Offer</a>',
            status=status,
            **fields,
        )

    return make


def editor(client, *slugs):
    call_command("seed_permissions", verbosity=0)
    user = UserFactory(username="editor", is_staff=True, is_superuser=True)
    role = Role.objects.create(name="Editor", slug="editor")
    role.permissions.set(Permission.objects.filter(slug__in=slugs))
    assert role.permissions.count() == len(slugs)
    role.users.add(user)
    client.force_login(user)


def save(client, nl):
    form = {
        "subject": "After",
        "from_email": "f@example.com",
        "target_list_id": nl.target_list_id,
        "body_markdown": "hi",
        "status": "draft",
    }
    return client.put(
        reverse("escalated:admin_newsletters_show", args=[nl.pk]), json.dumps(form), content_type="application/json"
    )


@pytest.mark.parametrize("status", ["sending", "paused", "sent", "failed"])
def test_a_newsletter_that_is_going_out_or_was_sent_cannot_be_changed(client, newsletter, status):
    nl = newsletter(status)
    editor(client, "newsletters.manage", "newsletters.send")

    assert save(client, nl).status_code == 422
    nl.refresh_from_db()
    assert (nl.subject, nl.status) == ("Before", status)


def test_changing_a_scheduled_newsletter_needs_the_send_permission(client, newsletter):
    nl = newsletter("scheduled")
    editor(client, "newsletters.manage")

    assert save(client, nl).status_code == 403
    nl.refresh_from_db()
    assert (nl.subject, nl.status) == ("Before", "scheduled")


@pytest.mark.parametrize(
    "status,slugs", [("draft", ["newsletters.manage"]), ("scheduled", ["newsletters.manage", "newsletters.send"])]
)
def test_the_right_people_edit_drafts_and_scheduled_newsletters(client, newsletter, status, slugs):
    nl = newsletter(status)
    editor(client, *slugs)

    assert save(client, nl).status_code == 302
    nl.refresh_from_db()
    assert nl.subject == "After"


# --- Click links ---------------------------------------------------------------------


@pytest.fixture
def delivery(newsletter):
    nl = newsletter("sent")
    contact = Contact.objects.create(email="reader@example.com", name="Reader")
    return NewsletterDelivery.objects.create(
        newsletter_id=nl.id,
        contact_id=contact.id,
        email_at_send=contact.email,
        tracking_token="t" * 40,
        sent_at=timezone.now(),
    )


def click(client, token, target, **extra):
    encoded = base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
    return client.get(reverse("escalated:newsletters_public_click", args=[token]), {"u": encoded, **extra})


def mailed_link(delivery):
    delivery.newsletter = Newsletter.objects.get(pk=delivery.newsletter_id)
    delivery.contact = Contact.objects.get(pk=delivery.contact_id)
    body = NewsletterRenderer().render(delivery)
    return html.unescape(re.search(r'href="([^"]*/escalated/n/c/[^"]*)"', body).group(1))


def test_a_mailed_link_redirects_to_its_target(client, delivery):
    delivery.tracking_token = "t" * 39
    delivery.save()
    query = mailed_link(delivery).split("?", 1)[1]
    url = reverse("escalated:newsletters_public_click", args=[delivery.tracking_token])

    response = client.get(f"{url}?{query}")
    assert response.status_code == 302
    assert response["Location"] == TARGET
    delivery.refresh_from_db()
    assert delivery.clicks_count == 1


def test_a_link_that_was_not_in_the_mail_is_refused(client, delivery):
    signature = mailed_link(delivery).rsplit("s=", 1)[1]
    for token in (delivery.tracking_token, "unknown"):
        assert click(client, token, "https://evil.example/").status_code == 400
        assert click(client, token, "https://evil.example/", s=signature).status_code == 400


def test_a_link_mailed_before_links_were_signed_still_works(client, delivery):
    # Those links carry the address as it stands in the HTML.
    old = html.escape(TARGET)
    assert click(client, delivery.tracking_token, old).status_code == 302

    Contact.objects.all().delete()
    assert click(client, delivery.tracking_token, old).status_code == 302
    assert click(client, delivery.tracking_token, "https://other.example/").status_code == 400

    # A newer delivery's links are always signed.
    NewsletterDelivery.objects.filter(pk=delivery.pk).update(tracking_token="n" * 39)
    assert click(client, "n" * 39, old).status_code == 400


def test_a_signed_link_works_after_the_secret_key_is_rotated(client, delivery, settings):
    query = mailed_link(delivery).split("?", 1)[1]
    url = reverse("escalated:newsletters_public_click", args=[delivery.tracking_token]) + "?" + query
    Newsletter.objects.all().delete()

    settings.SECRET_KEY, settings.SECRET_KEY_FALLBACKS = "new-key", [settings.SECRET_KEY]
    assert client.get(url).status_code == 302
    settings.SECRET_KEY_FALLBACKS = []
    assert client.get(url).status_code == 400


def test_planned_deliveries_get_signed_tokens(newsletter, target_list):
    from escalated.models import NewsletterListMember

    contact = Contact.objects.create(email="reader@example.com", name="Reader")
    NewsletterListMember.objects.create(list_id=target_list.id, contact_id=contact.id)
    NewsletterPlanner().plan(newsletter("draft"))

    assert len(NewsletterDelivery.objects.get().tracking_token) == 39


def test_a_due_newsletter_another_run_has_started_is_not_started_again(newsletter):
    due = timezone.now() - timedelta(minutes=1)
    first, second = newsletter("scheduled", scheduled_at=due), newsletter("scheduled", scheduled_at=due)
    started = []

    def plan(self, nl):
        started.append((nl.pk, nl.status))
        Newsletter.objects.exclude(pk=nl.pk).update(status="sending")

    with patch.object(NewsletterPlanner, "plan", plan):
        call_command("dispatch_newsletters")

    assert started in ([(first.pk, "sending")], [(second.pk, "sending")])


def test_a_raw_ampersand_in_a_link_keeps_its_parameter(client, delivery):
    raw = "https://landing.example/?a=1&region=ca&copy=2"
    body = f'<a href="{raw}">1</a><a href="{raw.replace("&", "&#38;")}">2</a>'
    Newsletter.objects.update(body_markdown=body)

    query = mailed_link(delivery).split("?", 1)[1]
    url = reverse("escalated:newsletters_public_click", args=[delivery.tracking_token])
    assert client.get(f"{url}?{query}")["Location"] == raw
    rendered = NewsletterRenderer().render(delivery)
    links = re.findall(r'href="([^"]*/escalated/n/c/[^"]*)"', rendered)
    assert len(links) == 2 and links[0] == links[1]


def test_a_newsletter_that_cannot_be_started_does_not_hold_up_the_rest(newsletter):
    due = timezone.now() - timedelta(minutes=1)
    bad, good = newsletter("scheduled", scheduled_at=due), newsletter("scheduled", scheduled_at=due)
    plan = NewsletterPlanner.plan

    def fail_first(self, nl):
        if nl.pk == bad.pk:
            raise RuntimeError("broken segment")
        plan(self, nl)

    dispatch = "escalated.management.commands.dispatch_newsletters.NewsletterDispatcher.dispatch_batch"
    with patch.object(NewsletterPlanner, "plan", fail_first), patch(dispatch) as batch:
        with pytest.raises(CommandError, match=str(bad.pk)):
            call_command("dispatch_newsletters")

    batch.assert_called_once()
    bad.refresh_from_db()
    good.refresh_from_db()
    assert (bad.status, good.status) == ("scheduled", "sending")


def test_a_newsletter_sent_at_once_is_saved_together_with_its_deliveries(client, target_list):
    editor(client, "newsletters.manage", "newsletters.send")
    form = {
        "subject": "Now",
        "from_email": "f@example.com",
        "target_list_id": target_list.id,
        "body_markdown": "hi",
        "status": "sending",
    }
    # Until it is planned, no other connection may see it as sending.
    with (
        patch("escalated.views.newsletter_admin.mail_configured", return_value=True),
        patch.object(NewsletterPlanner, "plan", side_effect=RuntimeError("stopped")),
        pytest.raises(RuntimeError, match="stopped"),
    ):
        client.post(reverse("escalated:admin_newsletters_index"), json.dumps(form), content_type="application/json")

    assert not Newsletter.objects.exists()


def test_a_newsletter_that_starts_sending_meanwhile_is_not_deleted(client, newsletter):
    editor(client, "newsletters.manage")
    nl = newsletter("draft")
    started = []

    def start_after_it_is_loaded(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if not started and sql.startswith("SELECT") and f'FROM "{Newsletter._meta.db_table}"' in sql.replace("`", '"'):
            started.append(True)
            with connection.cursor() as cursor:
                cursor.execute(f"UPDATE {Newsletter._meta.db_table} SET status = 'sending'")
        return result

    with connection.execute_wrapper(start_after_it_is_loaded):
        response = client.delete(reverse("escalated:admin_newsletters_show", args=[nl.pk]))

    assert started
    assert response.status_code == 422
    assert Newsletter.objects.filter(pk=nl.pk).exists()


class LaggingReplica:
    """Sends reads of newsletters to a replica, which does not exist here, once one was written."""

    written = False

    def db_for_read(self, model, **hints):
        return "replica" if model is Newsletter and self.written else None

    def db_for_write(self, model, **hints):
        self.written = self.written or model is Newsletter


def test_a_claimed_newsletter_is_read_where_it_was_claimed(newsletter, settings):
    nl = newsletter("scheduled", scheduled_at=timezone.now() - timedelta(minutes=1))
    settings.DATABASE_ROUTERS = [LaggingReplica()]

    dispatch = "escalated.management.commands.dispatch_newsletters.NewsletterDispatcher.dispatch_batch"
    with patch.object(NewsletterPlanner, "plan") as plan, patch(dispatch):
        call_command("dispatch_newsletters")

    assert [call.args[0].pk for call in plan.call_args_list] == [nl.pk]


def test_deliveries_are_counted_where_they_are_written(newsletter, settings):
    class Router:
        def db_for_read(self, model, **hints):
            return "replica" if model is NewsletterDelivery else None  # Does not exist here.

    settings.ESCALATED = {**settings.ESCALATED, "newsletter_auto_pause_threshold": 1}
    nl = newsletter("sending")
    for number, status in enumerate(("bounced", "pending")):
        contact = Contact.objects.create(email=f"{status}@example.com")
        NewsletterDelivery.objects.create(
            newsletter_id=nl.pk,
            contact_id=contact.pk,
            email_at_send=contact.email,
            status=status,
            tracking_token=str(number) * 40,
        )
    settings.DATABASE_ROUTERS = [Router()]

    NewsletterDispatcher()._finalize_completed_newsletters()
    nl.refresh_from_db()
    assert nl.status == "sending"
    NewsletterDispatcher()._check_auto_pause()
    nl.refresh_from_db()
    assert nl.status == "paused"
