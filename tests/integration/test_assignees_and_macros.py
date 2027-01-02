"""Only staff can be given tickets, and a macro does only what its user may do."""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from escalated.access import required_for
from escalated.models import (
    AgentProfile,
    ApiToken,
    Automation,
    ChatSession,
    EscalationRule,
    Macro,
    Permission,
    Role,
    Ticket,
    TicketStatus,
)
from escalated.services.automation_runner import AutomationRunner
from escalated.services.chat_availability_service import ChatAvailabilityService
from escalated.services.chat_routing_service import ChatRoutingService
from escalated.services.chat_session_service import ChatChanged, ChatNotWaiting, ChatSessionService
from escalated.services.escalation_service import EscalationService
from escalated.services.macro_service import MacroService
from escalated.services.workflow_engine import WorkflowEngine
from escalated.ticket_access import assign_stored, assignable_user, ticket_access
from escalated.workflow_models import DelayedAction, Workflow
from tests.factories import DepartmentFactory, EscalationRuleFactory, TicketFactory, UserFactory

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
        ({"type": "assign"}, "ticket.assign"),
        ({"type": "status", "value": "closed"}, "ticket.close"),
        ({"type": "set_status", "value": "resolved"}, "ticket.close"),
        ({"type": "status", "value": "done"}, "ticket.close"),
        ({"type": "reply", "value": "Hello"}, "reply.create"),
        ({"type": "add_note", "value": "Hello"}, "reply.create_internal"),
    ],
)
def test_a_macro_needs_the_permission_of_each_action(client, settings, agent, action, slug):
    call_command("seed_permissions")
    settings.ESCALATED = {**getattr(settings, "ESCALATED", {}), "ACCESS": {"roles_permissions": True}}
    TicketStatus.objects.create(label="Done", slug="done", category="solved")
    role = Role.objects.create(name="Editor", slug="editor")
    role.permissions.set(Permission.objects.filter(slug__in=["ticket.view", "ticket.edit", "macro.view"]))
    role.users.add(agent)
    ticket = TicketFactory(status=Ticket.Status.OPEN, priority="low")
    macro = macro_by(agent, {"type": "priority", "value": "high"}, {"value": agent.pk, **action})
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
    second = UserFactory(username="second", is_staff=True)
    _, session = ChatSessionService().start_chat(name="Guest", email="guest@example.com")
    stale = ChatSession.objects.get(pk=session.pk)
    ChatSessionService().assign_agent(session, agent)

    with pytest.raises(ChatNotWaiting):
        ChatSessionService().assign_agent(stale, second)

    session.refresh_from_db()
    assert (session.agent, session.ticket.assigned_to) == (agent, agent)


def test_a_custom_solved_status_needs_ticket_close_on_every_route():
    TicketStatus.objects.create(label="Done", slug="done", category="solved")
    TicketStatus.objects.create(label="Parked", slug="parked", category="on_hold")

    routes = {"agent_ticket_status": "status", "api:ticket_status": "status", "agent_ticket_bulk": "value"}
    for name, data in routes.items():
        assert "ticket.close" in required_for(name, {"action": "status", data: "done"}, "POST")
        assert "ticket.close" not in required_for(name, {"action": "status", data: "parked"}, "POST")


@pytest.mark.parametrize("route", ["agent_ticket_macro", "admin_tickets_macro", "api"])
def test_a_private_macro_is_not_found_for_others(client, agent, route):
    macro = macro_by(UserFactory(username="owner"), {"type": "priority", "value": "high"})
    Macro.objects.filter(pk=macro.pk).update(is_shared=False)
    user = UserFactory(username="other", is_staff=True)
    ticket = TicketFactory(priority="low")
    if route == "api":
        url = f"/support/api/v1/tickets/{ticket.reference}/macro/"
        token = ApiToken.create_token(user, "t", ["agent"])["plain_text_token"]
        extra = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
    else:
        client.force_login(user)
        url, extra = reverse(f"escalated:{route}", args=[ticket.pk]), {}

    response = client.post(url, json.dumps({"macro_id": macro.pk}), content_type="application/json", **extra)

    assert response.status_code == 404
    ticket.refresh_from_db()
    assert ticket.priority == "low"


def test_an_assignee_is_checked_against_the_department_the_ticket_moves_to(client, settings, agent):
    settings.ESCALATED = {**getattr(settings, "ESCALATED", {}), "VISIBILITY": "department"}
    here, there = DepartmentFactory(), DepartmentFactory()
    target = UserFactory(username="target")
    there.agents.add(target)
    ticket = TicketFactory(department=here, assigned_to=None, priority="low")
    admin = UserFactory(username="admin", is_staff=True)
    client.force_login(admin)
    url = reverse("escalated:admin_tickets_macro", args=[ticket.pk])
    move, assign = {"type": "department", "value": there.pk}, {"type": "assign", "value": target.pk}
    raise_priority = {"type": "priority", "value": "high"}

    refused = macro_by(admin, raise_priority, assign, move)
    assert client.post(url, {"macro_id": refused.pk}).status_code == 422
    ticket.refresh_from_db()
    assert (ticket.priority, ticket.assigned_to) == ("low", None)

    assert client.post(url, {"macro_id": macro_by(admin, move, assign).pk}).status_code == 302
    ticket.refresh_from_db()
    assert (ticket.department, ticket.assigned_to) == (there, target)

    _, session = ChatSessionService().start_chat(name="Guest", email="guest@example.com", department=here)
    ChatSessionService().assign_agent(session, admin)
    response = client.post(
        reverse("escalated:agent_chat_transfer", args=[session.pk]),
        json.dumps({"agent_id": target.pk, "department_id": there.pk}),
        content_type="application/json",
    )
    assert response.status_code == 200


def test_a_chat_stays_waiting_when_its_ticket_cannot_be_assigned(agent):
    _, session = ChatSessionService().start_chat(name="Guest", email="guest@example.com")

    with patch.object(Ticket, "save", side_effect=RuntimeError), pytest.raises(RuntimeError):
        ChatSessionService().assign_agent(session, agent)

    session.refresh_from_db()
    assert (session.status, session.agent) == (ChatSession.Status.WAITING, None)


def test_a_chat_moved_out_of_sight_is_routed_to_an_agent_there(settings):
    settings.ESCALATED = {**getattr(settings, "ESCALATED", {}), "VISIBILITY": "department"}
    here, there = DepartmentFactory(), DepartmentFactory()
    sender, target = UserFactory(username="sender"), UserFactory(username="target")
    here.agents.add(sender)
    there.agents.add(target)
    _, session = ChatSessionService().start_chat(name="Guest", email="guest@example.com", department=here)
    ChatSessionService().assign_agent(session, sender)

    routed = "escalated.services.chat_routing_service.ChatRoutingService.find_available_agent"
    with ticket_access(sender), patch(routed, return_value=target):
        ChatSessionService().transfer_chat(session, from_agent=sender, to_department=there)

    session.refresh_from_db()
    assert (session.status, session.agent) == (ChatSession.Status.ACTIVE, target)


def test_a_chat_that_ended_meanwhile_is_not_transferred(agent):
    _, session = ChatSessionService().start_chat(name="Guest", email="guest@example.com")
    ChatSessionService().assign_agent(session, agent)
    stale = ChatSession.objects.get(pk=session.pk)
    ChatSessionService().end_chat(session, ended_by=agent)

    with pytest.raises(ChatChanged):
        ChatSessionService().transfer_chat(stale, from_agent=agent, to_agent=UserFactory(username="second"))

    session.refresh_from_db()
    assert (session.status, session.agent) == (ChatSession.Status.ENDED, agent)


@pytest.mark.parametrize("assignee", [987654, "nobody"])
def test_a_macro_whose_assignee_is_not_found_changes_nothing(agent, assignee):
    ticket = TicketFactory(priority="low")
    macro = macro_by(agent, {"type": "priority", "value": "high"}, {"type": "assign", "value": assignee})

    with pytest.raises(ValidationError):
        MacroService().apply(macro, ticket, agent)

    ticket.refresh_from_db()
    assert ticket.priority == "low"


def test_chats_are_routed_to_active_staff_only(agent, customer):
    disabled = UserFactory(username="disabled", is_staff=True, is_active=False)
    for user in (disabled, customer, agent):
        AgentProfile.objects.create(user=user, chat_status=AgentProfile.ChatStatus.ONLINE)
    ticket, session = ChatSessionService().start_chat(name="Guest", email="guest@example.com")

    for user in (disabled, customer):
        with pytest.raises(ValidationError):
            ChatSessionService().assign_agent(session, user)
    assert ChatRoutingService().find_available_agent(ticket=ticket) == agent
    assert ChatRoutingService().evaluate_routing()["total_online_agents"] == 1


def test_chat_is_available_only_with_an_agent_to_route_to(agent, customer):
    AgentProfile.objects.create(user=customer, chat_status=AgentProfile.ChatStatus.ONLINE)
    assert not ChatAvailabilityService().is_available()

    AgentProfile.objects.create(user=agent, chat_status=AgentProfile.ChatStatus.ONLINE)
    assert ChatAvailabilityService().get_online_agents() == [agent]


def test_a_department_id_is_read_the_same_way_when_a_macro_is_checked(settings, agent):
    settings.ESCALATED = {**getattr(settings, "ESCALATED", {}), "VISIBILITY": "department"}
    here, there = DepartmentFactory(), DepartmentFactory()
    target = UserFactory(username="target")
    here.agents.add(target)
    ticket = TicketFactory(department=here, assigned_to=None)
    macro = macro_by(agent, {"type": "department", "value": f" {there.pk} "}, {"type": "assign", "value": target.pk})

    with pytest.raises(ValidationError):
        MacroService().apply(macro, ticket, UserFactory(username="admin", is_staff=True))
    ticket.refresh_from_db()
    assert ticket.department == here


FORM = "application/x-www-form-urlencoded"
CLOSED = json.dumps({"status": "closed"})
BULK = {"action": "status", "value": "closed"}


@pytest.mark.parametrize(
    ("route", "body", "content_type", "slug"),
    [
        ("api_status", CLOSED, "text/plain", "ticket.close"),
        ("api_status", CLOSED, FORM, "ticket.close"),
        ("agent_status", "status=closed", FORM, "ticket.close"),
        # Valid as JSON and as a form, which this view reads.
        ("agent_status", '{"status": "open", "x": "&status=closed&"}', FORM, "ticket.close"),
        ("bulk", BULK, "text/plain", "ticket.close"),
        ("bulk", BULK, FORM, "ticket.close"),
        ("api_reply", '{"body": "Hi", "is_internal_note": true}', "text/plain", "reply.create_internal"),
        ("api_reply", '{"body": "Hi", "is_internal_note": true}', FORM, "reply.create_internal"),
        ("api_reply", '{"body": "Hi", "is_internal_note": "y"}', "application/json", "reply.create_internal"),
    ],
)
def test_the_content_type_does_not_change_the_permission_needed(
    client, settings, agent, route, body, content_type, slug
):
    call_command("seed_permissions")
    settings.ESCALATED = {**getattr(settings, "ESCALATED", {}), "ACCESS": {"roles_permissions": True}}
    role = Role.objects.create(name="Editor", slug="editor")
    role.permissions.set(Permission.objects.filter(slug__in=["ticket.view", "ticket.edit", "reply.create"]))
    role.users.add(agent)
    ticket = TicketFactory(status=Ticket.Status.OPEN)
    if route == "bulk":
        body = json.dumps({**body, "ticket_ids": [ticket.pk]})

    def send():
        if route.startswith("api_"):
            token = ApiToken.create_token(agent, "t", ["agent"])["plain_text_token"]
            url = f"/support/api/v1/tickets/{ticket.reference}/{route.removeprefix('api_')}/"
            method = "PATCH" if route == "api_status" else "POST"
            return client.generic(method, url, body, content_type, HTTP_AUTHORIZATION=f"Bearer {token}")
        client.force_login(agent)
        name, args = ("agent_ticket_bulk", []) if route == "bulk" else ("agent_ticket_status", [ticket.pk])
        return client.generic("POST", reverse(f"escalated:{name}", args=args), body, content_type)

    def changed():
        ticket.refresh_from_db()
        return ticket.status == "closed" or ticket.replies.filter(is_internal_note=True).exists()

    response = send()
    assert response.status_code == 403
    assert slug in response.content.decode()
    assert not changed()

    role.permissions.add(Permission.objects.get(slug=slug))
    assert send().status_code in (200, 201, 302)
    assert changed()


def _assign_by(kind, value, ticket, **more):
    """Assign the ticket through a stored rule of the given kind, which also raises the priority."""
    if kind == "escalation":
        EscalationRuleFactory(
            trigger_type="sla_breach", actions={"set_priority": "urgent", "assign_to_id": value, **more}
        )
        EscalationService.evaluate_all()
        return
    name = "assign_agent" if kind == "workflow" else "assign"
    actions = [{"type": name, "value": value}, {"type": "change_priority", "value": "urgent"}]
    if kind == "workflow":
        WorkflowEngine()._execute_actions(SimpleNamespace(actions=actions), ticket, {})
    else:
        Automation.objects.create(name="A", conditions=[], actions=actions)
        AutomationRunner().run()


@pytest.mark.parametrize("kind", ["workflow", "automation", "escalation"])
def test_stored_rules_assign_tickets_to_staff_only(kind, agent, customer):
    inactive = UserFactory(username="gone", is_staff=True, is_active=False)
    for value, assignee in (
        (customer.pk, None),
        (inactive.pk, None),
        (999999, None),
        ("nobody", None),
        (str(agent.pk), agent),
    ):
        ticket = TicketFactory(assigned_to=None, priority="low", sla_first_response_breached=True)
        _assign_by(kind, value, ticket)
        ticket.refresh_from_db()
        assert (ticket.assigned_to, ticket.priority) == (assignee, "urgent"), value
        EscalationRule.objects.all().delete()
        Automation.objects.all().delete()


@pytest.mark.parametrize("kind", ["workflow", "automation"])
def test_stored_rules_can_still_unassign(kind, agent):
    ticket = TicketFactory(assigned_to=agent)
    _assign_by(kind, None, ticket)
    ticket.refresh_from_db()
    assert ticket.assigned_to is None


def test_an_escalation_rule_checks_the_assignee_in_the_department_it_moves_to(settings, agent):
    settings.ESCALATED = {**settings.ESCALATED, "VISIBILITY": "department"}
    there = DepartmentFactory(name="There", slug="there")
    target = UserFactory(username="target")
    there.agents.add(target)
    for user, assignee in ((agent, None), (target, target)):
        ticket = TicketFactory(assigned_to=None, sla_first_response_breached=True)
        _assign_by("escalation", user.pk, ticket, department_id=there.pk)
        ticket.refresh_from_db()
        assert (ticket.department, ticket.assigned_to) == (there, assignee)
        EscalationRule.objects.all().delete()


def test_a_workflow_checks_the_assignee_in_the_department_a_later_action_moves_to(settings, agent):
    settings.ESCALATED = {**settings.ESCALATED, "VISIBILITY": "department"}
    here, there = DepartmentFactory(name="Here", slug="here"), DepartmentFactory(name="There", slug="there")
    target = UserFactory(username="target")
    here.agents.add(agent)
    there.agents.add(target)
    for user, assignee in ((agent, None), (target, target)):
        ticket = TicketFactory(department=here, assigned_to=None)
        actions = [{"type": "assign_agent", "value": user.pk}, {"type": "set_department", "value": there.pk}]
        WorkflowEngine()._execute_actions(SimpleNamespace(actions=actions), ticket, {})
        ticket.refresh_from_db()
        assert (ticket.department, ticket.assigned_to) == (there, assignee)


def test_a_workflow_checks_the_assignee_where_the_ticket_is_when_the_assignment_runs(settings, agent):
    settings.ESCALATED = {**settings.ESCALATED, "VISIBILITY": "department"}
    there, elsewhere = DepartmentFactory(name="There", slug="there"), DepartmentFactory(name="Else", slug="else")
    target = UserFactory(username="target")
    there.agents.add(agent)
    elsewhere.agents.add(target)

    def moved_meanwhile(engine, action, ticket):
        Ticket.objects.filter(pk=ticket.pk).update(department=elsewhere)

    for user, assignee in ((agent, None), (target, target)):
        ticket = TicketFactory(department=None, assigned_to=None)
        actions = [
            {"type": "set_department", "value": there.pk},
            {"type": "send_webhook", "value": "https://example.test"},
            {"type": "assign_agent", "value": user.pk},
        ]
        with patch.object(WorkflowEngine, "_send_webhook", moved_meanwhile):
            WorkflowEngine()._execute_actions(SimpleNamespace(actions=actions), ticket, {})
        ticket.refresh_from_db()
        assert (ticket.department, ticket.assigned_to) == (elsewhere, assignee)


@pytest.mark.parametrize("department_id", [987654, True, "nowhere"])
def test_a_workflow_goes_on_after_a_department_that_cannot_be_used(agent, department_id):
    ticket = TicketFactory(department=None, assigned_to=None)
    actions = [
        {"type": "set_department", "value": department_id},
        {"type": "assign_agent", "value": agent.pk},
        {"type": "change_priority", "value": "urgent"},
    ]
    executed = WorkflowEngine()._execute_actions(SimpleNamespace(actions=actions), ticket, {})
    assert [row["result"] for row in executed] == ["failed", "executed", "executed"]
    assert ticket.department_id is None
    ticket.refresh_from_db()
    assert (ticket.department_id, ticket.assigned_to, ticket.priority) == (None, agent, "urgent")


@pytest.mark.parametrize("delayed", [False, True])
def test_an_assignment_is_taken_back_when_the_move_it_was_checked_against_fails(settings, agent, delayed):
    settings.ESCALATED = {**settings.ESCALATED, "VISIBILITY": "department"}
    here = DepartmentFactory(name="Here", slug="here")
    both = UserFactory(username="both")
    here.agents.add(both)
    workflow = Workflow.objects.create(name="W", trigger_event="ticket.updated", conditions={}, actions=[])
    for user, assignee in ((agent, None), (both, both)):
        there = DepartmentFactory(name="There", slug="there")
        there.agents.add(user)
        ticket = TicketFactory(department=here, assigned_to=None, priority="low")
        actions = [
            {"type": "assign_agent", "value": user.pk},
            {"type": "send_webhook", "value": "https://example.test"},
            {"type": "set_department", "value": there.pk},
            {"type": "change_priority", "value": "urgent"},
        ]
        workflow.actions = [{"type": "delay", "value": 0, "remaining_actions": actions}] if delayed else actions
        # The department is deleted while the webhook is being sent.
        with patch.object(WorkflowEngine, "_send_webhook", lambda _engine, _action, _ticket, gone=there: gone.delete()):
            executed = WorkflowEngine()._execute_actions(workflow, ticket, {})
            WorkflowEngine().process_delayed_actions()
        ticket.refresh_from_db()
        assert (ticket.department, ticket.assigned_to, ticket.priority) == (here, assignee, "urgent")
        if not delayed:
            first = "executed" if assignee else "failed"
            assert [row["result"] for row in executed] == [first, "executed", "failed", "executed"]


def test_a_failed_move_leaves_an_assignment_by_somebody_else(settings, agent, customer):
    settings.ESCALATED = {**settings.ESCALATED, "VISIBILITY": "department"}
    DepartmentFactory(name="There", slug="there").agents.add(agent)
    for value in (customer.pk, "nobody"):
        ticket = TicketFactory(department=None, assigned_to=agent)
        actions = [{"type": "assign_agent", "value": value}, {"type": "set_department", "value": 987654}]
        WorkflowEngine()._execute_actions(SimpleNamespace(actions=actions), ticket, {})
        ticket.refresh_from_db()
        assert ticket.assigned_to == agent


def test_an_assignment_is_checked_only_against_a_move_before_the_next_one(settings, agent):
    settings.ESCALATED = {**settings.ESCALATED, "VISIBILITY": "department"}
    here, there = DepartmentFactory(name="Here", slug="here"), DepartmentFactory(name="There", slug="there")
    here.agents.add(agent)
    ticket = TicketFactory(department=here, assigned_to=None)
    actions = [
        {"type": "assign_agent", "value": agent.pk},
        {"type": "assign_agent", "value": None},
        {"type": "set_department", "value": there.pk},
    ]
    workflow = SimpleNamespace(conditions={"all": []}, actions=actions)
    preview = WorkflowEngine().dry_run(workflow, ticket)["actions"]
    assert [row["would_execute"] for row in preview] == [True] * 3
    executed = WorkflowEngine()._execute_actions(workflow, ticket, {})
    assert [row["result"] for row in executed] == ["executed"] * 3
    ticket.refresh_from_db()
    assert (ticket.department, ticket.assigned_to) == (there, None)


def test_delayed_actions_queued_at_slightly_different_times_belong_together(settings, agent):
    settings.ESCALATED = {**settings.ESCALATED, "VISIBILITY": "department"}
    there = DepartmentFactory(name="There", slug="there")
    there.agents.add(agent)
    ticket = TicketFactory(department=None, assigned_to=None)
    workflow = Workflow.objects.create(name="W", trigger_event="ticket.updated", conditions={}, actions=[])
    due = timezone.now() - timedelta(minutes=1)
    actions = [{"type": "assign_agent", "value": agent.pk}, {"type": "set_department", "value": there.pk}]
    for index, action in enumerate(actions):
        DelayedAction.objects.create(
            workflow=workflow, ticket=ticket, action_data=action, execute_at=due + timedelta(milliseconds=20 * index)
        )
    WorkflowEngine().process_delayed_actions()
    ticket.refresh_from_db()
    assert (ticket.department, ticket.assigned_to) == (there, agent)


def test_an_escalation_rule_reads_the_relations_of_the_ticket_from_the_primary_database(settings, agent):
    class Router:
        def db_for_read(self, model, **hints):
            return "replica"  # Does not exist here.

    here, there = DepartmentFactory(name="Here", slug="here"), DepartmentFactory(name="There", slug="there")
    ticket = TicketFactory(department=here, assigned_to=agent, sla_resolution_breached=True)
    rule = EscalationRuleFactory(actions={"department_id": there.pk})
    unassigned = EscalationRuleFactory(conditions={"unassigned_only": True})
    ticket = Ticket.objects.get(pk=ticket.pk)
    settings.DATABASE_ROUTERS = [Router()]
    assert not EscalationService._matches_conditions(ticket, unassigned)
    [(_signal, changed)] = EscalationService._apply_actions(ticket, rule)
    assert (changed["old_department"], changed["new_department"]) == (here, there)


def test_a_stored_assignment_keeps_unsaved_changes_of_the_caller(agent):
    ticket = TicketFactory(subject="Old", assigned_to=None)
    ticket.subject = "Edited"
    assign_stored(ticket, agent.pk)
    assert (ticket.subject, ticket.assigned_to) == ("Edited", agent)


@pytest.mark.parametrize("assigns", [False, True])
def test_a_workflow_keeps_a_move_made_since_the_ticket_was_loaded(agent, customer, assigns):
    there = DepartmentFactory(name="There", slug="there")
    ticket = TicketFactory(department=None, assigned_to=None, status="open")
    Ticket.objects.filter(pk=ticket.pk).update(department=there)
    actions = [
        {"type": "change_priority", "value": "urgent"},
        {"type": "change_status", "value": "in_progress"},
        {"type": "set_type", "value": "problem"},
    ]
    if assigns:  # Refused: not staff.
        actions.insert(0, {"type": "assign_agent", "value": customer.pk})
    WorkflowEngine()._execute_actions(SimpleNamespace(actions=actions), ticket, {})
    assert ticket.department_id == (there.pk if assigns else None)
    ticket.refresh_from_db()
    assert (ticket.department, ticket.assigned_to) == (there, None)
    assert (ticket.priority, ticket.status, ticket.ticket_type) == ("urgent", "in_progress", "problem")


def test_a_delayed_assignment_is_checked_where_a_later_delayed_action_moves_the_ticket(settings, agent):
    settings.ESCALATED = {**settings.ESCALATED, "VISIBILITY": "department"}
    here, there = DepartmentFactory(name="Here", slug="here"), DepartmentFactory(name="There", slug="there")
    target = UserFactory(username="target")
    here.agents.add(agent)
    there.agents.add(target)
    workflow = Workflow.objects.create(name="W", trigger_event="ticket.updated", conditions={}, actions=[])
    for user, assignee in ((agent, None), (target, target)):
        ticket = TicketFactory(department=here, assigned_to=None)
        remaining = [{"type": "assign_agent", "value": user.pk}, {"type": "set_department", "value": there.pk}]
        workflow.actions = [{"type": "delay", "value": 0, "remaining_actions": remaining}]
        WorkflowEngine()._execute_actions(workflow, ticket, {})
        assert WorkflowEngine().process_delayed_actions() == 2
        ticket.refresh_from_db()
        assert (ticket.department, ticket.assigned_to) == (there, assignee)


def test_an_escalation_rule_acts_on_the_ticket_as_it_is_now(settings, agent):
    settings.ESCALATED = {**settings.ESCALATED, "VISIBILITY": "department"}
    here, there = DepartmentFactory(name="Here", slug="here"), DepartmentFactory(name="There", slug="there")
    target = UserFactory(username="target")
    here.agents.add(agent)
    there.agents.add(target)
    for user, assignee in ((agent, None), (target, target)):
        ticket = TicketFactory(department=here, assigned_to=None, priority="low", sla_resolution_breached=True)
        rule = EscalationRuleFactory(actions={"set_priority": "urgent", "assign_to_id": user.pk})
        # Moved by somebody else after the rules loaded it.
        Ticket.objects.filter(pk=ticket.pk).update(department=there)
        assert EscalationService._execute_actions(ticket, rule)
        ticket.refresh_from_db()
        assert (ticket.department, ticket.assigned_to, ticket.priority) == (there, assignee, "urgent")


@pytest.mark.parametrize("change", ["closed", "deleted", "answered"])
def test_an_escalation_rule_leaves_a_ticket_it_no_longer_applies_to(change):
    ticket = TicketFactory(priority="low", sla_resolution_breached=True)
    EscalationRuleFactory(actions={"set_priority": "urgent", "escalate": True})
    matches = EscalationService._matches_conditions
    row = Ticket.objects.filter(pk=ticket.pk)

    def changed_meanwhile(ticket, rule):
        matched = matches(ticket, rule)
        if change == "closed":
            row.update(status="closed")
        elif change == "deleted":
            row.delete()
        else:
            row.update(sla_resolution_breached=False)
        return matched

    with patch.object(EscalationService, "_matches_conditions", changed_meanwhile):
        assert EscalationService.evaluate_all() == 0
    assert row.values_list("status", "priority").first() in (None, ("closed", "low"), (ticket.status, "low"))
    assert row.exists() is (change != "deleted")


def test_the_escalation_activity_lists_only_the_applied_actions(agent, customer):
    there = DepartmentFactory(name="There", slug="there")
    for user, department_id, names in (
        (customer, 987654, {"set_priority"}),
        (agent, there.pk, {"set_priority", "assign_to_id", "department_id"}),
    ):
        ticket = TicketFactory(department=None, assigned_to=None, priority="low", sla_resolution_breached=True)
        rule = EscalationRuleFactory(
            actions={"set_priority": "urgent", "assign_to_id": user.pk, "department_id": department_id}
        )
        EscalationService._execute_actions(ticket, rule)
        activity = ticket.activities.get(type="escalated")
        assert activity.properties["actions"] == {name: rule.actions[name] for name in names}


def test_a_preview_shows_the_actions_a_workflow_would_refuse(settings, agent):
    settings.ESCALATED = {**settings.ESCALATED, "VISIBILITY": "department"}
    here, there = DepartmentFactory(name="Here", slug="here"), DepartmentFactory(name="There", slug="there")
    here.agents.add(agent)
    ticket = TicketFactory(department=here, assigned_to=None)
    assign = {"type": "assign_agent", "value": agent.pk}
    move, gone = ({"type": "set_department", "value": value} for value in (there.pk, 987654))
    for actions, shown in (
        ([assign, gone], [True, False]),
        ([assign, move], [False, True]),
        ([move, assign], [True, False]),
    ):
        result = WorkflowEngine().dry_run(SimpleNamespace(conditions={"all": []}, actions=actions), ticket)
        assert [row["would_execute"] for row in result["actions"]] == shown
    ticket.refresh_from_db()
    assert (ticket.department, ticket.assigned_to) == (here, None)


def test_a_workflow_runs_its_actions_in_their_stored_order(settings, agent):
    settings.ESCALATED = {**settings.ESCALATED, "VISIBILITY": "department"}
    first, last = DepartmentFactory(name="First", slug="first"), DepartmentFactory(name="Last", slug="last")
    first.agents.add(agent)
    ticket = TicketFactory(department=None, assigned_to=None)
    actions = [
        {"type": "assign_agent", "value": agent.pk},
        {"type": "set_department", "value": True},
        {"type": "set_department", "value": first.pk},
        {"type": "send_webhook", "value": "https://example.test"},
        {"type": "set_department", "value": last.pk},
    ]
    seen = []
    with patch.object(WorkflowEngine, "_send_webhook", lambda _engine, _action, t: seen.append(t.department_id)):
        executed = WorkflowEngine()._execute_actions(SimpleNamespace(actions=actions), ticket, {})
    ticket.refresh_from_db()
    assert (ticket.department, ticket.assigned_to) == (last, agent)
    assert seen == [first.pk]
    assert [row["type"] for row in executed] == [action["type"] for action in actions]


@pytest.mark.parametrize("moves", [False, True])
def test_an_assignee_is_checked_against_the_primary_database(settings, agent, moves):
    class Router:
        def db_for_read(self, model, **hints):
            return "replica"  # Does not exist here.

    settings.ESCALATED = {**settings.ESCALATED, "VISIBILITY": "department"}
    here = DepartmentFactory(name="Here", slug="here")
    here.agents.add(agent)
    outsider = UserFactory(username="outsider")
    DepartmentFactory(name="Other", slug="other").agents.add(outsider)
    ticket = TicketFactory(department=None if moves else here, assigned_to=None)
    settings.DATABASE_ROUTERS = [Router()]

    department_id = here.pk if moves else None
    assert assignable_user(agent.pk, ticket, department_id) == agent
    with pytest.raises(ValidationError):
        assignable_user(outsider.pk, ticket, department_id)
    assign_stored(ticket, agent.pk, department_id)
    assert ticket.assigned_to == agent
