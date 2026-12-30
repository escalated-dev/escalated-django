"""
Dict-based serializers for converting Django model instances to plain dicts
suitable for Inertia.js props. No DRF dependency required.
"""

from django.contrib.contenttypes.models import ContentType
from django.utils.timesince import timesince

from escalated.attachment_access import download_url
from escalated.ticket_access import serialize_account


def _format_dt(dt):
    """Format a datetime for JSON output, or return None."""
    if dt is None:
        return None
    return dt.isoformat()


def _human_dt(dt):
    """Return a human-readable relative time string, or None."""
    if dt is None:
        return None
    return f"{timesince(dt)} ago"


def _user_dict(user):
    """Serialize a user to a minimal dict."""
    if user is None:
        return None
    return {
        "id": user.pk,
        "name": getattr(user, "get_full_name", lambda: str(user))(),
        "email": getattr(user, "email", ""),
    }


class TicketSerializer:
    @staticmethod
    def _serialize_subjects(ticket):
        from escalated.ticket_subjects import serialize_ticket_subject_link

        links = ticket.subjects.select_related("content_type").all()
        return [serialize_ticket_subject_link(link) for link in links]

    @staticmethod
    def serialize(ticket, include_replies=False, include_activities=False):
        data = {
            "id": ticket.pk,
            "reference": ticket.reference,
            "ticket_type": ticket.ticket_type,
            **serialize_account(ticket),
            "subject": ticket.subject,
            "description": ticket.description,
            "status": ticket.status,
            "status_display": ticket.get_status_display(),
            "priority": ticket.priority,
            "priority_display": ticket.get_priority_display(),
            "channel": ticket.channel,
            "assigned_to": _user_dict(ticket.assigned_to),
            "department": (DepartmentSerializer.serialize(ticket.department) if ticket.department else None),
            "sla_policy": (SlaPolicySerializer.serialize_brief(ticket.sla_policy) if ticket.sla_policy else None),
            "tags": [TagSerializer.serialize(tag) for tag in ticket.tags.all()],
            "subjects": TicketSerializer._serialize_subjects(ticket),
            "is_open": ticket.is_open,
            "first_response_at": _format_dt(ticket.first_response_at),
            "first_response_due_at": _format_dt(ticket.first_response_due_at),
            "resolution_due_at": _format_dt(ticket.resolution_due_at),
            "sla_first_response_breached": ticket.sla_first_response_breached,
            "sla_resolution_breached": ticket.sla_resolution_breached,
            "resolved_at": _format_dt(ticket.resolved_at),
            "closed_at": _format_dt(ticket.closed_at),
            "metadata": ticket.metadata,
            "created_at": _format_dt(ticket.created_at),
            "updated_at": _format_dt(ticket.updated_at),
        }

        # Ticket-level attachments
        data["attachments"] = [AttachmentSerializer.serialize(a) for a in ticket.attachments.all()]

        # Guest ticket fields
        data["is_guest"] = ticket.is_guest
        data["guest_name"] = ticket.guest_name
        data["guest_email"] = ticket.guest_email
        data["requester_name"] = ticket.requester_name
        data["requester_email"] = ticket.requester_email
        data["last_reply_at"] = _format_dt(ticket.last_reply_at)
        data["last_reply_author"] = ticket.last_reply_author
        data["is_live_chat"] = ticket.is_live_chat
        data["is_snoozed"] = ticket.is_snoozed

        # Include requester info
        try:
            requester = ticket.requester
            data["requester"] = _user_dict(requester) if requester else None
        except Exception:
            data["requester"] = None

        if include_replies:
            data["replies"] = [ReplySerializer.serialize(reply) for reply in ticket.replies.filter(is_deleted=False)]

        if include_activities:
            data["activities"] = [ActivitySerializer.serialize(activity) for activity in ticket.activities.all()[:50]]

        # Detail-only fields: chat session, requester ticket count, related tickets
        if include_replies or include_activities:
            # Chat session context
            chat_session = ticket.chat_sessions.order_by("-created_at").first()
            if chat_session:
                data["chat_session_id"] = chat_session.pk
                data["chat_started_at"] = _format_dt(chat_session.started_at)
                data["chat_metadata"] = chat_session.metadata
                # Chat messages are delivered via replies; provide an empty list
                # so the frontend key is always present.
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

    @staticmethod
    def serialize_list(tickets):
        return [TicketSerializer.serialize(t) for t in tickets]


class CustomerTicketSerializer:
    """
    The ticket fields a requester may see, on the customer and guest pages.
    TicketSerializer is for staff: it carries metadata, SLA policy, account and
    staff emails. Here staff appear by display name only; requesters see their
    own name and email.
    """

    @staticmethod
    def _person(ticket, user):
        """The requester as themselves; anyone else as a display name."""
        person = _user_dict(user)
        if person is None:
            return None
        own = (
            ticket.requester_object_id is not None
            and str(user.pk) == str(ticket.requester_object_id)
            and ticket.requester_content_type_id == ContentType.objects.get_for_model(user).pk
        )
        return person if own else {"name": person["name"]}

    @staticmethod
    def list_item(ticket):
        """One row of Escalated/Customer/Index."""
        return {
            "id": ticket.pk,
            "reference": ticket.reference,
            "ticket_type": ticket.ticket_type,
            "subject": ticket.subject,
            "status": ticket.status,
            "status_display": ticket.get_status_display(),
            "priority": ticket.priority,
            "priority_display": ticket.get_priority_display(),
            "channel": ticket.channel,
            "assigned_to": CustomerTicketSerializer._person(ticket, ticket.assigned_to),
            "department": {"name": ticket.department.name} if ticket.department else None,
            "tags": [{"id": tag.pk, "name": tag.name, "color": tag.color} for tag in ticket.tags.all()],
            "is_open": ticket.is_open,
            "is_guest": ticket.is_guest,
            "requester_name": ticket.requester_name,
            "requester_email": ticket.requester_email,
            "last_reply_at": _format_dt(ticket.last_reply_at),
            "last_reply_author": ticket.last_reply_author,
            "first_response_due_at": _format_dt(ticket.first_response_due_at),
            "resolution_due_at": _format_dt(ticket.resolution_due_at),
            "sla_first_response_breached": ticket.sla_first_response_breached,
            "sla_resolution_breached": ticket.sla_resolution_breached,
            "resolved_at": _format_dt(ticket.resolved_at),
            "closed_at": _format_dt(ticket.closed_at),
            "created_at": _format_dt(ticket.created_at),
            "updated_at": _format_dt(ticket.updated_at),
        }

    @staticmethod
    def serialize(ticket):
        """The ticket on Escalated/Customer/Show and Escalated/Guest/Show, without its replies."""
        return {
            **CustomerTicketSerializer.list_item(ticket),
            "description": ticket.description,
            "guest_name": ticket.guest_name,
            "guest_email": ticket.guest_email,
            "attachments": AttachmentSerializer.serialize_list(ticket.attachments.all()),
        }

    @staticmethod
    def replies(ticket, replies):
        """Public replies; an internal note is never included."""
        return [
            {
                "id": reply.pk,
                "ticket_id": reply.ticket_id,
                "author": CustomerTicketSerializer._person(ticket, reply.author),
                "body": reply.body,
                "is_internal_note": False,
                "is_pinned": reply.is_pinned,
                "type": reply.type,
                "type_display": reply.get_type_display(),
                "attachments": AttachmentSerializer.serialize_list(reply.attachments.all()),
                "created_at": _format_dt(reply.created_at),
                "updated_at": _format_dt(reply.updated_at),
            }
            for reply in replies
            if not reply.is_internal_note
        ]


class ReplySerializer:
    @staticmethod
    def serialize(reply):
        return {
            "id": reply.pk,
            "ticket_id": reply.ticket_id,
            "author": _user_dict(reply.author),
            "body": reply.body,
            "is_internal_note": reply.is_internal_note,
            "is_pinned": reply.is_pinned,
            "type": reply.type,
            "type_display": reply.get_type_display(),
            "metadata": reply.metadata,
            "attachments": [AttachmentSerializer.serialize(a) for a in reply.attachments.all()],
            "created_at": _format_dt(reply.created_at),
            "updated_at": _format_dt(reply.updated_at),
        }

    @staticmethod
    def serialize_list(replies):
        return [ReplySerializer.serialize(r) for r in replies]


class TagSerializer:
    @staticmethod
    def serialize(tag):
        return {
            "id": tag.pk,
            "name": tag.name,
            "slug": tag.slug,
            "color": tag.color,
        }

    @staticmethod
    def serialize_list(tags):
        return [TagSerializer.serialize(t) for t in tags]


class DepartmentSerializer:
    @staticmethod
    def serialize(department):
        return {
            "id": department.pk,
            "name": department.name,
            "slug": department.slug,
            "description": department.description,
            "is_active": department.is_active,
            "agent_count": department.agents.count(),
            "created_at": _format_dt(department.created_at),
            "updated_at": _format_dt(department.updated_at),
        }

    @staticmethod
    def serialize_list(departments):
        return [DepartmentSerializer.serialize(d) for d in departments]


class SlaPolicySerializer:
    @staticmethod
    def serialize(policy):
        return {
            "id": policy.pk,
            "name": policy.name,
            "department_id": policy.department_id,
            "ticket_type": policy.ticket_type,
            "description": policy.description,
            "is_default": policy.is_default,
            "first_response_hours": policy.first_response_hours,
            "resolution_hours": policy.resolution_hours,
            "business_hours_only": policy.business_hours_only,
            "is_active": policy.is_active,
            "created_at": _format_dt(policy.created_at),
            "updated_at": _format_dt(policy.updated_at),
        }

    @staticmethod
    def serialize_brief(policy):
        """Minimal serialization for embedding in ticket data."""
        return {
            "id": policy.pk,
            "name": policy.name,
            "is_default": policy.is_default,
        }

    @staticmethod
    def serialize_list(policies):
        return [SlaPolicySerializer.serialize(p) for p in policies]


class EscalationRuleSerializer:
    @staticmethod
    def serialize(rule):
        return {
            "id": rule.pk,
            "name": rule.name,
            "description": rule.description,
            "trigger_type": rule.trigger_type,
            "trigger_type_display": rule.get_trigger_type_display(),
            "conditions": rule.conditions,
            "actions": rule.actions,
            "order": rule.order,
            "is_active": rule.is_active,
            "created_at": _format_dt(rule.created_at),
            "updated_at": _format_dt(rule.updated_at),
        }

    @staticmethod
    def serialize_list(rules):
        return [EscalationRuleSerializer.serialize(r) for r in rules]


class CannedResponseSerializer:
    @staticmethod
    def serialize(response):
        return {
            "id": response.pk,
            "title": response.title,
            "body": response.body,
            "category": response.category,
            "created_by": _user_dict(response.created_by),
            "is_shared": response.is_shared,
            "created_at": _format_dt(response.created_at),
            "updated_at": _format_dt(response.updated_at),
        }

    @staticmethod
    def serialize_list(responses):
        return [CannedResponseSerializer.serialize(r) for r in responses]


class ActivitySerializer:
    @staticmethod
    def serialize(activity):
        data = {
            "id": activity.pk,
            "ticket_id": activity.ticket_id,
            "type": activity.type,
            "type_display": activity.get_type_display(),
            "properties": activity.properties,
            "created_at": _format_dt(activity.created_at),
            "created_at_human": _human_dt(activity.created_at),
        }
        try:
            causer = activity.causer
            data["causer"] = _user_dict(causer) if causer else None
        except Exception:
            data["causer"] = None
        return data


class AttachmentSerializer:
    @staticmethod
    def serialize(attachment):
        return {
            "id": attachment.pk,
            "original_filename": attachment.original_filename,
            "mime_type": attachment.mime_type,
            "size": attachment.size,
            "size_kb": attachment.size_kb,
            # A signed, expiring, access-checked link; never the MEDIA URL.
            "url": download_url(attachment),
            "created_at": _format_dt(attachment.created_at),
        }

    @staticmethod
    def serialize_list(attachments):
        return [AttachmentSerializer.serialize(a) for a in attachments]


class EscalatedSettingSerializer:
    @staticmethod
    def serialize(setting):
        return {
            "id": setting.pk,
            "key": setting.key,
            "value": setting.value,
            "created_at": _format_dt(setting.created_at),
            "updated_at": _format_dt(setting.updated_at),
        }

    @staticmethod
    def serialize_list(settings_qs):
        return [EscalatedSettingSerializer.serialize(s) for s in settings_qs]

    @staticmethod
    def serialize_as_dict(settings_qs):
        """Serialize settings as a key-value dict for frontend use."""
        return {s.key: s.value for s in settings_qs}


class MacroSerializer:
    @staticmethod
    def serialize(macro):
        return {
            "id": macro.pk,
            "name": macro.name,
            "description": macro.description,
            "actions": macro.actions,
            "is_shared": macro.is_shared,
            "order": macro.order,
            "created_by": _user_dict(macro.created_by),
            "created_at": _format_dt(macro.created_at),
            "updated_at": _format_dt(macro.updated_at),
        }

    @staticmethod
    def serialize_list(macros):
        return [MacroSerializer.serialize(m) for m in macros]


class SatisfactionRatingSerializer:
    @staticmethod
    def serialize(rating):
        data = {
            "id": rating.pk,
            "ticket_id": rating.ticket_id,
            "rating": rating.rating,
            "comment": rating.comment,
            "created_at": _format_dt(rating.created_at),
        }
        try:
            rater = rating.rated_by
            data["rated_by"] = _user_dict(rater) if rater else None
        except Exception:
            data["rated_by"] = None
        return data


class AuditLogSerializer:
    @staticmethod
    def serialize(log):
        return {
            "id": log.pk,
            "user": _user_dict(log.user),
            "action": log.action,
            "auditable_type": str(log.auditable_content_type),
            "auditable_id": log.auditable_object_id,
            "old_values": log.old_values,
            "new_values": log.new_values,
            "ip_address": log.ip_address,
            "user_agent": log.user_agent,
            "created_at": _format_dt(log.created_at),
        }

    @staticmethod
    def serialize_list(logs):
        return [AuditLogSerializer.serialize(log) for log in logs]


class TicketStatusSerializer:
    @staticmethod
    def serialize(status):
        return {
            "id": status.pk,
            "label": status.label,
            "slug": status.slug,
            "category": status.category,
            "color": status.color,
            "description": status.description,
            "position": status.position,
            "is_default": status.is_default,
            "created_at": _format_dt(status.created_at),
            "updated_at": _format_dt(status.updated_at),
        }

    @staticmethod
    def serialize_list(statuses):
        return [TicketStatusSerializer.serialize(s) for s in statuses]


class HolidaySerializer:
    @staticmethod
    def serialize(holiday):
        return {
            "id": holiday.pk,
            "name": holiday.name,
            "date": str(holiday.date),
            "recurring": holiday.recurring,
        }


class BusinessScheduleSerializer:
    @staticmethod
    def serialize(schedule, include_holidays=True):
        data = {
            "id": schedule.pk,
            "name": schedule.name,
            "timezone": schedule.timezone,
            "is_default": schedule.is_default,
            "schedule": schedule.schedule,
            "created_at": _format_dt(schedule.created_at),
            "updated_at": _format_dt(schedule.updated_at),
        }
        if include_holidays:
            data["holidays"] = [HolidaySerializer.serialize(h) for h in schedule.holidays.all()]
        return data

    @staticmethod
    def serialize_list(schedules):
        return [BusinessScheduleSerializer.serialize(s) for s in schedules]


class PermissionSerializer:
    @staticmethod
    def serialize(permission):
        return {
            "id": permission.pk,
            "name": permission.name,
            "slug": permission.slug,
            "group": permission.group,
            "description": permission.description,
        }

    @staticmethod
    def serialize_list(permissions):
        return [PermissionSerializer.serialize(p) for p in permissions]

    @staticmethod
    def serialize_grouped(permissions):
        """Group permissions by their group field."""
        grouped = {}
        for p in permissions:
            group = p.group
            if group not in grouped:
                grouped[group] = []
            grouped[group].append(PermissionSerializer.serialize(p))
        return grouped


class RoleSerializer:
    @staticmethod
    def serialize(role, include_permissions=False):
        data = {
            "id": role.pk,
            "name": role.name,
            "slug": role.slug,
            "description": role.description,
            "is_system": role.is_system,
            "users_count": role.users.count()
            if hasattr(role, "_prefetched_objects_cache")
            else getattr(role, "users__count", role.users.count()),
            "created_at": _format_dt(role.created_at),
            "updated_at": _format_dt(role.updated_at),
        }
        if include_permissions:
            data["permissions"] = PermissionSerializer.serialize_list(role.permissions.all())
        return data

    @staticmethod
    def serialize_list(roles):
        return [RoleSerializer.serialize(r) for r in roles]


class CustomFieldSerializer:
    @staticmethod
    def serialize(field):
        return {
            "id": field.pk,
            "name": field.name,
            "slug": field.slug,
            "type": field.type,
            "context": field.context,
            "options": field.options,
            "required": field.required,
            "placeholder": field.placeholder,
            "description": field.description,
            "validation_rules": field.validation_rules,
            "conditions": field.conditions,
            "position": field.position,
            "active": field.active,
            "created_at": _format_dt(field.created_at),
            "updated_at": _format_dt(field.updated_at),
        }

    @staticmethod
    def serialize_list(fields):
        return [CustomFieldSerializer.serialize(f) for f in fields]


class CustomFieldValueSerializer:
    @staticmethod
    def serialize(value):
        return {
            "id": value.pk,
            "custom_field_id": value.custom_field_id,
            "entity_type": str(value.entity_content_type),
            "entity_id": value.entity_object_id,
            "value": value.value,
        }

    @staticmethod
    def serialize_list(values):
        return [CustomFieldValueSerializer.serialize(v) for v in values]


class TicketLinkSerializer:
    @staticmethod
    def serialize(link, direction="parent"):
        ticket = link.child_ticket if direction == "parent" else link.parent_ticket
        return {
            "id": link.pk,
            "link_type": link.link_type,
            "direction": direction,
            "ticket": {
                "id": ticket.pk,
                "reference": ticket.reference,
                "ticket_type": ticket.ticket_type,
                **serialize_account(ticket),
                "subject": ticket.subject,
                "status": ticket.status,
                "type": getattr(ticket, "type", "question"),
            },
        }


class SideConversationReplySerializer:
    @staticmethod
    def serialize(reply):
        return {
            "id": reply.pk,
            "side_conversation_id": reply.side_conversation_id,
            "body": reply.body,
            "author": _user_dict(reply.author),
            "created_at": _format_dt(reply.created_at),
            "updated_at": _format_dt(reply.updated_at),
        }

    @staticmethod
    def serialize_list(replies):
        return [SideConversationReplySerializer.serialize(r) for r in replies]


class SideConversationSerializer:
    @staticmethod
    def serialize(conversation, include_replies=True):
        data = {
            "id": conversation.pk,
            "ticket_id": conversation.ticket_id,
            "subject": conversation.subject,
            "channel": conversation.channel,
            "status": conversation.status,
            "created_by": _user_dict(conversation.created_by),
            "created_at": _format_dt(conversation.created_at),
            "updated_at": _format_dt(conversation.updated_at),
        }
        if include_replies:
            replies = conversation.replies.all()
            data["replies"] = SideConversationReplySerializer.serialize_list(replies)
            data["reply_count"] = len(data["replies"])
        elif hasattr(conversation, "reply_count"):
            data["reply_count"] = conversation.reply_count
        return data

    @staticmethod
    def serialize_list(conversations):
        return [SideConversationSerializer.serialize(c) for c in conversations]


class ArticleCategorySerializer:
    @staticmethod
    def serialize(category):
        data = {
            "id": category.pk,
            "name": category.name,
            "slug": category.slug,
            "parent_id": category.parent_id,
            "position": category.position,
            "description": category.description,
            "created_at": _format_dt(category.created_at),
            "updated_at": _format_dt(category.updated_at),
        }
        if hasattr(category, "articles__count"):
            data["articles_count"] = category.articles__count
        elif hasattr(category, "articles_count"):
            data["articles_count"] = category.articles_count
        return data

    @staticmethod
    def serialize_list(categories):
        return [ArticleCategorySerializer.serialize(c) for c in categories]


class ArticleSerializer:
    @staticmethod
    def serialize(article):
        return {
            "id": article.pk,
            "category": (ArticleCategorySerializer.serialize(article.category) if article.category else None),
            "title": article.title,
            "slug": article.slug,
            "body": article.body,
            "status": article.status,
            "author": _user_dict(article.author),
            "view_count": article.view_count,
            "helpful_count": article.helpful_count,
            "not_helpful_count": article.not_helpful_count,
            "published_at": _format_dt(article.published_at),
            "created_at": _format_dt(article.created_at),
            "updated_at": _format_dt(article.updated_at),
        }

    @staticmethod
    def serialize_list(articles):
        return [ArticleSerializer.serialize(a) for a in articles]


class AgentProfileSerializer:
    @staticmethod
    def serialize(profile):
        return {
            "id": profile.pk,
            "user_id": profile.user_id,
            "user": _user_dict(profile.user) if hasattr(profile, "user") else None,
            "agent_type": profile.agent_type,
            "max_tickets": profile.max_tickets,
            "created_at": _format_dt(profile.created_at),
            "updated_at": _format_dt(profile.updated_at),
        }

    @staticmethod
    def serialize_list(profiles):
        return [AgentProfileSerializer.serialize(p) for p in profiles]


class SkillSerializer:
    @staticmethod
    def serialize_index_row(skill):
        return {
            "id": skill.pk,
            "name": skill.name,
            "agents_count": getattr(skill, "agents_count", skill.agents.count()),
            "routing_tags_count": getattr(skill, "routing_tags_count", skill.routing_tags.count()),
            "routing_departments_count": getattr(
                skill,
                "routing_departments_count",
                skill.routing_departments.count(),
            ),
            "updated_at": _format_dt(skill.updated_at),
        }

    @staticmethod
    def serialize_index_list(skills):
        return [SkillSerializer.serialize_index_row(s) for s in skills]

    @staticmethod
    def serialize_for_form(skill):
        return {
            "id": skill.pk,
            "name": skill.name,
            "description": skill.description,
            "routing_tag_ids": list(skill.routing_tags.order_by("pk").values_list("pk", flat=True)),
            "routing_department_ids": list(skill.routing_departments.order_by("pk").values_list("pk", flat=True)),
            "agents": [
                {"user_id": row.user_id, "proficiency": row.proficiency}
                for row in skill.agent_skills.order_by("user_id", "pk")
            ],
        }

    @staticmethod
    def serialize(skill):
        data = {
            "id": skill.pk,
            "name": skill.name,
            "slug": skill.slug,
            "description": getattr(skill, "description", None),
            "created_at": _format_dt(skill.created_at),
            "updated_at": _format_dt(skill.updated_at),
        }
        if hasattr(skill, "agents_count"):
            data["agents_count"] = skill.agents_count
        elif hasattr(skill, "agents__count"):
            data["agents_count"] = skill.agents__count
        return data

    @staticmethod
    def serialize_list(skills):
        return [SkillSerializer.serialize(s) for s in skills]


class AgentCapacitySerializer:
    @staticmethod
    def serialize(cap):
        return {
            "id": cap.pk,
            "user_id": cap.user_id,
            "agent_name": (cap.user.get_full_name() or cap.user.username) if cap.user else "Unknown",
            "channel": cap.channel,
            "max_concurrent": cap.max_concurrent,
            "current_count": cap.current_count,
            "load_percentage": cap.load_percentage(),
        }

    @staticmethod
    def serialize_list(capacities):
        return [AgentCapacitySerializer.serialize(c) for c in capacities]


class WebhookSerializer:
    AVAILABLE_EVENTS = [
        "ticket.created",
        "ticket.updated",
        "ticket.status_changed",
        "ticket.resolved",
        "ticket.closed",
        "ticket.reopened",
        "ticket.assigned",
        "ticket.unassigned",
        "ticket.escalated",
        "ticket.priority_changed",
        "ticket.department_changed",
        "reply.created",
        "note.created",
        "sla.breached",
        "sla.warning",
        "ticket.tag_added",
        "ticket.tag_removed",
        "chat.started",
        "chat.assigned",
        "chat.transferred",
        "chat.message",
        "chat.ended",
    ]

    @staticmethod
    def serialize(webhook):
        data = {
            "id": webhook.pk,
            "url": webhook.url,
            # A subscription saved under a legacy name is shown under its
            # canonical name, so the form ticks it and saving keeps it.
            "events": webhook.subscribed_events(),
            # The signing secret signs deliveries and is never sent; the page
            # learns only whether one is set.
            "has_secret": bool(webhook.secret),
            "active": webhook.active,
            "created_at": _format_dt(webhook.created_at),
            "updated_at": _format_dt(webhook.updated_at),
        }
        if hasattr(webhook, "deliveries_count"):
            data["deliveries_count"] = webhook.deliveries_count
        elif hasattr(webhook, "deliveries__count"):
            data["deliveries_count"] = webhook.deliveries__count
        return data

    @staticmethod
    def serialize_list(webhooks):
        return [WebhookSerializer.serialize(w) for w in webhooks]


class WebhookDeliverySerializer:
    @staticmethod
    def serialize(delivery):
        return {
            "id": delivery.pk,
            "webhook_id": delivery.webhook_id,
            "event": delivery.event,
            "payload": delivery.payload,
            "response_code": delivery.response_code,
            "response_body": delivery.response_body,
            "attempts": delivery.attempts,
            "is_success": delivery.is_success(),
            "delivered_at": _format_dt(delivery.delivered_at),
            "created_at": _format_dt(delivery.created_at),
        }

    @staticmethod
    def serialize_list(deliveries):
        return [WebhookDeliverySerializer.serialize(d) for d in deliveries]


class AutomationSerializer:
    @staticmethod
    def serialize(automation):
        conditions = automation.conditions or []
        actions = automation.actions or []
        # Extract the trigger type from the first condition if available
        trigger_type = None
        if conditions and isinstance(conditions, list) and len(conditions) > 0:
            first = conditions[0]
            if isinstance(first, dict):
                trigger_type = first.get("type") or first.get("field")
        return {
            "id": automation.pk,
            "name": automation.name,
            "conditions": conditions,
            "actions": actions,
            "active": automation.active,
            "position": automation.position,
            "trigger_type": trigger_type,
            "condition_count": len(conditions) if isinstance(conditions, list) else 0,
            "action_count": len(actions) if isinstance(actions, list) else 0,
            "last_run_at": _format_dt(automation.last_run_at),
            "created_at": _format_dt(automation.created_at),
            "updated_at": _format_dt(automation.updated_at),
        }

    @staticmethod
    def serialize_list(automations):
        return [AutomationSerializer.serialize(a) for a in automations]


class CustomObjectSerializer:
    @staticmethod
    def serialize(obj):
        data = {
            "id": obj.pk,
            "name": obj.name,
            "slug": obj.slug,
            "fields_schema": obj.fields_schema,
            "created_at": _format_dt(obj.created_at),
            "updated_at": _format_dt(obj.updated_at),
        }
        if hasattr(obj, "records_count"):
            data["records_count"] = obj.records_count
        elif hasattr(obj, "records__count"):
            data["records_count"] = obj.records__count
        return data

    @staticmethod
    def serialize_list(objects):
        return [CustomObjectSerializer.serialize(o) for o in objects]


class CustomObjectRecordSerializer:
    @staticmethod
    def serialize(record):
        return {
            "id": record.pk,
            "object_id": record.object_id,
            "data": record.data,
            "created_at": _format_dt(record.created_at),
            "updated_at": _format_dt(record.updated_at),
        }

    @staticmethod
    def serialize_list(records):
        return [CustomObjectRecordSerializer.serialize(r) for r in records]


def ticket_detail(ticket, pinned_notes=(), satisfaction_rating=None):
    """
    The ``ticket`` prop of the agent and admin ticket screens. The shared pages
    read the thread, activity, pinned notes and rating from the ticket itself
    (``ticket.replies``, ``ticket.activities``, ``ticket.pinned_notes``).
    """
    data = TicketSerializer.serialize(ticket, include_replies=True, include_activities=True)
    data["pinned_notes"] = ReplySerializer.serialize_list(pinned_notes)
    data["satisfaction_rating"] = satisfaction_rating
    return data


REQUESTER_TICKETS_LIMIT = 5


def requester_tickets(ticket):
    """
    The requester's five most recent other tickets, newest first, matched as
    ``requester_ticket_count`` is (the requester, else a guest's email) and
    through the ticket visibility scope. ``[]`` when the requester is unknown.
    """
    from escalated.models import Ticket as _Ticket

    if ticket.requester_content_type_id and ticket.requester_object_id:
        others = _Ticket.objects.filter(
            requester_content_type_id=ticket.requester_content_type_id,
            requester_object_id=ticket.requester_object_id,
        )
    elif ticket.guest_email:
        others = _Ticket.objects.filter(guest_email=ticket.guest_email)
    else:
        return []

    rows = (
        others.exclude(pk=ticket.pk)
        .order_by("-created_at", "-pk")
        .only("pk", "reference", "subject", "status", "created_at", "updated_at")[:REQUESTER_TICKETS_LIMIT]
    )
    return [
        {
            "id": other.pk,
            "reference": other.reference,
            "subject": other.subject,
            "status": str(other.status),
            "created_at": _format_dt(other.created_at),
            "updated_at": _format_dt(other.updated_at),
        }
        for other in rows
    ]
