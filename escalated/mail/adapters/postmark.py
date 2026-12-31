import hmac as hmac_module
import json
import logging

from escalated.conf import get_setting
from escalated.mail import address_parser, sender_authentication
from escalated.mail.adapters.base import BaseAdapter
from escalated.mail.inbound_message import InboundMessage

logger = logging.getLogger("escalated")


class PostmarkAdapter(BaseAdapter):
    """
    Adapter for Postmark inbound email webhooks.

    Postmark sends inbound emails as JSON POST requests.

    Expected JSON fields:
        - FromFull: { Email, Name }
        - ToFull: [{ Email, Name }]
        - Subject: string
        - TextBody: plain text body
        - HtmlBody: HTML body
        - MessageID: Postmark message ID
        - Headers: [{ Name, Value }]
        - Attachments: [{ Name, ContentType, ContentLength, Content (base64) }]
    """

    @property
    def name(self) -> str:
        return "postmark"

    def verify_request(self, request) -> bool:
        """
        Verify the Postmark inbound webhook.

        Postmark does not use signature-based verification for inbound webhooks.
        Instead, it relies on the unique inbound address hash. We verify the
        request by checking for the presence of the configured inbound token
        in the request headers (X-Postmark-Inbound-Token) if one is set.
        """
        expected_token = get_setting("POSTMARK_INBOUND_TOKEN")
        if not expected_token:
            # No token configured — reject request for security
            logger.warning("Escalated: Postmark inbound token not configured — rejecting request.")
            return False

        # Postmark can include the token as a query param or header
        request_token = request.headers.get("X-Postmark-Inbound-Token", "")
        if not request_token:
            request_token = request.GET.get("token", "")

        if not request_token:
            logger.warning("Postmark webhook missing inbound token")
            return False

        return hmac_module.compare_digest(request_token.encode(), str(expected_token).encode())

    def parse_request(self, request) -> InboundMessage:
        """Parse a Postmark inbound webhook JSON payload into an InboundMessage."""
        try:
            data = json.loads(request.body)
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError(f"Invalid Postmark JSON payload: {exc}") from exc

        # From is the whole header and FromFull one mailbox of it, so when both
        # are given they must name the same one.
        from_full = data.get("FromFull") or {}
        full_email = from_full.get("Email")
        listed = str(data.get("From") or full_email or "")
        from_name, from_email = address_parser.sender(listed)
        if full_email:
            _, email = address_parser.sender(full_email)
            if email.lower() == from_email.lower():
                from_email = email
            else:
                from_name, from_email = address_parser.unidentified(listed)
        if from_email:
            from_name = from_full.get("Name") or from_name

        # Extract first To address
        to_full = data.get("ToFull", [])
        to_email = address_parser.first_email(to_full[0]["Email"] if to_full else data.get("To", ""))

        # Parse headers into dict
        headers = {}
        for header in data.get("Headers", []):
            headers[header.get("Name", "")] = header.get("Value", "")

        in_reply_to = headers.get("In-Reply-To")
        references = headers.get("References")
        message_id = data.get("MessageID") or headers.get("Message-ID")

        # Collect attachments (Postmark sends base64-encoded content)
        attachments = []
        for att in data.get("Attachments", []):
            attachments.append(
                {
                    "filename": att.get("Name", "unnamed"),
                    "content_type": att.get("ContentType", "application/octet-stream"),
                    "size": att.get("ContentLength", 0),
                    "content_base64": att.get("Content"),
                }
            )

        # Build raw headers string for storage
        "\n".join(f"{h.get('Name', '')}: {h.get('Value', '')}" for h in data.get("Headers", []))

        return InboundMessage(
            from_email=from_email,
            from_name=from_name or None,
            to_email=to_email,
            subject=data.get("Subject", ""),
            body_text=data.get("TextBody"),
            body_html=data.get("HtmlBody"),
            message_id=message_id,
            in_reply_to=in_reply_to,
            references=references,
            headers=headers,
            attachments=attachments,
            authentication=self.authentication(data.get("Headers")),
        )

    @staticmethod
    def authentication(headers) -> dict | None:
        """
        Sender authentication from the first Authentication-Results header in
        Postmark's ``Headers`` list, which lists the message's headers top
        first. Only that one is trusted: it is the one the receiving server
        added, and later ones arrived with the message.
        """
        ordered = [
            (str(header["Name"]), str(header["Value"]))
            for header in (headers if isinstance(headers, list) else [])
            if isinstance(header, dict) and header.get("Name") is not None and header.get("Value") is not None
        ]
        return sender_authentication.from_ordered_headers(ordered)
