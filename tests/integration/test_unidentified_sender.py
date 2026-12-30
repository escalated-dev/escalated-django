"""Mail whose From header names no single sender is nobody's mail."""

import json

import pytest
from django.contrib.auth import get_user_model
from django.test import RequestFactory

from escalated.mail.adapters.imap import IMAPAdapter
from escalated.mail.adapters.mailgun import MailgunAdapter
from escalated.mail.adapters.postmark import PostmarkAdapter
from escalated.mail.adapters.ses import SESAdapter
from escalated.models import Contact, EscalatedSetting, Ticket
from escalated.services.inbound_email_service import InboundEmailService
from tests.factories import UserFactory

TWO = "Jane <jane@example.com>, Eve <eve@example.org>"


def mailgun(**fields):
    return MailgunAdapter().parse_request(RequestFactory().post("/", {"recipient": "s@example.com", **fields}))


def postmark(**data):
    request = RequestFactory().post("/", data=json.dumps(data), content_type="application/json")
    return PostmarkAdapter().parse_request(request)


def test_mailgun():
    assert mailgun(**{"from": TWO, "sender": "jane@example.com"}).from_email == ""
    assert mailgun(**{"from": '"<eve@example.org>" <jane@example.com>'}).from_email == "jane@example.com"
    assert mailgun(sender="jane@example.com").from_email == "jane@example.com"


def test_postmark():
    jane = {"Email": "jane@example.com", "Name": "Jane"}
    assert postmark(From=TWO, FromFull=jane).from_email == ""
    assert postmark(From="Eve <eve@example.org>", FromFull=jane).from_email == ""
    message = postmark(From="Jane <Jane@example.com>", FromFull=jane)
    assert (message.from_email, message.from_name) == ("jane@example.com", "Jane")


def test_ses():
    header = {"name": "From", "value": "jane@example.com"}
    sender = SESAdapter._sender
    assert sender({"commonHeaders": {"from": ["Jane <jane@example.com>"]}}) == ("Jane", "jane@example.com")
    assert sender({"commonHeaders": {"from": ["jane@example.com", "eve@example.org"]}})[1] == ""
    assert sender({"commonHeaders": {"from": ["jane@example.com"]}, "headers": [header, header]})[1] == ""
    assert sender({"commonHeaders": {"from": []}, "source": "jane@example.com"})[1] == ""


def test_imap():
    adapter = IMAPAdapter()
    assert adapter._parse_raw_email(f"From: {TWO}\n\nHi").from_email == ""
    assert adapter._parse_raw_email("From: jane@example.com\nFrom: eve@example.org\n\nHi").from_email == ""
    assert adapter._parse_raw_email("From: Jane <jane@example.com>\n\nHi").from_email == "jane@example.com"


@pytest.mark.django_db
def test_an_unidentified_sender_is_matched_to_nobody():
    get_user_model().objects.create(username="no_email", email="")
    shared = UserFactory(username="shared_guest")
    EscalatedSetting.set("guest_policy_mode", "guest_user")
    EscalatedSetting.set("guest_policy_user_id", str(shared.pk))

    inbound = InboundEmailService.process(mailgun(**{"from": TWO, "subject": "Hi", "body-plain": "Text"}), "mailgun")

    ticket = Ticket.objects.get(pk=inbound.ticket_id)
    assert (ticket.requester_object_id, ticket.guest_email, ticket.contact_id) == (None, None, None)
    assert ticket.guest_name == TWO
    assert not Contact.objects.exists()
