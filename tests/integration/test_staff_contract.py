import pytest

from escalated.access import required_for
from escalated.api_serializers import ApiMacroSerializer
from escalated.models import ApiToken
from tests.factories import MacroFactory, TicketFactory, UserFactory

pytestmark = pytest.mark.django_db


def test_legacy_actions_are_presented_under_their_staff_api_names():
    actions = [
        {"type": "set_priority", "value": "medium"},
        {"type": "add_note", "value": "ok"},
        {"type": "set_status", "value": "open"},
        {"type": "add_tags", "value": [1]},
        {"type": "send_reply", "value": "hi"},
        {"type": "department", "value": 2},
    ]
    macro = MacroFactory(actions=actions)
    result = ApiMacroSerializer.serialize(macro)["actions"]
    assert [a["type"] for a in result] == ["priority", "note", "status", "tags", "reply", "department"]
    assert [a["value"] for a in result] == [a["value"] for a in actions]
    assert macro.actions[0]["type"] == "set_priority"


def test_canonical_item_delete_requires_ticket_delete():
    assert required_for("api:v1_ticket_show", {}, "DELETE") == ["ticket.delete"]


def test_assignment_refuses_a_customer_and_keeps_the_assignee(client, agent_user):
    ticket = TicketFactory(assigned_to=agent_user)
    token = ApiToken.create_token(agent_user, "Staff", ["agent"])["plain_text_token"]
    response = client.post(
        f"/support/api/v1/tickets/{ticket.reference}/assign",
        {"agent_id": UserFactory().pk},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 422
    assert isinstance(response.json()["errors"]["agent_id"], list)
    ticket.refresh_from_db()
    assert ticket.assigned_to == agent_user
