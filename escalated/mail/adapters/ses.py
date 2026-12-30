import base64
import binascii
import hashlib
import json
import logging
import re
from urllib.parse import urlparse

import requests
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from django.core.cache import cache

from escalated.conf import get_setting
from escalated.mail import address_parser, sender_authentication
from escalated.mail.adapters.base import BaseAdapter
from escalated.mail.adapters.ses_s3 import read_message
from escalated.mail.inbound_message import InboundMessage

logger = logging.getLogger("escalated")

# The fields SNS signs, in order, per message type. Subject is signed only
# when the notification has one.
_SIGNED_FIELDS = {
    "Notification": ("Message", "MessageId", "Subject", "Timestamp", "TopicArn", "Type"),
    "SubscriptionConfirmation": ("Message", "MessageId", "SubscribeURL", "Timestamp", "Token", "TopicArn", "Type"),
    "UnsubscribeConfirmation": ("Message", "MessageId", "SubscribeURL", "Timestamp", "Token", "TopicArn", "Type"),
}
_OPTIONAL_SIGNED_FIELDS = ("Subject",)
_SIGNATURE_HASHES = {"1": hashes.SHA1, "2": hashes.SHA256}
_CERT_CACHE_SECONDS = 3600


class SESAdapter(BaseAdapter):
    """
    Adapter for AWS SES inbound email via SNS notifications.

    AWS SES can be configured to publish inbound emails to an SNS topic,
    which then POSTs to a webhook URL. The request body is a JSON-encoded
    SNS notification.

    Flow:
    1. SNS sends a SubscriptionConfirmation request (must auto-confirm).
    2. SNS sends Notification messages with the SES email content.

    The SES notification content includes:
        - mail.source: sender email
        - mail.commonHeaders: { from, to, subject, messageId }
        - content: Raw email (base64-encoded or plain)
    """

    @property
    def name(self) -> str:
        return "ses"

    def verify_request(self, request) -> bool:
        """
        Verify the SNS message: the Topic ARN must be the configured one and
        the signature must check out against Amazon's signing certificate.

        The topic ARN is not a secret, and agent replies by email trust the
        SES receipt verdicts in the notification, so an unsigned or wrongly
        signed message is always refused.
        """
        try:
            data = json.loads(request.body)
        except (json.JSONDecodeError, TypeError):
            logger.warning("SES adapter: invalid JSON in request body")
            return False

        # Verify Topic ARN — reject if not configured
        expected_arn = get_setting("SES_TOPIC_ARN")
        if not expected_arn:
            logger.warning("Escalated: SES Topic ARN not configured — rejecting request.")
            return False

        topic_arn = data.get("TopicArn", "")
        if topic_arn != expected_arn:
            logger.warning(f"SES adapter: Topic ARN mismatch. Expected '{expected_arn}', got '{topic_arn}'")
            return False

        # Validate SNS message type
        message_type = data.get("Type", "")
        if message_type not in (
            "SubscriptionConfirmation",
            "Notification",
            "UnsubscribeConfirmation",
        ):
            logger.warning(f"SES adapter: unexpected SNS message type: {message_type}")
            return False

        if not self._verify_signature(data):
            logger.warning("SES adapter: SNS signature verification failed")
            return False

        return True

    def _verify_signature(self, data: dict) -> bool:
        """Check the SNS signature (SignatureVersion 1 is SHA1, 2 is SHA256)."""
        signing_cert_url = data.get("SigningCertURL") or data.get("SigningCertUrl")
        if not isinstance(signing_cert_url, str) or not self._is_valid_cert_url(signing_cert_url):
            logger.warning(f"SES adapter: missing or invalid SigningCertURL: {signing_cert_url!r}")
            return False

        hash_class = _SIGNATURE_HASHES.get(str(data.get("SignatureVersion", "")))
        if hash_class is None:
            return False

        try:
            signature = base64.b64decode(str(data.get("Signature") or ""), validate=True)
        except (binascii.Error, ValueError):
            return False
        if not signature:
            return False

        string_to_sign = self._string_to_sign(data)
        if string_to_sign is None:
            return False

        certificate = self._signing_certificate(signing_cert_url)
        if certificate is None:
            return False

        try:
            certificate.public_key().verify(signature, string_to_sign, padding.PKCS1v15(), hash_class())
        except (InvalidSignature, TypeError, ValueError):
            return False
        return True

    @staticmethod
    def _string_to_sign(data: dict) -> bytes | None:
        fields = _SIGNED_FIELDS.get(data.get("Type", ""))
        if fields is None:
            return None
        parts = []
        for field in fields:
            value = data.get(field)
            if value is None:
                if field in _OPTIONAL_SIGNED_FIELDS:
                    continue
                return None
            parts.append(f"{field}\n{value}\n")
        return "".join(parts).encode("utf-8")

    @staticmethod
    def _signing_certificate(url: str):
        """Amazon's signing certificate, fetched without following redirects and cached."""
        cache_key = "escalated:sns-cert:" + hashlib.sha256(url.encode("utf-8")).hexdigest()
        pem = cache.get(cache_key)
        if pem is None:
            try:
                response = requests.get(url, timeout=(5, 10), allow_redirects=False)
            except Exception as exc:
                logger.warning(f"SES adapter: could not fetch the SNS signing certificate: {exc}")
                return None
            if response.status_code != 200:
                logger.warning(f"SES adapter: SNS signing certificate answered HTTP {response.status_code}")
                return None
            pem = response.content
        try:
            certificate = x509.load_pem_x509_certificate(pem)
        except (TypeError, ValueError):
            logger.warning("SES adapter: SNS signing certificate is not a PEM certificate")
            return None
        cache.set(cache_key, pem, _CERT_CACHE_SECONDS)
        return certificate

    @classmethod
    def _is_valid_cert_url(cls, url: str) -> bool:
        return cls._is_valid_sns_url(url) and urlparse(url).path.endswith(".pem")

    def parse_request(self, request) -> InboundMessage:
        """Parse an SNS notification containing an SES inbound email."""
        try:
            sns_data = json.loads(request.body)
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError(f"Invalid SNS JSON payload: {exc}") from exc

        message_type = sns_data.get("Type", "")

        # Handle subscription confirmation
        if message_type == "SubscriptionConfirmation":
            self._handle_subscription_confirmation(sns_data)
            raise ValueError("SNS SubscriptionConfirmation handled")

        if message_type != "Notification":
            raise ValueError(f"Unexpected SNS message type: {message_type}")

        # Parse the SES notification from the Message field
        try:
            ses_message = json.loads(sns_data.get("Message", "{}"))
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError(f"Invalid SES message in SNS notification: {exc}") from exc

        mail_data = ses_message.get("mail", {})
        common_headers = mail_data.get("commonHeaders", {})

        # Extract from address
        from_name, from_email = self._sender(mail_data)

        # Extract to address
        to_list = common_headers.get("to", [])
        to_email = address_parser.first_email(to_list[0] if to_list else "")

        # Extract body from content (if raw email is included)
        body_text = None
        body_html = None
        attachments = []
        action = (ses_message.get("receipt") or {}).get("action") or {}
        content = ses_message.get("content")
        if content and action.get("encoding") == "BASE64":
            content = base64.b64decode("".join(content.split()), validate=True)
        elif not content and action.get("type") == "S3":
            content = read_message(action)
        if content:
            body_text, body_html, attachments = self._parse_raw_email(content)

        # Build headers from SES mail headers
        headers = {}
        for header in mail_data.get("headers", []):
            headers[header.get("name", "")] = header.get("value", "")

        return InboundMessage(
            from_email=from_email,
            from_name=from_name or None,
            to_email=to_email,
            subject=common_headers.get("subject", ""),
            body_text=body_text,
            body_html=body_html,
            message_id=common_headers.get("messageId") or mail_data.get("messageId"),
            in_reply_to=headers.get("In-Reply-To"),
            references=headers.get("References"),
            headers=headers,
            attachments=attachments,
            authentication=self.authentication(ses_message),
        )

    @staticmethod
    def authentication(ses_message: dict) -> dict | None:
        """
        Sender authentication from the SES receipt verdicts
        (``receipt.spfVerdict`` / ``dkimVerdict`` / ``dmarcVerdict``). The SNS
        notification comes from AWS, so these are trusted; any
        Authentication-Results header inside the message is not read.
        """
        receipt = ses_message.get("receipt") if isinstance(ses_message.get("receipt"), dict) else {}
        mail = ses_message.get("mail") if isinstance(ses_message.get("mail"), dict) else {}
        dkim_signatures = [
            str(header.get("value") or "")
            for header in (mail.get("headers") if isinstance(mail.get("headers"), list) else [])
            if isinstance(header, dict) and str(header.get("name") or "").lower() == "dkim-signature"
        ]
        source = mail.get("source")
        return sender_authentication.from_ses_receipt(
            receipt, str(source) if source is not None else None, dkim_signatures
        ) or {"source": sender_authentication.SOURCE_SES}

    def _handle_subscription_confirmation(self, data):
        """
        Auto-confirm an SNS subscription by fetching the SubscribeURL.

        This allows the webhook endpoint to be registered with SNS
        automatically when it first receives the confirmation request.
        Only fetches URLs that point to legitimate Amazon SNS endpoints.
        """
        subscribe_url = data.get("SubscribeURL")
        if not subscribe_url or not self._is_valid_sns_url(subscribe_url):
            logger.warning(f"SNS SubscriptionConfirmation has missing or invalid SubscribeURL: {subscribe_url!r}")
            return

        try:
            # Only ever reached after verify_request checked the signature.
            response = requests.get(subscribe_url, timeout=(5, 10), allow_redirects=False)
            if response.status_code == 200:
                logger.info(f"SNS subscription confirmed: {data.get('TopicArn', '')}")
            else:
                logger.error(f"Failed to confirm SNS subscription: HTTP {response.status_code}")
        except Exception as exc:
            logger.error(f"Failed to confirm SNS subscription: {exc}")

    @staticmethod
    def _is_valid_sns_url(url: str) -> bool:
        """Validate that a URL points to a legitimate Amazon SNS endpoint (https, no userinfo or port)."""
        try:
            parsed = urlparse(url)
            return bool(
                parsed.scheme == "https"
                and "@" not in parsed.netloc
                and parsed.port is None
                and re.fullmatch(r"sns\.[a-z0-9-]+\.amazonaws\.com", parsed.netloc)
            )
        except Exception:
            return False

    @staticmethod
    def _sender(mail_data: dict) -> tuple:
        """
        The (name, email) of the one sender. SES's parsed from list and the
        From header it received must agree, or the message has no identified
        sender.
        """
        # An empty list means no known sender; the envelope address is not one.
        listed = (mail_data.get("commonHeaders") or {}).get("from")
        if listed is None:
            listed = mail_data.get("source") or ""
        if isinstance(listed, list):
            listed = ", ".join(value for value in listed if isinstance(value, str))
        name, email = address_parser.sender(listed)

        received = [
            address_parser.sender(header.get("value"))[1]
            for header in mail_data.get("headers") or []
            if isinstance(header, dict) and str(header.get("name") or "").strip().lower() == "from"
        ]
        if not received or (len(received) == 1 and received[0].lower() == email.lower()):
            return name, email
        return address_parser.unidentified(str(listed))

    @staticmethod
    def _parse_raw_email(raw_content: str | bytes) -> tuple:
        """Parse MIME without decoding binary attachments as text."""
        import email
        from email import policy

        parser = email.message_from_bytes if isinstance(raw_content, bytes) else email.message_from_string
        msg = parser(raw_content, policy=policy.default)
        attachments = []

        text_body = None
        html_body = None

        if msg.is_multipart():
            for part in msg.walk():
                content_type = part.get_content_type()
                if part.is_attachment():
                    payload = part.get_payload(decode=True) or b""
                    attachments.append(
                        {
                            "filename": part.get_filename() or "unnamed",
                            "content_type": content_type,
                            "size": len(payload),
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
            body = msg.get_content()
            if content_type == "text/html":
                html_body = body
            else:
                text_body = body

        return text_body, html_body, attachments
