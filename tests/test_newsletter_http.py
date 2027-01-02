import json
from unittest.mock import patch

import pytest
from django.http import HttpResponse
from django.test import Client, override_settings

from tests.factories import UserFactory


@pytest.fixture
def admin_client(db):
    user = UserFactory(username="nl_admin", is_staff=True, is_superuser=True)
    client = Client()
    client.force_login(user)
    return client


@pytest.fixture
def newsletters_on():
    with override_settings(ESCALATED={"enable_newsletters": True, "UI_ENABLED": True, "app_url": "http://testserver"}):
        yield


@pytest.mark.django_db
class TestNewsletterHttp:
    def test_public_routes_404_when_disabled(self, admin_client):
        resp = admin_client.get("/support/escalated/n/o/testtoken/")
        assert resp.status_code == 404

    def test_public_open_when_enabled(self, admin_client, newsletters_on):
        resp = admin_client.get("/support/escalated/n/o/abc123/")
        assert resp.status_code == 200
        assert resp["Content-Type"] == "image/png"

    def test_admin_index_requires_auth(self, newsletters_on):
        client = Client()
        resp = client.get("/support/admin/newsletters/")
        assert resp.status_code in (302, 403)

    def test_admin_index_renders(self, admin_client, newsletters_on):
        with patch("escalated.views.newsletter_admin.render_page") as mock_render:
            mock_render.return_value = HttpResponse(status=200)
            admin_client.get("/support/admin/newsletters/")
            mock_render.assert_called_once()
            assert mock_render.call_args[0][1] == "Escalated/Admin/Newsletters/Index"

    def test_permission_enforcement(self, newsletters_on):
        user = UserFactory(username="agent_nl", is_staff=False)
        client = Client()
        client.force_login(user)
        resp = client.get("/support/admin/newsletters/")
        assert resp.status_code == 403

    def test_webhook_postmark(self, admin_client, newsletters_on):
        resp = admin_client.post(
            "/support/escalated/webhooks/newsletter/postmark/",
            data=json.dumps({"RecordType": "Open", "MessageID": "<n-1-abc123@localhost>"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}

    def test_a_sendgrid_block_is_not_a_hard_bounce(self, newsletters_on):
        kinds = ("bounce", "blocked")
        events = [{"event": "bounce", "type": kind, "smtp-id": f"<n-5-{kind}@app.test>"} for kind in kinds]
        with patch("escalated.views.newsletter_webhooks.NewsletterTracker.record_bounce") as record:
            Client().post(
                "/support/escalated/webhooks/newsletter/sendgrid/",
                data=json.dumps(events),
                content_type="application/json",
            )
        assert [call.args[:2] for call in record.call_args_list] == [("bounce", "hard"), ("blocked", "soft")]

    def test_a_sendgrid_drop_is_a_hard_bounce_only_because_of_the_address(self, newsletters_on):
        address = ["Bounced Address", "Invalid", "Unsubscribed Address", "Spam Reporting Address"]
        other = ["Invalid SMTPAPI header", "Spam Content", "Recipient List over Package Quota", None]
        events = [{"event": "dropped", "reason": reason, "smtp-id": "<n-5-a@app.test>"} for reason in address + other]
        with patch("escalated.views.newsletter_webhooks.NewsletterTracker.record_bounce") as record:
            Client().post(
                "/support/escalated/webhooks/newsletter/sendgrid/",
                data=json.dumps(events),
                content_type="application/json",
            )
        assert [call.args[1] for call in record.call_args_list] == ["hard"] * 4 + ["soft"] * 4

    @pytest.mark.parametrize("field", ["eventType", "notificationType"])
    def test_an_ses_event_is_matched_by_the_original_message_id(self, newsletters_on, field):
        original = [{"name": "Subject", "value": "Hi"}, {"name": "Message-ID", "value": "<n-5-abc123@app.test>"}]
        mail = {"messageId": "0100019a-provider-id-000000", "headers": original}
        event = {field: "Bounce", "mail": mail, "bounce": {"bounceType": "Permanent"}}
        with patch("escalated.views.newsletter_webhooks.NewsletterTracker.record_bounce") as record:
            Client().post(
                "/support/escalated/webhooks/newsletter/ses/",
                data=json.dumps({"Type": "Notification", "Message": json.dumps(event)}),
                content_type="text/plain",
            )
        record.assert_called_once_with("abc123", "hard", None)

    @pytest.mark.parametrize("provider", ["postmark", "mailgun", "ses", "sendgrid"])
    @pytest.mark.parametrize(
        "body",
        [
            "[]",
            "1",
            "null",
            "",
            "not json",
            b"\xff",
            '[1, {"event": "bounce", "type": "blocked", "reason": {"a": 1}}]',
            '{"event-data": [1]}',
            '{"event-data": {"event": "failed", "message": [1], "delivery-status": "x"}}',
            '{"event-data": {"event": "failed", "message": {"headers": null}}}',
            '{"eventType": "Click", "mail": "x", "click": "x"}',
            '{"eventType": "Open", "mail": {"headers": [1, {"name": 1}], "commonHeaders": "x"}}',
            '{"Message": "[1]", "eventType": "Bounce", "mail": [1], "bounce": "x"}',
        ],
    )
    def test_webhooks_ignore_a_body_of_another_shape(self, newsletters_on, provider, body):
        response = Client().post(
            f"/support/escalated/webhooks/newsletter/{provider}/", data=body, content_type="application/json"
        )
        assert response.status_code == 200

    def test_view_in_browser_always_200(self, admin_client, newsletters_on):
        resp = admin_client.get("/support/escalated/n/v/missing/")
        assert resp.status_code == 200
        assert "unavailable" in resp.content.decode().lower()
