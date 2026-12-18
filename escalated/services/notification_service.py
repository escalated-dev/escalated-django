import hashlib
import hmac
import json
import logging

import requests
from django.conf import settings
from django.template.loader import render_to_string
from django.utils.translation import gettext as _

from escalated.conf import get_setting
from escalated.outbound_security import UnsafeOutboundUrl, validate_outbound_webhook_url

logger = logging.getLogger("escalated")


class NotificationService:
    """Sends notifications through configured channels (email, webhook)."""

    @staticmethod
    def _active_chat(ticket):
        from escalated.models import Ticket

        return (
            ticket.channel == "chat"
            and ticket.chat_ended_at is None
            and ticket.status not in (Ticket.Status.RESOLVED, Ticket.Status.CLOSED)
        )

    @staticmethod
    def _recipient_email(user, ticket):
        from escalated.ticket_access import allows_ticket

        if user is None or not allows_ticket(user, ticket):
            return None
        return getattr(user, "email", None)

    @staticmethod
    def notify_ticket_created(ticket):
        """Send notification when a new ticket is created."""
        channels = get_setting("NOTIFICATION_CHANNELS")

        if "email" in channels and not NotificationService._active_chat(ticket):
            from escalated.mail.threading import get_threading_headers

            headers = get_threading_headers(ticket, reply=None)
            NotificationService._send_email(
                subject="[{}] {}".format(
                    ticket.reference,
                    _("New ticket: %(subject)s") % {"subject": ticket.subject},
                ),
                template="escalated/emails/new_ticket.html",
                context={"ticket": ticket},
                recipient=NotificationService._get_requester_email(ticket),
                extra_headers=headers,
                recipient_user=NotificationService._get_requester(ticket),
            )

        NotificationService._fire_webhook(
            "ticket.created",
            {
                "ticket_id": ticket.pk,
                "reference": ticket.reference,
                "subject": ticket.subject,
                "priority": ticket.priority,
            },
        )

    @staticmethod
    def notify_reply_added(ticket, reply):
        """Send notification when a reply is added."""
        channels = get_setting("NOTIFICATION_CHANNELS")

        if "email" in channels and not NotificationService._active_chat(ticket):
            from escalated.mail.threading import get_threading_headers

            headers = get_threading_headers(ticket, reply=reply)

            # Notify the requester if an agent replied
            requester_email = NotificationService._get_requester_email(ticket)
            if requester_email and reply.author != ticket.requester:
                NotificationService._send_email(
                    subject="[{}] {}".format(
                        ticket.reference,
                        _("New reply on: %(subject)s") % {"subject": ticket.subject},
                    ),
                    template="escalated/emails/reply.html",
                    context={"ticket": ticket, "reply": reply},
                    recipient=requester_email,
                    extra_headers=headers,
                    recipient_user=NotificationService._get_requester(ticket),
                )

            # Notify assigned agent if customer replied
            if ticket.assigned_to and reply.author != ticket.assigned_to:
                agent_email = NotificationService._recipient_email(ticket.assigned_to, ticket)
                if agent_email:
                    NotificationService._send_email(
                        subject="[{}] {}".format(
                            ticket.reference,
                            _("Customer reply on: %(subject)s") % {"subject": ticket.subject},
                        ),
                        template="escalated/emails/reply.html",
                        context={"ticket": ticket, "reply": reply},
                        recipient=agent_email,
                        extra_headers=headers,
                        recipient_user=ticket.assigned_to,
                    )

            # Notify followers (except the author and assignee, already notified)
            NotificationService._notify_followers(
                ticket,
                reply.author,
                subject="[{}] {}".format(
                    ticket.reference,
                    _("New reply on: %(subject)s") % {"subject": ticket.subject},
                ),
                template="escalated/emails/reply.html",
                context={"ticket": ticket, "reply": reply},
                exclude_user_ids=[
                    ticket.assigned_to_id,
                ]
                if ticket.assigned_to_id
                else [],
            )

        NotificationService._fire_webhook(
            "reply.created",
            {
                "ticket_id": ticket.pk,
                "reference": ticket.reference,
                "reply_id": reply.pk,
                "is_internal": reply.is_internal_note,
            },
        )

    @staticmethod
    def notify_ticket_assigned(ticket, agent, actor=None):
        """Send notification to an agent when they are assigned a ticket."""
        channels = get_setting("NOTIFICATION_CHANNELS")
        # Assigning a ticket to yourself tells you nothing (no email).
        self_assigned = actor is not None and getattr(actor, "pk", None) == getattr(agent, "pk", object())

        if "email" in channels and not self_assigned:
            agent_email = NotificationService._recipient_email(agent, ticket)
            if agent_email:
                NotificationService._send_email(
                    subject="[{}] {}".format(
                        ticket.reference,
                        _("Ticket assigned to you: %(subject)s") % {"subject": ticket.subject},
                    ),
                    template="escalated/emails/assigned.html",
                    context={"ticket": ticket, "agent": agent},
                    recipient=agent_email,
                    recipient_user=agent,
                )

        NotificationService._fire_webhook(
            "ticket.assigned",
            {
                "ticket_id": ticket.pk,
                "reference": ticket.reference,
                "agent_id": agent.pk,
            },
        )

    @staticmethod
    def notify_mentioned(ticket, user, mentioned_by):
        """Email an agent mentioned in a reply or note (escalated-laravel's MentionNotification)."""
        if "email" not in get_setting("NOTIFICATION_CHANNELS"):
            return
        email = NotificationService._recipient_email(user, ticket)
        if email:
            NotificationService._send_email(
                subject=_("You were mentioned in ticket #%(reference)s") % {"reference": ticket.reference},
                template="escalated/emails/mention.html",
                context={"ticket": ticket, "agent": user, "mentioned_by": mentioned_by},
                recipient=email,
                recipient_user=user,
            )

    @staticmethod
    def notify_status_changed(ticket, old_status, new_status):
        """Send notification when ticket status changes."""
        channels = get_setting("NOTIFICATION_CHANNELS")

        if "email" in channels:
            requester_email = NotificationService._get_requester_email(ticket)
            if requester_email:
                NotificationService._send_email(
                    subject="[{}] {}".format(
                        ticket.reference,
                        _("Status updated: %(subject)s") % {"subject": ticket.subject},
                    ),
                    template="escalated/emails/status_changed.html",
                    context={
                        "ticket": ticket,
                        "old_status": old_status,
                        "new_status": new_status,
                    },
                    recipient=requester_email,
                    recipient_user=NotificationService._get_requester(ticket),
                )

            # Notify followers of status changes
            NotificationService._notify_followers(
                ticket,
                causer=None,
                subject="[{}] {}".format(
                    ticket.reference,
                    _("Status updated: %(subject)s") % {"subject": ticket.subject},
                ),
                template="escalated/emails/status_changed.html",
                context={
                    "ticket": ticket,
                    "old_status": old_status,
                    "new_status": new_status,
                },
            )

        NotificationService._fire_webhook(
            "ticket.status_changed",
            {
                "ticket_id": ticket.pk,
                "reference": ticket.reference,
                "old_status": old_status,
                "new_status": new_status,
            },
        )

    @staticmethod
    def notify_sla_breach(ticket, breach_type):
        """Send notification when an SLA is breached."""
        channels = get_setting("NOTIFICATION_CHANNELS")

        if "email" in channels and ticket.assigned_to:
            agent_email = NotificationService._recipient_email(ticket.assigned_to, ticket)
            if agent_email:
                NotificationService._send_email(
                    subject="[SLA BREACH] [{}] {}".format(
                        ticket.reference,
                        _("%(breach_type)s: %(subject)s")
                        % {
                            "breach_type": breach_type,
                            "subject": ticket.subject,
                        },
                    ),
                    template="escalated/emails/sla_breach.html",
                    context={"ticket": ticket, "breach_type": breach_type},
                    recipient=agent_email,
                    recipient_user=ticket.assigned_to,
                )

        NotificationService._fire_webhook(
            "sla.breached",
            {
                "ticket_id": ticket.pk,
                "reference": ticket.reference,
                "breach_type": breach_type,
            },
        )

    @staticmethod
    def notify_ticket_escalated(ticket, reason):
        """Send notification when a ticket is escalated."""
        channels = get_setting("NOTIFICATION_CHANNELS")

        if "email" in channels and ticket.assigned_to:
            agent_email = NotificationService._recipient_email(ticket.assigned_to, ticket)
            if agent_email:
                NotificationService._send_email(
                    subject=f"[ESCALATED] [{ticket.reference}] {ticket.subject}",
                    template="escalated/emails/escalated.html",
                    context={"ticket": ticket, "reason": reason},
                    recipient=agent_email,
                    recipient_user=ticket.assigned_to,
                )

        NotificationService._fire_webhook(
            "ticket.escalated",
            {
                "ticket_id": ticket.pk,
                "reference": ticket.reference,
                "reason": reason,
            },
        )

    @staticmethod
    def notify_ticket_resolved(ticket):
        """Send notification when a ticket is resolved."""
        channels = get_setting("NOTIFICATION_CHANNELS")

        if "email" in channels:
            requester_email = NotificationService._get_requester_email(ticket)
            if requester_email:
                NotificationService._send_email(
                    subject="[{}] {}".format(
                        ticket.reference,
                        _("Status updated: %(subject)s") % {"subject": ticket.subject},
                    ),
                    template="escalated/emails/resolved.html",
                    context={"ticket": ticket},
                    recipient=requester_email,
                    recipient_user=NotificationService._get_requester(ticket),
                )

        NotificationService._fire_webhook(
            "ticket.resolved",
            {
                "ticket_id": ticket.pk,
                "reference": ticket.reference,
            },
        )

    # ----- Internal helpers -----

    @staticmethod
    def _notify_followers(ticket, causer, subject, template, context, exclude_user_ids=None):
        """
        Send email notifications to all followers of a ticket.

        Args:
            ticket: The ticket whose followers to notify.
            causer: The user who caused the event (excluded from notifications).
            subject: Email subject line.
            template: Email template name.
            context: Template context dict.
            exclude_user_ids: Additional user IDs to exclude (e.g. assignee).
        """
        exclude_ids = set(exclude_user_ids or [])
        if causer is not None:
            exclude_ids.add(causer.pk)

        try:
            followers = ticket.followers.all()
            for follower in followers:
                if follower.pk in exclude_ids:
                    continue
                follower_email = NotificationService._recipient_email(follower, ticket)
                if follower_email:
                    NotificationService._send_email(
                        subject=subject,
                        template=template,
                        context=context,
                        recipient=follower_email,
                        recipient_user=follower,
                    )
        except Exception as e:
            logger.error(f"Failed to notify followers for ticket {ticket.reference}: {e}")

    @staticmethod
    def _get_requester(ticket):
        """The ticket's requester user, or None (a guest ticket, or a requester that no longer exists)."""
        try:
            return ticket.requester if ticket.requester_object_id else None
        except Exception:
            return None

    @staticmethod
    def _get_requester_email(ticket):
        """Extract the email from the ticket's requester (GenericForeignKey)."""
        try:
            requester = ticket.requester
            if requester:
                return NotificationService._recipient_email(requester, ticket)
        except Exception:
            pass
        return None

    @staticmethod
    def _send_email(subject, template, context, recipient, extra_headers=None, recipient_user=None):
        """Send an HTML email using Django's mail system with optional headers.

        When ``context["ticket"]`` is present AND
        ``ESCALATED_EMAIL_INBOUND_SECRET`` is configured, the message
        gets a signed Reply-To so inbound provider webhooks can verify
        ticket identity without trusting the mail client's threading
        headers.

        ``recipient_user`` is the user ``recipient`` belongs to, when known.
        While agent replies by email are on, a staff recipient who is not the
        ticket's requester gets a Reply-To bound to them instead, and the
        body says they can answer by replying
        (docs/agent-email-replies.md).
        """
        if not recipient:
            return

        try:
            # Inject branding context for templates that use it
            from escalated.mail import quoted_reply
            from escalated.mail.threading import get_agent_reply_to, get_branding_context, get_signed_reply_to
            from escalated.support.inbound_email_settings import reply_marker_enabled

            context.setdefault("branding", get_branding_context())

            ticket = context.get("ticket")
            agent_reply_to = get_agent_reply_to(ticket, recipient_user) if ticket is not None else None
            # Per recipient, so a context shared by several sends is not changed.
            context = {
                **context,
                "reply_marker": quoted_reply.marker_line() if ticket is not None and reply_marker_enabled() else "",
                "agent_reply_hint": bool(agent_reply_to),
            }

            html_body = render_to_string(template, context)
            from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "support@escalated.dev")

            from django.core.mail import EmailMessage

            signed = agent_reply_to or (get_signed_reply_to(ticket) if ticket is not None else None)
            reply_to = [signed] if signed else None

            msg = EmailMessage(
                subject=subject,
                body=html_body,
                from_email=from_email,
                to=[recipient],
                headers=extra_headers or {},
                reply_to=reply_to,
            )
            msg.content_subtype = "html"
            msg.send(fail_silently=True)
        except Exception as e:
            logger.error(f"Failed to send email to {recipient}: {e}")

    @staticmethod
    def _fire_webhook(event, payload):
        """POST event data to the configured webhook URL with optional HMAC-SHA256 signing."""
        webhook_url = get_setting("WEBHOOK_URL")
        if not webhook_url:
            return

        try:
            body = {"event": event, "data": payload}
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "escalated-django/0.1.0",
            }

            # Add HMAC-SHA256 signature if a webhook secret is configured
            secret = get_setting("WEBHOOK_SECRET") or getattr(settings, "ESCALATED_WEBHOOK_SECRET", None)
            if secret:
                body_bytes = json.dumps(body, default=str).encode("utf-8")
                signature = hmac.new(
                    secret.encode("utf-8"),
                    body_bytes,
                    hashlib.sha256,
                ).hexdigest()
                headers["X-Escalated-Signature"] = signature

            validate_outbound_webhook_url(webhook_url)
            requests.post(
                webhook_url,
                json=body,
                timeout=10,
                headers=headers,
                allow_redirects=False,
            )
        except UnsafeOutboundUrl as e:
            logger.warning(f"Blocked unsafe webhook URL for {event}: {e}")
        except Exception as e:
            logger.error(f"Failed to fire webhook for {event}: {e}")
