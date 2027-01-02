"""Reads go to a replica that lags: it has none of the rows a request writes to the primary."""

import json

import pytest
from django.apps import apps
from django.db import connections
from django.test import Client
from django.urls import reverse

from escalated.models import AgentProfile, ChatSession, Contact, EscalatedSetting, Ticket
from escalated.services.chat_session_service import ChatSessionService
from escalated.services.sla_service import SlaService
from tests.factories import DepartmentFactory, SlaPolicyFactory, TicketFactory, UserFactory, WebhookFactory
from tests.guest_proof import proof

pytestmark = [
    pytest.mark.skipif(connections["default"].vendor != "sqlite", reason="Copies an SQLite database."),
    pytest.mark.django_db(databases=["default", "replica"]),
]

EMAIL = "ann@example.com"
BULK = {"agent_bulk": "/support/agent/tickets/bulk/", "admin_bulk": "/support/admin/tickets/bulk/"}


class ReadReplica:
    def db_for_read(self, model, **hints):
        return "replica"

    def db_for_write(self, model, **hints):
        return "default"


@pytest.fixture(scope="module", autouse=True)
def replica(django_db_setup, django_db_blocker):
    """A second database with the same tables."""
    connections.databases["replica"] = {**connections["default"].settings_dict, "NAME": ":memory:"}
    with django_db_blocker.unblock():
        for alias in ("default", "replica"):
            connections[alias].ensure_connection()
        connections["default"].connection.backup(connections["replica"].connection)
    yield
    connections["replica"].close()
    del connections["replica"]
    del connections.databases["replica"]


@pytest.fixture
def use_replica(settings):
    """Call it once the data exists. The replica has what the database has then."""

    def start():
        for model in apps.get_models(include_auto_created=True):
            for row in model._base_manager.using("default"):
                row.save_base(using="replica", raw=True)
        settings.DATABASE_ROUTERS = [ReadReplica()]

    yield start
    settings.DATABASE_ROUTERS = []


def open_ticket(surface, **fields):
    urls = {
        "guest": reverse("escalated:guest_ticket_store"),
        "widget": reverse("escalated:widget_contract_tickets"),
        "mobile": "/support/api/v1/mobile/guest/tickets",
        "chat": reverse("escalated:widget_contract_chat_start"),
    }
    body = {"name": "Ann", "email": EMAIL, "subject": "Help", "description": "Broken", **fields}
    return Client().post(urls[surface], json.dumps(body), content_type="application/json")


@pytest.fixture(autouse=True)
def widget_on(db):
    for key in ("widget_enabled", "chat_enabled"):
        EscalatedSetting.set(key, "1")


@pytest.mark.parametrize("surface", ["guest", "widget", "mobile", "chat"])
def test_a_guest_opens_a_ticket(use_replica, surface):
    policy = SlaPolicyFactory(is_default=True)
    contact = Contact.objects.create(email=EMAIL, name="Ann")
    code = proof(EMAIL, "chat" if surface == "chat" else "ticket")
    use_replica()
    department = DepartmentFactory()  # Not on the replica yet.
    response = open_ticket(surface, department_id=department.pk, **code)
    assert response.status_code in (201, 302)
    assert not Ticket.unrestricted.using("replica").exists()
    ticket = Ticket.unrestricted.using("default").get()
    assert ticket.department_id == department.pk
    assert ticket.sla_policy_id == policy.pk
    assert ticket.contact_id == (None if surface == "chat" else contact.pk)


@pytest.mark.parametrize("visibility", ["all", "department"])
def test_a_chat_goes_to_an_available_agent(use_replica, settings, visibility):
    settings.ESCALATED = {**settings.ESCALATED, "VISIBILITY": visibility}
    department = DepartmentFactory()
    agent = UserFactory(username="agent")
    department.agents.add(agent)
    AgentProfile.objects.create(user=agent, chat_status=AgentProfile.ChatStatus.ONLINE)
    code = proof(EMAIL, "chat")
    use_replica()
    response = open_ticket("chat", department_id=department.pk, **code)
    assert response.status_code == 201
    assert response.json()["status"] == ChatSession.Status.ACTIVE
    assert ChatSession.objects.using("default").get().agent_id == agent.pk


@pytest.mark.parametrize("new_agent", [False, True])
@pytest.mark.parametrize("page", ["agent", "admin", "agent_bulk", "admin_bulk"])
def test_staff_assign_a_ticket(use_replica, page, new_agent):
    admin = UserFactory(username="admin", is_staff=True, is_superuser=True)
    department = DepartmentFactory()
    agent = UserFactory(username="agent")
    if not new_agent:
        department.agents.add(agent)
    ticket = TicketFactory(department=department, assigned_to=None, status="open")
    WebhookFactory(events=["ticket.assigned"], active=True)
    client = Client()
    client.force_login(admin)
    use_replica()
    if new_agent:  # Joined since: the replica does not know yet.
        department.agents.through.objects.using("default").create(department_id=department.pk, user_id=agent.pk)
    if page.endswith("_bulk"):
        body = {"action": "assign", "ticket_ids": [ticket.pk], "value": agent.pk}
        response = client.post(BULK[page], json.dumps(body), content_type="application/json")
    else:
        response = client.post(f"/support/{page}/tickets/{ticket.pk}/assign/", {"agent_id": agent.pk})
    assert response.status_code in (200, 302), response.content
    stored = Ticket.unrestricted.using("default").get(pk=ticket.pk)
    assert (stored.assigned_to_id, stored.status) == (agent.pk, "in_progress")
    assert stored.activities.using("default").filter(type="assigned", causer_object_id=admin.pk).exists()


def test_the_default_sla_policy_is_selected_again(use_replica):
    ticket = TicketFactory()
    policy = SlaPolicyFactory(is_default=True)
    use_replica()
    loaded = Ticket.objects.get(pk=ticket.pk)
    SlaService.attach_default_policy(loaded)
    assert Ticket.unrestricted.using("default").get(pk=ticket.pk).sla_policy_id == policy.pk


def test_a_chat_goes_to_an_agent_the_replica_does_not_have(use_replica):
    department = DepartmentFactory()
    WebhookFactory(events=["chat.assigned"], active=True)
    use_replica()
    agent = UserFactory(username="agent")
    department.agents.through.objects.using("default").create(department_id=department.pk, user_id=agent.pk)
    _, session = ChatSessionService().start_chat(name="Ann", email=EMAIL, department=None, subject=None)
    ChatSessionService().assign_agent(session, agent)
    assert ChatSession.objects.using("default").get().agent_id == agent.pk
