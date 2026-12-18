"""
Which Reply-To each recipient's copy of a ticket notification carries, and
what the agent reply option adds to the body (docs/agent-email-replies.md).
"""

import pytest
from django.core import mail
from django.template.loader import render_to_string
from django.utils import timezone

from escalated.mail.message_id_util import build_agent_reply_to, build_reply_to
from escalated.models import EscalatedSetting, Ticket
from escalated.services.notification_service import NotificationService
from tests.factories import DepartmentFactory, ReplyFactory, TicketFactory, UserFactory

SECRET = "test-secret"
DOMAIN = "support.example.com"
HINT = "Reply to this email to answer the customer, or start with #note for an internal note."


@pytest.fixture
def mail_settings(settings):
    settings.ESCALATED = {
        **settings.ESCALATED,
        "NOTIFICATION_CHANNELS": ["email"],
        "EMAIL_DOMAIN": DOMAIN,
        "EMAIL_INBOUND_SECRET": SECRET,
    }
    return settings


def agent_replies(settings, enabled=True):
    settings.ESCALATED = {**settings.ESCALATED, "AGENT_REPLIES": {"ENABLED": enabled}}


@pytest.fixture
def people(mail_settings, db):
    customer = UserFactory(username="sam", email="sam@customer.test")
    agent = UserFactory(username="dana", email="dana@example.com")
    follower = UserFactory(username="lee", email="lee@example.com")
    for user in (agent, follower):
        DepartmentFactory().agents.add(user)
    ticket = TicketFactory(requester=customer, assigned_to=agent, description="The printer is on fire.")
    ticket.follow(follower.pk)
    reply = ReplyFactory(ticket=ticket, author=customer, body="It is still smoking.")
    return {"customer": customer, "agent": agent, "follower": follower, "ticket": ticket, "reply": reply}


def test_live_chat_preserves_webhooks_and_resumes_email_after_chat(people, monkeypatch):
    events = []
    monkeypatch.setattr(NotificationService, "_fire_webhook", lambda event, data: events.append(event))
    ticket = people["ticket"]
    ticket.channel = "chat"
    ticket.status = Ticket.Status.OPEN
    ticket.save()
    staff_reply = ReplyFactory(ticket=ticket, author=people["agent"], body="How can I help?")
    mail.outbox.clear()
    events.clear()

    NotificationService.notify_ticket_created(ticket)
    NotificationService.notify_reply_added(ticket, people["reply"])
    NotificationService.notify_reply_added(ticket, staff_reply)
    assert events == ["ticket.created", "reply.created", "reply.created"]
    assert not mail.outbox

    ticket.chat_ended_at = timezone.now()
    NotificationService.notify_reply_added(ticket, staff_reply)
    assert sent_to(mail.outbox, people["customer"].email)
    assert sent_to(mail.outbox, people["follower"].email)


def send_every_notification(people):
    ticket, reply, agent = people["ticket"], people["reply"], people["agent"]
    # A staff reply, so the requester copy of the reply notification is sent too.
    staff_reply = ReplyFactory(ticket=ticket, author=people["follower"], body="On it.")
    NotificationService.notify_ticket_created(ticket)
    NotificationService.notify_reply_added(ticket, reply)
    NotificationService.notify_reply_added(ticket, staff_reply)
    NotificationService.notify_ticket_assigned(ticket, agent)
    NotificationService.notify_mentioned(ticket, agent, "Lee")
    NotificationService.notify_status_changed(ticket, "open", "in_progress")
    NotificationService.notify_sla_breach(ticket, "first_response")
    NotificationService.notify_ticket_escalated(ticket, "too slow")
    NotificationService.notify_ticket_resolved(ticket)
    return mail.outbox


def sent_to(outbox, address):
    return [message for message in outbox if message.to == [address]]


@pytest.mark.django_db
class TestReplyTo:
    def test_every_recipient_gets_todays_reply_to_while_agent_replies_are_off(self, people):
        expected = [build_reply_to(people["ticket"].pk, SECRET, DOMAIN)]

        outbox = send_every_notification(people)

        recipients = {message.to[0] for message in outbox}
        assert recipients == {"sam@customer.test", "dana@example.com", "lee@example.com"}
        for message in outbox:
            assert message.reply_to == expected, message.subject

    def test_a_staff_recipient_gets_their_own_reply_to_while_agent_replies_are_on(self, settings, people):
        agent_replies(settings)
        ticket = people["ticket"]
        requester_address = [build_reply_to(ticket.pk, SECRET, DOMAIN)]

        outbox = send_every_notification(people)

        for person in ("agent", "follower"):
            user = people[person]
            mine = sent_to(outbox, user.email)
            assert mine, person
            for message in mine:
                assert message.reply_to == [build_agent_reply_to(ticket.pk, user.pk, SECRET, DOMAIN)], message.subject
        customer_copies = sent_to(outbox, "sam@customer.test")
        assert customer_copies
        for message in customer_copies:
            assert message.reply_to == requester_address, message.subject

    def test_a_staff_member_who_is_the_requester_keeps_the_requester_reply_to(self, settings, people):
        agent_replies(settings)
        ticket = TicketFactory(requester=people["agent"])

        NotificationService.notify_ticket_created(ticket)

        [message] = mail.outbox
        assert message.reply_to == [build_reply_to(ticket.pk, SECRET, DOMAIN)]

    def test_a_follower_who_is_not_staff_keeps_the_requester_reply_to(self, settings, people):
        agent_replies(settings)
        ticket = people["ticket"]
        outsider = UserFactory(username="outsider", email="outsider@customer.test")
        ticket.follow(outsider.pk)

        NotificationService.notify_status_changed(ticket, "open", "in_progress")

        [message] = sent_to(mail.outbox, "outsider@customer.test")
        assert message.reply_to == [build_reply_to(ticket.pk, SECRET, DOMAIN)]

    def test_no_reply_to_without_an_inbound_secret_even_with_agent_replies_on(self, settings, people):
        settings.ESCALATED = {**settings.ESCALATED, "EMAIL_INBOUND_SECRET": "", "AGENT_REPLIES": {"ENABLED": True}}

        outbox = send_every_notification(people)

        assert outbox
        for message in outbox:
            assert message.reply_to == []

    def test_the_admin_setting_turns_agent_addresses_on(self, people):
        EscalatedSetting.set("agent_replies_enabled", "1")

        NotificationService.notify_ticket_assigned(people["ticket"], people["agent"])

        [message] = mail.outbox
        assert message.reply_to == [build_agent_reply_to(people["ticket"].pk, people["agent"].pk, SECRET, DOMAIN)]


@pytest.mark.django_db
class TestBody:
    def test_the_marker_partial_renders_nothing_while_the_options_are_off(self):
        assert render_to_string("escalated/emails/_reply_marker.html", {}) == ""
        assert (
            render_to_string("escalated/emails/_reply_marker.html", {"reply_marker": "", "agent_reply_hint": False})
            == ""
        )

    def test_adds_no_marker_or_hint_to_the_mail_while_the_options_are_off(self, people):
        outbox = send_every_notification(people)

        for message in outbox:
            assert "##-" not in message.body, message.subject
            assert "#note" not in message.body, message.subject
            assert '<body>\n    <div class="header">' in message.body, message.subject

    def test_shows_the_customers_words_the_marker_and_the_hint_in_agent_notifications(self, settings, people):
        agent_replies(settings)
        ticket = people["ticket"]

        NotificationService.notify_reply_added(ticket, people["reply"])
        NotificationService.notify_sla_breach(ticket, "first_response")
        Ticket.objects.filter(pk=ticket.pk).update(assigned_to=None)

        agent_copies = sent_to(mail.outbox, "dana@example.com")
        reply_copy = next(m for m in agent_copies if "Customer reply" in m.subject)
        assert "##- Reply above this line -##" in reply_copy.body
        assert HINT in reply_copy.body
        assert "It is still smoking." in reply_copy.body
        assert "Please do not reply directly" not in reply_copy.body
        breach_copy = next(m for m in agent_copies if "SLA BREACH" in m.subject)
        assert HINT in breach_copy.body
        assert "The printer is on fire." in breach_copy.body

    def test_customer_copies_get_the_marker_but_not_the_hint(self, settings, people):
        agent_replies(settings)
        ticket = people["ticket"]
        staff_reply = ReplyFactory(ticket=ticket, author=people["agent"], body="On it.")

        NotificationService.notify_reply_added(ticket, staff_reply)

        [customer_copy] = sent_to(mail.outbox, "sam@customer.test")
        assert "##- Reply above this line -##" in customer_copy.body
        assert "#note" not in customer_copy.body

    def test_adds_the_marker_for_requesters_when_only_requester_stripping_is_on(self, people):
        EscalatedSetting.set("strip_quoted_requester_replies", "1")

        NotificationService.notify_ticket_resolved(people["ticket"])

        [message] = mail.outbox
        assert "##- Reply above this line -##" in message.body
        assert "#note" not in message.body
