"""
Admin > Settings > AI assist (docs/ai-assist.md): settings, provider
connections, Test connection, Fetch models and the usage log. API keys go in
and never come back out.
"""

import json
from unittest import mock

import pytest
from django.db import connection as db_connection
from django.urls import reverse

from escalated.models import AiConnection, AiRequest, EscalatedSetting
from escalated.services.ai import settings as ai_settings
from escalated.views.admin_settings_pages import FLASH_SESSION_KEY
from tests.factories import UserFactory
from tests.integration.test_ai_assist_agent import FakeResponse, Provider

pytestmark = pytest.mark.django_db

KEY = "sk-admin-4b3c2d1e0f9a8877"
INERTIA = {"HTTP_X_INERTIA": "true"}


@pytest.fixture
def admin(client, admin_user):
    client.force_login(admin_user)
    return admin_user


@pytest.fixture
def provider():
    fake = Provider(FakeResponse({"model": "gpt-test", "choices": [{"message": {"content": "OK"}}]}))
    with mock.patch("escalated.services.ai.drivers.requests.request", side_effect=fake):
        yield fake


def make_connection(**overrides):
    values = {
        "name": "OpenAI",
        "driver": "openai_compatible",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-test",
        "is_active": True,
    }
    values.update(overrides)
    return AiConnection.objects.create(api_key=KEY, **values)


def raw_key(connection):
    with db_connection.cursor() as cursor:
        cursor.execute(f"SELECT api_key FROM {AiConnection._meta.db_table} WHERE id = %s", [connection.pk])
        return cursor.fetchone()[0]


def send(client, method, url, data=None):
    return getattr(client, method)(
        url, json.dumps(data or {}), content_type="application/json", HTTP_ACCEPT="application/json"
    )


def update_url():
    return reverse("escalated:admin_settings_ai_update")


def connection_url(connection):
    return reverse("escalated:admin_settings_ai_connection", args=[connection.pk])


def test_renders_the_page_with_every_setting_at_its_default_and_no_key(client, admin):
    connection = make_connection()

    response = client.get(reverse("escalated:admin_settings_ai"), **INERTIA)

    assert response.status_code == 200
    page = response.json()
    assert page["component"] == "Escalated/Admin/Settings/AiAssist"
    assert page["props"]["settings"] == {
        "ai_enabled": False,
        "ai_default_connection_id": None,
        "ai_feature_suggest_reply": True,
        "ai_feature_summarize": True,
        "ai_feature_rewrite": True,
        "ai_instructions": "",
        "ai_include_internal_notes": False,
        "ai_include_customer_email": False,
        "ai_knowledge_base": True,
        "ai_max_output_tokens": 800,
        "ai_temperature": 0.3,
        "ai_requests_per_minute": 10,
        "ai_log_content": False,
    }
    assert page["props"]["connections"] == [
        {
            "id": connection.pk,
            "name": "OpenAI",
            "driver": "openai_compatible",
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-test",
            "is_active": True,
            "api_key_set": True,
        }
    ]
    assert page["props"]["drivers"] == ["openai_compatible", "anthropic"]
    assert page["props"]["usage"] == []
    assert KEY not in response.content.decode()
    assert raw_key(connection) not in response.content.decode()


def test_reads_config_as_the_fallback_until_a_setting_is_saved(settings):
    settings.ESCALATED = {**settings.ESCALATED, "AI": {"REQUESTS_PER_MINUTE": 25, "INSTRUCTIONS": "From config"}}

    assert ai_settings.get("ai_requests_per_minute") == 25
    assert ai_settings.get("ai_instructions") == "From config"

    ai_settings.save({"ai_requests_per_minute": 5})
    assert ai_settings.get("ai_requests_per_minute") == 5


def test_saves_settings(client, admin):
    connection = make_connection()

    response = client.post(
        update_url(),
        json.dumps(
            {
                "ai_enabled": True,
                "ai_default_connection_id": connection.pk,
                "ai_feature_suggest_reply": True,
                "ai_feature_summarize": False,
                "ai_feature_rewrite": True,
                "ai_instructions": "Sign off as Support.",
                "ai_include_internal_notes": True,
                "ai_include_customer_email": False,
                "ai_knowledge_base": False,
                "ai_max_output_tokens": 1200,
                "ai_temperature": 0.7,
                "ai_requests_per_minute": 30,
                "ai_log_content": True,
            }
        ),
        content_type="application/json",
        **INERTIA,
    )

    assert response.status_code == 302
    assert client.session[FLASH_SESSION_KEY] == {"success": "AI assist settings updated."}
    saved = ai_settings.all_settings()
    assert saved["ai_enabled"] is True
    assert saved["ai_default_connection_id"] == connection.pk
    assert saved["ai_feature_summarize"] is False
    assert saved["ai_instructions"] == "Sign off as Support."
    assert saved["ai_include_internal_notes"] is True
    assert saved["ai_knowledge_base"] is False
    assert saved["ai_max_output_tokens"] == 1200
    assert saved["ai_temperature"] == 0.7
    assert saved["ai_requests_per_minute"] == 30
    assert saved["ai_log_content"] is True


def test_saves_a_plain_form_post(client, admin):
    make_connection()

    response = client.post(update_url(), {"ai_enabled": "1", "ai_temperature": "0.5", "ai_default_connection_id": ""})

    assert response.status_code == 302
    assert ai_settings.get("ai_enabled") is True
    assert ai_settings.get("ai_temperature") == 0.5
    assert ai_settings.get("ai_default_connection_id") is None


def test_refuses_to_turn_on_without_an_active_connection_or_with_an_unknown_default(client, admin):
    refused = send(client, "post", update_url(), {"ai_enabled": True})
    assert refused.status_code == 422
    assert refused.json()["errors"]["ai_enabled"] == ["Add an active connection before turning AI assist on."]
    assert EscalatedSetting.get("ai_enabled") is None

    unknown = send(client, "post", update_url(), {"ai_default_connection_id": 999})
    assert unknown.json()["errors"]["ai_default_connection_id"] == ["Choose one of the connections below."]

    bounds = send(client, "post", update_url(), {"ai_temperature": 5, "ai_requests_per_minute": 0})
    assert set(bounds.json()["errors"]) == {"ai_temperature", "ai_requests_per_minute"}


def test_adds_a_connection_with_the_key_encrypted_at_rest(client, admin):
    response = send(
        client,
        "post",
        reverse("escalated:admin_settings_ai_connections_store"),
        {
            "name": "OpenRouter",
            "driver": "openai_compatible",
            "base_url": "https://openrouter.ai/api/v1/",
            "api_key": KEY,
            "model": "openai/gpt-test",
        },
    )

    assert response.status_code == 302
    connection = AiConnection.objects.get()
    assert connection.base_url == "https://openrouter.ai/api/v1"
    assert connection.is_active is True
    assert connection.api_key == KEY
    assert KEY not in raw_key(connection)
    assert "api_key" not in connection.to_admin_dict()


def test_adds_a_local_connection_without_a_key(client, admin):
    send(
        client,
        "post",
        reverse("escalated:admin_settings_ai_connections_store"),
        {"name": "Ollama", "driver": "openai_compatible", "base_url": "http://localhost:11434/v1", "model": "llama3.2"},
    )

    assert AiConnection.objects.get().has_api_key() is False


def test_validates_connections(client, admin):
    response = send(
        client,
        "post",
        reverse("escalated:admin_settings_ai_connections_store"),
        {"name": "", "driver": "gemini_native", "base_url": "ftp://example.com", "model": ""},
    )

    assert response.status_code == 422
    assert set(response.json()["errors"]) == {"name", "driver", "base_url", "model"}
    assert AiConnection.objects.count() == 0


def test_keeps_the_key_when_blank_or_masked_and_replaces_or_clears_it_on_request(client, admin):
    connection = make_connection()
    fields = {
        "name": "Renamed",
        "driver": "openai_compatible",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-new",
        "is_active": True,
    }

    response = send(client, "put", connection_url(connection), {**fields, "api_key": ""})
    assert response.status_code == 303
    connection.refresh_from_db()
    assert (connection.name, connection.model, connection.api_key) == ("Renamed", "gpt-new", KEY)

    send(client, "put", connection_url(connection), {**fields, "api_key": "********"})
    connection.refresh_from_db()
    assert connection.api_key == KEY

    send(client, "put", connection_url(connection), {**fields, "api_key": "sk-new-key"})
    connection.refresh_from_db()
    assert connection.api_key == "sk-new-key"

    send(client, "put", connection_url(connection), {**fields, "clear_api_key": True})
    connection.refresh_from_db()
    assert connection.has_api_key() is False


def test_deletes_a_connection_and_clears_it_as_the_default(client, admin):
    connection = make_connection()
    ai_settings.save({"ai_default_connection_id": connection.pk})

    response = client.delete(connection_url(connection))

    assert response.status_code == 303
    assert AiConnection.objects.count() == 0
    assert ai_settings.get("ai_default_connection_id") is None


def test_tests_a_saved_connection_and_never_returns_the_key(client, admin, provider):
    connection = make_connection()

    response = send(client, "post", reverse("escalated:admin_settings_ai_test"), {"connection_id": connection.pk})

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert response.json()["model"] == "gpt-test"
    assert response.json()["message"].startswith("Connected. The model answered in ")
    assert KEY not in response.content.decode()
    assert provider.last["headers"]["Authorization"] == f"Bearer {KEY}"
    assert "OK" in provider.last["json"]["messages"][1]["content"]
    assert AiRequest.objects.count() == 0


def test_tests_unsaved_values_with_the_saved_key_when_the_form_leaves_it_blank(client, admin, provider):
    provider.answers = [FakeResponse({"content": [{"type": "text", "text": "OK"}]})]
    connection = make_connection(
        name="Anthropic", driver="anthropic", base_url="https://api.anthropic.com", model="claude-old"
    )

    response = send(
        client,
        "post",
        reverse("escalated:admin_settings_ai_test"),
        {
            "connection_id": connection.pk,
            "driver": "anthropic",
            "base_url": "https://api.anthropic.com/v1",
            "model": "claude-test",
            "api_key": "",
        },
    )

    assert response.json()["ok"] is True
    assert provider.last["url"] == "https://api.anthropic.com/v1/messages"
    assert provider.last["headers"]["x-api-key"] == KEY
    assert provider.last["json"]["model"] == "claude-test"
    connection.refresh_from_db()
    assert connection.model == "claude-old"


def test_reports_the_provider_error_from_a_test(client, admin, provider):
    provider.answers = [FakeResponse({"error": {"message": "The model `gpt-nope` does not exist"}}, 404)]

    response = send(
        client,
        "post",
        reverse("escalated:admin_settings_ai_test"),
        {
            "driver": "openai_compatible",
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-nope",
            "api_key": "sk-x",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "message": "The provider answered 404: The model `gpt-nope` does not exist",
    }


def test_declines_a_provider_response_above_the_byte_limit(client, admin, provider, monkeypatch):
    from escalated.services.ai import drivers

    monkeypatch.setattr(drivers, "MAX_RESPONSE_BYTES", 8)
    provider.answers = [FakeResponse({"data": []})]
    connection = make_connection()
    response = send(client, "post", reverse("escalated:admin_settings_ai_models"), {"connection_id": connection.pk})
    assert response.status_code == 422
    assert "size limit" in response.json()["message"]


def test_fetches_the_model_list_from_either_driver(client, admin, provider):
    provider.answers = [
        FakeResponse({"data": [{"id": "gpt-b"}, {"id": "gpt-a"}, {"id": "gpt-a"}, {"id": "gpt-10"}, {"id": "gpt-9"}]}),
        FakeResponse({"data": [{"id": "claude-z", "type": "model"}, {"id": "claude-a", "type": "model"}]}),
    ]
    connection = make_connection()
    url = reverse("escalated:admin_settings_ai_models")

    assert send(client, "post", url, {"connection_id": connection.pk}).json() == {
        "models": ["gpt-9", "gpt-10", "gpt-a", "gpt-b"]
    }
    assert provider.last["url"] == "https://api.openai.com/v1/models"

    response = send(
        client, "post", url, {"driver": "anthropic", "base_url": "https://api.anthropic.com", "api_key": "sk-ant-x"}
    )
    assert response.json() == {"models": ["claude-a", "claude-z"]}
    call = provider.last
    assert call["method"] == "GET"
    assert call["url"].startswith("https://api.anthropic.com/v1/models")
    assert call["headers"]["x-api-key"] == "sk-ant-x"
    assert call["headers"]["anthropic-version"] == "2023-06-01"


def test_answers_422_when_the_model_list_cannot_be_fetched(client, admin, provider):
    bad_gateway = FakeResponse(None, 502)
    bad_gateway.text = "<html>Bad gateway</html>"
    provider.answers = [bad_gateway]

    response = send(
        client,
        "post",
        reverse("escalated:admin_settings_ai_models"),
        {"driver": "openai_compatible", "base_url": "https://example.test/v1"},
    )

    assert response.status_code == 422
    assert response.json() == {"message": "The provider answered 502."}


def test_lists_the_last_100_requests_without_their_content(client, admin):
    connection = make_connection()
    agent = UserFactory(username="smith", first_name="Agent", last_name="Smith")
    AiRequest.objects.bulk_create(
        [
            AiRequest(
                user=agent,
                ai_connection_id=connection.pk,
                feature="summarize",
                model="gpt-test",
                input_tokens=10,
                output_tokens=5,
                duration_ms=400,
                status="success",
                prompt="PROMPT TEXT",
                response="RESPONSE TEXT",
            )
            for _ in range(101)
        ]
    )

    response = client.get(reverse("escalated:admin_settings_ai_usage"), HTTP_ACCEPT="application/json")

    assert response.status_code == 200
    rows = response.json()["data"]
    assert len(rows) == 100
    assert {key: rows[0][key] for key in ("agent", "feature", "connection", "model", "status", "error")} == {
        "agent": "Agent Smith",
        "feature": "summarize",
        "connection": "OpenAI",
        "model": "gpt-test",
        "status": "success",
        "error": None,
    }
    assert (rows[0]["input_tokens"], rows[0]["output_tokens"], rows[0]["duration_ms"]) == (10, 5, 400)
    assert "PROMPT TEXT" not in response.content.decode()
    assert "RESPONSE TEXT" not in response.content.decode()


def test_keeps_agents_out_of_the_admin_ai_routes(client, agent_user, provider):
    client.force_login(agent_user)
    connection = make_connection()

    assert client.get(reverse("escalated:admin_settings_ai")).status_code == 403
    assert send(client, "post", update_url(), {"ai_enabled": True}).status_code == 403
    test_url = reverse("escalated:admin_settings_ai_test")
    assert send(client, "post", test_url, {"connection_id": connection.pk}).status_code == 403
    models_url = reverse("escalated:admin_settings_ai_models")
    assert send(client, "post", models_url, {"connection_id": connection.pk}).status_code == 403
    assert client.get(reverse("escalated:admin_settings_ai_usage")).status_code == 403
    assert send(client, "delete", connection_url(connection)).status_code == 403

    assert provider.calls == []
    assert AiConnection.objects.count() == 1


def test_never_sends_a_saved_key_to_a_different_server_unless_typed_again(client, admin, provider):
    connection = make_connection()
    fields = {"name": "OpenAI", "driver": "openai_compatible", "model": "gpt-test", "is_active": True}
    moved = {"connection_id": connection.pk, "base_url": "https://attacker.example/v1"}

    tested = send(client, "post", reverse("escalated:admin_settings_ai_test"), moved)
    assert tested.status_code == 422
    assert tested.json() == {"message": "Enter the API key again when you change the server it is sent to."}
    assert send(client, "post", reverse("escalated:admin_settings_ai_models"), moved).status_code == 422

    refused = send(client, "put", connection_url(connection), {**fields, "base_url": "https://attacker.example/v1"})
    assert "api_key" in refused.json()["errors"]
    connection.refresh_from_db()
    assert connection.base_url == "https://api.openai.com/v1"
    assert provider.calls == []

    # A new path on the same server keeps the key, and so does a new key on a new server.
    send(client, "put", connection_url(connection), {**fields, "base_url": "https://api.openai.com/v2"})
    connection.refresh_from_db()
    assert connection.api_key == KEY

    send(
        client, "put", connection_url(connection), {**fields, "base_url": "https://other.example/v1", "api_key": "sk-o"}
    )
    connection.refresh_from_db()
    assert (connection.base_url, connection.api_key) == ("https://other.example/v1", "sk-o")
