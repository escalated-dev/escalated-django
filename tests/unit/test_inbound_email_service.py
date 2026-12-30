import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import OperationalError, connection
from django.test import RequestFactory
from django.utils import timezone

from escalated.mail.inbound_message import InboundMessage
from escalated.mail.message_id_util import build_reply_to
from escalated.models import InboundEmail, Reply, Ticket
from escalated.services.inbound_email_service import InboundEmailService
from escalated.views.inbound import inbound_webhook
from tests.factories import DepartmentFactory, TicketFactory, UserFactory

SECRET = "test-secret"
DOMAIN = "support.example.com"


@pytest.fixture
def escalated_settings(settings):
    settings.ESCALATED = {
        "NOTIFICATION_CHANNELS": [],
        "WEBHOOK_URL": None,
        "EMAIL_DOMAIN": DOMAIN,
        "EMAIL_INBOUND_SECRET": "",
    }
    return settings


@pytest.fixture
def with_secret(escalated_settings):
    escalated_settings.ESCALATED = {**escalated_settings.ESCALATED, "EMAIL_INBOUND_SECRET": SECRET}
    return escalated_settings


@pytest.fixture
def requester(db):
    return UserFactory(username="owner", email="owner@example.com")


def message(**overrides):
    attrs = {
        "from_email": "owner@example.com",
        "from_name": "Owner",
        "to_email": f"support@{DOMAIN}",
        "subject": "Question",
        "body_text": "Hello",
        "body_html": None,
        "message_id": f"<{uuid.uuid4().hex}@mail.example.net>",
    }
    attrs.update(overrides)
    return InboundMessage(**attrs)


def process(msg):
    return InboundEmailService.process(msg, adapter_name="mailgun")


@pytest.mark.django_db
def test_unidentified_deliveries_open_separate_tickets(escalated_settings):
    # IMAP returns an empty string for a message without a Message-ID header.
    first = process(message(subject="First question", message_id=""))
    second = process(message(subject="Second question", message_id=""))

    assert first.ticket_id and second.ticket_id and first.ticket_id != second.ticket_id
    assert first.message_id is None and second.message_id is None


@pytest.mark.django_db
def test_overlapping_deliveries_return_the_same_ticket(escalated_settings):
    mail = message()
    delivered = []
    waiting = True

    def complete_other_delivery(execute, sql, params, many, context):
        nonlocal waiting
        result = execute(sql, params, many, context)
        if (
            waiting
            and sql.startswith("SELECT")
            and InboundEmail._meta.db_table in sql
            and mail.message_id in (params or ())
        ):
            # Both workers saw an empty inbox. Let the second one finish before
            # the first attempts to insert its audit record.
            waiting = False
            delivered.append(process(mail))
        return result

    with connection.execute_wrapper(complete_other_delivery):
        inbound = process(mail)

    assert [record.ticket_id for record in delivered] == [inbound.ticket_id]
    assert Ticket.objects.count() == 1


@pytest.mark.django_db
class TestWithoutInboundSecret:
    def test_requester_reply_by_subject_reference_is_accepted(self, escalated_settings, requester):
        ticket = TicketFactory(requester=requester)

        inbound = process(message(from_email="Owner@Example.com", subject=f"RE: [{ticket.reference}] Question"))

        assert inbound.ticket_id == ticket.pk
        assert inbound.reply is not None
        assert inbound.reply.author == requester

    def test_guest_reply_threads_through_canonical_in_reply_to(self, escalated_settings):
        ticket = TicketFactory(guest_email="guest@example.com", guest_token="t" * 32)

        inbound = process(message(from_email="guest@example.com", in_reply_to=f"<ticket-{ticket.pk}@{DOMAIN}>"))

        assert inbound.ticket_id == ticket.pk
        assert inbound.reply is not None
        assert inbound.reply.author is None

    def test_stranger_quoting_subject_reference_gets_a_new_ticket(self, escalated_settings, requester):
        ticket = TicketFactory(requester=requester)

        inbound = process(message(from_email="stranger@example.net", subject=f"RE: [{ticket.reference}] Your order"))

        assert inbound.status == "processed"
        assert inbound.ticket_id != ticket.pk
        assert inbound.reply_id is None
        assert Reply.objects.filter(ticket=ticket).count() == 0
        assert Ticket.objects.get(pk=inbound.ticket_id).guest_email == "stranger@example.net"

    def test_stranger_threading_onto_closed_ticket_does_not_reopen_it(self, escalated_settings, requester):
        ticket = TicketFactory(requester=requester, status=Ticket.Status.CLOSED)

        inbound = process(
            message(
                from_email="stranger@example.net",
                subject=f"RE: [{ticket.reference}] Closed",
                in_reply_to=f"<ticket-{ticket.pk}@{DOMAIN}>",
            )
        )

        ticket.refresh_from_db()
        assert inbound.ticket_id != ticket.pk
        assert ticket.status == Ticket.Status.CLOSED
        assert Reply.objects.filter(ticket=ticket).count() == 0

    def test_requester_reply_reopens_closed_ticket(self, escalated_settings, requester):
        ticket = TicketFactory(requester=requester, status=Ticket.Status.CLOSED)

        inbound = process(message(subject=f"RE: [{ticket.reference}] Closed"))

        ticket.refresh_from_db()
        assert inbound.ticket_id == ticket.pk
        assert ticket.status == Ticket.Status.REOPENED


@pytest.mark.django_db
class TestWithInboundSecret:
    def test_spoofed_agent_from_is_not_posted_as_the_agent(self, with_secret, requester):
        agent = UserFactory(username="agent", email="agent@example.com")
        DepartmentFactory().agents.add(agent)
        ticket = TicketFactory(requester=requester)

        inbound = process(
            message(
                from_email="agent@example.com",
                to_email=build_reply_to(ticket.pk, SECRET, DOMAIN),
                subject=f"RE: [{ticket.reference}] Update",
                in_reply_to=f"<ticket-{ticket.pk}@{DOMAIN}>",
            )
        )

        assert inbound.ticket_id != ticket.pk
        assert Reply.objects.filter(ticket=ticket).count() == 0
        assert Reply.objects.filter(author=agent).count() == 0

    def test_signed_reply_to_is_required(self, with_secret, requester):
        ticket = TicketFactory(requester=requester)

        inbound = process(
            message(subject=f"RE: [{ticket.reference}] Question", in_reply_to=f"<ticket-{ticket.pk}@{DOMAIN}>")
        )

        assert inbound.ticket_id != ticket.pk
        assert Reply.objects.filter(ticket=ticket).count() == 0

    def test_forged_signature_is_rejected(self, with_secret, requester):
        ticket = TicketFactory(requester=requester)

        inbound = process(message(to_email=f"reply+{ticket.pk}.deadbeef@{DOMAIN}"))

        assert inbound.ticket_id != ticket.pk
        assert Reply.objects.filter(ticket=ticket).count() == 0

    def test_signed_requester_reply_is_accepted_and_reopens(self, with_secret, requester):
        ticket = TicketFactory(requester=requester, status=Ticket.Status.RESOLVED)

        inbound = process(message(from_email="Owner@Example.com", to_email=build_reply_to(ticket.pk, SECRET, DOMAIN)))

        ticket.refresh_from_db()
        assert inbound.ticket_id == ticket.pk
        assert inbound.reply.author == requester
        assert ticket.status == Ticket.Status.REOPENED


@pytest.mark.django_db
def test_a_webhook_is_asked_to_retry_while_its_message_is_pending(escalated_settings):
    escalated_settings.ESCALATED = {**escalated_settings.ESCALATED, "INBOUND_EMAIL_ENABLED": True}
    mail = message()
    InboundEmail.objects.create(message_id=mail.message_id, from_email="", to_email="", subject="", adapter="mailgun")

    with patch("escalated.views.inbound.get_adapter") as adapter:
        adapter.return_value.parse_request.return_value = mail

        def deliver():
            return inbound_webhook(RequestFactory().post("/"), "mailgun").status_code

        assert deliver() == 503
        InboundEmail.objects.update(updated_at=timezone.now() - timedelta(minutes=11))
        assert deliver() == 200
    assert Ticket.objects.count() == 1


@pytest.mark.django_db
def test_a_late_database_error_is_raised_only_when_a_retry_is_recognised(escalated_settings):
    with patch.object(InboundEmailService, "_handle_attachments", side_effect=OperationalError("gone")):
        assert process(message(message_id="")).status == "processed"
        with pytest.raises(OperationalError):
            process(message())

    assert Ticket.objects.count() == 2


@pytest.mark.django_db
@pytest.mark.parametrize("is_reply", [False, True])
def test_a_worker_that_lost_its_record_saves_nothing(escalated_settings, requester, is_reply):
    mail = message()
    if is_reply:
        ticket = process(message()).ticket
        mail = message(subject=f"Re: [{ticket.reference}]")
    tickets = Ticket.objects.count()
    find = InboundEmailService._find_ticket
    results = []

    def stall(msg):
        if not results:
            results.append(None)
            InboundEmail.objects.filter(message_id=mail.message_id).update(
                updated_at=timezone.now() - timedelta(minutes=11)
            )
            results[0] = process(mail)
        return find(msg)

    with patch.object(InboundEmailService, "_find_ticket", side_effect=stall):
        late = process(mail)

    assert (late.ticket_id, late.status) == (results[0].ticket_id, "processed")
    assert (Ticket.objects.count(), Reply.objects.count()) == ((tickets, 1) if is_reply else (1, 0))
