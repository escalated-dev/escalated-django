"""
The ticket text an AI assist prompt carries (docs/ai-assist.md).

Subject, status, priority, department, requester name (email only when the
admin allows it), the public conversation oldest first, internal notes only
when the admin allows them, and for Suggest reply up to three matching
published knowledge base articles. The oldest messages are dropped first to
stay under ``ESCALATED["AI"]["MAX_CONTEXT_CHARACTERS"]``.
"""

import html
import re

from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.html import strip_tags

from escalated.services.ai import settings as ai_settings
from escalated.services.ai.drivers import limit

MAX_ARTICLES = 3
ARTICLE_CHARACTERS = 1500


def display_name(user, fallback=None):
    """A user's full name, else their username, else ``fallback``."""
    if user is None:
        return fallback
    name = ""
    full_name = getattr(user, "get_full_name", None)
    if callable(full_name):
        name = (full_name() or "").strip()
    if not name:
        username = getattr(user, "get_username", None)
        name = (username() if callable(username) else str(user)) or ""
    return name or fallback


def plain(text):
    """
    HTML to plain text: block ends become line breaks, tags go, entities are
    decoded, runs of blank lines collapse.
    """
    text = re.sub(r"<\s*br\s*/?>", "\n", str(text or ""), flags=re.IGNORECASE)
    text = re.sub(r"</\s*(p|div|li|h[1-6]|blockquote|tr)\s*>", "\n", text, flags=re.IGNORECASE)
    text = html.unescape(strip_tags(text))
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _value(value):
    return str(value if value not in (None, "") else "none").replace("_", " ")


def _length(messages):
    return sum(len(message) for message in messages) + len(messages)


def build(ticket, with_knowledge_base=False, request=None):
    """The ticket as prompt text: header, conversation, then any articles."""
    try:
        budget_limit = max(2000, int(ai_settings.config("MAX_CONTEXT_CHARACTERS", 24000)))
    except (TypeError, ValueError):
        budget_limit = 24000

    header = _header(ticket)
    articles = _articles(ticket, request) if with_knowledge_base else ""
    budget = budget_limit - len(header) - len(articles)

    messages = _messages(ticket)
    dropped = 0

    # Drop the oldest messages until the rest fit; the newest one always
    # stays, cut down if it alone is too long.
    while len(messages) > 1 and _length(messages) > budget:
        messages.pop(0)
        dropped += 1
    if messages and _length(messages) > budget:
        messages[0] = limit(messages[0], max(500, budget), " [cut]")

    conversation = "Conversation, oldest first:\n"
    if dropped > 0:
        conversation += f"({dropped} earlier message(s) left out for length.)\n"
    conversation += "\n".join(messages) if messages else "(no messages)\n"

    return (header + "\n" + conversation + ("\n" + articles if articles else "")).strip()


def _header(ticket):
    lines = [
        "Subject: " + plain(ticket.subject),
        "Status: " + _value(ticket.status),
        "Priority: " + _value(ticket.priority),
        "Department: " + (ticket.department.name if ticket.department_id and ticket.department else "none"),
        "Customer: " + plain(ticket.requester_name),
    ]
    email = ticket.requester_email or ""
    if ai_settings.get("ai_include_customer_email") and email:
        lines.append("Customer email: " + email)
    return "\n".join(lines) + "\n"


def _messages(ticket):
    entries = []
    if str(ticket.description or "").strip():
        entries.append((ticket.created_at, f"Customer ({plain(ticket.requester_name)})", ticket.description))

    replies = ticket.replies.filter(is_deleted=False).select_related("author")
    if not ai_settings.get("ai_include_internal_notes"):
        replies = replies.filter(is_internal_note=False)
    for reply in replies.order_by("created_at", "id"):
        entries.append((reply.created_at, _author(ticket, reply), reply.body))

    messages = []
    for at, who, body in entries:
        text = plain(body)
        if not text:
            continue
        when = timezone.localtime(at).strftime("%Y-%m-%d %H:%M") if at else ""
        messages.append(f"[{when}] {who}:\n{text}\n")
    return messages


def _author(ticket, reply):
    from escalated.services.agent_panel import is_customer_side

    customer = is_customer_side(reply)
    if reply.author_id is not None and reply.author is not None:
        name = display_name(reply.author, ticket.requester_name if customer else "Agent")
    else:
        name = ticket.requester_name if customer else "System"

    if reply.is_internal_note:
        return f"Internal note by agent ({plain(name)}), not visible to the customer"
    return ("Customer" if customer else "Agent") + f" ({plain(name)})"


def _articles(ticket, request=None):
    from django.db.models import Case, IntegerField, Q, Value, When

    from escalated.kb_guards import kb_enabled
    from escalated.models import Article

    if not ai_settings.get("ai_knowledge_base") or not kb_enabled():
        return ""

    words = []
    for word in re.split(r"[\W_]+", str(ticket.subject or "").lower()):
        if len(word) >= 4 and word not in words:
            words.append(word)
    words = sorted(words, key=len, reverse=True)[:5]
    if not words:
        return ""

    matches = Q()
    for word in words:
        matches |= Q(title__icontains=word) | Q(body__icontains=word)
    articles = (
        Article.objects.published()
        .filter(matches)
        .annotate(
            title_match=Case(
                When(title__icontains=words[0], then=Value(0)), default=Value(1), output_field=IntegerField()
            )
        )
        .order_by("title_match", "-updated_at", "-id")[:MAX_ARTICLES]
    )
    articles = list(articles)
    if not articles:
        return ""

    text = "Knowledge base articles that may help:\n"
    for article in articles:
        text += "\nTitle: " + plain(article.title) + "\n"
        link = _article_url(article, request)
        if link:
            text += "Link: " + link + "\n"
        text += limit(plain(article.body), ARTICLE_CHARACTERS, " [cut]") + "\n"
    return text


def _article_url(article, request=None):
    try:
        path = reverse("escalated:customer_kb_show", args=[article.slug])
    except NoReverseMatch:
        return None
    return request.build_absolute_uri(path) if request is not None else path
