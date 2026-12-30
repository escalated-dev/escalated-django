"""Only staff can be given tickets, and a macro does only what its user may do."""

import json

import pytest
from django.core.management import call_command
from django.urls import reverse

from escalated.models import ChatSession, Macro, Permission, Role, Ticket
from escalated.services.chat_session_service import ChatNotWaiting, ChatSessionService
from tests.factories import DepartmentFactory, TicketFactory, UserFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def agent():
    user = UserFactory(username="agent")
    DepartmentFactory().agents.add(user)
    return user


@pytest.fixture
def customer():
    return UserFactory(username="customer")


def macro_by(user, *actions):
    return Macro.objects.create(name="M", created_by=user, actions=list(actions))


def test_tickets_are_assigned_to_staff_only(client, agent, customer):
    admin = UserFactory(username="admin", is_staff=True)
    inactive = UserFactory(username="gone", is_staff=True, is_active=False)
    ticket = TicketFactory(assigned_to=None)
    client.force_login(admin)

    for name in ("agent_ticket_assign", "admin_tickets_assign"):
        url = reverse(f"escalated:{name}", args=[ticket.pk])
        for user in (customer, inactive):
            assert client.post(url, {"agent_id": user.pk}).status_code == 422
    for name in ("agent_ticket_bulk", "admin_tickets_bulk"):
        body = {"action": "assign", "ticket_ids": [ticket.pk], "value": customer.pk}
        client.post(reverse(f"escalated:{name}"), json.dumps(body), content_type="application/json")
    ticket.refresh_from_db()
    assert ticket.assigned_to is None

    client.post(reverse("escalated:agent_ticket_assign", args=[ticket.pk]), {"agent_id": agent.pk})
    ticket.refresh_from_db()
    assert ticket.assigned_to == agent


def test_chats_are_transferred_to_staff_only(client, agent, customer):
    _, session = ChatSessionService().start_chat(name="Guest", email="guest@example.com")
    ChatSessionService().assign_agent(session, agent)
    client.force_login(agent)

    response = client.post(
        reverse("escalated:agent_chat_transfer", args=[session.pk]),
        json.dumps({"agent_id": customer.pk}),
        content_type="application/json",
    )

    assert response.status_code == 422
    session.refresh_from_db()
    assert session.agent == agent


def test_a_macro_cannot_assign_to_a_customer(client, agent, customer):
    ticket = TicketFactory(assigned_to=None, priority="low")
    macro = macro_by(agent, {"type": "priority", "value": "high"}, {"type": "assign", "value": customer.pk})
    client.force_login(agent)

    response = client.post(reverse("escalated:agent_ticket_macro", args=[ticket.pk]), {"macro_id": macro.pk})

    assert response.status_code == 422
    ticket.refresh_from_db()
    assert (ticket.assigned_to, ticket.priority) == (None, "low")


@pytest.mark.parametrize(
    ("action", "slug"),
    [
        ({"type": "assign", "value": 1}, "ticket.assign"),
        ({"type": "status", "value": "closed"}, "ticket.close"),
        ({"type": "set_status", "value": "resolved"}, "ticket.close"),
        ({"type": "reply", "value": "Hello"}, "reply.create"),
        ({"type": "add_note", "value": "Hello"}, "reply.create_internal"),
    ],
)
def test_a_macro_needs_the_permission_of_each_action(client, settings, agent, action, slug):
    call_command("seed_permissions")
    settings.ESCALATED = {**getattr(settings, "ESCALATED", {}), "ACCESS": {"roles_permissions": True}}
    role = Role.objects.create(name="Editor", slug="editor")
    role.permissions.set(Permission.objects.filter(slug__in=["ticket.view", "ticket.edit", "macro.manage"]))
    role.users.add(agent)
    ticket = TicketFactory(status=Ticket.Status.OPEN, priority="low")
    macro = macro_by(agent, {"type": "priority", "value": "high"}, action)
    client.force_login(agent)
    url = reverse("escalated:agent_ticket_macro", args=[ticket.pk])

    response = client.post(url, {"macro_id": macro.pk}, HTTP_ACCEPT="application/json")

    assert response.status_code == 403
    assert slug in response.content.decode()
    ticket.refresh_from_db()
    assert (ticket.status, ticket.priority) == (Ticket.Status.OPEN, "low")

    role.permissions.add(Permission.objects.get(slug=slug))
    assert client.post(url, {"macro_id": macro.pk}).status_code == 302
    ticket.refresh_from_db()
    assert ticket.priority == "high"


def test_only_one_agent_gets_a_waiting_chat(agent):
    second = UserFactory(username="second")
    _, session = ChatSessionService().start_chat(name="Guest", email="guest@example.com")
    stale = ChatSession.objects.get(pk=session.pk)
    ChatSessionService().assign_agent(session, agent)

    with pytest.raises(ChatNotWaiting):
        ChatSessionService().assign_agent(stale, second)

    session.refresh_from_db()
    assert (session.agent, session.ticket.assigned_to) == (agent, agent)
