"""
The agent reply, reopen and quoted-history options on the admin Settings
page: stored in EscalatedSetting, settings.ESCALATED as the fallback, sent to
the shared page as typed values with supported_settings and
agent_replies_notice.
"""

import json

import pytest
from django.test import Client
from django.urls import reverse

from escalated.models import EscalatedSetting
from escalated.support import inbound_email_settings

SETTINGS_UPDATE_URL = "/support/admin/settings/update/"

AGENT_REPLY_SETTING_KEYS = [
    "agent_replies_enabled",
    "agent_replies_require_authentication",
    "agent_replies_allowed_domains",
    "agent_replies_notify_on_rejection",
    "agent_replies_trusted_authserv_ids",
]
REPLY_HANDLING_SETTING_KEYS = ["reopen_on_requester_reply", "reopen_on_agent_reply", "strip_quoted_requester_replies"]


@pytest.fixture
def admin_client(admin_user, settings):
    settings.ESCALATED = {**settings.ESCALATED, "EMAIL_INBOUND_SECRET": "test-secret"}
    client = Client()
    client.force_login(admin_user)
    return client


def props(client):
    response = client.get(reverse("escalated:admin_settings"), HTTP_X_INERTIA="true")
    assert response.status_code == 200
    return json.loads(response.content)["props"]


def post_json(client, body):
    return client.post(SETTINGS_UPDATE_URL, data=json.dumps(body), content_type="application/json")


@pytest.mark.django_db
class TestReplyByEmailSettings:
    def test_shows_the_options_with_config_values_until_an_admin_saves_them(self, admin_client, settings):
        settings.ESCALATED = {
            **settings.ESCALATED,
            "AGENT_REPLIES": {
                "ENABLED": True,
                "ALLOWED_DOMAINS": ["Example.com", "corp.example.net"],
                "TRUSTED_AUTHSERV_IDS": ["mx.example.com"],
            },
            "REOPEN_ON_REPLY": {"REQUESTER": "resolved_only"},
        }

        page = props(admin_client)

        values = page["settings"]
        assert values["agent_replies_enabled"] is True
        assert values["agent_replies_require_authentication"] is True
        assert values["agent_replies_allowed_domains"] == "example.com, corp.example.net"
        assert values["agent_replies_notify_on_rejection"] is True
        assert values["agent_replies_trusted_authserv_ids"] == "mx.example.com"
        assert values["reopen_on_requester_reply"] == "resolved_only"
        assert values["reopen_on_agent_reply"] == "never"
        assert values["strip_quoted_requester_replies"] is False
        assert page["agent_replies_notice"] is None
        for key in AGENT_REPLY_SETTING_KEYS + REPLY_HANDLING_SETTING_KEYS:
            assert key in page["supported_settings"], key

    def test_defaults_on_a_fresh_install(self, admin_client):
        values = props(admin_client)["settings"]

        assert values["agent_replies_enabled"] is False
        assert values["agent_replies_allowed_domains"] == ""
        assert values["agent_replies_trusted_authserv_ids"] == ""
        assert values["reopen_on_requester_reply"] == "always"
        assert values["reopen_on_agent_reply"] == "never"

    def test_saves_the_options_and_the_saved_values_win_over_config(self, admin_client, settings):
        settings.ESCALATED = {**settings.ESCALATED, "AGENT_REPLIES": {"ENABLED": False}}

        response = post_json(
            admin_client,
            {
                "agent_replies_enabled": True,
                "agent_replies_require_authentication": False,
                "agent_replies_allowed_domains": " Example.com;\ncorp.example.net ",
                "agent_replies_notify_on_rejection": False,
                "agent_replies_trusted_authserv_ids": "MX.Example.com,  mx2.example.com",
                "reopen_on_requester_reply": "never",
                "reopen_on_agent_reply": "resolved_only",
                "strip_quoted_requester_replies": True,
            },
        )

        assert response.status_code == 302
        assert EscalatedSetting.get("agent_replies_allowed_domains") == "example.com, corp.example.net"
        assert inbound_email_settings.agent_replies_enabled() is True
        assert inbound_email_settings.agent_replies_require_authentication() is False
        assert inbound_email_settings.agent_replies_notify_on_rejection() is False
        assert inbound_email_settings.agent_replies_allowed_domains() == ["example.com", "corp.example.net"]
        assert EscalatedSetting.get("agent_replies_trusted_authserv_ids") == "mx.example.com, mx2.example.com"
        assert inbound_email_settings.trusted_authserv_ids() == ["mx.example.com", "mx2.example.com"]
        assert inbound_email_settings.reopen_on_reply("requester") == "never"
        assert inbound_email_settings.reopen_on_reply("agent") == "resolved_only"
        assert inbound_email_settings.strip_quoted_requester_replies() is True

    def test_a_form_post_saves_them_too(self, admin_client):
        admin_client.post(SETTINGS_UPDATE_URL, {"agent_replies_enabled": "1", "reopen_on_agent_reply": "always"})

        assert inbound_email_settings.agent_replies_enabled() is True
        assert inbound_email_settings.reopen_on_reply("agent") == "always"

    def test_refuses_an_unknown_reopen_value_or_a_malformed_name_and_saves_nothing(self, admin_client):
        post_json(
            admin_client,
            {
                "reopen_on_agent_reply": "sometimes",
                "agent_replies_allowed_domains": "example.com, not a domain",
                "agent_replies_trusted_authserv_ids": "mx.example.com, mx/evil",
                "agent_replies_enabled": True,
            },
        )

        assert EscalatedSetting.get("reopen_on_agent_reply") is None
        assert EscalatedSetting.get("agent_replies_enabled") is None
        errors = props(admin_client)["errors"]
        for key in ("reopen_on_agent_reply", "agent_replies_allowed_domains", "agent_replies_trusted_authserv_ids"):
            assert key in errors, key

    def test_hides_the_agent_reply_switches_and_explains_why_when_no_inbound_secret_is_set(
        self, admin_client, settings
    ):
        settings.ESCALATED = {**settings.ESCALATED, "EMAIL_INBOUND_SECRET": ""}

        page = props(admin_client)

        assert "EMAIL_INBOUND_SECRET" in page["agent_replies_notice"]
        for key in AGENT_REPLY_SETTING_KEYS:
            assert key not in page["supported_settings"], key
        for key in REPLY_HANDLING_SETTING_KEYS:
            assert key in page["supported_settings"], key
