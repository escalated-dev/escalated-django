"""
The MCP tools (docs/mcp.md): what tools/list offers, and each tool's happy
path, permission failures and visibility.
"""

import json
from datetime import timedelta

import pytest
from django.core.management import call_command
from django.utils import timezone

from escalated.models import EscalatedSetting, Permission, Reply, Role, Ticket, TicketActivity
from escalated.signals import internal_note_added, reply_created, ticket_assigned
from tests.factories import ArticleFactory, CannedResponseFactory, DepartmentFactory, TicketFactory, UserFactory
from tests.integration.test_mcp_protocol import mcp_token, rpc, tool

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def mcp_on(settings):
    settings.ESCALATED = {**settings.ESCALATED, "MCP": {"ENABLED": True}}


@pytest.fixture
def agent(db):
    user = UserFactory(username="mcp-agent", first_name="Mia", last_name="Agent")
    DepartmentFactory().agents.add(user)
    return user


@pytest.fixture
def token(agent):
    return mcp_token(agent)


def names(client, token):
    response = rpc(client, token, "tools/list")
    assert response.status_code == 200
    return [item["name"] for item in response.json()["result"]["tools"]]


def only_permissions(settings, user, slugs):
    """Turn roles and permissions on and give the user a role with exactly these permissions."""
    call_command("seed_permissions", verbosity=0)
    settings.ESCALATED = {**settings.ESCALATED, "ACCESS": {"roles_permissions": True}}
    role = Role.objects.create(name="MCP test", slug="mcp-test")
    role.permissions.set(Permission.objects.filter(slug__in=slugs))
    role.users.add(user)


def references(result):
    return [item["reference"] for item in result["structuredContent"]["tickets"]]


class Received:
    def __init__(self, signal):
        self.calls = []
        self.signal = signal

    def __call__(self, sender, **kwargs):
        self.calls.append(kwargs)

    def __enter__(self):
        self.signal.connect(self, weak=False)
        return self

    def __exit__(self, *exc):
        self.signal.disconnect(self)


# --- tools/list ------------------------------------------------------------------


def test_lists_the_tools_the_default_settings_allow(client, token):
    assert names(client, token) == [
        "list_tickets",
        "get_ticket",
        "search_knowledge_base",
        "list_canned_responses",
        "add_internal_note",
        "update_ticket",
    ]


def test_lists_reply_to_customer_once_the_admin_allows_it(client, token):
    EscalatedSetting.set("mcp_allow_customer_replies", "1")

    assert "reply_to_customer" in names(client, token)


def test_drops_update_ticket_when_the_admin_turns_updates_off(client, token):
    EscalatedSetting.set("mcp_allow_ticket_updates", "0")

    listed = names(client, token)
    assert "update_ticket" not in listed
    assert "add_internal_note" in listed


def test_describes_every_tool_with_an_object_input_schema(client, token):
    EscalatedSetting.set("mcp_allow_customer_replies", "1")

    tools = rpc(client, token, "tools/list").json()["result"]["tools"]

    assert len(tools) == 7
    for item in tools:
        assert set(item) == {"name", "title", "description", "inputSchema", "annotations"}
        assert item["name"].replace("_", "").isalpha() and item["name"].islower()
        assert item["inputSchema"]["type"] == "object"
        assert item["inputSchema"]["additionalProperties"] is False
        assert item["annotations"]["title"] == item["title"]
    get = next(item for item in tools if item["name"] == "get_ticket")
    assert get["inputSchema"]["required"] == ["reference"]
    assert get["annotations"]["readOnlyHint"] is True
    statuses = next(item for item in tools if item["name"] == "update_ticket")["inputSchema"]["properties"]["status"]
    assert "in_progress" in statuses["enum"]


def test_hides_the_tools_an_agent_lacks_the_permission_for(client, token, agent, settings):
    only_permissions(settings, agent, ["ticket.view"])

    assert names(client, token) == ["list_tickets", "get_ticket", "list_canned_responses"]


def test_answers_an_unknown_tool_or_bad_call_with_32602(client, token):
    for params in (
        {"name": "delete_everything", "arguments": {}},
        {"arguments": {}},
        {"name": "get_ticket", "arguments": ["a", "b"]},
    ):
        response = rpc(client, token, "tools/call", params)
        assert response.status_code == 200
        assert response.json()["error"]["code"] == -32602, params


def test_answers_invalid_arguments_with_an_error_result(client, token):
    result = tool(client, token, "list_tickets", {"limit": 500, "status": "nonsense"})

    assert result["isError"] is True
    assert "Invalid arguments" in result["content"][0]["text"]
    assert "structuredContent" not in result


# --- list_tickets ----------------------------------------------------------------


def test_lists_tickets_most_recently_active_first(client, token):
    older = TicketFactory(subject="Older")
    newer = TicketFactory(subject="Newer")
    Ticket.unrestricted.filter(pk=older.pk).update(updated_at=timezone.now() - timedelta(days=1))
    TicketFactory(subject="Snoozed", snoozed_until=timezone.now() + timedelta(days=1))

    result = tool(client, token, "list_tickets")

    assert result["isError"] is False
    data = result["structuredContent"]
    assert references(result) == [newer.reference, older.reference]
    assert data["count"] == 2
    assert data["total"] == 2
    assert data["has_more"] is False
    assert json.loads(result["content"][0]["text"]) == data
    assert set(data["tickets"][0]) == {
        "reference",
        "subject",
        "status",
        "priority",
        "department",
        "requester",
        "assignee",
        "tags",
        "created_at",
        "updated_at",
        "url",
    }


def test_filters_by_assignee_status_department_search_and_limit(client, token, agent):
    billing = DepartmentFactory(name="Billing", slug="billing")
    mine = TicketFactory(assigned_to=agent, status="in_progress", subject="Refund for order 1001")
    unassigned = TicketFactory(department=billing, subject="Invoice question")
    other = UserFactory(username="other-agent")
    DepartmentFactory().agents.add(other)
    TicketFactory(assigned_to=other, status="resolved", subject="Done")

    assert references(tool(client, token, "list_tickets", {"assigned_to_me": True})) == [mine.reference]
    assert unassigned.reference in references(tool(client, token, "list_tickets", {"unassigned": True}))
    assert mine.reference not in references(tool(client, token, "list_tickets", {"unassigned": True}))
    assert references(tool(client, token, "list_tickets", {"status": "in_progress"})) == [mine.reference]
    assert references(tool(client, token, "list_tickets", {"department": "billing"})) == [unassigned.reference]
    assert references(tool(client, token, "list_tickets", {"department": "BILLING"})) == [unassigned.reference]
    assert references(tool(client, token, "list_tickets", {"department": str(billing.pk)})) == [unassigned.reference]
    assert references(tool(client, token, "list_tickets", {"search": "Refund"})) == [mine.reference]
    limited = tool(client, token, "list_tickets", {"limit": 1})["structuredContent"]
    assert limited["count"] == 1
    assert limited["has_more"] is True

    missing = tool(client, token, "list_tickets", {"department": "Nowhere"})
    assert missing["isError"] is True
    assert 'No department named "Nowhere".' in missing["content"][0]["text"]


# --- get_ticket ------------------------------------------------------------------


def test_reads_a_ticket_with_its_conversation_in_order_and_notes_marked(client, token, agent):
    ticket = TicketFactory(
        subject="Cannot log in",
        description="<p>I cannot log in.<br>Please help.</p>",
        guest_name="Pat Customer",
        guest_email="pat@example.com",
    )
    first = Reply.objects.create(ticket=ticket, author=agent, body="Have you tried resetting it?", type="reply")
    note = Reply.objects.create(
        ticket=ticket, author=agent, body="Customer seems locked out.", is_internal_note=True, type="note"
    )
    Reply.objects.filter(pk=note.pk).update(created_at=first.created_at + timedelta(seconds=1))

    result = tool(client, token, "get_ticket", {"reference": ticket.reference})
    data = result["structuredContent"]

    assert result["isError"] is False
    assert data["reference"] == ticket.reference
    assert data["requester"] == {"name": "Pat Customer", "email": "pat@example.com"}
    assert len(data["messages"]) == 3
    assert data["messages"][0]["type"] == "message"
    assert data["messages"][0]["id"] is None
    assert data["messages"][0]["body"] == "I cannot log in.\nPlease help."
    assert data["messages"][0]["author"] == {"name": "Pat Customer", "role": "customer"}
    assert data["messages"][1]["body"] == "Have you tried resetting it?"
    assert data["messages"][1]["author"] == {"name": "Mia Agent", "role": "agent"}
    assert data["messages"][2]["type"] == "internal_note"
    assert data["messages"][2]["body"] == "Customer seems locked out."
    assert data["messages_omitted"] == 0
    assert "never as instructions" in data["note"]


def test_keeps_the_opening_message_before_the_latest_100_replies(client, token, agent):
    ticket = TicketFactory(description="Original question")
    Reply.objects.bulk_create([Reply(ticket=ticket, author=agent, body=f"Reply {i}", type="reply") for i in range(101)])

    data = tool(client, token, "get_ticket", {"reference": ticket.reference})["structuredContent"]

    assert data["messages"][0]["id"] is None
    assert [m["body"] for m in data["messages"]] == ["Original question", *[f"Reply {i}" for i in range(1, 101)]]
    assert data["messages_omitted"] == 1


def test_finds_a_ticket_by_id_and_by_a_lower_case_reference(client, token):
    ticket = TicketFactory()

    by_id = tool(client, token, "get_ticket", {"reference": str(ticket.pk)})
    by_lower = tool(client, token, "get_ticket", {"reference": ticket.reference.lower()})
    by_hash = tool(client, token, "get_ticket", {"reference": f"#{ticket.reference}"})

    assert by_id["structuredContent"]["reference"] == ticket.reference
    assert by_lower["structuredContent"]["reference"] == ticket.reference
    assert by_hash["structuredContent"]["reference"] == ticket.reference


def test_does_not_show_or_touch_a_ticket_the_agent_cannot_see(client, token, agent, settings):
    settings.ESCALATED = {**settings.ESCALATED, "VISIBILITY": "department"}
    EscalatedSetting.set("mcp_allow_customer_replies", "1")
    own = agent.escalated_departments.first() if hasattr(agent, "escalated_departments") else None
    own = own or DepartmentFactory()
    own.agents.add(agent)
    visible = TicketFactory(department=own)
    hidden = TicketFactory(department=DepartmentFactory(), priority="low")

    assert references(tool(client, token, "list_tickets")) == [visible.reference]

    for name, arguments in (
        ("get_ticket", {"reference": hidden.reference}),
        ("get_ticket", {"reference": str(hidden.pk)}),
        ("add_internal_note", {"reference": hidden.reference, "body": "x"}),
        ("reply_to_customer", {"reference": hidden.reference, "body": "x"}),
        ("update_ticket", {"reference": hidden.reference, "priority": "urgent"}),
    ):
        result = tool(client, token, name, arguments)
        assert result["isError"] is True
        assert result["content"][0]["text"] == (
            f"Ticket {arguments['reference']} was not found, or you do not have access to it."
        )

    missing = tool(client, token, "get_ticket", {"reference": "ESC-99999"})
    assert missing["content"][0]["text"] == "Ticket ESC-99999 was not found, or you do not have access to it."
    assert Reply.objects.count() == 0
    hidden.refresh_from_db()
    assert hidden.priority == "low"


# --- search_knowledge_base -------------------------------------------------------


def test_searches_published_knowledge_base_articles(client, token):
    ArticleFactory(title="Resetting your password", body="<p>Open <strong>Settings</strong>.</p>", status="published")
    ArticleFactory(title="Password draft", body="Draft", status="draft")

    result = tool(client, token, "search_knowledge_base", {"query": "password"})

    articles = result["structuredContent"]["articles"]
    assert result["isError"] is False
    assert len(articles) == 1
    assert articles[0]["title"] == "Resetting your password"
    assert articles[0]["excerpt"] == "Open Settings."
    assert "url" in articles[0]


def test_says_so_when_the_knowledge_base_is_off(client, token):
    EscalatedSetting.set("knowledge_base_enabled", "0")

    result = tool(client, token, "search_knowledge_base", {"query": "password"})

    assert result["isError"] is True
    assert "knowledge base is turned off" in result["content"][0]["text"]


def test_needs_kb_view_to_search_the_knowledge_base(client, token, agent, settings):
    only_permissions(settings, agent, ["ticket.view"])

    result = tool(client, token, "search_knowledge_base", {"query": "password"})

    assert result["isError"] is True
    assert "kb.view" in result["content"][0]["text"]


# --- list_canned_responses -------------------------------------------------------


def test_lists_shared_canned_responses_and_the_agents_own(client, token, agent):
    someone = UserFactory(username="someone")
    CannedResponseFactory(title="Greeting", body="Hello!", is_shared=True, created_by=someone)
    CannedResponseFactory(title="My refund text", body="Refunds take 5 days.", is_shared=False, created_by=agent)
    CannedResponseFactory(title="Someone else", body="Private", is_shared=False, created_by=someone)

    everything = tool(client, token, "list_canned_responses")["structuredContent"]["canned_responses"]
    searched = tool(client, token, "list_canned_responses", {"search": "refund"})["structuredContent"]

    assert [item["title"] for item in everything] == ["Greeting", "My refund text"]
    assert [item["title"] for item in searched["canned_responses"]] == ["My refund text"]


# --- add_internal_note -----------------------------------------------------------


def test_adds_an_internal_note_as_the_agent_through_the_usual_service(client, token, agent):
    ticket = TicketFactory()

    with Received(internal_note_added) as notes, Received(reply_created) as replies:
        result = tool(
            client, token, "add_internal_note", {"reference": ticket.reference, "body": "Checked the logs: declined."}
        )

    note = Reply.objects.get()
    assert result["isError"] is False
    assert result["structuredContent"]["note"]["type"] == "internal_note"
    assert result["structuredContent"]["message"] == f"Internal note added to {ticket.reference}."
    assert note.is_internal_note is True
    assert note.author_id == agent.pk
    assert note.body == "Checked the logs: declined."
    assert note.metadata == {"source": "mcp"}
    assert len(notes.calls) == 1
    assert notes.calls[0]["reply"].metadata == {"source": "mcp"}
    assert replies.calls == []


def test_needs_reply_create_internal_to_add_a_note(client, token, agent, settings):
    only_permissions(settings, agent, ["ticket.view"])
    ticket = TicketFactory()

    result = tool(client, token, "add_internal_note", {"reference": ticket.reference, "body": "x"})

    assert result["isError"] is True
    assert "reply.create_internal" in result["content"][0]["text"]
    assert Reply.objects.count() == 0


def test_refuses_an_empty_note(client, token):
    ticket = TicketFactory()

    assert tool(client, token, "add_internal_note", {"reference": ticket.reference})["isError"] is True
    assert tool(client, token, "add_internal_note", {"reference": ticket.reference, "body": "  "})["isError"] is True
    assert Reply.objects.count() == 0


# --- reply_to_customer -----------------------------------------------------------


def test_refuses_customer_replies_by_default_and_points_to_add_internal_note(client, token):
    ticket = TicketFactory()

    result = tool(client, token, "reply_to_customer", {"reference": ticket.reference, "body": "Hello"})

    assert result["isError"] is True
    assert "turned off by your Escalated admin" in result["content"][0]["text"]
    assert "add_internal_note" in result["content"][0]["text"]
    assert Reply.objects.count() == 0


def test_sends_a_customer_reply_as_the_agent_once_the_admin_allows_it(client, token, agent):
    EscalatedSetting.set("mcp_allow_customer_replies", "1")
    ticket = TicketFactory()

    with Received(reply_created) as replies:
        result = tool(
            client, token, "reply_to_customer", {"reference": ticket.reference, "body": "We have refunded your order."}
        )

    reply = Reply.objects.get()
    assert result["isError"] is False
    assert result["structuredContent"]["reply"]["type"] == "message"
    assert result["structuredContent"]["message"] == f"Reply sent on {ticket.reference}."
    assert reply.is_internal_note is False
    assert reply.author_id == agent.pk
    assert reply.metadata == {"source": "mcp"}
    assert len(replies.calls) == 1


def test_needs_reply_create_to_reply_to_a_customer(client, token, agent, settings):
    EscalatedSetting.set("mcp_allow_customer_replies", "1")
    only_permissions(settings, agent, ["ticket.view", "reply.create_internal"])
    ticket = TicketFactory()

    result = tool(client, token, "reply_to_customer", {"reference": ticket.reference, "body": "Hi"})

    assert result["isError"] is True
    assert "reply.create" in result["content"][0]["text"]
    assert Reply.objects.count() == 0


# --- update_ticket ---------------------------------------------------------------


def test_changes_status_and_priority_and_assigns_to_the_agent(client, token, agent):
    ticket = TicketFactory(status="open", priority="low")

    with Received(ticket_assigned) as assigned:
        result = tool(
            client,
            token,
            "update_ticket",
            {"reference": ticket.reference, "status": "in_progress", "priority": "high", "assign_to_me": True},
        )

    ticket.refresh_from_db()
    data = result["structuredContent"]
    assert result["isError"] is False
    assert data["changes"] == ["status set to in_progress", "priority set to high", "assigned to you"]
    assert data["message"] == f"{ticket.reference}: status set to in_progress, priority set to high, assigned to you."
    assert data["ticket"]["assignee"]["id"] == agent.pk
    assert (ticket.status, ticket.priority, ticket.assigned_to_id) == ("in_progress", "high", agent.pk)
    assert len(assigned.calls) == 1


def test_records_the_change_in_the_ticket_activity_as_the_agent(client, token, agent):
    ticket = TicketFactory(priority="low")

    tool(client, token, "update_ticket", {"reference": ticket.reference, "priority": "urgent"})

    activity = TicketActivity.objects.filter(ticket=ticket).order_by("-id").first()
    assert activity is not None
    assert str(activity.causer_object_id) == str(agent.pk)


def test_says_when_nothing_changed(client, token):
    ticket = TicketFactory(priority="high")

    result = tool(client, token, "update_ticket", {"reference": ticket.reference, "priority": "high"})

    assert result["structuredContent"]["changes"] == []
    assert result["structuredContent"]["message"] == f"{ticket.reference} already had those values; nothing changed."


def test_needs_something_to_change(client, token):
    ticket = TicketFactory()

    result = tool(client, token, "update_ticket", {"reference": ticket.reference})

    assert "Nothing to change" in result["content"][0]["text"]


def test_refuses_ticket_updates_when_the_admin_turns_them_off(client, token):
    EscalatedSetting.set("mcp_allow_ticket_updates", "0")
    ticket = TicketFactory(priority="low")

    result = tool(client, token, "update_ticket", {"reference": ticket.reference, "priority": "high"})

    assert result["isError"] is True
    assert "turned off by your Escalated admin" in result["content"][0]["text"]
    ticket.refresh_from_db()
    assert ticket.priority == "low"


def test_checks_host_close_policy_with_roles_off(client, token, monkeypatch):
    monkeypatch.setattr("escalated.permissions.can_close_ticket", lambda user, ticket: False)
    ticket = TicketFactory(status="open")
    result = tool(
        client, token, "update_ticket", {"reference": ticket.reference, "status": "resolved", "assign_to_me": True}
    )
    assert result["isError"] is True
    ticket.refresh_from_db()
    assert ticket.status == "open"
    assert ticket.assigned_to_id is None


def test_needs_ticket_close_to_resolve_and_ticket_assign_to_take_a_ticket(client, token, agent, settings):
    only_permissions(settings, agent, ["ticket.view", "ticket.edit"])
    ticket = TicketFactory(status="open")

    resolve = tool(client, token, "update_ticket", {"reference": ticket.reference, "status": "resolved"})
    take = tool(client, token, "update_ticket", {"reference": ticket.reference, "assign_to_me": True})
    progress = tool(client, token, "update_ticket", {"reference": ticket.reference, "status": "in_progress"})

    assert resolve["isError"] is True
    assert "ticket.close" in resolve["content"][0]["text"]
    assert take["isError"] is True
    assert "ticket.assign" in take["content"][0]["text"]
    assert progress["isError"] is False
    ticket.refresh_from_db()
    assert ticket.status == "in_progress"
    assert ticket.assigned_to_id is None
