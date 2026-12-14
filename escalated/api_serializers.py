"""
Dict-based serializers for the REST API, producing JSON-compatible output that
matches the Laravel API response format.
"""

from escalated.attachment_access import download_url
from escalated.serializers import _format_dt, _human_dt
from escalated.ticket_access import serialize_account


class ApiTicketCollectionSerializer:
    """Slim ticket serializer for list endpoints."""

    @staticmethod
    def serialize(ticket):
        assignee = ticket.assigned_to
        department = ticket.department

        return {
            "id": ticket.pk,
            "reference": ticket.reference,
            "ticket_type": ticket.ticket_type,
            **serialize_account(ticket),
            "subject": ticket.subject,
            "status": ticket.status,
            "status_label": ticket.get_status_display(),
            "priority": ticket.priority,
            "priority_label": ticket.get_priority_display(),
            "requester": {
                "name": ticket.requester_name,
                "email": ticket.requester_email,
            },
            "assignee": (
                {
                    "id": assignee.pk,
                    "name": getattr(assignee, "get_full_name", lambda: str(assignee))(),
                }
                if assignee
                else None
            ),
            "department": ({"id": department.pk, "name": department.name} if department else None),
            "sla_breached": (ticket.sla_first_response_breached or ticket.sla_resolution_breached),
            "last_customer_reply_at": _format_dt(ticket.last_customer_activity_at),
            "last_reply_at": _format_dt(ticket.last_reply_at),
            "last_reply_author": ticket.last_reply_author,
            "is_live_chat": ticket.is_live_chat,
            "is_snoozed": ticket.is_snoozed,
            "created_at": _format_dt(ticket.created_at),
            "updated_at": _format_dt(ticket.updated_at),
        }

    @staticmethod
    def serialize_list(tickets):
        return [ApiTicketCollectionSerializer.serialize(t) for t in tickets]


class ApiTicketDetailSerializer:
    """Full ticket serializer for detail endpoints."""

    @staticmethod
    def _serialize_subjects(ticket):
        from escalated.ticket_subjects import serialize_ticket_subject_link

        links = ticket.subjects.select_related("content_type").all()
        return [serialize_ticket_subject_link(link) for link in links]

    @staticmethod
    def serialize(ticket, include_replies=True, include_activities=True, viewer=None):
        assignee = ticket.assigned_to
        department = ticket.department

        data = {
            "id": ticket.pk,
            "reference": ticket.reference,
            "ticket_type": ticket.ticket_type,
            **serialize_account(ticket),
            "subject": ticket.subject,
            "description": ticket.description,
            "status": ticket.status,
            "status_label": ticket.get_status_display(),
            "priority": ticket.priority,
            "priority_label": ticket.get_priority_display(),
            "channel": ticket.channel,
            "metadata": ticket.metadata,
            "external_reference": getattr(ticket, "external_reference", None),
            "last_customer_reply_at": _format_dt(ticket.last_customer_activity_at),
            "sla_breached": ticket.sla_first_response_breached or ticket.sla_resolution_breached,
            "followers_count": ticket.followers_count,
            "is_following": viewer is not None and ticket.is_followed_by(viewer.pk),
            "requester": {
                "kind": "guest" if ticket.is_guest else "user",
                "id": ticket.requester_object_id,
                "name": ticket.requester_name,
                "email": ticket.requester_email,
            },
            "assignee": (
                {
                    "id": assignee.pk,
                    "name": getattr(assignee, "get_full_name", lambda: str(assignee))(),
                    "email": getattr(assignee, "email", ""),
                }
                if assignee
                else None
            ),
            "department": ({"id": department.pk, "name": department.name} if department else None),
            "tags": [{"id": tag.pk, "name": tag.name, "color": tag.color} for tag in ticket.tags.all()],
            "subjects": ApiTicketDetailSerializer._serialize_subjects(ticket),
            "sla": {
                "first_response_due_at": _format_dt(ticket.first_response_due_at),
                "first_response_at": _format_dt(ticket.first_response_at),
                "first_response_breached": ticket.sla_first_response_breached,
                "resolution_due_at": _format_dt(ticket.resolution_due_at),
                "resolution_breached": ticket.sla_resolution_breached,
            },
            "attachments": [ApiAttachmentSerializer.serialize(a) for a in ticket.attachments.all()],
            "last_reply_at": _format_dt(ticket.last_reply_at),
            "last_reply_author": ticket.last_reply_author,
            "is_live_chat": ticket.is_live_chat,
            "is_snoozed": ticket.is_snoozed,
            "resolved_at": _format_dt(ticket.resolved_at),
            "closed_at": _format_dt(ticket.closed_at),
            "created_at": _format_dt(ticket.created_at),
            "updated_at": _format_dt(ticket.updated_at),
        }

        if include_replies:
            data["replies"] = [ApiReplySerializer.serialize(reply) for reply in ticket.replies.filter(is_deleted=False)]

        if include_activities:
            data["activities"] = [
                ApiActivitySerializer.serialize(activity) for activity in ticket.activities.all()[:20]
            ]

        # Chat session context
        chat_session = ticket.chat_sessions.order_by("-created_at").first()
        if chat_session:
            data["chat_session_id"] = chat_session.pk
            data["chat_started_at"] = _format_dt(chat_session.started_at)
            data["chat_metadata"] = chat_session.metadata
            data["chat_messages"] = []
        else:
            data["chat_session_id"] = None
            data["chat_started_at"] = None
            data["chat_metadata"] = None
            data["chat_messages"] = []

        # Requester ticket count
        requester_ct = ticket.requester_content_type
        requester_oid = ticket.requester_object_id
        if requester_ct and requester_oid:
            from escalated.models import Ticket as _Ticket

            data["requester_ticket_count"] = _Ticket.objects.filter(
                requester_content_type=requester_ct,
                requester_object_id=requester_oid,
            ).count()
        elif ticket.guest_email:
            from escalated.models import Ticket as _Ticket

            data["requester_ticket_count"] = _Ticket.objects.filter(guest_email=ticket.guest_email).count()
        else:
            data["requester_ticket_count"] = 0

        # Related tickets (via TicketLink)
        related = []
        for link in ticket.links_as_parent.select_related("child_ticket"):
            t = link.child_ticket
            related.append(
                {
                    "id": link.pk,
                    "reference": t.reference,
                    "subject": t.subject,
                    "status": t.status,
                }
            )
        for link in ticket.links_as_child.select_related("parent_ticket"):
            t = link.parent_ticket
            related.append(
                {
                    "id": link.pk,
                    "reference": t.reference,
                    "subject": t.subject,
                    "status": t.status,
                }
            )
        data["related_tickets"] = related

        return data


class ApiReplySerializer:
    """Reply serializer for API output."""

    @staticmethod
    def serialize(reply):
        author = reply.author
        data = {
            "id": reply.pk,
            "body": reply.body,
            "is_internal_note": reply.is_internal_note,
            "is_pinned": reply.is_pinned,
            "author": (
                {
                    "id": author.pk,
                    "name": getattr(author, "get_full_name", lambda: str(author))(),
                    "email": getattr(author, "email", None),
                }
                if author
                else None
            ),
            "attachments": [ApiAttachmentSerializer.serialize(a) for a in reply.attachments.all()],
            "created_at": _format_dt(reply.created_at),
        }
        return data


class ApiActivitySerializer:
    """Activity serializer for API output."""

    @staticmethod
    def serialize(activity):
        data = {
            "id": activity.pk,
            "type": activity.type,
            "description": activity.get_type_display(),
            "properties": activity.properties,
            "created_at": _format_dt(activity.created_at),
            "created_at_human": _human_dt(activity.created_at),
        }
        try:
            causer = activity.causer
            data["causer"] = (
                {"id": causer.pk, "name": getattr(causer, "get_full_name", lambda: str(causer))()} if causer else None
            )
        except Exception:
            data["causer"] = None
        return data


class ApiAttachmentSerializer:
    """Attachment serializer for API output."""

    @staticmethod
    def serialize(attachment):
        return {
            "id": attachment.pk,
            "filename": attachment.original_filename,
            "mime_type": attachment.mime_type,
            "size": attachment.size,
            "url": download_url(attachment),
        }


class ApiAgentSerializer:
    """Agent (user) serializer for API output."""

    @staticmethod
    def serialize(user):
        return {
            "id": user.pk,
            "name": getattr(user, "get_full_name", lambda: str(user))(),
            "email": getattr(user, "email", ""),
        }

    @staticmethod
    def serialize_list(users):
        return [ApiAgentSerializer.serialize(u) for u in users]


class ApiDepartmentSerializer:
    """Department serializer for API output."""

    @staticmethod
    def serialize(department):
        return {
            "id": department.pk,
            "name": department.name,
            "description": department.description,
            "is_active": department.is_active,
        }

    @staticmethod
    def serialize_list(departments):
        return [ApiDepartmentSerializer.serialize(d) for d in departments]


class ApiTagSerializer:
    """Tag serializer for API output."""

    @staticmethod
    def serialize(tag):
        return {
            "id": tag.pk,
            "name": tag.name,
            "color": tag.color,
        }

    @staticmethod
    def serialize_list(tags):
        return [ApiTagSerializer.serialize(t) for t in tags]


class ApiCannedResponseSerializer:
    """Canned response serializer for API output."""

    @staticmethod
    def serialize(response):
        return {
            "id": response.pk,
            "title": response.title,
            "body": response.body,
        }

    @staticmethod
    def serialize_list(responses):
        return [ApiCannedResponseSerializer.serialize(r) for r in responses]


class ApiMacroSerializer:
    """Macro serializer for API output."""

    ACTION_NAMES = {
        "set_status": "status",
        "set_priority": "priority",
        "add_note": "note",
        "send_reply": "reply",
        "add_tags": "tags",
    }

    @staticmethod
    def serialize(macro):
        return {
            "id": macro.pk,
            "name": macro.name,
            "actions": [
                {**action, "type": ApiMacroSerializer.ACTION_NAMES.get(action["type"], action["type"])}
                if isinstance(action, dict) and "type" in action
                else action
                for action in macro.actions
            ],
            "order": macro.order,
        }

    @staticmethod
    def serialize_list(macros):
        return [ApiMacroSerializer.serialize(m) for m in macros]


class ApiTokenSerializer:
    """API token serializer for admin views."""

    @staticmethod
    def serialize(token):
        tokenable = token.tokenable
        return {
            "id": token.pk,
            "name": token.name,
            "kind": token.kind,
            "extension_id": token.extension_id,
            "user_name": (getattr(tokenable, "get_full_name", lambda: str(tokenable))() if tokenable else None),
            "user_email": getattr(tokenable, "email", None) if tokenable else None,
            "abilities": token.abilities,
            "last_used_at": _format_dt(token.last_used_at),
            "last_used_ip": token.last_used_ip,
            "expires_at": _format_dt(token.expires_at),
            "is_expired": token.is_expired,
            "created_at": _format_dt(token.created_at),
        }

    @staticmethod
    def serialize_list(tokens):
        return [ApiTokenSerializer.serialize(t) for t in tokens]
