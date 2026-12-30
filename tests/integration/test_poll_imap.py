import contextlib
import imaplib
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connection
from django.utils import timezone

from escalated import signals
from escalated.mail.adapters.imap import IMAPAdapter
from escalated.models import InboundEmail, Reply, Ticket, Workflow
from escalated.services.inbound_email_service import InboundEmailService
from tests.factories import UserFactory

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
        self.read_only = False

    def select(self, mailbox):
        return "OK", [b"1"]

    def response(self, code):
        return code, [b"77"]

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [b" ".join(uid for uid in self.messages if uid not in self.seen)]
        if command == "STORE":
            if self.read_only:
                return "NO", [b"read-only"]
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
        raise OperationalError("database is down")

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
    parse = IMAPAdapter._parse_raw_email

    def broken_first(self, raw):
        if "First" in raw:
            raise ValueError("bad header")
        return parse(self, raw)

    monkeypatch.setattr(IMAPAdapter, "_parse_raw_email", broken_first)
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


def test_mail_the_server_does_not_hand_over_stays_unread(mailbox, monkeypatch):
    mailbox.messages[b"1"] = None
    output = poll(limit=1)
    assert mailbox.seen == [b"2"]  # The refused one does not use up the limit.
    assert "Left unread: IMAP UID 1" in output
    assert InboundEmail.objects.count() == 1

    mailbox.messages = {b"1": None, b"2": None, b"3": None}
    mailbox.seen, mailbox.fetched = [], []
    monkeypatch.setattr(IMAPAdapter, "REFUSED_LIMIT", 2)
    poll()
    assert mailbox.fetched == [b"3", b"1"]  # On from where the last poll stopped.


def make_stale():
    InboundEmail.objects.update(updated_at=timezone.now() - timedelta(minutes=11))


def test_a_database_error_leaves_the_mail_unread_and_records_nothing(mailbox):
    with patch.object(InboundEmailService, "_find_ticket", side_effect=OperationalError("locked")):
        poll(limit=1)
    assert mailbox.seen == []
    assert not InboundEmail.objects.exists()

    poll()
    assert mailbox.seen == [b"2", b"3", b"1"]
    assert Ticket.objects.count() == 3


@pytest.mark.parametrize("is_reply", [False, True])
def test_work_saved_before_a_crash_is_not_done_twice(mailbox, is_reply):
    subject = "First"
    if is_reply:
        ticket = Ticket.objects.create(subject="T", description="D", guest_email="jane@example.com")
        subject = f"Re: [{ticket.reference}]"
    mailbox.messages = {b"1": mail(subject, "<1@x>")}

    class Killed(BaseException):
        pass

    with patch.object(InboundEmailService, "_handle_attachments", side_effect=Killed), pytest.raises(Killed):
        poll()
    record = InboundEmail.objects.get()
    assert (record.status, record.ticket_id is None, record.reply_id is None) == ("pending", False, not is_reply)

    poll()
    assert mailbox.seen == []  # Its worker may still be at it.

    make_stale()
    poll()
    record.refresh_from_db()
    assert mailbox.seen == [b"1"]
    assert record.status == "processed"
    assert "Attachments may be missing" in record.error_message
    assert (Ticket.objects.count(), Reply.objects.count()) == (1, int(is_reply))


def test_the_ticket_and_its_record_are_saved_together(mailbox):
    with patch.object(InboundEmailService, "_link", return_value=lambda row: 1 / 0):
        poll(limit=1)

    assert not Ticket.objects.exists()
    assert InboundEmail.objects.get().status == "failed"


def test_a_server_that_does_not_mark_mail_read_is_reported(mailbox):
    mailbox.read_only = True
    output = poll()

    assert "did not mark 3 message(s) read" in output
    assert Ticket.objects.count() == 3


def test_mail_that_stays_unread_does_not_block_the_mail_behind_it(mailbox):
    mailbox.read_only = True
    fetched = []
    for new in (None, b"4", None, None, None):
        if new:
            mailbox.messages[new] = mail("Fourth", "<4@x>")
        with contextlib.suppress(CommandError):
            poll(limit=1)
        fetched.append(mailbox.fetched[-1])

    # Up to the newest there was when the pass began, then from the oldest.
    assert fetched == [b"1", b"2", b"3", b"1", b"2"]


def test_a_reply_saved_before_a_crash_reopens_its_ticket(mailbox):
    ticket = Ticket.objects.create(subject="T", description="D", guest_email="jane@example.com", status="closed")
    mailbox.messages = {b"1": mail(f"Re: [{ticket.reference}]", "<1@x>")}

    class Killed(BaseException):
        pass

    with patch.object(InboundEmailService, "_reopen_after_reply", side_effect=Killed), pytest.raises(Killed):
        poll()

    ticket.refresh_from_db()
    assert (Reply.objects.count(), ticket.status) == (1, "reopened")


def test_a_failure_is_not_recorded_over_another_workers_claim(mailbox):
    mailbox.messages = {b"1": mail("First", "<1@x>")}
    taken = []

    def take_over(execute, sql, params, many, context):
        # Another worker claims the record just before the failure is written.
        if not taken and sql.startswith("UPDATE") and "failed" in params:
            taken.append(True)
            InboundEmail.objects.update(updated_at=timezone.now() + timedelta(minutes=1))
        return execute(sql, params, many, context)

    with (
        patch.object(InboundEmailService, "_process_message", side_effect=ValueError("broken")),
        connection.execute_wrapper(take_over),
    ):
        poll()

    assert taken
    assert InboundEmail.objects.get().status == "pending"


def test_reopening_does_not_write_over_a_later_change(mailbox):
    agent = UserFactory(username="agent")
    ticket = Ticket.objects.create(subject="T", description="D", guest_email="jane@example.com", status="closed")
    mailbox.messages = {b"1": mail(f"Re: [{ticket.reference}]", "<1@x>")}

    def assign_meanwhile(sender, **kwargs):
        Ticket.objects.filter(pk=ticket.pk).update(assigned_to=agent)

    reopened = []
    signals.reply_created.connect(assign_meanwhile)
    signals.ticket_reopened.connect(count := lambda **kwargs: reopened.append(kwargs["ticket"].pk))
    try:
        poll()
    finally:
        signals.reply_created.disconnect(assign_meanwhile)
        signals.ticket_reopened.disconnect(count)

    ticket.refresh_from_db()
    assert (ticket.status, ticket.assigned_to) == ("reopened", agent)
    assert reopened == [ticket.pk]


def test_a_workflow_on_the_reply_does_not_close_the_ticket_again(mailbox):
    now = timezone.now()
    ticket = Ticket.objects.create(
        subject="T", description="D", guest_email="jane@example.com", status="closed", resolved_at=now, closed_at=now
    )
    Workflow.objects.create(
        name="Raise",
        trigger_event="reply.created",
        conditions={"all": []},
        actions=[{"type": "change_priority", "value": "urgent"}],
    )
    mailbox.messages = {b"1": mail(f"Re: [{ticket.reference}]", "<1@x>")}
    poll()

    ticket.refresh_from_db()
    assert (ticket.priority, ticket.status) == ("urgent", "reopened")
    assert (ticket.resolved_at, ticket.closed_at) == (None, None)


def test_the_reopening_is_announced_before_the_reply(mailbox):
    ticket = Ticket.objects.create(subject="T", description="D", guest_email="jane@example.com", status="closed")
    Workflow.objects.create(
        name="Start",
        trigger_event="reply.created",
        conditions={"all": []},
        actions=[{"type": "change_status", "value": "in_progress"}],
    )
    mailbox.messages = {b"1": mail(f"Re: [{ticket.reference}]", "<1@x>")}

    seen = []
    signals.ticket_reopened.connect(reopened := lambda ticket, **kwargs: seen.append(("reopened", ticket.status)))
    signals.reply_created.connect(replied := lambda **kwargs: seen.append("reply"))
    try:
        poll()
    finally:
        signals.ticket_reopened.disconnect(reopened)
        signals.reply_created.disconnect(replied)

    ticket.refresh_from_db()
    assert seen == [("reopened", "reopened"), "reply"]
    assert ticket.status == "in_progress"


class LaggingReplica:
    """Sends reads of inbound emails to a replica, which does not exist here."""

    def db_for_read(self, model, **hints):
        return "replica" if model is InboundEmail else None

    def db_for_write(self, model, **hints):
        return None


def test_a_record_taken_over_is_read_where_it_was_claimed(mailbox, settings):
    mailbox.messages = {b"1": mail("First", "<1@x>")}
    InboundEmail.objects.create(message_id="<1@x>", from_email="jane@example.com", to_email="", subject="First")
    make_stale()
    settings.DATABASE_ROUTERS = [LaggingReplica()]
    poll()

    assert mailbox.seen == [b"1"]
    assert InboundEmail.objects.using("default").get().status == "processed"


def test_the_mail_left_unread_is_counted(mailbox):
    with patch.object(InboundEmailService, "_find_ticket", side_effect=[OperationalError("locked"), None]):
        output = poll(limit=2)

    assert mailbox.seen == [b"2"]
    assert "2 message(s) left unread" in output
