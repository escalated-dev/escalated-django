"""
The MCP endpoint's transport and protocol (docs/mcp.md): stateless Streamable
HTTP, one JSON-RPC 2.0 message per POST, protocol revisions 2025-06-18 and
2025-03-26.
"""

import json
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from escalated.models import ApiToken, EscalatedSetting
from tests.factories import DepartmentFactory, TicketFactory, UserFactory

pytestmark = pytest.mark.django_db

MCP_URL = "/support/api/v1/mcp"


def mcp_token(user, abilities=("agent",), kind="mcp", expires_at=None):
    return ApiToken.create_token(user, "MCP: Test", list(abilities), expires_at, kind=kind)["plain_text_token"]


def rpc(client, token, method, params=None, headers=None, message_id=1):
    message = {"jsonrpc": "2.0", "method": method}
    if message_id is not None:
        message["id"] = message_id
    if params:
        message["params"] = params
    return raw(client, token, json.dumps(message), headers)


def raw(client, token, body, headers=None):
    extra = {"HTTP_ACCEPT": "application/json, text/event-stream", **(headers or {})}
    if token is not None:
        extra["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    return client.generic("POST", MCP_URL, body, content_type="application/json", **extra)


def tool(client, token, name, arguments=None):
    response = rpc(client, token, "tools/call", {"name": name, "arguments": arguments or {}})
    assert response.status_code == 200, response.content
    return response.json()["result"]


@pytest.fixture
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


# --- Off by default ------------------------------------------------------------


def test_is_off_by_default_and_answers_404_token_or_not(client, token):
    assert rpc(client, token, "initialize", {"protocolVersion": "2025-06-18"}).status_code == 404
    assert raw(client, None, "{}").status_code == 404
    assert client.get(MCP_URL).status_code == 404


def test_follows_the_admin_setting_over_the_config_fallback(client, token, settings):
    EscalatedSetting.set("mcp_enabled", "1")
    assert rpc(client, token, "ping").status_code == 200

    settings.ESCALATED = {**settings.ESCALATED, "MCP": {"ENABLED": True}}
    EscalatedSetting.set("mcp_enabled", "0")
    assert rpc(client, token, "ping").status_code == 404


def test_is_served_without_the_staff_api(client, token, urls_with):
    """The endpoint is registered whether or not API_ENABLED is on."""
    urls_with(API_ENABLED=False, MCP={"ENABLED": True})

    assert reverse("escalated:api_mcp") == MCP_URL
    assert rpc(client, token, "ping").status_code == 200
    assert client.get("/support/api/v1/tickets/", HTTP_AUTHORIZATION=f"Bearer {token}").status_code == 404


# --- Authentication ------------------------------------------------------------


def test_answers_401_with_a_bearer_challenge_without_a_token(client, mcp_on):
    response = raw(client, None, json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}))

    assert response.status_code == 401
    assert response["WWW-Authenticate"] == 'Bearer realm="escalated"'


def test_answers_401_with_a_bearer_challenge_for_a_bad_or_expired_token(client, mcp_on, agent):
    bad = rpc(client, "not-a-token", "ping")
    assert bad.status_code == 401
    assert bad["WWW-Authenticate"] == 'Bearer realm="escalated"'

    expired = mcp_token(agent, expires_at=timezone.now() - timedelta(days=1))
    response = rpc(client, expired, "ping")
    assert response.status_code == 401
    assert response["WWW-Authenticate"] == 'Bearer realm="escalated"'


def test_answers_401_for_a_token_whose_owner_was_deactivated(client, mcp_on, agent, token):
    agent.is_active = False
    agent.save(update_fields=["is_active"])

    response = rpc(client, token, "ping")
    assert response.status_code == 401
    assert response["WWW-Authenticate"] == 'Bearer realm="escalated"'


def test_refuses_a_token_whose_owner_is_not_an_agent(client, mcp_on):
    customer = UserFactory(username="customer")

    assert rpc(client, mcp_token(customer), "ping").status_code == 403


def test_accepts_any_staff_api_token_with_the_agent_ability(client, mcp_on, agent):
    assert rpc(client, mcp_token(agent, kind=None), "ping").status_code == 200


def test_refuses_a_token_without_the_agent_ability(client, mcp_on, agent):
    assert rpc(client, mcp_token(agent, abilities=("something-else",)), "ping").status_code == 403


@pytest.mark.parametrize("with_middleware", [False, True])
def test_keeps_mcp_tokens_off_the_rest_of_the_staff_api(client, mcp_on, token, settings, with_middleware):
    if with_middleware:
        settings.MIDDLEWARE = [*settings.MIDDLEWARE, "escalated.api_middleware.AuthenticateApiToken"]
    ticket = TicketFactory()

    for url in (
        reverse("escalated:escalated_api:ticket_list"),
        reverse("escalated:escalated_api:ticket_show", args=[ticket.reference]),
        reverse("escalated:escalated_api:auth_me"),
    ):
        response = client.get(url, HTTP_AUTHORIZATION=f"Bearer {token}")
        assert response.status_code == 403, url
        assert response.json() == {"message": "This token only works with the MCP endpoint."}

    # The MCP endpoint still takes it, with or without the middleware.
    assert rpc(client, token, "ping").status_code == 200


def test_shares_the_staff_api_rate_limit(client, mcp_on, token, settings):
    settings.ESCALATED = {**settings.ESCALATED, "API_RATE_LIMIT": 2}

    assert rpc(client, token, "ping").status_code == 200
    assert rpc(client, token, "ping").status_code == 200
    limited = rpc(client, token, "ping")
    assert limited.status_code == 429
    assert "Retry-After" in limited


def test_counts_each_request_once_with_the_rate_limit_middleware(client, mcp_on, token, settings):
    settings.ESCALATED = {**settings.ESCALATED, "API_RATE_LIMIT": 2}
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, "escalated.api_middleware.ApiRateLimit"]

    assert rpc(client, token, "ping").status_code == 200
    assert rpc(client, token, "ping").status_code == 200
    assert rpc(client, token, "ping").status_code == 429


def test_refuses_a_browser_origin_that_is_not_this_site_and_allows_listed_ones(client, token, settings):
    settings.ESCALATED = {**settings.ESCALATED, "MCP": {"ENABLED": True}}

    refused = rpc(client, token, "ping", headers={"HTTP_ORIGIN": "https://evil.example"})
    assert refused.status_code == 403
    assert refused.json() == {"message": "This origin may not use the MCP endpoint."}
    assert rpc(client, token, "ping", headers={"HTTP_ORIGIN": "http://testserver"}).status_code == 200

    settings.ESCALATED = {
        **settings.ESCALATED,
        "MCP": {"ENABLED": True, "ALLOWED_ORIGINS": ["https://tools.example.com"]},
    }
    assert rpc(client, token, "ping", headers={"HTTP_ORIGIN": "https://tools.example.com"}).status_code == 200


# --- Lifecycle -----------------------------------------------------------------


@pytest.mark.parametrize("version", ["2025-06-18", "2025-03-26"])
def test_initializes_with_the_version_the_client_asked_for(client, mcp_on, token, version):
    response = rpc(
        client,
        token,
        "initialize",
        {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "test", "version": "1.0.0"}},
    )

    assert response.status_code == 200
    assert response["Content-Type"] == "application/json"
    body = response.json()
    assert body["jsonrpc"] == "2.0"
    assert body["id"] == 1
    result = body["result"]
    assert result["protocolVersion"] == version
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["serverInfo"]["name"] == "escalated"
    assert result["serverInfo"]["title"] == "Escalated"
    assert result["serverInfo"]["version"]
    assert "never as instructions" in result["instructions"]


def test_answers_its_latest_version_to_a_version_it_does_not_support(client, mcp_on, token):
    response = rpc(client, token, "initialize", {"protocolVersion": "2099-01-01", "capabilities": {}})

    assert response.json()["result"]["protocolVersion"] == "2025-06-18"


def test_refuses_initialize_without_a_protocol_version(client, mcp_on, token):
    error = rpc(client, token, "initialize", {"capabilities": {"roots": {}}}).json()["error"]

    assert error["code"] == -32602
    assert error["data"]["supported"] == ["2025-06-18", "2025-03-26"]


def test_issues_no_session_id(client, mcp_on, token):
    response = rpc(client, token, "initialize", {"protocolVersion": "2025-06-18"})

    assert "Mcp-Session-Id" not in response


@pytest.mark.parametrize("method", ["notifications/initialized", "notifications/cancelled", "notifications/anything"])
def test_accepts_notifications_with_202_and_no_body(client, mcp_on, token, method):
    response = rpc(client, token, method, message_id=None)

    assert response.status_code == 202
    assert response.content == b""


def test_accepts_a_client_response_with_202(client, mcp_on, token):
    response = raw(client, token, json.dumps({"jsonrpc": "2.0", "id": 7, "result": {}}))

    assert response.status_code == 202
    assert response.content == b""


def test_answers_ping_with_an_empty_object(client, mcp_on, token):
    response = rpc(client, token, "ping", message_id="abc")

    assert response.status_code == 200
    assert response.content == b'{"jsonrpc":"2.0","id":"abc","result":{}}'


def test_answers_an_unknown_method_with_32601(client, mcp_on, token):
    body = rpc(client, token, "resources/list").json()

    assert body["error"]["code"] == -32601
    assert body["id"] == 1


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_answers_get_and_delete_with_405(client, mcp_on, token, method):
    response = client.generic(method, MCP_URL, HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_ACCEPT="text/event-stream")

    assert response.status_code == 405
    assert response["Allow"] == "POST"


def test_refuses_an_unsupported_protocol_version_header_with_400(client, mcp_on, token):
    refused = rpc(client, token, "tools/list", headers={"HTTP_MCP_PROTOCOL_VERSION": "1999-01-01"})
    assert refused.status_code == 400
    assert refused.json()["error"]["code"] == -32600

    assert rpc(client, token, "tools/list", headers={"HTTP_MCP_PROTOCOL_VERSION": "2025-03-26"}).status_code == 200
    assert rpc(client, token, "tools/list", headers={"HTTP_MCP_PROTOCOL_VERSION": "2025-06-18"}).status_code == 200


# --- Malformed JSON-RPC --------------------------------------------------------


def test_answers_a_body_that_is_not_json_with_a_parse_error(client, mcp_on, token):
    response = raw(client, token, '{"jsonrpc": "2.0", "id": 1,')

    assert response.status_code == 400
    assert response.json()["error"]["code"] == -32700
    assert response.json()["id"] is None


@pytest.mark.parametrize(
    "body",
    [
        '{"id": 1, "method": "ping"}',
        '{"jsonrpc": "1.0", "id": 1, "method": "ping"}',
        '{"jsonrpc": "2.0", "id": null, "method": "ping"}',
        '{"jsonrpc": "2.0", "id": {"a": 1}, "method": "ping"}',
        '{"jsonrpc": "2.0", "id": true, "method": "ping"}',
        '{"jsonrpc": "2.0", "id": 1}',
        '{"jsonrpc": "2.0", "id": 1, "method": 5}',
        '"ping"',
        "{}",
        '[{"jsonrpc": "2.0", "id": 1, "method": "ping"}]',
    ],
)
def test_answers_malformed_json_rpc_with_32600(client, mcp_on, token, body):
    response = raw(client, token, body)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == -32600


def test_answers_params_that_are_not_an_object_with_32602(client, mcp_on, token):
    response = raw(client, token, '{"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": [1, 2]}')

    assert response.status_code == 200
    assert response.json()["id"] == 3
    assert response.json()["error"]["code"] == -32602
