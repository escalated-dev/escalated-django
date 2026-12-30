"""Renders a NewsletterDelivery to themed HTML.

Hosts plug in a Markdown converter via ``ESCALATED["newsletter_markdown_renderer"]``
(any callable taking ``str -> str``). When unset, a minimal escape+paragraph
fallback is used. Themes are Django templates at
``escalated/newsletter_themes/<slug>.html``.
"""

from __future__ import annotations

import base64
import html
import re
from collections.abc import Callable
from urllib.parse import urlparse

from django.conf import settings
from django.template.loader import get_template
from django.utils.crypto import constant_time_compare, salted_hmac

from escalated.models import Contact, Newsletter, NewsletterDelivery, NewsletterTemplate

ALLOWED_SCHEMES = {"http", "https", "mailto", "tel"}

# The token length of deliveries whose links are always signed. Tokens were 40
# characters before links were signed, so the length tells the two apart.
SIGNED_TOKEN_LENGTH = 39

_AMPERSAND = re.compile(r"&(?:amp|#0*38|#x0*26);", re.IGNORECASE)
_LINK = re.compile(r'(<a\s[^>]*\bhref=)(["\'])(.*?)\2', re.IGNORECASE)


def click_signature(token: str, target: str, key: str | None = None) -> str:
    """The signature of a click-tracking link: its target, for one delivery."""
    return salted_hmac(
        "escalated.newsletter-click", f"{token}|{target}", secret=key or settings.SECRET_KEY, algorithm="sha256"
    ).hexdigest()[:32]


def _conf(key: str, default=None):
    return (getattr(settings, "ESCALATED", {}) or {}).get(key, default)


class NewsletterRenderer:
    def render(self, delivery) -> str:
        """The mail for a delivery. Previews and test mails, which have no stored delivery, get direct links."""
        return self._render_with_links(delivery, signed=delivery.pk is not None)

    def render_for_browser(self, delivery) -> str:
        """
        The page for "view in browser". Its links are direct: it shows the
        newsletter as it is now, and only links that were mailed are signed.
        """
        return self._render_with_links(delivery, signed=False)

    def _render_with_links(self, delivery, signed: bool) -> str:
        themed = self._render_untracked(delivery)
        if not _conf("newsletter_tracking_enabled", True):
            return themed
        themed = self._rewrite_links(themed, delivery, signed)
        return self._inject_pixel(themed, delivery)

    def is_tracked_link(self, token: str, target: str, signature: str) -> bool:
        """
        Whether a click-tracking request may be sent on to ``target``: the
        link is signed, or (mail sent before links were signed) the newsletter
        that went out with this token contains that link and its template has
        not changed since.
        """
        for key in [settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS]:
            if constant_time_compare(click_signature(token, target, key), signature):
                return True
        if len(token) == SIGNED_TOKEN_LENGTH:
            return False

        delivery = NewsletterDelivery.objects.filter(tracking_token=token).first()
        newsletter = Newsletter.objects.filter(pk=delivery.newsletter_id).first() if delivery else None
        if newsletter is None:
            return False
        # Links without merge fields can still be checked once the contact is gone.
        contact = Contact.objects.filter(pk=delivery.contact_id).first() or Contact()
        template = NewsletterTemplate.objects.filter(pk=newsletter.template_id).first()
        if template is not None and not newsletter.body_markdown:
            if template.updated_at > (delivery.sent_at or delivery.created_at):
                return False
        newsletter.template = template
        delivery.newsletter = newsletter
        delivery.contact = contact
        return any(match.group(3) == target for match in _LINK.finditer(self._render_untracked(delivery)))

    def _render_untracked(self, delivery) -> str:
        n = delivery.newsletter
        contact = delivery.contact
        body_md = n.body_markdown or (n.template.body_markdown if n.template_id and n.template else "")
        theme_slug = (
            n.theme
            or (n.template.theme if n.template_id and n.template else None)
            or _conf("newsletter_default_theme", "default")
        )

        body = self._markdown_to_html(body_md or "")
        body = self._resolve_merge_fields(body, contact, delivery)

        return self._render_theme(
            theme_slug,
            {
                "subject": n.subject,
                "body": body,
                "unsubscribe_url": self.unsubscribe_url(delivery),
                "view_in_browser_url": self.view_in_browser_url(delivery),
                "brand": self._brand(),
            },
        )

    def unsubscribe_url(self, delivery) -> str:
        return f"{self._base_url()}/escalated/n/u/{delivery.tracking_token}"

    def view_in_browser_url(self, delivery) -> str:
        return f"{self._base_url()}/escalated/n/v/{delivery.tracking_token}"

    # -----

    def _base_url(self) -> str:
        return (_conf("app_url", "http://localhost") or "http://localhost").rstrip("/")

    def _brand(self) -> dict:
        return {
            "name": _conf("app_name", "Support"),
            "accent": _conf("newsletter_brand_accent", "#2563eb"),
            "logo_url": _conf("newsletter_brand_logo_url"),
            "physical_address": _conf("newsletter_brand_physical_address"),
        }

    def _markdown_to_html(self, md: str) -> str:
        renderer: Callable[[str], str] | None = _conf("newsletter_markdown_renderer")
        if callable(renderer):
            return renderer(md)
        escaped = html.escape(md)
        paragraphs = escaped.split("\n\n")
        return "<p>" + "</p><p>".join(paragraphs) + "</p>"

    def _resolve_merge_fields(self, body: str, contact, delivery) -> str:
        def repl(match: re.Match[str]) -> str:
            path = match.group(1).strip()
            return html.escape(self._resolve_path(path, contact, delivery))

        return re.sub(r"\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}", repl, body)

    def _resolve_path(self, path: str, contact, delivery) -> str:
        if path == "contact.name":
            return contact.name or ""
        if path == "contact.first_name":
            return (contact.name or "").split(" ")[0] if contact.name else ""
        if path == "contact.email":
            return contact.email or ""
        if path == "unsubscribe_url":
            return self.unsubscribe_url(delivery)
        if path == "view_in_browser_url":
            return self.view_in_browser_url(delivery)
        if path.startswith("contact.metadata."):
            key = path.split(".", 2)[2]
            return str((contact.metadata or {}).get(key, ""))
        return ""

    def _render_theme(self, slug: str, ctx: dict) -> str:
        try:
            template = get_template(f"escalated/newsletter_themes/{slug}.html")
        except Exception:
            template = get_template("escalated/newsletter_themes/default.html")
        return template.render(ctx)

    def _rewrite_links(self, body: str, delivery, signed: bool = True) -> str:
        unsub = self.unsubscribe_url(delivery)
        view = self.view_in_browser_url(delivery)

        def repl(match: re.Match[str]) -> str:
            attr_prefix, quote, href = match.group(1), match.group(2), match.group(3)
            if not href or href.startswith("#"):
                return match.group(0)
            scheme = urlparse(href).scheme.lower()
            if scheme not in ALLOWED_SCHEMES:
                return f"{attr_prefix}{quote}#{quote}"
            if scheme in {"mailto", "tel"}:
                return match.group(0)
            if href.startswith(unsub) or href.startswith(view):
                return match.group(0)
            if not signed:
                return match.group(0)
            # Only the ampersand: html.unescape() would also read the start of
            # a raw "&region=" as an entity.
            target = _AMPERSAND.sub("&", href)
            encoded = base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
            signature = click_signature(delivery.tracking_token, target)
            tracked = f"{self._base_url()}/escalated/n/c/{delivery.tracking_token}?u={encoded}&s={signature}"
            return f"{attr_prefix}{quote}{html.escape(tracked)}{quote}"

        return _LINK.sub(repl, body)

    def _inject_pixel(self, body: str, delivery) -> str:
        url = f"{self._base_url()}/escalated/n/o/{delivery.tracking_token}.gif"
        pixel = f'<img src="{html.escape(url)}" width="1" height="1" alt="" />'
        if "</body>" in body:
            return body.replace("</body>", f"{pixel}</body>")
        return body + pixel
