"""
The SES adapter checks the SNS signature before trusting a notification.

Agent replies by email trust the SES receipt verdicts because they arrive in a
notification Amazon signed, so a POST that merely names the right topic must
not get through.
"""

import base64
import datetime
import json
from unittest.mock import patch

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID
from django.core.cache import cache
from django.test import RequestFactory

from escalated.mail.adapters.ses import SESAdapter

TOPIC = "arn:aws:sns:us-east-1:123456789012:escalated-inbound"
CERT_URL = "https://sns.us-east-1.amazonaws.com/SimpleNotificationService-abc123.pem"


def _key_and_cert():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "sns.amazonaws.com")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return key, cert.public_bytes(serialization.Encoding.PEM)


KEY, CERT_PEM = _key_and_cert()
OTHER_KEY, _ = _key_and_cert()


def _canonical(payload):
    if payload["Type"] == "Notification":
        keys = ["Message", "MessageId", "Subject", "Timestamp", "TopicArn", "Type"]
    else:
        keys = ["Message", "MessageId", "SubscribeURL", "Timestamp", "Token", "TopicArn", "Type"]
    return "".join(f"{k}\n{payload[k]}\n" for k in keys if k in payload).encode()


def _sign(payload, key=KEY, version="1"):
    payload = {**payload, "SignatureVersion": version, "SigningCertURL": CERT_URL}
    algorithm = hashes.SHA1() if version == "1" else hashes.SHA256()
    payload["Signature"] = base64.b64encode(key.sign(_canonical(payload), padding.PKCS1v15(), algorithm)).decode()
    return payload


def _notification(**overrides):
    message = {
        "mail": {"source": "agent@example.com", "commonHeaders": {"from": ["agent@example.com"], "to": ["x@y.z"]}},
        "receipt": {"dmarcVerdict": {"status": "PASS"}},
    }
    payload = {
        "Type": "Notification",
        "MessageId": "22b80b92-fdea-4c2c-8f9d-bdfb0c7bf324",
        "TopicArn": TOPIC,
        "Message": json.dumps(message),
        "Timestamp": "2026-12-11T12:00:00.000Z",
    }
    payload.update(overrides)
    return payload


class _Response:
    def __init__(self, status_code=200, content=CERT_PEM):
        self.status_code = status_code
        self.content = content


@pytest.fixture(autouse=True)
def _topic(settings):
    settings.ESCALATED = {**settings.ESCALATED, "SES_TOPIC_ARN": TOPIC}
    cache.clear()
    yield
    cache.clear()


def _verify(payload):
    request = RequestFactory().post("/support/inbound/ses/", json.dumps(payload), content_type="application/json")
    return SESAdapter().verify_request(request)


@pytest.mark.parametrize("version", ["1", "2"])
def test_accepts_a_notification_signed_by_the_certificate(version):
    with patch("escalated.mail.adapters.ses.requests.get", return_value=_Response()) as get:
        assert _verify(_sign(_notification(), version=version)) is True
    get.assert_called_once()
    assert get.call_args.args[0] == CERT_URL
    assert get.call_args.kwargs["allow_redirects"] is False
    assert get.call_args.kwargs["timeout"]


def test_accepts_a_signed_subscription_confirmation():
    payload = _sign(
        {
            "Type": "SubscriptionConfirmation",
            "MessageId": "165545c9-2a5c-472c-8df2-7ff2be2b3b1b",
            "Token": "2336412f37",
            "TopicArn": TOPIC,
            "Message": "You have chosen to subscribe.",
            "SubscribeURL": "https://sns.us-east-1.amazonaws.com/?Action=ConfirmSubscription&Token=2336412f37",
            "Timestamp": "2026-12-11T12:00:00.000Z",
        }
    )
    with patch("escalated.mail.adapters.ses.requests.get", return_value=_Response()):
        assert _verify(payload) is True


def test_rejects_an_unsigned_notification_that_names_the_topic():
    with patch("escalated.mail.adapters.ses.requests.get", return_value=_Response()) as get:
        assert _verify(_notification()) is False
    get.assert_not_called()


def test_rejects_a_notification_signed_by_another_key():
    with patch("escalated.mail.adapters.ses.requests.get", return_value=_Response()):
        assert _verify(_sign(_notification(), key=OTHER_KEY)) is False


def test_rejects_a_notification_changed_after_signing():
    payload = _sign(_notification())
    forged = json.loads(payload["Message"])
    forged["receipt"]["dmarcVerdict"]["status"] = "FAIL"
    payload["Message"] = json.dumps(forged)
    with patch("escalated.mail.adapters.ses.requests.get", return_value=_Response()):
        assert _verify(payload) is False


@pytest.mark.parametrize(
    "cert_url",
    [
        "http://sns.us-east-1.amazonaws.com/cert.pem",
        "https://sns.us-east-1.amazonaws.com.evil.test/cert.pem",
        "https://evil.test/cert.pem",
        "https://sns.us-east-1.amazonaws.com/cert.txt",
        "https://user@sns.us-east-1.amazonaws.com/cert.pem",
        "https://sns.us-east-1.amazonaws.com:8443/cert.pem",
    ],
)
def test_never_fetches_a_certificate_from_anywhere_but_sns(cert_url):
    payload = {**_sign(_notification()), "SigningCertURL": cert_url}
    with patch("escalated.mail.adapters.ses.requests.get", return_value=_Response()) as get:
        assert _verify(payload) is False
    get.assert_not_called()


def test_rejects_an_unknown_signature_version():
    payload = {**_sign(_notification()), "SignatureVersion": "3"}
    with patch("escalated.mail.adapters.ses.requests.get", return_value=_Response()):
        assert _verify(payload) is False


def test_rejects_when_the_certificate_cannot_be_fetched():
    with patch("escalated.mail.adapters.ses.requests.get", return_value=_Response(status_code=404)):
        assert _verify(_sign(_notification())) is False
    with patch("escalated.mail.adapters.ses.requests.get", side_effect=OSError("down")):
        assert _verify(_sign(_notification())) is False


def test_caches_the_certificate():
    with patch("escalated.mail.adapters.ses.requests.get", return_value=_Response()) as get:
        assert _verify(_sign(_notification())) is True
        assert _verify(_sign(_notification(MessageId="another"))) is True
    assert get.call_count == 1


def test_still_rejects_a_topic_mismatch():
    with patch("escalated.mail.adapters.ses.requests.get", return_value=_Response()):
        assert _verify(_sign(_notification(TopicArn="arn:aws:sns:us-east-1:1:other"))) is False


SUBSCRIBE_URL = "https://sns.us-east-1.amazonaws.com/?Action=ConfirmSubscription&Token=2336412f37"


def test_confirms_a_subscription_without_following_redirects():
    adapter = SESAdapter()
    with patch("escalated.mail.adapters.ses.requests.get", return_value=_Response()) as get:
        adapter._handle_subscription_confirmation({"SubscribeURL": SUBSCRIBE_URL, "TopicArn": TOPIC})
    get.assert_called_once()
    assert get.call_args.args[0] == SUBSCRIBE_URL
    assert get.call_args.kwargs["allow_redirects"] is False
    assert get.call_args.kwargs["timeout"]


@pytest.mark.parametrize(
    "url",
    [
        "https://user@sns.us-east-1.amazonaws.com/?Action=ConfirmSubscription",
        "https://sns.us-east-1.amazonaws.com:8443/?Action=ConfirmSubscription",
        "http://sns.us-east-1.amazonaws.com/?Action=ConfirmSubscription",
    ],
)
def test_never_visits_a_subscribe_url_off_sns(url):
    with patch("escalated.mail.adapters.ses.requests.get", return_value=_Response()) as get:
        SESAdapter()._handle_subscription_confirmation({"SubscribeURL": url, "TopicArn": TOPIC})
    get.assert_not_called()
