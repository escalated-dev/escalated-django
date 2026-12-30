from __future__ import annotations

import email
import hashlib
import imaplib
import logging
import re
from email import policy

from django.core.cache import cache

from escalated.conf import get_setting
from escalated.mail import address_parser, sender_authentication
from escalated.mail.adapters.base import BaseAdapter
from escalated.mail.inbound_message import InboundMessage

logger = logging.getLogger("escalated")


class MessageNotDownloaded(Exception):
    """The server did not hand over the message; it may on a later poll."""


class IMAPAdapter(BaseAdapter):
    """
    Adapter for polling an IMAP mailbox for inbound emails.

    Unlike the webhook-based adapters, this adapter is not called from a
    web request. Instead, it connects to an IMAP server, fetches unread
    messages, and returns them as InboundMessage instances.

    Used by the `poll_imap` management command.
    """

    @property
    def name(self) -> str:
        return "imap"

    def verify_request(self, request) -> bool:
        """IMAP adapter does not receive webhook requests."""
        return False

    def parse_request(self, request) -> InboundMessage:
        """IMAP adapter does not parse webhook requests."""
        raise NotImplementedError("IMAPAdapter does not handle webhook requests. Use fetch_messages() instead.")

    def connect(self) -> imaplib.IMAP4_SSL | imaplib.IMAP4:
        """
        Establish a connection to the configured IMAP server.

        Returns:
            An authenticated IMAP connection.

        Raises:
            ConnectionError: If connection or authentication fails.
        """
        host = get_setting("IMAP_HOST")
        port = get_setting("IMAP_PORT")
        encryption = get_setting("IMAP_ENCRYPTION")
        username = get_setting("IMAP_USERNAME")
        password = get_setting("IMAP_PASSWORD")

        if not all([host, username, password]):
            raise ConnectionError(
                "IMAP connection settings are incomplete. "
                "Set IMAP_HOST, IMAP_USERNAME, and IMAP_PASSWORD in ESCALATED settings."
            )

        try:
            if encryption == "ssl":
                conn = imaplib.IMAP4_SSL(host, port or 993)
            else:
                conn = imaplib.IMAP4(host, port or 143)
                if encryption == "starttls":
                    conn.starttls()

            conn.login(username, password)
            logger.info(f"Connected to IMAP server {host}:{port}")
            return conn
        except (imaplib.IMAP4.error, OSError) as exc:
            raise ConnectionError(f"Failed to connect to IMAP server {host}:{port}: {exc}") from exc

    # Messages the server does not hand over before a poll stops. They do not
    # count against its limit, so they cannot keep it from those behind them.
    REFUSED_LIMIT = 50

    def fetch_messages(self) -> list[InboundMessage]:
        """
        Fetch the unread messages and mark each one read. Use :meth:`poll` to
        mark a message read only once it was handled.

        Returns:
            List of InboundMessage instances.
        """
        messages = []

        def collect(message, error, mailbox_id):
            if message is None:
                logger.error(f"Error parsing IMAP message ({mailbox_id}): {error}")
                return False
            messages.append(message)
            return True

        self.poll(collect)
        return messages

    def poll(self, handle, limit: int | None = None) -> int:
        """
        Hand unread messages to ``handle(message, error, mailbox_id)`` one at a
        time, oldest first. A message is downloaded only when its turn comes,
        and marked read only when ``handle`` returns True. One that cannot be
        read is passed as None with the error. ``mailbox_id`` names the message
        in the mailbox. One the server does not hand over is passed as None
        with MessageNotDownloaded and stays unread.

        After a poll that did not get through all of them, the next one goes on
        with the messages after it, up to the newest there was when this pass
        began, and then turns to the oldest again. So mail that stays unread
        cannot keep a poll from the mail behind it.

        A lost connection raises and leaves the remaining messages unread. A
        server that refuses to mark messages read raises after the last one.

        Args:
            limit: Most messages to hand over; None for all.

        Returns:
            How many messages were unread.
        """
        conn = self.connect()
        mailbox = get_setting("IMAP_MAILBOX") or "INBOX"

        try:
            status, data = conn.select(mailbox)
            if status != "OK":
                logger.error(f"Failed to select IMAP mailbox '{mailbox}': {data}")
                return 0
            validity = self._uid_validity(conn)

            # UIDs, unlike message numbers, stay the same when another client
            # removes a message during the poll.
            status, found = conn.uid("SEARCH", None, "UNSEEN")
            if status != "OK" or not found or not found[0]:
                logger.debug("No unread messages found in IMAP mailbox")
                return 0

            uids = sorted(found[0].split(), key=int)
            logger.info(f"Found {len(uids)} unread message(s) in IMAP mailbox")

            position_key = f"escalated.imap-position.{self._account_digest(mailbox, validity)}"
            position, newest = cache.get(position_key) or (0, 0)
            ahead = [uid for uid in uids if position < int(uid) <= newest]
            order = ahead + [uid for uid in uids if not position < int(uid) <= newest]
            last = None

            refused = []
            taken = not_downloaded = 0
            try:
                for uid in order:
                    if taken == limit or not_downloaded == self.REFUSED_LIMIT:
                        break
                    last = uid
                    number = uid.decode("ascii", "replace")
                    mailbox_id = f"IMAP UID {number}" + (f", UIDVALIDITY {validity}" if validity else "")
                    message = error = None
                    # PEEK leaves the message unread. A lost connection is not
                    # this message's fault, so it is not caught here.
                    status, parts = conn.uid("FETCH", uid, "(BODY.PEEK[])")
                    raw = next((part[1] for part in parts or [] if isinstance(part, tuple)), None)
                    if status != "OK" or raw is None:
                        not_downloaded += 1
                        handle(None, MessageNotDownloaded("The message could not be downloaded."), mailbox_id)
                        continue
                    taken += 1
                    try:
                        if isinstance(raw, bytes):
                            raw = raw.decode("utf-8", errors="replace")
                        message = self._parse_raw_email(raw)
                        if validity and not (message.message_id or "").strip():
                            # Lets two polls that see the message make one ticket of it.
                            message.message_id = self._mailbox_message_id(mailbox, validity, number)
                    except Exception as exc:  # noqa: BLE001 - any parser error means an unreadable message
                        error = exc

                    if handle(message, error, mailbox_id):
                        status, answer = conn.uid("STORE", uid, "+FLAGS", "(\\Seen)")
                        if status != "OK":
                            refused.append(f"{number}: {answer}")
            finally:
                # Also when a message ends the connection each time it is fetched.
                if last == order[-1]:
                    cache.delete(position_key)
                elif last is not None:
                    newest = newest if last in ahead else int(uids[-1])
                    cache.set(position_key, (int(last), newest), 7 * 24 * 60 * 60)

            if refused:
                raise imaplib.IMAP4.error(f"The server did not mark {len(refused)} message(s) read ({refused[0]})")
            return len(uids)
        finally:
            try:
                conn.close()
                conn.logout()
            except Exception:
                pass

    @staticmethod
    def _uid_validity(conn) -> str | None:
        """The mailbox's UIDVALIDITY, or None when the server does not give it."""
        _, values = conn.response("UIDVALIDITY")
        value = values[0] if values else None
        return value.decode("ascii", "replace") if isinstance(value, bytes) else value

    @staticmethod
    def _mailbox_message_id(mailbox: str, validity: str, uid: str) -> str:
        """A stand-in Message-ID for a message that has none, the same each time it is fetched."""
        digest = IMAPAdapter._account_digest(mailbox)[:16]
        return f"<{validity}.{uid}.{digest}@imap.invalid>"

    @staticmethod
    def _account_digest(mailbox: str, *more) -> str:
        account = [str(get_setting("IMAP_HOST")).lower(), str(get_setting("IMAP_USERNAME")), mailbox]
        return hashlib.sha256("\n".join([*account, *map(str, more)]).encode("utf-8")).hexdigest()

    def _parse_raw_email(self, raw_email: str) -> InboundMessage:
        """
        Parse a raw RFC822 email string into an InboundMessage.

        Args:
            raw_email: The raw email content as a string.

        Returns:
            InboundMessage instance.
        """
        msg = email.message_from_string(raw_email, policy=policy.default)

        # Parse From header
        from_name, from_email_addr = address_parser.sender(", ".join(str(v) for v in msg.get_all("From", [])))

        # Parse To header
        to_email = address_parser.first_email(msg.get("To", ""))

        # Extract body parts
        text_body = None
        html_body = None
        attachments = []

        if msg.is_multipart():
            for part in msg.walk():
                content_type = part.get_content_type()
                content_disposition = str(part.get("Content-Disposition", ""))

                if "attachment" in content_disposition:
                    filename = part.get_filename() or "unnamed"
                    payload = part.get_payload(decode=True)
                    attachments.append(
                        {
                            "filename": filename,
                            "content_type": content_type,
                            "size": len(payload) if payload else 0,
                            "data": payload,
                        }
                    )
                    continue

                if content_type == "text/plain" and text_body is None:
                    text_body = part.get_content()
                elif content_type == "text/html" and html_body is None:
                    html_body = part.get_content()
        else:
            content_type = msg.get_content_type()
            body_content = msg.get_content()
            if content_type == "text/html":
                html_body = body_content
            else:
                text_body = body_content

        # Build headers dict
        headers = {}
        raw_headers_lines = []
        for key in msg.keys():
            headers[key] = str(msg[key])
            raw_headers_lines.append(f"{key}: {msg[key]}")

        return InboundMessage(
            from_email=from_email_addr,
            from_name=from_name or None,
            to_email=to_email,
            subject=str(msg.get("Subject", "")),
            body_text=text_body,
            body_html=html_body,
            message_id=str(msg.get("Message-ID", "")),
            in_reply_to=str(msg.get("In-Reply-To", "")) or None,
            references=str(msg.get("References", "")) or None,
            headers=headers,
            attachments=attachments,
            authentication=self.authentication(re.split(r"\r?\n\r?\n", raw_email, maxsplit=1)[0]),
        )

    @staticmethod
    def authentication(raw_headers: str) -> dict | None:
        """
        Sender authentication from the topmost Authentication-Results header,
        the one the mailbox's own server added on delivery. Headers below it
        arrived with the message and could have been written by the sender.
        """
        ordered = []
        for field in re.split(r"\r?\n(?![ \t])", raw_headers or ""):
            name, colon, value = field.partition(":")
            if colon:
                ordered.append((name, re.sub(r"\r?\n[ \t]+", " ", value).strip()))
        return sender_authentication.from_ordered_headers(ordered)
