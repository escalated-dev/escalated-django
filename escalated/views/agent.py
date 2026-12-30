import datetime
import json

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Avg, Q
from django.http import HttpResponseForbidden, HttpResponseNotFound, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext as _

from escalated.access import forbidden
from escalated.models import (
    CannedResponse,
    Department,
    Macro,
    Reply,
    SatisfactionRating,
    Tag,
    Ticket,
)
from escalated.permissions import can_update_ticket, can_view_ticket, is_admin, is_agent
from escalated.rendering import account_filter_errors, invalid, paginated, render_page
from escalated.request_data import request_data
from escalated.serializers import (
    ActivitySerializer,
    AttachmentSerializer,
    CannedResponseSerializer,
    DepartmentSerializer,
    MacroSerializer,
    ReplySerializer,
    SatisfactionRatingSerializer,
    TagSerializer,
    TicketSerializer,
    requester_tickets,
    ticket_detail,
)
from escalated.services import agent_panel
from escalated.services.agent_inbox import AgentInbox, apply_filters, filter_errors
from escalated.services.ai import settings as ai_settings
from escalated.services.ticket_service import TicketService
from escalated.ticket_access import assignable_agents, ensure_assignable
from escalated.user_keys import user_pk

User = get_user_model()

# The agent panel's new list filters (shared frontend docs/agent-panel.md).
NEW_LIST_FILTER_KEYS = (
    "assigned_to",
    "unassigned",
    "department_id",
    "sla_breached",
    "sla_at_risk",
    "resolved_today",
    "open",
    "updated_within_hours",
    "view",
    "sort_by",
    "sort_dir",
)

LIST_FILTER_KEYS = (
    "status",
    "priority",
    "ticket_type",
    "assigned",
    "department",
    "tag",
    "search",
    "following",
    *NEW_LIST_FILTER_KEYS,
)


def _require_agent(request):
    """Return an error response if user is not an agent, else None."""
    if not request.user.is_authenticated:
        return redirect("login")
    if not is_agent(request.user) and not is_admin(request.user):
        return HttpResponseForbidden(_("Agent access required."))
    return None


@login_required
def dashboard(request):
    """Agent dashboard with ticket statistics."""
    check = _require_agent(request)
    if check:
        return check

    user = request.user
    my_tickets = Ticket.objects.assigned_to(user.pk)

    # CSAT stats
    avg_csat = SatisfactionRating.objects.aggregate(avg_rating=Avg("rating"))["avg_rating"]
    total_ratings = SatisfactionRating.objects.count()
    resolved_with_rating = SatisfactionRating.objects.filter(
        ticket__status__in=[Ticket.Status.RESOLVED, Ticket.Status.CLOSED]
    ).count()

    stats = {
        "total_open": Ticket.objects.open().count(),
        "my_open": my_tickets.open().count(),
        "unassigned": Ticket.objects.unassigned().open().count(),
        "breached_sla": Ticket.objects.breached_sla().open().count(),
        "by_priority": {p.value: Ticket.objects.open().filter(priority=p.value).count() for p in Ticket.Priority},
        "by_status": {s.value: Ticket.objects.filter(status=s.value).count() for s in Ticket.Status},
        "avg_csat_rating": round(avg_csat, 1) if avg_csat else None,
        "total_ratings": total_ratings,
        "resolved_with_rating_count": resolved_with_rating,
    }

    recent_tickets = my_tickets.open().select_related("department").prefetch_related("tags")[:10]

    return render_page(
        request,
        "Escalated/Agent/Dashboard",
        props={
            "stats": stats,
            "recent_tickets": TicketSerializer.serialize_list(recent_tickets),
        },
    )


@login_required
def ticket_list(request):
    """List tickets visible to the agent with filters."""
    check = _require_agent(request)
    if check:
        return check

    requested = {key: request.GET.get(key) for key in LIST_FILTER_KEYS if key in request.GET}
    errors = {**account_filter_errors(request.GET), **(filter_errors(requested) or {})}
    if errors:
        return invalid(request, errors, reverse("escalated:agent_ticket_list"))

    inbox = AgentInbox(request.user)
    filters = inbox.normalise_filters(requested)
    queue = inbox.queue_for(filters)
    inbox.remember(getattr(request, "session", None), queue)
    filters = inbox.list_filters(filters, queue)

    tickets = Ticket.objects.select_related("assigned_to", "department").prefetch_related("tags")
    from escalated.ticket_access import filter_accounts

    tickets = filter_accounts(tickets, request.GET)
    tickets = apply_filters(tickets, filters, request.user)

    status = request.GET.get("status")
    priority = request.GET.get("priority")
    assigned = request.GET.get("assigned")
    department = request.GET.get("department")
    tag = request.GET.get("tag")
    search = request.GET.get("search")
    following = request.GET.get("following")

    sort = request.GET.get("sort", "-created_at")
    allowed_sorts = [
        "created_at",
        "-created_at",
        "priority",
        "-priority",
        "updated_at",
        "-updated_at",
    ]
    if filters.get("sort_by") in ("created_at", "updated_at", "priority"):
        direction = "" if str(filters.get("sort_dir", "desc")).lower() == "asc" else "-"
        sort = f"{direction}{filters['sort_by']}"
    if sort in allowed_sorts:
        tickets = tickets.order_by(sort, "-id")

    paginator = Paginator(tickets, 25)
    page = paginator.get_page(request.GET.get("page", 1))

    return render_page(
        request,
        "Escalated/Agent/TicketIndex",
        props={
            "tickets": paginated(request, page, _list_rows(page.object_list, request.user)),
            "filters": {
                "status": status,
                "priority": priority,
                "assigned": assigned,
                "department": department,
                "tag": tag,
                "search": search,
                "sort": sort,
                "following": following,
                **{key: request.GET.get(key) for key in NEW_LIST_FILTER_KEYS if key in request.GET},
            },
            "statuses": [{"value": s.value, "label": s.label} for s in Ticket.Status],
            "priorities": [{"value": p.value, "label": p.label} for p in Ticket.Priority],
            "departments": DepartmentSerializer.serialize_list(Department.objects.filter(is_active=True)),
            "tags": TagSerializer.serialize_list(Tag.objects.all()),
            "queue": inbox.queue_prop(queue),
            **inbox.inbox_props(queue),
        },
    )


def _list_rows(tickets, agent=None):
    """
    List rows, each with its latest public reply for the one-line preview and
    (for the agent) ``is_unread``, ``requester_online`` and
    ``requester_last_seen_at`` (ADR 2026-11-05-agent-panel-data).
    """
    tickets = list(tickets)
    rows = TicketSerializer.serialize_list(tickets)
    panel = agent_panel.row_fields(agent, tickets) if agent is not None else {}
    for row, ticket in zip(rows, tickets):
        row.update(panel.get(ticket.pk, {}))
        reply = ticket.latest_public_reply
        row["latest_reply"] = (
            {"id": reply.pk, "body": reply.body, "created_at": reply.created_at.isoformat()} if reply else None
        )
    return rows


@login_required
def ticket_show(request, ticket_id):
    """Show a ticket with all details for an agent."""
    check = _require_agent(request)
    if check:
        return check

    try:
        ticket = (
            Ticket.objects.select_related("assigned_to", "department", "sla_policy")
            .prefetch_related(
                "tags",
                "replies__author",
                "replies__attachments",
                "activities",
                "attachments",
                "chat_sessions",
                "links_as_parent__child_ticket",
                "links_as_child__parent_ticket",
            )
            .get(pk=ticket_id)
        )
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    if not can_view_ticket(request.user, ticket):
        return HttpResponseForbidden(_("You cannot view this ticket."))

    replies = ticket.replies.filter(is_deleted=False).select_related("author")
    activities = ticket.activities.all()[:50]

    canned_responses = CannedResponse.objects.filter(Q(is_shared=True) | Q(created_by=request.user))

    # Macros available to this agent (shared + own)
    macros = Macro.objects.filter(Q(is_shared=True) | Q(created_by=request.user)).order_by("order")

    # Pinned notes
    pinned_notes = ticket.replies.filter(is_deleted=False, is_internal_note=True, is_pinned=True).select_related(
        "author"
    )

    # Satisfaction rating
    try:
        satisfaction_rating = ticket.satisfaction_rating
        satisfaction_data = SatisfactionRatingSerializer.serialize(satisfaction_rating)
    except SatisfactionRating.DoesNotExist:
        satisfaction_data = None

    inbox = AgentInbox(request.user)
    queue = inbox.recalled(getattr(request, "session", None))
    # Opening the ticket in the agent panel is reading it.
    agent_panel.mark_read(request.user, ticket)
    panel = agent_panel.row_fields(request.user, [ticket])[ticket.pk]

    return render_page(
        request,
        "Escalated/Agent/TicketShow",
        props={
            "ticket": {
                **ticket_detail(ticket, pinned_notes, satisfaction_data),
                **panel,
                "requester_tickets": requester_tickets(ticket),
            },
            "customActions": _custom_actions_for(request, ticket),
            "replies": ReplySerializer.serialize_list(replies),
            "activities": [ActivitySerializer.serialize(a) for a in activities],
            "attachments": AttachmentSerializer.serialize_list(ticket.attachments.all()),
            # The staff this ticket can be reassigned to (agents and admins who may see it).
            "agents": assignable_agents(ticket),
            "departments": DepartmentSerializer.serialize_list(Department.objects.filter(is_active=True)),
            "tags": TagSerializer.serialize_list(Tag.objects.all()),
            # The page declares cannedResponses; canned_responses is kept for host overrides.
            "cannedResponses": CannedResponseSerializer.serialize_list(canned_responses),
            "canned_responses": CannedResponseSerializer.serialize_list(canned_responses),
            "macros": MacroSerializer.serialize_list(macros),
            # AI assist (docs/ai-assist.md): None while it is off.
            "ai": ai_settings.page_prop(),
            "statuses": [{"value": s.value, "label": s.label} for s in Ticket.Status],
            "priorities": [{"value": p.value, "label": p.label} for p in Ticket.Priority],
            "can_update": can_update_ticket(request.user, ticket),
            "is_following": ticket.is_followed_by(request.user.pk),
            "followers_count": ticket.followers_count,
            "pinned_notes": ReplySerializer.serialize_list(pinned_notes),
            "satisfaction_rating": satisfaction_data,
            "queue": inbox.queue_prop(queue),
            **inbox.inbox_props(queue),
        },
    )


@login_required
def ticket_update(request, ticket_id):
    """Update ticket fields (subject, description)."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    if not can_update_ticket(request.user, ticket):
        return HttpResponseForbidden(_("You cannot update this ticket."))

    service = TicketService()
    data = {}
    if "subject" in request_data(request):
        data["subject"] = request_data(request)["subject"]
    if "description" in request_data(request):
        data["description"] = request_data(request)["description"]

    service.update(ticket, request.user, data)
    return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)


@login_required
def ticket_reply(request, ticket_id):
    """Agent reply to a ticket."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    body = request_data(request).get("body", "").strip()
    if not body:
        return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)

    service = TicketService()
    reply = service.reply(ticket, request.user, {"body": body})

    # Handle attachments
    files = request.FILES.getlist("attachments")
    if files:
        from escalated.conf import get_setting
        from escalated.services.attachment_service import AttachmentService

        for f in files[: get_setting("MAX_ATTACHMENTS")]:
            try:
                AttachmentService.attach(reply, f)
            except Exception:
                pass

    return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)


@login_required
def ticket_note(request, ticket_id):
    """Add an internal note to a ticket."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    body = request_data(request).get("body", "").strip()
    if not body:
        return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)

    service = TicketService()
    service.add_note(ticket, request.user, body)

    return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)


@login_required
def ticket_assign(request, ticket_id):
    """Assign a ticket to an agent."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    agent_id = request_data(request).get("agent_id")
    if not agent_id:
        # Unassign
        service = TicketService()
        service.unassign(ticket, request.user)
    else:
        try:
            agent = User.objects.get(pk=agent_id)
        except User.DoesNotExist:
            return HttpResponseNotFound(_("Agent not found"))

        ensure_assignable(agent, ticket)
        service = TicketService()
        service.assign(ticket, request.user, agent)

    return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)


@login_required
def ticket_status(request, ticket_id):
    """Change ticket status."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    new_status = request_data(request).get("status")
    valid_statuses = [s.value for s in Ticket.Status]
    if new_status not in valid_statuses:
        return HttpResponseForbidden(_("Invalid status."))

    service = TicketService()
    service.change_status(ticket, request.user, new_status)

    return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)


@login_required
def ticket_priority(request, ticket_id):
    """Change ticket priority."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    new_priority = request_data(request).get("priority")
    valid_priorities = [p.value for p in Ticket.Priority]
    if new_priority not in valid_priorities:
        return HttpResponseForbidden(_("Invalid priority."))

    service = TicketService()
    service.change_priority(ticket, request.user, new_priority)

    return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)


@login_required
def ticket_tags(request, ticket_id):
    """Add or remove tags from a ticket."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    service = TicketService()

    add_tags = request_data(request).getlist("add_tags")
    if add_tags:
        service.add_tags(ticket, request.user, [int(t) for t in add_tags])

    remove_tags = request_data(request).getlist("remove_tags")
    if remove_tags:
        service.remove_tags(ticket, request.user, [int(t) for t in remove_tags])

    return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)


@login_required
def ticket_subjects_store(request, ticket_id):
    """Attach a host-app subject to a ticket."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    from escalated.views.ticket_subjects import attach_ticket_subject

    return attach_ticket_subject(request, ticket)


@login_required
def ticket_subjects_destroy(request, ticket_id, subject_id):
    """Detach a ticket subject link."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "DELETE":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    from escalated.views.ticket_subjects import detach_ticket_subject

    return detach_ticket_subject(request, ticket, subject_id)


@login_required
def ticket_department(request, ticket_id):
    """Change ticket department."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    department_id = request_data(request).get("department_id")
    try:
        department = Department.objects.get(pk=department_id)
    except Department.DoesNotExist:
        return HttpResponseNotFound(_("Department not found"))

    service = TicketService()
    service.change_department(ticket, request.user, department)

    return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)


# ---------------------------------------------------------------------------
# Bulk Actions
# ---------------------------------------------------------------------------


@login_required
def ticket_bulk_action(request):
    """Perform bulk actions on multiple tickets."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        body = request_data(request)

    action = body.get("action", "")
    ticket_ids = body.get("ticket_ids", [])
    value = body.get("value")

    if not action or not ticket_ids:
        return redirect("escalated:agent_ticket_list")

    service = TicketService()
    user = request.user
    success_count = 0

    tickets = Ticket.objects.filter(pk__in=ticket_ids)

    for ticket in tickets:
        try:
            if action == "assign":
                if value:
                    try:
                        agent = User.objects.get(pk=user_pk(value))
                        ensure_assignable(agent, ticket)
                        service.assign(ticket, user, agent)
                    except (User.DoesNotExist, ValidationError):
                        continue
                else:
                    service.unassign(ticket, user)
            elif action == "status":
                valid_statuses = [s.value for s in Ticket.Status]
                if value in valid_statuses:
                    service.change_status(ticket, user, value)
            elif action == "priority":
                valid_priorities = [p.value for p in Ticket.Priority]
                if value in valid_priorities:
                    service.change_priority(ticket, user, value)
            elif action == "tag":
                tag_ids = value if isinstance(value, list) else [value]
                service.add_tags(ticket, user, [int(t) for t in tag_ids])
            elif action == "close":
                service.close(ticket, user)
            elif action == "delete":
                ticket.delete()
            elif action in ("mark_read", "mark_unread"):
                # Per-agent read markers (ADR 2026-11-05-agent-panel-data).
                if not can_view_ticket(user, ticket):
                    continue
                (agent_panel.mark_read if action == "mark_read" else agent_panel.mark_unread)(user, ticket)
            else:
                continue
            success_count += 1
        except Exception:
            pass

    return redirect("escalated:agent_ticket_list")


# ---------------------------------------------------------------------------
# Apply Macro
# ---------------------------------------------------------------------------


@login_required
def ticket_apply_macro(request, ticket_id):
    """Apply a macro to a ticket."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    macro_id = request_data(request).get("macro_id")
    if not macro_id:
        return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)

    try:
        macro = Macro.objects.filter(Q(is_shared=True) | Q(created_by=request.user)).get(pk=macro_id)
    except Macro.DoesNotExist:
        return HttpResponseNotFound(_("Macro not found"))

    from escalated.services.macro_service import MacroService

    macro_service = MacroService()
    try:
        macro_service.apply(macro, ticket, request.user)
    except PermissionDenied as exc:
        return forbidden(request, str(exc))

    return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)


def _custom_actions_for(request, ticket):
    """Serialize the visible custom actions for a ticket, adding url + method."""
    from django.urls import reverse

    from escalated.action_registry import registry

    result = []
    for action in registry.visible_for(ticket, request.user):
        result.append(
            {
                **action,
                "url": reverse("escalated:agent_ticket_custom_action", args=[ticket.pk, action["key"]]),
                "method": "post",
            }
        )
    return result


@login_required
def ticket_custom_action(request, ticket_id, action):
    """Trigger a host-defined custom ticket action."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    from escalated.action_registry import registry
    from escalated.signals import custom_action_triggered

    config = registry.find(action)
    if config is None or not registry.is_visible(config, ticket, request.user):
        return HttpResponseNotFound(_("Custom action not found"))
    if not registry.is_enabled(config, ticket, request.user):
        return HttpResponseForbidden(_("Custom action is not enabled"))

    try:
        payload = (json.loads(request.body or "{}") or {}).get("payload") or {}
    except (ValueError, TypeError):
        payload = {}
    if not payload:
        payload = request_data(request).get("payload") or {}

    custom_action_triggered.send(
        sender=Ticket,
        ticket=ticket,
        user=request.user,
        action_key=action,
        payload=payload,
        metadata=registry.metadata(config, ticket, request.user),
    )

    return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)


# ---------------------------------------------------------------------------
# Follow / Unfollow
# ---------------------------------------------------------------------------


@login_required
def ticket_follow(request, ticket_id):
    """Toggle follow/unfollow on a ticket."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    user_id = request.user.pk

    if ticket.is_followed_by(user_id):
        ticket.unfollow(user_id)
    else:
        ticket.follow(user_id)

    return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)


# ---------------------------------------------------------------------------
# Presence Indicators
# ---------------------------------------------------------------------------


@login_required
def ticket_presence(request, ticket_id):
    """Report presence on a ticket and return other viewers."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    user_id = request.user.pk
    user_name = request.user.get_full_name() or request.user.username
    cache_key = f"escalated.presence.{ticket.pk}.{user_id}"

    # Store this user's presence with 30s TTL
    cache.set(cache_key, {"id": user_id, "name": user_name}, 30)

    # Track active user IDs for this ticket (with 120s TTL)
    list_key = f"escalated.presence_list.{ticket.pk}"
    active_ids = cache.get(list_key, [])
    if user_id not in active_ids:
        active_ids.append(user_id)
    cache.set(list_key, active_ids, 120)

    # Collect viewers (other users who are still present)
    viewers = []
    for uid in active_ids:
        if uid != user_id:
            viewer_data = cache.get(f"escalated.presence.{ticket.pk}.{uid}")
            if viewer_data:
                viewers.append(viewer_data)

    return JsonResponse({"viewers": viewers})


# ---------------------------------------------------------------------------
# Snooze / Unsnooze
# ---------------------------------------------------------------------------


def _snooze_until(value):
    """The validated ``snoozed_until``, or an error message: required, a date, in the future."""
    from django.utils import timezone
    from django.utils.dateparse import parse_date, parse_datetime

    if value in (None, ""):
        return None, _("The snoozed until field is required.")
    until = None
    if isinstance(value, str):
        try:
            until = parse_datetime(value.strip())
            if until is None:
                day = parse_date(value.strip())
                until = datetime.datetime.combine(day, datetime.time.min) if day else None
        except ValueError:
            until = None
    if until is None:
        return None, _("The snoozed until field must be a valid date.")
    if timezone.is_naive(until):
        until = timezone.make_aware(until)
    if until <= timezone.now():
        return None, _("The snoozed until field must be a date after now.")
    return until, None


@login_required
def ticket_snooze(request, ticket_id):
    """Snooze a ticket from the agent panel until a future date."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    if not can_update_ticket(request.user, ticket):
        return HttpResponseForbidden(_("You cannot update this ticket."))

    until, error = _snooze_until(request_data(request).get("snoozed_until"))
    if error:
        return JsonResponse({"message": error, "errors": {"snoozed_until": [error]}}, status=422)

    ticket.snooze(until=until, user=request.user)

    return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)


@login_required
def ticket_unsnooze(request, ticket_id):
    """Unsnooze a ticket from the agent panel, restoring its previous status."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    if not can_update_ticket(request.user, ticket):
        return HttpResponseForbidden(_("You cannot update this ticket."))

    if ticket.snoozed_until is not None:
        ticket.unsnooze()

    return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)


# ---------------------------------------------------------------------------
# Pin / Unpin Reply
# ---------------------------------------------------------------------------


@login_required
def ticket_pin_reply(request, ticket_id, reply_id):
    """Toggle pin on an internal note."""
    check = _require_agent(request)
    if check:
        return check

    if request.method != "POST":
        return HttpResponseForbidden(_("Method not allowed"))

    try:
        ticket = Ticket.objects.get(pk=ticket_id)
    except Ticket.DoesNotExist:
        return HttpResponseNotFound(_("Ticket not found"))

    try:
        reply = Reply.objects.get(pk=reply_id, ticket=ticket)
    except Reply.DoesNotExist:
        return HttpResponseNotFound(_("Reply not found"))

    if not reply.is_internal_note:
        return HttpResponseForbidden(_("Only internal notes can be pinned."))

    reply.is_pinned = not reply.is_pinned
    reply.save(update_fields=["is_pinned", "updated_at"])

    return redirect("escalated:agent_ticket_show", ticket_id=ticket_id)
