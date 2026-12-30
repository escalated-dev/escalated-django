import imaplib
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError
from django.utils import timezone

from escalated.mail.adapters.imap import IMAPAdapter
from escalated.models import InboundEmail, Ticket
from escalated.services.inbound_email_service import InboundEmailService

pytestmark = pytest.mark.django_db


def mail(subject, message_id=None, body="Hello"):
    lines = ["From: Jane <jane@example.com>", "To: support@example.com", f"Subject: {subject}"]
    if message_id:
        lines.append(f"Message-ID: {message_id}")
    return ("\r\n".join(lines) + f"\r\n\r\n{body}\r\n").encode()


class FakeMailbox:
    """The parts of imaplib the adapter uses, over a dict of UID to raw message."""

    def __init__(self, messages):
        self.messages = messages
        self.seen = []
        self.fetched = []
        self.drop_connection_at = None

    def select(self, mailbox):
        return "OK", [b"1"]

    def response(self, code):
        return code, [b"77"]

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [b" ".join(uid for uid in self.messages if uid not in self.seen)]
        if command == "STORE":
            self.seen.append(args[0])
            return "OK", [None]
        uid, what = args
        if uid == self.drop_connection_at:
            raise imaplib.IMAP4.abort("connection lost")
        self.fetched.append(uid)
        if "PEEK" not in what:
            self.seen.append(uid)
        raw = self.messages[uid]
        return ("NO", [None]) if raw is None else ("OK", [(b"1 (BODY[] {1}", raw), b")"])

    def close(self):
        pass

    def logout(self):
        pass


@pytest.fixture
def mailbox(settings, monkeypatch):
    settings.ESCALATED = {
        "NOTIFICATION_CHANNELS": [],
        "WEBHOOK_URL": None,
        "INBOUND_EMAIL_ENABLED": True,
        "IMAP_HOST": "imap.example.com",
        "IMAP_USERNAME": "support",
        "IMAP_PASSWORD": "secret",
    }
    box = FakeMailbox({b"1": mail("First", "<1@x>"), b"2": mail("Second", "<2@x>"), b"3": mail("Third", "<3@x>")})
    monkeypatch.setattr(IMAPAdapter, "connect", lambda self: box)
    return box


def poll(**options):
    out = StringIO()
    call_command("poll_imap", stdout=out, stderr=out, **options)
    return out.getvalue()


def test_each_message_is_marked_read_after_its_outcome_is_saved(mailbox, monkeypatch):
    process = InboundEmailService.process

    def check(message, adapter_name="unknown"):
        assert len(mailbox.seen) == InboundEmail.objects.count()
        return process(message, adapter_name)

    monkeypatch.setattr(InboundEmailService, "process", staticmethod(check))
    poll()

    assert mailbox.seen == [b"1", b"2", b"3"]
    assert Ticket.objects.count() == 3


def test_mail_stays_unread_when_nothing_can_be_recorded(mailbox, monkeypatch):
    def broken(*args, **kwargs):
        raise DatabaseError("database is down")

    monkeypatch.setattr(InboundEmailService, "process", staticmethod(broken))
    monkeypatch.setattr(InboundEmailService, "record_unreadable", staticmethod(broken))
    poll()
    assert mailbox.seen == []

    monkeypatch.undo()
    monkeypatch.setattr(IMAPAdapter, "connect", lambda self: mailbox)
    poll()
    assert Ticket.objects.count() == 3


def test_a_lost_connection_leaves_the_rest_unread(mailbox):
    mailbox.drop_connection_at = b"2"
    output = poll()

    assert "stopped early" in output
    assert mailbox.seen == [b"1"]
    assert InboundEmail.objects.count() == 1


def test_an_unreadable_message_is_recorded_and_does_not_block_the_queue(mailbox, monkeypatch):
    mailbox.messages[b"1"] = None
    poll(limit=1)
    record = InboundEmail.objects.get()
    assert record.status == "failed"
    assert record.error_message.startswith("IMAP UID 1, UIDVALIDITY 77: ")

    poll(limit=1)
    assert mailbox.seen == [b"1", b"2"]
    assert Ticket.objects.get().subject == "Second"


def test_a_poll_downloads_at_most_the_limit(mailbox):
    output = poll(limit=2)

    assert mailbox.fetched == [b"1", b"2"]
    assert "1 message(s) left unread" in output
    with pytest.raises(CommandError):
        poll(limit=0)


def test_a_message_without_an_id_opens_one_ticket_when_it_is_seen_twice(mailbox):
    mailbox.messages = {b"1": mail("No id")}
    poll()
    mailbox.seen = []
    poll()

    assert Ticket.objects.count() == 1


def test_a_message_left_pending_is_taken_over_later(mailbox):
    mailbox.messages = {b"1": mail("First", "<1@x>")}
    record = InboundEmail.objects.create(
        message_id="<1@x>", from_email="jane@example.com", to_email="", subject="First", adapter="imap"
    )
    poll()
    assert mailbox.seen == []
    assert Ticket.objects.count() == 0

    InboundEmail.objects.filter(pk=record.pk).update(updated_at=timezone.now() - timedelta(minutes=11))
    poll()
    record.refresh_from_db()
    assert mailbox.seen == [b"1"]
    assert record.status == "processed"
    assert Ticket.objects.count() == 1
