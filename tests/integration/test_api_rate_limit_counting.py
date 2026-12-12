"""ApiRateLimit counts the staff API requests it limits.

It is a new-style middleware, so Django never calls its process_response on
its own; the counter has to be bumped from __call__. The MCP endpoint counts
on the same key itself and must not be counted twice.
"""

import json

import pytest
from django.core.cache import cache
from django.urls import reverse

from escalated.models import ApiToken
from tests.factories import DepartmentFactory, UserFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def limited(settings):
    settings.MIDDLEWARE = [
        *settings.MIDDLEWARE,
        "escalated.api_middleware.AuthenticateApiToken",
        "escalated.api_middleware.ApiRateLimit",
    ]
    settings.ESCALATED = {**settings.ESCALATED, "API_RATE_LIMIT": 2, "MCP": {"ENABLED": True}}
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def agent():
    user = UserFactory(username="rate-agent")
    DepartmentFactory().agents.add(user)
    return user


def test_rest_requests_are_counted_and_limited(client, limited, agent):
    token = ApiToken.create_token(agent, "REST", ["agent"])["plain_text_token"]
    url = reverse("escalated:escalated_api:ticket_list")
    headers = {"HTTP_AUTHORIZATION": f"Bearer {token}", "HTTP_ACCEPT": "application/json"}

    assert client.get(url, **headers).status_code == 200
    second = client.get(url, **headers)
    assert second.status_code == 200
    assert second["X-RateLimit-Remaining"] == "0"
    assert client.get(url, **headers).status_code == 429


def test_mcp_requests_are_counted_once(client, limited, agent):
    token = ApiToken.create_token(agent, "MCP: Test", ["agent"], None, kind="mcp")["plain_text_token"]

    def ping():
        return client.generic(
            "POST",
            "/support/api/v1/mcp",
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json, text/event-stream",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

    assert ping().status_code == 200
    assert ping().status_code == 200
    assert ping().status_code == 429
