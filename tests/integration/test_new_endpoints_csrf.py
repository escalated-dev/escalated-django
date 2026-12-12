"""CSRF on the AI assist, MCP and inbound email endpoints with EscalatedCsrfMiddleware.

The agent and admin POSTs are session-authenticated and must keep Django's
CSRF check: refused without a token, accepted with the header the shared
frontend sends. The MCP endpoint (bearer token, no cookies) and the inbound
email webhook (posted by the mail provider) are exempt.
"""

import json

import pytest
from django.test import Client, override_settings

from escalated.models import ApiToken
from tests.factories import DepartmentFactory, TicketFactory, UserFactory

pytestmark = pytest.mark.django_db

STACK = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "escalated.middleware.EscalatedCsrfMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "inertia.middleware.InertiaMiddleware",
]


def _browser(user):
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)
    ticket = TicketFactory()
    page = client.get(f"/support/agent/tickets/{ticket.pk}/", HTTP_X_INERTIA="true")
    assert page.status_code == 200, page.content[:300]
    return client, ticket


def _post(client, url, body, token=None):
    headers = {"HTTP_ACCEPT": "application/json", "HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}
    if token is not None:
        headers["HTTP_X_CSRF_TOKEN"] = token
    return client.post(url, data=json.dumps(body), content_type="application/json", **headers)


def _csrf_token(client):
    from django.conf import settings

    return client.cookies[settings.CSRF_COOKIE_NAME].value


@pytest.fixture
def agent():
    user = UserFactory(username="csrf-agent", is_staff=True, is_superuser=True)
    DepartmentFactory().agents.add(user)
    return user


@override_settings(MIDDLEWARE=STACK)
@pytest.mark.parametrize(
    "path",
    [
        "agent/ai/rewrite/",
        "agent/tickets/{ticket}/ai/suggest-reply/",
        "agent/tickets/{ticket}/ai/summarize/",
        "agent/ai-assistants/tokens/",
        "admin/settings/ai/connections/",
        "admin/settings/ai/test/",
        "admin/settings/mcp/",
    ],
)
def test_session_posts_need_the_csrf_token(settings, agent, path):
    settings.ESCALATED = {**settings.ESCALATED, "AI": {"ENABLED": True}, "MCP": {"ENABLED": True}}
    client, ticket = _browser(agent)
    url = "/support/" + path.format(ticket=ticket.pk)

    assert _post(client, url, {}).status_code == 403
    assert _post(client, url, {}, token=_csrf_token(client)).status_code != 403


@override_settings(MIDDLEWARE=STACK)
def test_the_mcp_endpoint_takes_a_bearer_token_without_csrf(settings, agent):
    settings.ESCALATED = {**settings.ESCALATED, "MCP": {"ENABLED": True}}
    token = ApiToken.create_token(agent, "MCP: Test", ["agent"], None, kind="mcp")["plain_text_token"]
    client = Client(enforce_csrf_checks=True)

    response = client.post(
        "/support/api/v1/mcp",
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
        content_type="application/json",
        HTTP_ACCEPT="application/json, text/event-stream",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    assert response.json() == {"jsonrpc": "2.0", "id": 1, "result": {}}


@override_settings(MIDDLEWARE=STACK)
def test_the_inbound_webhook_is_not_refused_for_csrf(settings):
    settings.ESCALATED = {**settings.ESCALATED, "INBOUND_EMAIL_ENABLED": True, "SES_TOPIC_ARN": "arn:aws:sns:x"}
    client = Client(enforce_csrf_checks=True)

    response = client.post("/support/inbound/ses/", data="{}", content_type="application/json")

    # Refused by the adapter's own verification, not by CSRF.
    assert response.status_code == 403
    assert b"Request verification failed" in response.content
