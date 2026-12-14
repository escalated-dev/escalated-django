from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from escalated.models import ApiToken
from tests.factories import DepartmentFactory, UserFactory

pytestmark = pytest.mark.django_db
BASE = "/support/api/v1"
PAGE = "/support/agent/connect-extension"
TOKENS = "/support/agent/browser-extensions"
EXT = "a" * 32
URI = f"https://{EXT}.chromiumapp.org/"
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
PARAMS = {
    "redirect_uri": URI,
    "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    "code_challenge_method": "S256",
    "state": "state",
    "client_name": "<b>Inbox</b>" + "x" * 70,
}
INERTIA = {"HTTP_X_INERTIA": "true"}


@pytest.fixture(autouse=True)
def limits():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def agent(client):
    user = UserFactory()
    DepartmentFactory().agents.add(user)
    client.force_login(user)
    return user


def approve(client):
    response = client.post(PAGE + "/approve", PARAMS, content_type="application/json")
    assert response.status_code == 302
    assert response.url.startswith(URI + "?")
    query = parse_qs(urlsplit(response.url).query)
    assert query["state"] == ["state"]
    return query["code"][0]


def exchange(client, code, **extra):
    data = {"code": code, "code_verifier": VERIFIER, "redirect_uri": URI, **extra}
    return client.post(BASE + "/auth/exchange", data, content_type="application/json")


def test_redirect_validation_precedes_two_factor_and_frames_are_denied(client, agent, monkeypatch):
    from django.http import HttpResponseRedirect

    monkeypatch.setattr("escalated.access.enforce_two_factor", lambda *_: HttpResponseRedirect("/challenge"))
    invalid = client.get(PAGE, {"redirect_uri": URI + "bad"})
    assert invalid.status_code == 400
    challenge = client.get(PAGE, PARAMS)
    assert challenge.url == "/challenge"
    for response in (invalid, challenge):
        assert response["X-Frame-Options"] == "DENY"
        assert response["Content-Security-Policy"] == "frame-ancestors 'none'"


def test_public_discovery_and_signed_in_consent(client, agent):
    response = client.get(BASE + "/meta", HTTP_AUTHORIZATION="Bearer expired")
    assert response.status_code == 200
    assert response.json()["connect_url"] == "http://testserver" + PAGE
    assert response.json()["backend"] == "django"
    assert response.json()["web_url_template"] == "http://testserver/support/agent/tickets/{reference}/"
    assert response["X-RateLimit-Limit"] == "60"
    assert "backend_version" not in response.json()
    assert "Authorization" in response["Vary"]
    assert "no-store" in response["Cache-Control"]
    page = client.get(PAGE, PARAMS, **INERTIA)
    assert page.status_code == 200
    assert page.json()["component"] == "Escalated/Agent/ConnectExtension"
    props = page.json()["props"]
    assert props["extension_id"] == EXT
    assert props["client_name"] == PARAMS["client_name"][:64]
    assert page["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in page["Content-Security-Policy"]
    assert not ApiToken.objects.exists()
    deny = client.post(PAGE + "/deny", PARAMS, **INERTIA)
    assert deny.status_code == 409
    assert "error=access_denied" in deny["X-Inertia-Location"]
    assert not ApiToken.objects.exists()


def test_consent_checks_raw_redirect_staff_and_csrf(client, agent):
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(agent)
    assert strict.post(PAGE + "/approve", PARAMS).status_code == 403
    for bad in [URI + "\n", URI + "?x=1", URI.upper(), "https://example.org/", ""]:
        page = client.get(PAGE, {**PARAMS, "redirect_uri": bad})
        assert page.status_code == 400
        assert "Location" not in page
        assert page["X-Frame-Options"] == "DENY"
    assert "error=invalid_request" in client.get(PAGE, {**PARAMS, "code_challenge_method": "plain"}).url
    client.force_login(UserFactory())
    assert client.post(PAGE + "/approve", PARAMS).status_code == 403
    client.logout()
    assert "code_challenge" in client.get(PAGE, PARAMS).url


def test_exchange_issues_only_agent_token_and_revokes_on_replay(client, agent):
    code = approve(client)
    assert exchange(client, code, code_verifier=None).status_code == 422
    response = exchange(client, code)
    assert response.status_code == 200
    assert "no-store" in response["Cache-Control"]
    token = ApiToken.objects.get()
    assert token.kind == "browser_extension"
    assert token.extension_id == EXT
    assert token.abilities == ["agent"]
    assert token.tokenable == agent
    auth = {"HTTP_AUTHORIZATION": "Bearer " + response.json()["token"]}
    assert "backend_version" in client.get(BASE + "/meta", **auth).json()
    assert exchange(client, code).status_code == 400
    assert not ApiToken.objects.filter(pk=token.pk).exists()


def test_failures_consume_codes_and_rate_limit(client, agent):
    from escalated.models import ExtensionCode

    for changes in [{"code_verifier": "x" * 43}, {"redirect_uri": URI + "\n"}]:
        code = approve(client)
        assert exchange(client, code, **changes).json() == {"message": "Invalid or expired code."}
        assert exchange(client, code).status_code == 400
    code = approve(client)
    ExtensionCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    assert exchange(client, code).status_code == 400
    for _ in range(5):
        assert exchange(client, "unknown").status_code == 400
    limited = exchange(client, "unknown")
    assert limited.status_code == 429
    assert limited["Retry-After"].isdigit()
    assert limited["X-RateLimit-Remaining"] == "0"
    assert not ApiToken.objects.exists()


def test_approval_accepts_a_valid_csrf_token_and_rechecks_staff_on_exchange(client, agent):
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(agent)
    assert strict.get(PAGE, PARAMS, **INERTIA).status_code == 200
    response = strict.post(PAGE + "/approve", PARAMS, HTTP_X_CSRFTOKEN=strict.cookies["csrftoken"].value)
    assert response.status_code == 302
    code = parse_qs(urlsplit(response.url).query)["code"][0]
    agent.is_active = False
    agent.save()
    assert exchange(client, code).status_code == 400
    assert not ApiToken.objects.exists()


def test_exchange_keeps_its_quota_with_optional_api_middleware(settings, client, agent):
    settings.MIDDLEWARE = [
        *settings.MIDDLEWARE,
        "escalated.api_middleware.AuthenticateApiToken",
        "escalated.api_middleware.ApiRateLimit",
    ]
    assert client.get(BASE + "/meta", HTTP_AUTHORIZATION="Bearer invalid").status_code == 200
    response = exchange(client, approve(client))
    assert response.status_code == 200
    assert response["X-RateLimit-Limit"] == "10"
    assert response["X-RateLimit-Remaining"] == "9"


def test_extension_can_use_canonical_staff_paths_without_redirects(client, agent):
    from escalated.access import required_for

    auth = {"HTTP_AUTHORIZATION": "Bearer " + exchange(client, approve(client)).json()["token"]}
    for path in ("tickets", "canned-responses", "macros", "agents", "departments", "dashboard"):
        assert client.get(BASE + "/" + path, **auth).status_code == 200, path
    assert required_for("api:ticket_collection", {}, "POST") == ["ticket.create"]
    assert "ticket.close" in required_for("api:v1_ticket_status", {"status": "closed"}, "PATCH")
    assert "reply.create_internal" in required_for("api:v1_ticket_reply", {"is_internal_note": True}, "POST")
    payload = {"subject": "Staff test", "description": "Created from extension", "priority": "medium"}
    created = client.post(BASE + "/tickets", payload, content_type="application/json", **auth)
    assert created.status_code == 201
    detail = BASE + "/tickets/" + created.json()["data"]["reference"]
    assert client.get(detail, **auth).status_code == 200
    for method, path in (
        ("post", "reply"),
        ("patch", "status"),
        ("patch", "priority"),
        ("post", "assign"),
        ("post", "macro"),
    ):
        assert getattr(client, method)(detail + "/" + path).status_code == 401


def test_only_owner_manages_extension_tokens_and_client_can_revoke_itself(client, agent):
    success = exchange(client, approve(client))
    auth = {"HTTP_AUTHORIZATION": "Bearer " + success.json()["token"]}
    token = ApiToken.objects.get()
    other = ApiToken.create_token(agent, "regular")["token"]
    assert client.delete(f"{TOKENS}/{other.pk}").status_code == 404
    assert len(client.get(TOKENS, **INERTIA).json()["props"]["tokens"]) == 1
    user = UserFactory()
    DepartmentFactory().agents.add(user)
    client.force_login(user)
    assert client.delete(f"{TOKENS}/{token.pk}").status_code == 404
    assert client.post(BASE + "/auth/revoke", **auth).status_code == 204
    assert client.post(BASE + "/auth/revoke", **auth).status_code == 401
    assert ApiToken.objects.filter(pk=other.pk).exists()
