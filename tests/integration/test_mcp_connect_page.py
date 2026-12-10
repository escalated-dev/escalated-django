"""
The agent's "Connect an AI assistant" page and its token endpoints, and
Admin > Settings > MCP (docs/mcp.md).
"""

import hashlib
import json

import pytest

from escalated.models import ApiToken, EscalatedSetting
from tests.factories import DepartmentFactory, UserFactory
from tests.integration.test_mcp_protocol import rpc

pytestmark = pytest.mark.django_db

PAGE_URL = "/support/agent/ai-assistants/"
TOKENS_URL = "/support/agent/ai-assistants/tokens/"
SETTINGS_URL = "/support/admin/settings/mcp/"
MCP_URL = "http://testserver/support/api/v1/mcp"
INERTIA = {"HTTP_X_INERTIA": "true"}
SHARE = "escalated.middleware.EscalatedInertiaShareMiddleware"
MANIFEST = "tests/fixtures/escalated-pages.json"


@pytest.fixture
def agent(client):
    user = UserFactory(username="connect-agent")
    DepartmentFactory().agents.add(user)
    client.force_login(user)
    return user


@pytest.fixture
def admin(client, admin_user):
    client.force_login(admin_user)
    return admin_user


def make_token(user, name="MCP: Laptop", kind="mcp"):
    return ApiToken.create_token(user, name, ["agent"], None, kind=kind)["token"]


def other_agent():
    user = UserFactory(username="other-connect-agent")
    DepartmentFactory().agents.add(user)
    return user


def post_json(client, url, data):
    return client.post(url, json.dumps(data), content_type="application/json", HTTP_ACCEPT="application/json")


def delete_json(client, url):
    return client.delete(url, HTTP_ACCEPT="application/json")


def shared(client, url="/support/agent/tickets/"):
    response = client.get(url, **INERTIA)
    assert response.status_code == 200
    return response.json()["props"]["escalated"]


# --- Off (the default) -----------------------------------------------------------


def test_answers_404_on_every_agent_url_while_mcp_is_off(client, agent):
    token = make_token(agent)

    assert client.get(PAGE_URL).status_code == 404
    assert post_json(client, TOKENS_URL, {"name": "Laptop"}).status_code == 404
    assert delete_json(client, f"{TOKENS_URL}{token.pk}/").status_code == 404
    assert ApiToken.objects.filter(kind="mcp").count() == 1


def test_shares_no_connect_link_while_mcp_is_off(client, agent, settings):
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, SHARE]

    assert "mcp_connect_url" not in shared(client)


# --- On --------------------------------------------------------------------------


def test_shares_the_connect_link_with_agents_only_while_mcp_is_on(client, agent, settings):
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, SHARE]
    EscalatedSetting.set("mcp_enabled", "1")

    assert shared(client)["mcp_connect_url"] == PAGE_URL

    client.force_login(UserFactory(username="a-customer"))
    assert "mcp_connect_url" not in shared(client, "/support/tickets/")


def test_renders_the_page_with_the_endpoint_and_the_agents_own_mcp_tokens(client, agent):
    EscalatedSetting.set("mcp_enabled", "1")
    mine = make_token(agent)
    make_token(agent, "Admin-made", kind=None)
    make_token(other_agent(), "MCP: Theirs")

    response = client.get(PAGE_URL, **INERTIA)

    assert response.status_code == 200
    page = response.json()
    assert page["component"] == "Escalated/Agent/ConnectAiAssistant"
    props = page["props"]
    assert props["mcp_url"] == MCP_URL
    assert props["create_url"] == TOKENS_URL
    assert props["revoke_url_template"] == f"{TOKENS_URL}__ID__/"
    assert props["settings"] == {"allow_customer_replies": False, "allow_ticket_updates": True}
    assert [token["id"] for token in props["tokens"]] == [mine.pk]
    assert props["tokens"][0]["name"] == "Laptop"
    assert props["tokens"][0]["last_used_at"] is None
    assert "token" not in props["tokens"][0]


def test_creates_a_token_once_shown_in_the_answer_and_never_again(client, agent):
    EscalatedSetting.set("mcp_enabled", "1")

    response = post_json(client, TOKENS_URL, {"name": "  Claude Code on my laptop "})

    assert response.status_code == 201
    assert response["Cache-Control"] == "no-store"
    body = response.json()
    assert body["token"]["name"] == "Claude Code on my laptop"
    assert body["mcp_url"] == MCP_URL
    plain = body["plain_text_token"]
    token = ApiToken.objects.get(pk=body["token"]["id"])
    assert len(plain) == 64 and all(c in "0123456789abcdef" for c in plain)
    assert token.name == "MCP: Claude Code on my laptop"
    assert token.kind == "mcp"
    assert token.abilities == ["agent"]
    assert token.expires_at is None
    assert token.token == hashlib.sha256(plain.encode()).hexdigest()
    assert str(token.tokenable_object_id) == str(agent.pk)

    # It works on the MCP endpoint as this agent.
    assert rpc(client, plain, "ping").status_code == 200

    # The page lists it without the secret.
    listed = client.get(PAGE_URL, **INERTIA).json()["props"]["tokens"]
    assert len(listed) == 1
    assert plain not in json.dumps(listed)


@pytest.mark.parametrize("name", ["", "   ", "x" * 65, None, ["a"]])
def test_needs_a_name_for_a_new_token(client, agent, name):
    EscalatedSetting.set("mcp_enabled", "1")

    response = post_json(client, TOKENS_URL, {"name": name})

    assert response.status_code == 422
    assert "name" in response.json()["errors"]
    assert ApiToken.objects.count() == 0


def test_revokes_the_agents_own_mcp_token_and_no_other(client, agent):
    EscalatedSetting.set("mcp_enabled", "1")
    mine = make_token(agent)
    theirs = make_token(other_agent(), "MCP: Theirs")
    not_mcp = make_token(agent, "Admin-made", kind=None)

    assert delete_json(client, f"{TOKENS_URL}{theirs.pk}/").status_code == 404
    assert delete_json(client, f"{TOKENS_URL}{not_mcp.pk}/").status_code == 404
    revoked = delete_json(client, f"{TOKENS_URL}{mine.pk}/")
    assert revoked.status_code == 200
    assert revoked.json() == {"message": "Token revoked."}

    assert not ApiToken.objects.filter(pk=mine.pk).exists()
    assert ApiToken.objects.filter(pk=theirs.pk).exists()
    assert ApiToken.objects.filter(pk=not_mcp.pk).exists()


def test_an_inertia_revoke_goes_back_to_the_page(client, agent):
    EscalatedSetting.set("mcp_enabled", "1")
    mine = make_token(agent)

    response = client.delete(f"{TOKENS_URL}{mine.pk}/", **INERTIA)

    assert response.status_code == 303
    assert response["Location"] == PAGE_URL


def test_refuses_the_connect_page_to_a_user_without_agent_access(client):
    EscalatedSetting.set("mcp_enabled", "1")
    client.force_login(UserFactory(username="not-an-agent"))

    assert client.get(PAGE_URL).status_code == 403


# --- Admin > Settings > MCP ------------------------------------------------------


def test_shows_the_mcp_settings_with_their_defaults(client, admin):
    response = client.get(SETTINGS_URL, **INERTIA)

    page = response.json()
    assert page["component"] == "Escalated/Admin/Settings/Mcp"
    assert page["props"]["settings"] == {
        "mcp_enabled": False,
        "mcp_allow_customer_replies": False,
        "mcp_allow_ticket_updates": True,
    }
    assert page["props"]["mcp_url"] == MCP_URL
    assert page["props"]["connect_url"] == PAGE_URL
    assert page["props"]["update_url"] == SETTINGS_URL


def test_saves_the_mcp_settings_to_the_settings_store(client, admin):
    response = client.post(
        SETTINGS_URL,
        json.dumps({"mcp_enabled": True, "mcp_allow_customer_replies": True, "mcp_allow_ticket_updates": False}),
        content_type="application/json",
        **INERTIA,
    )

    assert response.status_code == 302
    assert EscalatedSetting.get("mcp_enabled") == "1"
    assert EscalatedSetting.get("mcp_allow_customer_replies") == "1"
    assert EscalatedSetting.get("mcp_allow_ticket_updates") == "0"


def test_validates_the_mcp_settings(client, admin):
    response = post_json(client, SETTINGS_URL, {"mcp_enabled": "maybe"})

    assert response.status_code == 422
    assert set(response.json()["errors"]) == {"mcp_enabled", "mcp_allow_customer_replies", "mcp_allow_ticket_updates"}
    assert EscalatedSetting.get("mcp_enabled") is None


def test_keeps_the_mcp_settings_from_agents(client, agent):
    assert client.get(SETTINGS_URL).status_code == 403
    assert post_json(client, SETTINGS_URL, {"mcp_enabled": True}).status_code == 403


def test_links_the_mcp_settings_page_from_the_main_settings_page(client, admin):
    page = client.get("/support/admin/settings/", **INERTIA).json()

    assert page["component"] == "Escalated/Admin/Settings"
    assert page["props"]["setting_pages"][0]["key"] == "mcp"
    assert page["props"]["setting_pages"][0]["url"] == SETTINGS_URL


def test_sends_both_pages_exactly_the_props_their_components_declare(client, agent, admin_user):
    EscalatedSetting.set("mcp_enabled", "1")
    with open(MANIFEST, encoding="utf-8") as handle:
        manifest = json.load(handle)["props"]

    def sent(url):
        props = client.get(url, **INERTIA).json()["props"]
        return sorted(set(props) - {"errors", "auth", "flash", "escalated", "ziggy"})

    assert sent(PAGE_URL) == manifest["Escalated/Agent/ConnectAiAssistant"]["props"]
    client.force_login(admin_user)
    assert sent(SETTINGS_URL) == manifest["Escalated/Admin/Settings/Mcp"]["props"]
