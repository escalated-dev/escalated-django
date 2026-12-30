import contextlib
import html as html_module
import logging
import os
import re
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import InterfaceError, OperationalError, router, transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import gettext as _

from escalated.conf import get_setting
from escalated.mail import html_sanitizer, quoted_reply, sender_authentication
from escalated.mail.inbound_message import InboundMessage
from escalated.mail.message_id_util import (
    is_agent_reply_to,
    parse_ticket_id_from_message_id,
    verify_agent_reply_to,
    verify_reply_to,
)
from escalated.mail.threading import get_inbound_secret
from escalated.models import Contact, InboundEmail, Ticket
from escalated.support import inbound_email_settings

logger = logging.getLogger("escalated")

# Pattern to match ticket references in subject lines, e.g. [ESC-A1B2C3]
REFERENCE_PATTERN = re.compile(r"\[([A-Za-z]+-[A-Za-z0-9]+)\]")


class InboundEmailTakenOver(Exception):
    """Another worker has claimed the record of the message being processed."""


class InboundEmailService:
    """
    Service responsible for processing inbound emails and converting them
    into tickets or replies within the Escalated system.

    Processing flow:
    1. Check for duplicate message_id
    2. Create InboundEmail log record
    3. A message sent to a staff member's own Reply-To (agent reply by
       email, docs/agent-email-replies.md) either posts on the ticket as
       them or is rejected; it never opens a ticket
    4. Find an existing ticket (signed Reply-To when a secret is set,
       otherwise Message-ID headers and the subject reference)
    5. Reply as the ticket's requester when the sender is that requester;
       otherwise create a new ticket (registered user, or guest)
    6. Reopen a resolved/closed ticket on an accepted reply, as
       reopen_on_reply says (requester default: always)
    7. Handle attachments
    8. Update InboundEmail record with result
    """

    # Why an agent's emailed reply was refused. Stored on the inbound email
    # (status "rejected", reason in error_message). The first two never send
    # a notice: the address was forged or names nobody, so there is no one
    # trustworthy to tell.
    REJECT_INVALID_ADDRESS = "invalid_address"
    REJECT_UNKNOWN_USER = "unknown_user"
    REJECT_TICKET_NOT_FOUND = "ticket_not_found"
    REJECT_SENDER_MISMATCH = "sender_mismatch"
    REJECT_NO_ACCESS = "no_access"
    REJECT_DOMAIN_NOT_ALLOWED = "domain_not_allowed"
    REJECT_NOT_AUTHENTICATED = "not_authenticated"
    # Header-based sender results, but no trusted authserv-id configured.
    REJECT_AUTHENTICATION_NOT_CONFIGURED = "authentication_not_configured"
    REJECT_EMPTY_BODY = "empty_body"

    SILENT_REJECTIONS = (REJECT_INVALID_ADDRESS, REJECT_UNKNOWN_USER)

    # Rejection notices one staff member can receive per hour.
    REJECTION_NOTICES_PER_HOUR = 3

    # First line that turns an agent's emailed reply into an internal note.
    NOTE_COMMAND = "#note"

    ALLOWED_TAGS = html_sanitizer.TAGS

    BLOCKED_EXTENSIONS = {
        "exe",
        "bat",
        "cmd",
        "com",
        "msi",
        "scr",
        "pif",
        "vbs",
        "vbe",
        "js",
        "jse",
        "wsf",
        "wsh",
        "ps1",
        "psm1",
        "psd1",
        "reg",
        "cpl",
        "hta",
        "inf",
        "lnk",
        "sct",
        "shb",
        "sys",
        "drv",
        "php",
        "phtml",
        "php3",
        "php4",
        "php5",
        "phar",
        "sh",
        "bash",
        "csh",
        "ksh",
        "pl",
        "py",
        "rb",
        "dll",
        "so",
        "dylib",
    }

    @staticmethod
    def _sanitize_html(html: str | None) -> str | None:
        """Reduce HTML to ordinary formatting (:mod:`escalated.mail.html_sanitizer`)."""
        if not html or not html.strip():
            return html
        return html_sanitizer.sanitize(html, InboundEmailService.ALLOWED_TAGS)

    @staticmethod
    def _get_sanitized_body(message, strip_quotes: bool = False) -> str:
        """Return the best available body, sanitizing HTML if no plain text is available.

        With ``strip_quotes``, quoted history is cut first
        (:mod:`escalated.mail.quoted_reply`).
        """
        if message.body_text:
            return quoted_reply.strip_text(message.body_text) if strip_quotes else message.body_text
        if message.body_html:
            html = quoted_reply.strip_html(message.body_html) if strip_quotes else message.body_html
            return InboundEmailService._sanitize_html(html) or ""
        return ""

    @staticmethod
    def process(message: InboundMessage, adapter_name: str = "unknown") -> InboundEmail:
        """
        Process a single inbound email message.

        Args:
            message: Normalized InboundMessage from an adapter.
            adapter_name: Name of the adapter that produced this message.

        Returns:
            InboundEmail record with processing result.

        Raises OperationalError or InterfaceError when the database fails for
        a moment. Nothing is recorded then, or, once the ticket or reply is
        saved, a pending record that names it. The mail should be offered again.
        One without a Message-ID could not be recognised then, so once its
        ticket or reply is saved the error is only logged.
        """
        fields = {
            "from_email": message.from_email,
            "from_name": message.from_name,
            "to_email": message.to_email,
            "subject": message.subject,
            "body_text": message.body_text,
            "body_html": InboundEmailService._sanitize_html(message.body_html),
            "raw_headers": "\n".join(f"{k}: {v}" for k, v in message.headers.items()) if message.headers else None,
            "adapter": adapter_name,
            "status": InboundEmail.Status.PENDING,
        }
        if message.message_id and message.message_id.strip():
            # The unique constraint resolves simultaneous arrivals. Only the
            # worker that created the receipt processes the message.
            inbound, created = InboundEmail.objects.get_or_create(message_id=message.message_id, defaults=fields)
            if not created and not InboundEmailService._reclaim(inbound, fields):
                InboundEmailService._finish_interrupted(inbound)
                logger.info("Skipping duplicate inbound email (message_id=%s)", message.message_id)
                return inbound
        else:
            inbound = InboundEmail.objects.create(message_id=None, **fields)

        claimed_at = inbound.updated_at
        try:
            # A reply sent to a staff member's own Reply-To. Handled completely
            # here: it either posts on the ticket as that staff member or is
            # rejected, and never opens a ticket.
            agent_address = InboundEmailService._agent_reply_address(message)
            if agent_address is not None:
                InboundEmailService._process_agent_reply(message, agent_address, inbound)
                return inbound

            ticket, reply = InboundEmailService._process_message(message, inbound)
            inbound.mark_processed(ticket, reply)
            logger.info(
                f"Inbound email processed: {message.from_email} -> "
                f"ticket {ticket.reference}" + (f" (reply #{reply.pk})" if reply else " (new ticket)")
            )
        except InboundEmailTakenOver:
            logger.warning(f"Inbound email {inbound.pk} was taken over by another worker")
            inbound.refresh_from_db(using=router.db_for_write(InboundEmail))
        except InboundEmailService.RETRYABLE as exc:
            # Without the record, the next delivery of this mail starts afresh.
            unsaved = InboundEmail.objects.filter(
                pk=inbound.pk, updated_at=claimed_at, status=InboundEmail.Status.PENDING, ticket__isnull=True
            )
            try:
                saved = not unsaved.delete()[0]
            except InboundEmailService.RETRYABLE:
                saved = inbound.ticket_id is not None
            if (message.message_id or "").strip() or not saved:
                raise
            logger.error(f"Inbound email {inbound.pk} without a Message-ID was saved, but not finished: {exc}")
            with contextlib.suppress(*InboundEmailService.RETRYABLE):
                inbound.mark_processed(inbound.ticket, inbound.reply)
        except Exception as exc:
            # Not when another worker has taken the record over since.
            InboundEmail.objects.filter(
                pk=inbound.pk, updated_at=inbound.updated_at, status=InboundEmail.Status.PENDING
            ).update(status=InboundEmail.Status.FAILED, error_message=str(exc), updated_at=timezone.now())
            inbound.refresh_from_db(using=router.db_for_write(InboundEmail))
            logger.error(f"Failed to process inbound email from {message.from_email}: {exc}")

        return inbound

    # The database failed, not the message.
    RETRYABLE = (OperationalError, InterfaceError)

    # How long a record may stay pending before a redelivery may take it over.
    STALE_PENDING_MINUTES = 10

    @staticmethod
    def _reclaim(inbound: InboundEmail, fields: dict) -> bool:
        """
        Claim a record left pending for longer than STALE_PENDING_MINUTES, whose
        worker most likely died, for another attempt. One that already has a
        ticket is never claimed. The conditions are part of the update, so
        concurrent retries cannot both claim it.
        """
        stale_before = timezone.now() - timedelta(minutes=InboundEmailService.STALE_PENDING_MINUTES)
        claimed = InboundEmail.objects.filter(
            pk=inbound.pk,
            ticket__isnull=True,
            status=InboundEmail.Status.PENDING,
            updated_at__lt=stale_before,
        ).update(**fields, updated_at=timezone.now())
        if claimed:
            inbound.refresh_from_db(using=router.db_for_write(InboundEmail))
        return bool(claimed)

    @staticmethod
    def _finish_interrupted(inbound: InboundEmail) -> None:
        """
        Close a stale pending record whose ticket or reply was saved: doing the
        work again would post it twice. Its attachments may be missing, so the
        record says that.
        """
        stale_before = timezone.now() - timedelta(minutes=InboundEmailService.STALE_PENDING_MINUTES)
        finished = InboundEmail.objects.filter(
            pk=inbound.pk,
            ticket__isnull=False,
            status=InboundEmail.Status.PENDING,
            updated_at__lt=stale_before,
        ).update(
            status=InboundEmail.Status.PROCESSED,
            error_message="Processing was interrupted after the message was saved. Attachments may be missing.",
            processed_at=timezone.now(),
            updated_at=timezone.now(),
        )
        if finished:
            logger.warning(f"Inbound email {inbound.pk} was interrupted; its attachments may be missing")
            inbound.refresh_from_db(using=router.db_for_write(InboundEmail))

    @staticmethod
    def _link(inbound: InboundEmail, ticket=None, reopen: bool = False):
        """
        An ``on_saved`` callback that names the new ticket, or reply on
        ``ticket``, on the record. When another worker has taken the record
        over since, it raises, which undoes the new ticket or reply. With
        ``reopen`` the ticket is reopened along with the reply, so a worker that
        dies right after does not leave the reply on a closed ticket.
        """

        def save(row):
            links = {"ticket": ticket or row, "reply": row if ticket else None, "updated_at": timezone.now()}
            held = InboundEmail.objects.filter(
                pk=inbound.pk,
                updated_at=inbound.updated_at,
                status=InboundEmail.Status.PENDING,
                ticket__isnull=True,
            )
            if not held.update(**links):
                raise InboundEmailTakenOver
            if reopen:
                old_status = ticket.status
                if Ticket.objects.filter(pk=ticket.pk, status=old_status).update(
                    status=Ticket.Status.REOPENED, resolved_at=None, closed_at=None, updated_at=timezone.now()
                ):
                    inbound.reopened_from = old_status
                # What saves the ticket on the reply's signals must not close it again.
                ticket.refresh_from_db(using=router.db_for_write(Ticket))
            for name, value in links.items():
                setattr(inbound, name, value)

        return save

    @staticmethod
    def record_unreadable(
        adapter_name: str, error: Exception, message: InboundMessage | None = None, mailbox_id: str | None = None
    ) -> InboundEmail:
        """
        Record a message that could not be read or logged, so a poller can
        count it as handled. Holds only what fits in any database; the message
        itself stays in the mailbox, where ``mailbox_id`` names it.
        """

        def text(value, length):
            clean = str(value or "").replace("\0", "").encode("utf-8", "replace").decode("utf-8")
            return clean[:length]

        return InboundEmail.objects.create(
            from_email=text(getattr(message, "from_email", ""), 250),
            to_email=text(getattr(message, "to_email", ""), 250),
            subject=text(getattr(message, "subject", ""), 200),
            status=InboundEmail.Status.FAILED,
            error_message=text(f"{mailbox_id}: {error}" if mailbox_id else error, 1000),
            adapter=adapter_name,
            processed_at=timezone.now(),
        )

    @staticmethod
    def _process_message(message: InboundMessage, inbound: InboundEmail):
        """
        Core processing logic. Returns (ticket, reply_or_none).

        Raises an exception on failure (caught by process()).
        """
        from escalated.drivers import get_driver

        driver = get_driver()

        ticket = InboundEmailService._find_ticket(message)

        # A thread match alone is not enough to post on a ticket: the sender
        # must also be the ticket's requester, and the reply is posted as that
        # requester, never as an identity named by the unauthenticated From
        # header. Anything else becomes a new ticket, so no mail is lost.
        if ticket is not None and InboundEmailService._is_requester_sender(ticket, message.from_email):
            author = ticket.requester
            reply = InboundEmailService._add_reply(driver, ticket, author, message, inbound)

            # Only an accepted reply reopens a resolved or closed ticket, as
            # reopen_on_reply.requester says (default: always, as before).
            InboundEmailService._reopen_after_reply(driver, ticket, "requester", author, inbound)

            # Handle attachments on the reply
            InboundEmailService._handle_attachments(reply, message.attachments)

            return ticket, reply

        if ticket is not None:
            logger.info(f"Inbound email matched ticket {ticket.reference} but not its requester; opening a new ticket")

        # New ticket. Resolve the sender as a registered user first.
        User = get_user_model()
        # Without an identified sender nobody may be matched, least of all a
        # user who has no email address.
        sender = (message.from_email or "").strip()
        user = User.objects.filter(email__iexact=sender).first() if sender else None
        ticket, reply = InboundEmailService._create_ticket(driver, user, message, inbound)

        # Handle attachments on the ticket
        InboundEmailService._handle_attachments(ticket, message.attachments)

        return ticket, reply

    @staticmethod
    def _find_ticket(message: InboundMessage):
        """
        Find the ticket an inbound email belongs to, or None.

        With ``EMAIL_INBOUND_SECRET`` configured, outbound mail carries the
        signed Reply-To (``reply+{id}.{hmac8}@domain``) and only that address
        links mail to a ticket: Message-IDs and subject references are
        guessable. Without a secret the unsigned chain is used: our canonical
        Message-ID in In-Reply-To / References, the subject reference, then
        Message-IDs of earlier inbound emails.
        """
        secret = get_inbound_secret()
        if secret:
            ticket_id = verify_reply_to((message.to_email or "").strip(), secret)
            if ticket_id is None:
                return None
            return Ticket.objects.filter(pk=ticket_id).first()

        header_ids = []
        if message.in_reply_to:
            header_ids.append(message.in_reply_to.strip())
        if message.references:
            header_ids.extend(reversed(message.references.strip().split()))

        for raw in header_ids:
            ticket_id = parse_ticket_id_from_message_id(raw)
            if ticket_id is not None:
                ticket = Ticket.objects.filter(pk=ticket_id).first()
                if ticket is not None:
                    return ticket

        ticket = InboundEmailService._find_ticket_by_reference(message.subject or "")
        if ticket is None and message.in_reply_to:
            ticket = InboundEmailService._find_ticket_by_message_id(message.in_reply_to)
        if ticket is None and message.references:
            ticket = InboundEmailService._find_ticket_by_references(message.references)
        return ticket

    @staticmethod
    def _is_requester_sender(ticket, from_email: str | None) -> bool:
        """Whether From is the ticket's guest email or its requester's email."""
        sender = (from_email or "").strip().lower()
        if not sender:
            return False
        if ticket.guest_email and ticket.guest_email.strip().lower() == sender:
            return True
        requester = ticket.requester if ticket.requester_object_id else None
        requester_email = getattr(requester, "email", None) or ""
        return requester_email.strip().lower() == sender

    @staticmethod
    def _reopen_after_reply(driver, ticket, kind: str, causer, inbound: InboundEmail):
        """
        Log and announce, once, that :meth:`_link` reopened the ticket along
        with the reply. The driver does so before the reply's own signals.
        """
        if inbound.reply_id is None:
            # A driver that keeps replies elsewhere: nothing was reopened yet.
            if InboundEmailService._reopens(ticket, kind):
                driver.transition_status(ticket, causer, Ticket.Status.REOPENED)
        elif getattr(inbound, "reopened_from", None):
            old_status, inbound.reopened_from = inbound.reopened_from, None
            driver.status_changed(ticket, causer, old_status, Ticket.Status.REOPENED)

    @staticmethod
    def _reopens(ticket, kind: str) -> bool:
        """
        Whether an emailed reply reopens a resolved or closed ticket, as
        reopen_on_reply says for this kind of reply ("requester" or "agent"):
        always (resolved or closed), resolved_only, or never.
        """
        mode = inbound_email_settings.reopen_on_reply(kind)
        if mode == inbound_email_settings.REOPEN_ALWAYS:
            return ticket.status in (Ticket.Status.RESOLVED, Ticket.Status.CLOSED)
        if mode == inbound_email_settings.REOPEN_RESOLVED_ONLY:
            return ticket.status == Ticket.Status.RESOLVED
        return False

    # ----- Agent reply by email -----

    @staticmethod
    def _agent_reply_address(message: InboundMessage):
        """Reserve old agent addresses even after the host turns off replies."""
        for address in message.recipient_addresses():
            if is_agent_reply_to(address):
                return address
        return None

    @staticmethod
    def _process_agent_reply(message: InboundMessage, address: str, inbound: InboundEmail):
        """
        Post a staff member's emailed reply on the ticket, or reject it.

        An out-of-office or other automatic reply is ignored first (status
        "ignored", no notice). Identity comes from the signed address alone.
        Every one of these must hold, in this order, or the message is
        rejected with the reason shown:

          1. the address MAC verifies                  invalid_address (no notice)
          2. the user it names exists                  unknown_user (no notice)
          3. the ticket it names exists                ticket_not_found
          4. From equals the user's stored email       sender_mismatch
          5. the user is an active agent or admin and
             may reply to the ticket (department and
             account scoping, roles and permissions
             when on)                                  no_access
          6. From's domain is allowed, when a list is
             set (agent_replies_allowed_domains)       domain_not_allowed
          7. sender authentication passes, when
             agent_replies_require_authentication      not_authenticated, or
             (header results with no trusted
             authserv-id configured)                   authentication_not_configured
          8. text is left after cutting quoted history empty_body

        A first line of exactly "#note" makes it an internal note, which also
        needs the internal-note permission (no_access otherwise).
        """
        from escalated.drivers import get_driver

        if InboundEmailService._is_auto_reply(message):
            inbound.mark_ignored("auto_reply")
            logger.info(f"Ignored an automatic reply to an agent address (inbound email {inbound.pk})")
            return

        verified = verify_agent_reply_to(address, get_inbound_secret())
        if verified is None or not inbound_email_settings.agent_replies_enabled():
            InboundEmailService._reject_agent_reply(inbound, InboundEmailService.REJECT_INVALID_ADDRESS)
            return
        ticket_id, user_id = verified

        agent = InboundEmailService._find_user_by_id(user_id)
        if agent is None:
            InboundEmailService._reject_agent_reply(
                inbound, InboundEmailService.REJECT_UNKNOWN_USER, ticket_id=ticket_id
            )
            return

        ticket = Ticket.objects.filter(pk=ticket_id).first()
        if ticket is None:
            InboundEmailService._reject_agent_reply(
                inbound, InboundEmailService.REJECT_TICKET_NOT_FOUND, agent=agent, ticket_id=ticket_id
            )
            return

        reason = InboundEmailService._agent_reply_check(message, agent, ticket)
        if reason is not None:
            InboundEmailService._reject_agent_reply(inbound, reason, agent=agent, ticket=ticket)
            return

        body, is_note = InboundEmailService._agent_reply_body(message)
        if is_note and not InboundEmailService._may_add_note(agent, ticket):
            InboundEmailService._reject_agent_reply(
                inbound, InboundEmailService.REJECT_NO_ACCESS, agent=agent, ticket=ticket
            )
            return
        if not InboundEmailService._plain_text(body).strip():
            InboundEmailService._reject_agent_reply(
                inbound, InboundEmailService.REJECT_EMPTY_BODY, agent=agent, ticket=ticket
            )
            return

        # Through the driver, so reply_created fires and the customer is
        # mailed exactly as for a reply typed in the app. A note fires
        # internal_note_added instead and mails no customer.
        driver = get_driver()
        reply = driver.add_reply(
            ticket,
            agent,
            {
                "body": body,
                "is_internal_note": is_note,
                "metadata": {"source": "inbound_email", "message_id": message.message_id},
                "on_saved": InboundEmailService._link(
                    inbound, ticket, reopen=not is_note and InboundEmailService._reopens(ticket, "agent")
                ),
                "after_saved": lambda: InboundEmailService._reopen_after_reply(driver, ticket, "agent", agent, inbound),
            },
        )
        InboundEmailService._handle_attachments(reply, message.attachments)
        if not is_note:
            InboundEmailService._reopen_after_reply(driver, ticket, "agent", agent, inbound)

        inbound.mark_processed(ticket, reply)
        logger.info(
            f"Agent email reply posted on ticket {ticket.reference} "
            f"(inbound email {inbound.pk}, reply {reply.pk}, internal note: {is_note})"
        )

    @staticmethod
    def _agent_reply_check(message: InboundMessage, agent, ticket):
        """Checks 4 to 7 of :meth:`_process_agent_reply`: the rejection reason, or None."""
        stored_email = InboundEmailService._normalize_email(getattr(agent, "email", None))
        if not stored_email or InboundEmailService._normalize_email(message.from_email) != stored_email:
            return InboundEmailService.REJECT_SENDER_MISMATCH

        if not InboundEmailService._may_reply(agent, ticket):
            return InboundEmailService.REJECT_NO_ACCESS

        allowed_domains = inbound_email_settings.agent_replies_allowed_domains()
        if allowed_domains and message.from_domain() not in allowed_domains:
            return InboundEmailService.REJECT_DOMAIN_NOT_ALLOWED

        if inbound_email_settings.agent_replies_require_authentication():
            result = sender_authentication.evaluate(
                message.authentication, message.from_domain(), inbound_email_settings.trusted_authserv_ids()
            )
            if result == sender_authentication.RESULT_NOT_CONFIGURED:
                return InboundEmailService.REJECT_AUTHENTICATION_NOT_CONFIGURED
            if result != sender_authentication.RESULT_PASS:
                return InboundEmailService.REJECT_NOT_AUTHENTICATED

        return None

    @staticmethod
    def _may_reply(agent, ticket) -> bool:
        """
        Still an active agent or admin, allowed to reply to the ticket
        (department visibility and account scoping, as the agent screens
        apply them) and, while roles and permissions are on, holding
        reply.create.
        """
        from escalated.access import allows
        from escalated.permissions import can_reply_ticket
        from escalated.services.agent_panel import is_staff_user

        if getattr(agent, "is_active", True) is False:
            return False
        return is_staff_user(agent) and can_reply_ticket(agent, ticket) and allows(agent, "reply.create")

    @staticmethod
    def _may_add_note(agent, ticket) -> bool:
        from escalated.access import allows
        from escalated.permissions import can_add_note

        return can_add_note(agent, ticket) and allows(agent, "reply.create_internal")

    @staticmethod
    def _agent_reply_body(message: InboundMessage):
        """The text to post for an agent's emailed reply, with quoted history cut, and whether it is a note."""
        if message.body_text:
            return InboundEmailService._extract_note_command(
                quoted_reply.strip_text(message.body_text, keep_whole_if_empty=False)
            )
        if message.body_html:
            html = quoted_reply.strip_html(message.body_html, keep_whole_if_empty=False)
            html, is_note = InboundEmailService._extract_note_command_from_html(html)
            return InboundEmailService._sanitize_html(html) or "", is_note
        return "", False

    @staticmethod
    def _extract_note_command(text: str):
        lines = re.split(r"\r\n|\r|\n", text)
        for index, line in enumerate(lines):
            if not line.strip():
                continue
            if line.strip().lower() != InboundEmailService.NOTE_COMMAND:
                return text, False
            del lines[index]
            return "\n".join(lines).strip(), True
        return text, False

    @staticmethod
    def _extract_note_command_from_html(html: str):
        plain = re.sub(r"<br\s*/?>|</(p|div|li|h[1-6])>", "\n", html, flags=re.IGNORECASE)
        _, is_note = InboundEmailService._extract_note_command(InboundEmailService._plain_text(plain))
        if not is_note:
            return html, False
        pattern = re.escape(InboundEmailService.NOTE_COMMAND) + r"\s*(<br\s*/?>)?"
        return re.sub(pattern, "", html, count=1, flags=re.IGNORECASE), True

    @staticmethod
    def _plain_text(html: str) -> str:
        return html_module.unescape(re.sub(r"<[^>]*>", "", html or ""))

    @staticmethod
    def _is_auto_reply(message: InboundMessage) -> bool:
        """An out-of-office or other automatic reply (RFC 3834 Auto-Submitted, Precedence, X-Autoreply)."""
        headers = {str(name).strip().lower(): value for name, value in (message.headers or {}).items()}

        def header(name):
            value = headers.get(name)
            return str(value).strip().lower() if isinstance(value, (str, int, float)) else ""

        auto_submitted = header("auto-submitted").split(";", 1)[0].strip()
        if auto_submitted and auto_submitted != "no":
            return True
        if header("precedence") in ("bulk", "junk", "auto_reply"):
            return True
        return header("x-autoreply") != "" or header("x-autorespond") != ""

    @staticmethod
    def _find_user_by_id(user_id: str):
        """
        The user with exactly this id (an integer, UUID or ULID as written in
        the address), or None. The id is compared as written, so lenient
        casting ("007" -> 7) cannot match another user.
        """
        user_model = get_user_model()
        try:
            user = user_model._default_manager.filter(pk=user_id).first()
        except (ValueError, TypeError, ValidationError):
            return None
        if user is None or str(user.pk) != user_id:
            return None
        return user

    @staticmethod
    def _normalize_email(email) -> str:
        return str(email or "").strip().lower()

    @staticmethod
    def _reject_agent_reply(inbound, reason, agent=None, ticket=None, ticket_id=None):
        """
        Mark an agent's emailed reply rejected, log it, and tell the staff
        member at their stored address (at most three notices an hour),
        unless the reason is one that sends no notice or notices are off.
        """
        inbound.mark_rejected(reason, ticket)
        logger.warning(
            f"Agent email reply rejected: {reason} (inbound email {inbound.pk}, "
            f"ticket {ticket.pk if ticket else ticket_id or '?'}, user {agent.pk if agent else '?'})"
        )

        if agent is None or reason in InboundEmailService.SILENT_REJECTIONS:
            return
        if not inbound_email_settings.agent_replies_notify_on_rejection():
            return
        stored_email = str(getattr(agent, "email", "") or "").strip()
        if not stored_email:
            return

        # A loop of rejections (a misconfigured forwarder, say) sends at most
        # a few notices an hour per person.
        if not InboundEmailService._rejection_notice_allowed(agent):
            logger.info(f"Agent email reply rejection notice rate-limited (user {agent.pk})")
            return

        reference = ticket.reference if ticket is not None else f"#{ticket_id or '?'}"
        try:
            InboundEmailService._send_rejection_notice(stored_email, reference, reason)
        except Exception as exc:  # noqa: BLE001 - a failed notice must not fail the inbound record
            logger.error(f"Failed to send agent reply rejection notice: {exc}")

    @staticmethod
    def _rejection_notice_allowed(agent) -> bool:
        key = f"escalated:agent-reply-rejected:{agent._meta.label_lower}:{agent.pk}"
        cache.add(key, 0, 3600)
        try:
            count = cache.incr(key)
        except ValueError:
            cache.set(key, 1, 3600)
            count = 1
        return count <= InboundEmailService.REJECTION_NOTICES_PER_HOUR

    @staticmethod
    def rejection_reason_text(reason: str) -> str:
        """The sentence a rejection notice gives for a reason code."""
        reasons = {
            InboundEmailService.REJECT_SENDER_MISMATCH: _(
                "it was sent from an address that does not match your account."
            ),
            InboundEmailService.REJECT_NOT_AUTHENTICATED: _(
                "your mail server did not prove the message came from your domain "
                "(DMARC, or SPF and DKIM, did not pass)."
            ),
            InboundEmailService.REJECT_AUTHENTICATION_NOT_CONFIGURED: _(
                "sender checks for replies by email are not set up yet. An administrator needs to "
                "finish the setup under Settings > Replies by Email."
            ),
            InboundEmailService.REJECT_DOMAIN_NOT_ALLOWED: _(
                "replies by email are not accepted from your email domain."
            ),
            InboundEmailService.REJECT_NO_ACCESS: _("you no longer have access to this ticket."),
            InboundEmailService.REJECT_TICKET_NOT_FOUND: _("the ticket no longer exists."),
            InboundEmailService.REJECT_EMPTY_BODY: _("no new text was found above the quoted message."),
        }
        return reasons.get(reason, reason)

    @staticmethod
    def _send_rejection_notice(email: str, reference: str, reason: str):
        """
        Tell a staff member that their emailed reply did not post, and why.

        Sent only to the address stored on their account, never to the From
        address of the rejected message, and marked auto-generated so an
        out-of-office responder does not answer it. It carries no signed
        Reply-To, so replying to it cannot post on a ticket.
        """
        from django.core.mail import EmailMessage

        subject = _("Your reply to %(reference)s did not post") % {"reference": reference}
        intro = _("Your emailed reply to ticket %(reference)s did not post: %(reason)s") % {
            "reference": reference,
            "reason": InboundEmailService.rejection_reason_text(reason),
        }
        message = EmailMessage(
            subject=subject,
            body=render_to_string("escalated/emails/agent_reply_rejected.html", {"subject": subject, "intro": intro}),
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "support@escalated.dev"),
            to=[email],
            headers={"Auto-Submitted": "auto-generated"},
        )
        message.content_subtype = "html"
        message.send()

    @staticmethod
    def _find_ticket_by_reference(subject: str):
        """
        Search the email subject for a ticket reference pattern like [ESC-A1B2C3].

        Returns the Ticket instance if found, None otherwise.
        """
        match = REFERENCE_PATTERN.search(subject)
        if match:
            reference = match.group(1)
            try:
                return Ticket.objects.get(reference=reference)
            except Ticket.DoesNotExist:
                logger.debug(f"Reference '{reference}' found in subject but no matching ticket")
        return None

    @staticmethod
    def _find_ticket_by_message_id(message_id: str):
        """
        Find a ticket by looking for an InboundEmail with the given message_id
        that was already processed.
        """
        previous = (
            InboundEmail.objects.filter(
                message_id=message_id,
                status=InboundEmail.Status.PROCESSED,
                ticket__isnull=False,
            )
            .select_related("ticket")
            .first()
        )
        return previous.ticket if previous else None

    @staticmethod
    def _find_ticket_by_references(references: str):
        """
        Search the References header for any known message_ids.

        The References header can contain multiple message IDs separated
        by whitespace.
        """
        message_ids = references.strip().split()
        for mid in reversed(message_ids):  # Check most recent first
            mid = mid.strip("<>")
            ticket = InboundEmailService._find_ticket_by_message_id(mid)
            if ticket:
                return ticket
        return None

    @staticmethod
    def _add_reply(driver, ticket, user, message: InboundMessage, inbound: InboundEmail):
        """Add a reply to an existing ticket."""
        strip = inbound_email_settings.strip_quoted_requester_replies()
        body = InboundEmailService._get_sanitized_body(message, strip_quotes=strip) or "(empty email body)"

        reply_data = {
            "body": body,
            "is_internal_note": False,
            "metadata": {
                "source": "inbound_email",
                "message_id": message.message_id,
            },
            "on_saved": InboundEmailService._link(
                inbound, ticket, reopen=InboundEmailService._reopens(ticket, "requester")
            ),
            "after_saved": lambda: InboundEmailService._reopen_after_reply(driver, ticket, "requester", user, inbound),
        }

        reply = driver.add_reply(ticket, user, reply_data)
        return reply

    @staticmethod
    def _create_ticket(driver, user, message: InboundMessage, inbound: InboundEmail):
        """
        Create a new ticket from an inbound email.

        If the sender is a registered user, create a normal ticket.
        If not, create a guest ticket.
        """
        body = InboundEmailService._get_sanitized_body(message) or "(empty email body)"
        subject = message.subject or "(no subject)"

        if user is not None:
            # Authenticated user ticket
            ticket = driver.create_ticket(
                user,
                {
                    "subject": subject,
                    "description": body,
                    "priority": get_setting("DEFAULT_PRIORITY"),
                    "channel": "email",
                    "metadata": {
                        "source": "inbound_email",
                        "message_id": message.message_id,
                    },
                    "on_saved": InboundEmailService._link(inbound),
                },
            )
        else:
            # Guest ticket — apply the admin-configured guest policy,
            # same branching as widget.widget_create_ticket uses.
            # See escalated.views.widget._apply_guest_policy.
            from escalated.views.widget import _apply_guest_policy

            guest_token = secrets.token_hex(32)
            # Dedupe inbound senders into a Contact so repeat emails land
            # on one identity (Pattern B). A sender nobody identified has none,
            # and the shared guest account must not stand in for them either.
            sender = (message.from_email or "").strip()
            contact = Contact.find_or_create_by_email(sender, message.from_name) if sender else None
            guest_policy = _apply_guest_policy if sender else dict

            attrs = guest_policy(
                {
                    "guest_name": message.from_name or sender or "Unknown sender",
                    "guest_email": sender or None,
                    "guest_token": guest_token,
                    "subject": subject,
                    "description": body,
                    "priority": get_setting("DEFAULT_PRIORITY"),
                    "channel": "email",
                    "contact": contact,
                    "metadata": {
                        "source": "inbound_email",
                        "message_id": message.message_id,
                    },
                }
            )
            with transaction.atomic(using=router.db_for_write(Ticket)):
                ticket = Ticket.objects.create(**attrs)
                InboundEmailService._link(inbound)(ticket)

            # Fire the ticket_created signal manually for guest tickets
            # (the driver.create_ticket handles this for auth users)
            from escalated.signals import ticket_created

            ticket_created.send(sender=Ticket, ticket=ticket, user=None)

        return ticket, None  # No reply for new tickets

    @staticmethod
    def _handle_attachments(content_object, attachments: list):
        """
        Attach files from the inbound email to the ticket or reply.

        Handles both uploaded file objects (Mailgun) and raw data (IMAP).
        """
        if not attachments:
            return

        from escalated.services.attachment_service import AttachmentService

        max_attachments = get_setting("MAX_ATTACHMENTS")

        for i, att in enumerate(attachments):
            if i >= max_attachments:
                logger.warning(f"Attachment limit ({max_attachments}) reached, skipping remaining attachments")
                break

            # Block dangerous file extensions
            filename = att.get("filename", "")
            _, extension = os.path.splitext(filename)
            extension = extension.lower().lstrip(".")
            if extension and extension in InboundEmailService.BLOCKED_EXTENSIONS:
                logger.info(
                    "Escalated: Blocked dangerous inbound attachment.",
                    extra={
                        "filename": filename,
                        "extension": extension,
                    },
                )
                continue

            try:
                # Adapter may provide a Django UploadedFile (Mailgun)
                # or raw data (IMAP) or base64 content (Postmark)
                uploaded_file = att.get("file")

                if uploaded_file is not None:
                    # Django UploadedFile (from Mailgun multipart upload)
                    AttachmentService.attach(
                        content_object,
                        uploaded_file,
                        original_filename=att.get("filename"),
                    )
                elif att.get("data") is not None:
                    # Raw bytes (from IMAP)
                    from django.core.files.base import ContentFile

                    filename = att.get("filename", "unnamed")
                    content_file = ContentFile(att["data"], name=filename)
                    AttachmentService.attach(
                        content_object,
                        content_file,
                        original_filename=filename,
                    )
                elif att.get("content_base64") is not None:
                    # Base64-encoded content (from Postmark)
                    import base64

                    from django.core.files.base import ContentFile

                    filename = att.get("filename", "unnamed")
                    raw_data = base64.b64decode(att["content_base64"])
                    content_file = ContentFile(raw_data, name=filename)
                    AttachmentService.attach(
                        content_object,
                        content_file,
                        original_filename=filename,
                    )
                else:
                    logger.warning(f"Attachment '{att.get('filename', 'unnamed')}' has no file data, skipping")
            except Exception as exc:
                logger.error(f"Failed to attach file '{att.get('filename', 'unnamed')}': {exc}")
