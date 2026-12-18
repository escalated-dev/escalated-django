import base64
import io
import json
from email.message import EmailMessage
from unittest.mock import patch

import pytest
from django.test import RequestFactory

from escalated.mail.adapters.ses import SESAdapter

BUCKET = "mail.example.org"
KEY = "inbound//a +%20"
ACTION = {"type": "S3", "bucketName": BUCKET, "objectKey": KEY}


def request_for(action, **extra):
    payload = {"mail": {"source": "a@example.org"}, "receipt": {"action": action}, **extra}
    return RequestFactory().post(
        "/", {"Type": "Notification", "TopicArn": "topic", "Message": json.dumps(payload)}, "application/json"
    )


def mime():
    msg = EmailMessage()
    msg.set_content("hello")
    msg.add_attachment(b"demo", maintype="application", subtype="octet-stream", filename="demo.bin")
    return msg.as_bytes()


@pytest.fixture
def client(settings):
    settings.ESCALATED = {**settings.ESCALATED, "SES_S3_BUCKET": BUCKET}
    with patch("escalated.mail.adapters.ses_s3._client") as factory:
        yield factory.return_value


def test_base64_before_mime():
    action = {"type": "SNS", "encoding": "BASE64"}
    result = SESAdapter().parse_request(request_for(action, content=base64.b64encode(mime()).decode()))
    assert result.body.strip() == "hello"
    assert result.attachments[0]["data"] == b"demo"


def test_reads_exact_key_and_closes_stream(client):
    stream = io.BytesIO(mime())
    client.get_object.return_value = {"Body": stream, "ResponseMetadata": {"HTTPStatusCode": 200}}
    result = SESAdapter().parse_request(request_for(ACTION))
    client.get_object.assert_called_once_with(Bucket=BUCKET, Key=KEY)
    assert stream.closed
    assert result.body.strip() == "hello"
    assert result.attachments[0]["data"] == b"demo"


def test_no_fetch_for_other_bucket_disabled_or_inline(settings, client):
    adapter = SESAdapter()
    adapter.parse_request(request_for({**ACTION, "bucketName": "unrelated"}))
    adapter.parse_request(request_for(ACTION, content="inline"))
    settings.ESCALATED = {**settings.ESCALATED, "SES_S3_BUCKET": None}
    adapter.parse_request(request_for(ACTION))
    client.get_object.assert_not_called()


@pytest.mark.parametrize("status,data,size", [(206, b"a", 1), (200, b"", 0), (200, b"a", 2), (200, b"abc", None)])
def test_unusable_reads_are_retryable(client, status, data, size):
    stream = io.BytesIO(data)
    client.get_object.return_value = {
        "Body": stream,
        "ContentLength": size,
        "ResponseMetadata": {"HTTPStatusCode": status},
    }
    with patch("escalated.mail.adapters.ses_s3.MAX_BYTES", 2), pytest.raises(RuntimeError):
        SESAdapter().parse_request(request_for(ACTION))
    assert stream.closed


def test_missing_credentials_are_retryable(settings):
    settings.ESCALATED = {**settings.ESCALATED, "SES_S3_BUCKET": BUCKET}
    with patch.dict("os.environ", clear=True), pytest.raises(RuntimeError):
        SESAdapter().parse_request(request_for(ACTION))


def test_bad_signature_cannot_trigger_s3(client, settings):
    from escalated.views.inbound import inbound_webhook

    settings.ESCALATED = {**settings.ESCALATED, "INBOUND_EMAIL_ENABLED": True, "SES_TOPIC_ARN": "topic"}
    assert inbound_webhook(request_for(ACTION), "ses").status_code == 403
    client.get_object.assert_not_called()


def test_storage_failure_requests_retry_before_processing(client, settings):
    from escalated.views.inbound import inbound_webhook

    settings.ESCALATED = {**settings.ESCALATED, "INBOUND_EMAIL_ENABLED": True, "SES_TOPIC_ARN": "topic"}
    client.get_object.side_effect = OSError("unavailable")
    with (
        patch.object(SESAdapter, "_verify_signature", return_value=True),
        patch("escalated.views.inbound.InboundEmailService.process") as process,
    ):
        assert inbound_webhook(request_for(ACTION), "ses").status_code == 500
        process.assert_not_called()
