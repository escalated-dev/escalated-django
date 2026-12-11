"""
reopen_on_reply: what an emailed reply does to a resolved or closed ticket,
set separately for requester and agent replies; and quoted history on a
requester's emailed reply (strip_quoted_requester_replies).
"""

import uuid
from pathlib import Path

import pytest

from escalated.mail import sender_authentication
from escalated.mail.inbound_message import InboundMessage
from escalated.mail.message_id_util import build_agent_reply_to, build_reply_to
from escalated.models import EscalatedSetting, InboundEmail, Reply, Ticket
from escalated.services.inbound_email_service import InboundEmailService
from tests.factories import DepartmentFactory, TicketFactory, UserFactory

SECRET = "test-secret"
DOMAIN = "support.example.com"
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "email_replies"


@pytest.fixture
def reply_settings(settings):
    settings.ESCALATED = {
        **settings.ESCALATED,
        "NOTIFICATION_CHANNELS": [],
        "EMAIL_DOMAIN": DOMAIN,
        "EMAIL_INBOUND_SECRET": SECRET,
        "AGENT_REPLIES": {"ENABLED": True, "TRUSTED_AUTHSERV_IDS": ["mx.test"]},
    }
    return settings


def reopen_config(settings, **modes):
    settings.ESCALATED = {**settings.ESCALATED, "REOPEN_ON_REPLY": modes}


@pytest.fixture
def customer(reply_settings, db):
    return UserFactory(username="sam", email="sam@customer.test")


@pytest.fixture
def agent(reply_settings, db):
    user = UserFactory(username="dana", email="dana@example.com")
    DepartmentFactory().agents.add(user)
    return user


def ticket_in(status, customer):
    ticket = TicketFactory(requester=customer)
    Ticket.objects.filter(pk=ticket.pk).update(status=status)
    return Ticket.objects.get(pk=ticket.pk)


def emailed_reply(kind, ticket, agent, body="One more thing."):
    if kind == "agent":
        to = build_agent_reply_to(ticket.pk, agent.pk, SECRET, DOMAIN)
        sender, domain = "dana@example.com", "example.com"
    else:
        to = build_reply_to(ticket.pk, SECRET, DOMAIN)
        sender, domain = "sam@customer.test", "customer.test"
    inbound = InboundEmailService.process(
        InboundMessage(
            from_email=sender,
            from_name=None,
            to_email=to,
            subject="RE: hello",
            body_text=body,
            body_html=None,
            message_id=f"<{uuid.uuid4().hex}@mail.test>",
            authentication=sender_authentication.from_authentication_results(
                f"mx.test; dmarc=pass header.from={domain}"
            ),
        ),
        adapter_name="mailgun",
    )
    assert inbound.status == InboundEmail.Status.PROCESSED, inbound.error_message
    assert Reply.objects.filter(ticket=ticket).count() == 1
    return inbound


def status_of(ticket):
    return Ticket.objects.get(pk=ticket.pk).status


RESOLVED, CLOSED, REOPENED = Ticket.Status.RESOLVED, Ticket.Status.CLOSED, Ticket.Status.REOPENED


@pytest.mark.django_db
class TestReopenOnReply:
    @pytest.mark.parametrize(
        "kind,mode,start,expected",
        [
            ("requester", "always", RESOLVED, REOPENED),
            ("requester", "always", CLOSED, REOPENED),
            ("requester", "resolved_only", RESOLVED, REOPENED),
            ("requester", "resolved_only", CLOSED, CLOSED),
            ("requester", "never", RESOLVED, RESOLVED),
            ("requester", "never", CLOSED, CLOSED),
            ("agent", "always", RESOLVED, REOPENED),
            ("agent", "always", CLOSED, REOPENED),
            ("agent", "resolved_only", RESOLVED, REOPENED),
            ("agent", "resolved_only", CLOSED, CLOSED),
            ("agent", "never", RESOLVED, RESOLVED),
            ("agent", "never", CLOSED, CLOSED),
        ],
    )
    def test_follows_reopen_on_reply_for_each_kind_of_reply_and_each_value(
        self, settings, customer, agent, kind, mode, start, expected
    ):
        reopen_config(settings, **{kind.upper(): mode})
        ticket = ticket_in(start, customer)

        emailed_reply(kind, ticket, agent)

        assert status_of(ticket) == expected

    def test_reopens_on_requester_replies_and_leaves_agent_replies_alone_by_default(self, customer, agent):
        requester_ticket = ticket_in(CLOSED, customer)
        agent_ticket = ticket_in(RESOLVED, customer)

        emailed_reply("requester", requester_ticket, agent)
        emailed_reply("agent", agent_ticket, agent)

        assert status_of(requester_ticket) == REOPENED
        assert status_of(agent_ticket) == RESOLVED

    def test_falls_back_to_the_defaults_when_config_holds_an_unknown_value_or_no_key(self, settings, customer, agent):
        settings.ESCALATED = {**settings.ESCALATED, "REOPEN_ON_REPLY": {"REQUESTER": "sometimes"}}
        requester_ticket = ticket_in(RESOLVED, customer)
        agent_ticket = ticket_in(RESOLVED, customer)

        emailed_reply("requester", requester_ticket, agent)
        emailed_reply("agent", agent_ticket, agent)

        assert status_of(requester_ticket) == REOPENED
        assert status_of(agent_ticket) == RESOLVED

    @pytest.mark.parametrize(
        "kind,configured,saved,expected",
        [("requester", "always", "never", RESOLVED), ("agent", "never", "always", REOPENED)],
    )
    def test_the_admin_setting_overrides_config(self, settings, customer, agent, kind, configured, saved, expected):
        reopen_config(settings, **{kind.upper(): configured})
        EscalatedSetting.set(f"reopen_on_{kind}_reply", saved)
        ticket = ticket_in(RESOLVED, customer)

        emailed_reply(kind, ticket, agent)

        assert status_of(ticket) == expected

    def test_does_not_reopen_for_an_internal_note_sent_by_email(self, settings, customer, agent):
        reopen_config(settings, AGENT="always")
        ticket = ticket_in(RESOLVED, customer)

        emailed_reply("agent", ticket, agent, body="#note\nChecked the logs.")

        assert status_of(ticket) == RESOLVED
        assert Reply.objects.get().is_internal_note is True


@pytest.mark.django_db
class TestRequesterQuotedReply:
    @pytest.fixture
    def body(self):
        return (FIXTURES / "apple-ios.txt").read_bytes().decode("utf-8")

    def test_keeps_a_requester_reply_whole_by_default_as_before(self, customer, agent, body):
        ticket = TicketFactory(requester=customer)

        inbound = emailed_reply("requester", ticket, agent, body=body)

        assert Reply.objects.get(pk=inbound.reply_id).body == body

    def test_cuts_quoted_history_when_turned_on_in_config(self, settings, customer, agent, body):
        settings.ESCALATED = {**settings.ESCALATED, "STRIP_QUOTED_REQUESTER_REPLIES": True}
        ticket = TicketFactory(requester=customer)

        inbound = emailed_reply("requester", ticket, agent, body=body)

        assert Reply.objects.get(pk=inbound.reply_id).body == "Thanks, that fixed it.\n\nSent from my iPhone"

    def test_cuts_quoted_history_when_turned_on_in_settings(self, customer, agent, body):
        EscalatedSetting.set("strip_quoted_requester_replies", "1")
        ticket = TicketFactory(requester=customer)

        inbound = emailed_reply("requester", ticket, agent, body=body)

        assert Reply.objects.get(pk=inbound.reply_id).body == "Thanks, that fixed it.\n\nSent from my iPhone"

    def test_a_forwarded_message_opens_a_ticket_with_its_quoted_history_intact(self, settings, customer):
        settings.ESCALATED = {**settings.ESCALATED, "STRIP_QUOTED_REQUESTER_REPLIES": True}
        body = "Please look at this.\n\n-----Original Message-----\nFrom: Vendor\nSent: Monday\n\nThe order is late."

        inbound = InboundEmailService.process(
            InboundMessage(
                from_email="sam@customer.test",
                from_name=None,
                to_email=f"support@{DOMAIN}",
                subject="FW: late order",
                body_text=body,
                body_html=None,
            ),
            adapter_name="mailgun",
        )

        assert Ticket.objects.get(pk=inbound.ticket_id).description == body
