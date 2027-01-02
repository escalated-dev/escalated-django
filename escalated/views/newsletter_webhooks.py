"""ESP webhook handlers for newsletter tracking events."""

from __future__ import annotations

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from escalated.request_data import load_json
from escalated.services.newsletter.tracker import NewsletterTracker
from escalated.views.newsletter_utils import newsletters_enabled_view, token_from_message_id

# Why SendGrid drops a mail because of its address. The other reasons are about
# the message or the account: an invalid SMTPAPI header, spam content, a
# recipient list over the package quota.
SENDGRID_ADDRESS_DROPS = frozenset({"bounced address", "invalid", "unsubscribed address", "spam reporting address"})
HARD_BOUNCE_POSTMARK = frozenset({"HardBounce", "BadEmailAddress", "BlockedRecipient"})


def _json_body(request):
    """The parsed body, or None when it is empty or not JSON."""
    try:
        return load_json(request.body)
    except ValueError:
        return None


def _object(value):
    return value if isinstance(value, dict) else {}


def _ses_token(mail):
    """
    Amazon gives each mail a ``messageId`` of its own. The one it was sent with
    is among the original headers.
    """
    headers = mail.get("headers")
    ids = [
        header.get("value")
        for header in (headers if isinstance(headers, list) else [])
        if isinstance(header, dict) and str(header.get("name")).lower() == "message-id"
    ]
    ids += [_object(mail.get("commonHeaders")).get("messageId"), mail.get("messageId")]
    return next(filter(None, (token_from_message_id(str(value or "")) for value in ids)), "")


def _reason(value):
    return None if value is None else str(value)


@csrf_exempt
@newsletters_enabled_view
@require_POST
def postmark(request):
    body = _object(_json_body(request))
    token = token_from_message_id(str(body.get("MessageID", "")))
    tracker = NewsletterTracker()
    record_type = str(body.get("RecordType", ""))
    if record_type == "Open":
        tracker.record_open(token)
    elif record_type == "Click":
        tracker.record_click(token, str(body.get("OriginalLink", "")))
    elif record_type == "Bounce":
        kind = "hard" if str(body.get("Type", "")) in HARD_BOUNCE_POSTMARK else "soft"
        tracker.record_bounce(token, kind, str(body.get("Description", "")))
    elif record_type == "SpamComplaint":
        tracker.record_complaint(token)
    return JsonResponse({"ok": True})


@csrf_exempt
@newsletters_enabled_view
@require_POST
def mailgun(request):
    body = _object(_json_body(request))
    event_data = _object(body.get("event-data"))
    message_id = str(_object(_object(event_data.get("message")).get("headers")).get("message-id", ""))
    token = token_from_message_id(message_id)
    tracker = NewsletterTracker()
    event = str(event_data.get("event", ""))
    if event == "opened":
        tracker.record_open(token)
    elif event == "clicked":
        tracker.record_click(token, str(event_data.get("url", "")))
    elif event == "failed":
        kind = "hard" if event_data.get("severity") == "permanent" else "soft"
        reason = str(_object(event_data.get("delivery-status")).get("description", ""))
        tracker.record_bounce(token, kind, reason)
    elif event == "complained":
        tracker.record_complaint(token)
    return JsonResponse({"ok": True})


@csrf_exempt
@newsletters_enabled_view
@require_POST
def ses(request):
    body = _object(_json_body(request))
    message = body.get("Message")
    if isinstance(message, str):
        try:
            message = load_json(message)
        except ValueError:
            message = {}
    if not isinstance(message, dict):
        message = body
    token = _ses_token(_object(message.get("mail")))
    tracker = NewsletterTracker()
    # Event publishing sends eventType, the feedback of an identity notificationType.
    event_type = message.get("eventType") or message.get("notificationType")
    if event_type == "Open":
        tracker.record_open(token)
    elif event_type == "Click":
        tracker.record_click(token, str(_object(message.get("click")).get("link", "")))
    elif event_type == "Bounce":
        bounce = _object(message.get("bounce"))
        kind = "hard" if bounce.get("bounceType") == "Permanent" else "soft"
        tracker.record_bounce(token, kind, _reason(bounce.get("bounceSubType")))
    elif event_type == "Complaint":
        tracker.record_complaint(token)
    return JsonResponse({"ok": True})


@csrf_exempt
@newsletters_enabled_view
@require_POST
def sendgrid(request):
    events = _json_body(request)
    if not isinstance(events, list):
        events = []
    tracker = NewsletterTracker()
    for event in events:
        if not isinstance(event, dict):
            continue
        message_id = str(event.get("smtp-id") or event.get("sg_message_id") or "")
        token = token_from_message_id(message_id)
        ev = event.get("event")
        if ev == "open":
            tracker.record_open(token)
        elif ev == "click":
            tracker.record_click(token, str(event.get("url", "")))
        elif ev == "bounce":
            # The other type, blocked, is a temporary refusal.
            kind = "hard" if event.get("type") == "bounce" else "soft"
            tracker.record_bounce(token, kind, _reason(event.get("reason")))
        elif ev == "dropped":
            reason = _reason(event.get("reason"))
            kind = "hard" if (reason or "").strip().lower() in SENDGRID_ADDRESS_DROPS else "soft"
            tracker.record_bounce(token, kind, reason)
        elif ev == "spamreport":
            tracker.record_complaint(token)
    return JsonResponse({"ok": True})
