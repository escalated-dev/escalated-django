"""Request-local ticket access, with explicit contexts for host integrations."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models, router, transaction
from django.http import JsonResponse
from django.urls import path as django_path
from django.utils.module_loading import import_string

from escalated.conf import get_setting

_actor = ContextVar("escalated_ticket_actor", default=None)


@contextmanager
def ticket_access(actor):
    """Scope queries to a user (or request); None is for trusted background work."""
    token = _actor.set(actor)
    try:
        yield
    finally:
        _actor.reset(token)


def current_actor():
    actor = _actor.get()
    return getattr(actor, "user", actor)


def account_options():
    return {"ENABLED": False, "SCOPE_AGENTS": False, "RESOLVER": None, **(get_setting("ACCOUNTS") or {})}


def validate_options():
    if get_setting("VISIBILITY") not in ("all", "department"):
        raise ImproperlyConfigured("ESCALATED VISIBILITY must be all or department.")
    options = account_options()
    if options["SCOPE_AGENTS"] and (not options["ENABLED"] or not options["RESOLVER"]):
        raise ImproperlyConfigured("Account visibility requires ENABLED and a RESOLVER.")
    if get_setting("MODE") in ("cloud", "hosted") and (
        get_setting("VISIBILITY") != "all" or options["ENABLED"] or get_setting("SLA").get("TARGETED")
    ):
        raise ImproperlyConfigured("Local ticket access and SLA targets are unavailable in cloud-only mode.")


def is_restricted(user, using=None):
    from escalated.permissions import is_admin, is_agent

    validate_options()
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and not is_admin(user)
        and (get_setting("VISIBILITY") == "department" or account_options()["SCOPE_AGENTS"])
        and is_agent(user, using=using)
    )


def resolve_account(model):
    options = account_options()
    if model is None or not options["ENABLED"]:
        return None
    resolver = options["RESOLVER"]
    if isinstance(resolver, str):
        resolver = import_string(resolver)
    if resolver is None:
        return None
    account = resolver(model)
    if account is not None and (not isinstance(account, models.Model) or account.pk is None or account._state.adding):
        raise ValidationError("The account resolver must return a persisted model or None.")
    return account


def account_identity(model):
    if model is None:
        return None
    return {"type": model._meta.concrete_model._meta.label, "id": str(model.pk)}


def normalize_account(value):
    if not isinstance(value, dict) or not isinstance(value.get("type"), str) or not value["type"]:
        raise ValidationError("An account condition requires type and id.")
    if isinstance(value.get("id"), bool) or not isinstance(value.get("id"), (str, int)) or str(value["id"]) == "":
        raise ValidationError("An account condition requires type and id.")
    return {"type": value["type"], "id": str(value["id"])}


def scope_tickets(queryset, user=None, using=None):
    from escalated.models import Department

    user = current_actor() if user is None else user
    if not is_restricted(user, using):
        return queryset
    if get_setting("VISIBILITY") == "department":
        # Read the package's pivot directly; never join a host user database.
        relation = Department._meta.get_field("agents")
        departments = Department.agents.through.objects.filter(
            **{relation.m2m_reverse_field_name() + "_id": user.pk}
        ).values(relation.m2m_field_name() + "_id")
        queryset = queryset.filter(department_id__in=departments)
    return _scope_accounts(queryset, user)


def _scope_accounts(queryset, user):
    if account_options()["SCOPE_AGENTS"]:
        account = account_identity(resolve_account(user))
        if account is None:
            return queryset.none()
        queryset = queryset.filter(account_type=account["type"], account_id=account["id"])
    return queryset


def allows_ticket(user, ticket, department_id=None, using=None):
    """
    Whether the user may see the ticket, or would once it is in the given
    department. ``using`` names the database to read, if not the default one.
    """
    if not is_restricted(user, using):
        return True
    from escalated.models import Department, Ticket

    if department_id is not None:
        if (
            get_setting("VISIBILITY") == "department"
            and not Department.objects.using(using).filter(pk=department_id, agents=user.pk).exists()
        ):
            return False
        return _scope_accounts(Ticket.unrestricted.using(using).filter(pk=ticket.pk), user).exists()
    return scope_tickets(Ticket.unrestricted.using(using), user, using).filter(pk=ticket.pk).exists()


def can_access_channel(user, channel):
    """Authorize subscriptions; restricted agents cannot join shared channels."""
    from escalated.models import Ticket
    from escalated.permissions import can_view_ticket, is_admin, is_agent

    if channel.startswith("escalated.agents."):
        # An agent's own notifications channel (ADR 2026-11-05-agent-panel-data).
        return bool(user and user.is_authenticated) and channel == f"escalated.agents.{user.pk}"
    if channel.startswith("ticket."):
        identifier = channel.removeprefix("ticket.")
        if not identifier.isdigit():
            return False
        ticket = Ticket.unrestricted.filter(pk=identifier).first()
        return ticket is not None and can_view_ticket(user, ticket)
    return (is_admin(user) or is_agent(user)) and not is_restricted(user)


def can_access_chat(user, session_id, guest_session=None):
    """Recheck membership for each WebSocket delivery when restrictions are enabled."""
    from escalated.chat_tokens import find_session
    from escalated.models import ChatSession
    from escalated.permissions import can_view_ticket

    if get_setting("VISIBILITY") == "all" and not account_options()["SCOPE_AGENTS"]:
        return True
    with ticket_access(None):
        session = ChatSession.objects.select_related("ticket").filter(pk=session_id).first()
    if session is None:
        return False
    if user and getattr(user, "is_authenticated", False):
        return can_view_ticket(user, session.ticket)
    if not guest_session:
        return False
    with ticket_access(None):
        return find_session(str(guest_session), ChatSession.objects.filter(pk=session.pk)) is not None


class TicketChildManager(models.Manager):
    def get_queryset(self):
        return scope_ticket_children(super().get_queryset())


def scope_ticket_children(queryset, *fields):
    if not is_restricted(current_actor()):
        return queryset
    from escalated.models import Ticket

    for field in fields or ("ticket_id",):
        queryset = queryset.filter(**{field + "__in": Ticket.objects.values("pk")})
    return queryset


class TicketLinkManager(models.Manager):
    def get_queryset(self):
        return scope_ticket_children(super().get_queryset(), "parent_ticket_id", "child_ticket_id")


def filter_accounts(queryset, params):
    if not account_options()["ENABLED"] or not ({"account_type", "account_id"} & params.keys()):
        return queryset
    identity = normalize_account({"type": params.get("account_type"), "id": params.get("account_id")})
    return queryset.filter(account_type=identity["type"], account_id=identity["id"])


def serialize_account(ticket):
    if not account_options()["ENABLED"]:
        return {}
    return {"account_type": ticket.account_type, "account_id": ticket.account_id}


def eligible_agents(agents, ticket):
    if get_setting("VISIBILITY") == "all" and not account_options()["SCOPE_AGENTS"]:
        return agents
    return agents.filter(pk__in=[agent.pk for agent in agents if allows_ticket(agent, ticket)])


def sla_targets(params):
    from escalated.models import Department, Ticket

    targets = {}
    if "department_id" in params:
        value = params.get("department_id") or None
        try:
            value = int(value) if value is not None else None
        except (ValueError, TypeError) as error:
            raise ValidationError("Invalid SLA department.") from error
        if value is not None and not Department.objects.filter(pk=value).exists():
            raise ValidationError("Invalid SLA department.")
        targets["department_id"] = value
    if "ticket_type" in params:
        value = params.get("ticket_type") or None
        if value is not None and value not in Ticket.TicketType.values:
            raise ValidationError("Invalid SLA ticket type.")
        targets["ticket_type"] = value
    return targets


def ticket_access_view(view):
    @wraps(view)
    def scoped(request, *args, **kwargs):
        with ticket_access(request):
            validate_options()
            try:
                response = view(request, *args, **kwargs)
            except ValidationError as error:
                return JsonResponse({"errors": error.messages}, status=422)
            if getattr(response, "streaming", False):
                content = response.streaming_content

                def stream():
                    with ticket_access(request):
                        yield from content

                response.streaming_content = stream()
            return response

    return scoped


def path(route, view, kwargs=None, name=None):
    """Package routes establish access context without host middleware changes."""
    return django_path(route, ticket_access_view(view) if callable(view) else view, kwargs, name)


class TicketAccessMiddleware:
    """Optional host middleware: install after AuthenticationMiddleware."""

    def __init__(self, get_response):
        self.get_response = ticket_access_view(get_response)

    def __call__(self, request):
        return self.get_response(request)


def is_active_staff(user, using=None):
    from escalated.permissions import is_admin, is_agent

    return getattr(user, "is_active", True) and (is_agent(user, using=using) or is_admin(user))


def ensure_assignable(agent, ticket, department_id=None):
    """
    Refuse an assignee somebody picked who is not active staff or may not see
    the ticket. Assigning a ticket grants access to it. ``department_id`` is
    the department the ticket is about to move to, if any.
    """
    from escalated.models import Department, Ticket

    # A replica may not have the ticket, its latest department or a new agent yet.
    primary = router.db_for_write(Ticket, instance=ticket)
    staff = is_active_staff(agent, using=router.db_for_write(Department))
    if not staff or not allows_ticket(agent, ticket, department_id, using=primary):
        raise ValidationError("That user cannot be assigned this ticket.")


def assignable_user(value, ticket, department_id=None):
    """
    The user a stored action (workflow, automation, escalation rule) assigns
    the ticket to. Raises ``ValidationError`` when there is no such user or
    ``ensure_assignable`` refuses them.
    """
    from django.contrib.auth import get_user_model

    from escalated.user_keys import user_pk

    users = get_user_model().objects.using(router.db_for_write(get_user_model()))
    user = users.filter(pk=user_pk(value)).first()
    if user is None:
        raise ValidationError("The user to assign the ticket to was not found.")
    ensure_assignable(user, ticket, department_id)
    return user


def lock_ticket(ticket, fields=None):
    """
    Lock the ticket in its write database and bring ``ticket``, or only the
    given fields of it, up to date: somebody may have changed it since it was
    loaded. Unsaved changes of those fields are lost. Needs a transaction
    there. Raises ``DoesNotExist`` when it is gone.
    """
    from escalated.models import Ticket

    primary = router.db_for_write(Ticket, instance=ticket)
    locked = Ticket.unrestricted.using(primary).select_for_update()
    ticket.refresh_from_db(using=primary, fields=fields, from_queryset=locked)


def assign_stored(ticket, value, department_id=None):
    """
    Assign the ticket for a stored action where it is now, and bring that up to
    date on ``ticket`` even if the assignment is refused. ``None`` unassigns it. ``department_id`` is
    the department the ticket is about to move to, if any. Raises as
    ``assignable_user`` does.
    """
    from escalated.models import Ticket

    primary = router.db_for_write(Ticket, instance=ticket)
    with transaction.atomic(using=primary):
        # Only what decides who may see it: the caller may have unsaved changes.
        lock_ticket(ticket, ["department", "account_type", "account_id"])
        ticket.assigned_to = None if value is None else assignable_user(value, ticket, department_id)
        ticket.save(update_fields=["assigned_to", "updated_at"])


def take_back_stored(ticket, value, department_id=None):
    """
    Unassign the ticket if it is still assigned to this user and they may not
    have it (any more). Returns whether it did. Arguments as ``assign_stored``.
    """
    from escalated.models import Ticket
    from escalated.user_keys import user_pk

    with transaction.atomic(using=router.db_for_write(Ticket, instance=ticket)):
        lock_ticket(ticket, ["department", "account_type", "account_id", "assigned_to"])
        try:
            still_theirs = ticket.assigned_to_id == user_pk(value)
        except ValidationError:
            still_theirs = False
        if not still_theirs:
            return False
        try:
            assignable_user(value, ticket, department_id)
        except ValidationError:
            ticket.assigned_to = None
            ticket.save(update_fields=["assigned_to", "updated_at"])
            return True
        return False


ASSIGNABLE_AGENT_LIMIT = 500


def assignable_agents(ticket):
    """
    The staff a ticket can be assigned to: active agents (members of an active
    department) and admins who may see the ticket under department visibility
    and account scoping. Capped at the first 500 by primary key, as
    escalated-laravel's AssignableAgents is.
    """
    from django.contrib.auth import get_user_model
    from django.db.models import Q

    from escalated.models import Department

    # Read the package's pivot directly; never join a host user database.
    relation = Department._meta.get_field("agents")
    user_column = relation.m2m_reverse_field_name() + "_id"
    agent_ids = list(
        Department.agents.through.objects.filter(**{relation.m2m_field_name() + "__is_active": True}).values_list(
            user_column, flat=True
        )
    )
    users = (
        get_user_model()
        .objects.filter(is_active=True)
        .filter(Q(pk__in=agent_ids) | Q(is_staff=True) | Q(is_superuser=True))
        .order_by("pk")[:ASSIGNABLE_AGENT_LIMIT]
    )
    return [
        {"id": user.pk, "name": user.get_full_name() or user.get_username()}
        for user in users
        if allows_ticket(user, ticket)
    ]
