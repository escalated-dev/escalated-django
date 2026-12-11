import re
from dataclasses import dataclass, field

_ADDRESS = re.compile(r"[^\s<>,;:\"'()]+@[^\s<>,;:\"'()]+")
_RECIPIENT_HEADERS = ("to", "delivered-to", "x-original-to")


@dataclass
class InboundMessage:
    """
    Normalized representation of an inbound email, independent of the
    source adapter (Mailgun, Postmark, SES, IMAP, etc.).

    ``authentication`` holds the sender-authentication results from the
    receiving side, shaped as :mod:`escalated.mail.sender_authentication`
    describes (spf, dkim, dmarc, ...), or ``None`` when the adapter has none.
    """

    from_email: str
    from_name: str | None
    to_email: str
    subject: str
    body_text: str | None
    body_html: str | None
    message_id: str | None = None
    in_reply_to: str | None = None
    references: str | None = None
    headers: dict = field(default_factory=dict)
    attachments: list = field(default_factory=list)
    authentication: dict | None = None

    @property
    def body(self) -> str:
        """Return the best available body content (plain text preferred)."""
        return self.body_text or self.body_html or ""

    def recipient_addresses(self) -> list[str]:
        """
        Every address this message was delivered to, as far as we can tell:
        the adapter's recipient, then the To, Delivered-To and X-Original-To
        headers, in that order, without duplicates (compared ignoring case;
        the first spelling is kept, since a user id in the address may be
        case-sensitive).
        """
        values = [self.to_email]
        for name, value in (self.headers or {}).items():
            if str(name).strip().lower() in _RECIPIENT_HEADERS:
                values.extend(value if isinstance(value, (list, tuple)) else [value])

        addresses = {}
        for value in values:
            for address in _ADDRESS.findall(str(value or "")):
                addresses.setdefault(address.lower(), address)
        return list(addresses.values())

    def from_domain(self) -> str:
        """The domain of the From address, lower-cased."""
        address = self.from_email or ""
        if "@" not in address:
            return ""
        return address.rsplit("@", 1)[1].strip().lower()
