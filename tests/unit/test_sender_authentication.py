"""Sender authentication for agent replies by email: parsing, the pass rule and the fail-closed trust rule."""

import json
import time

import pytest
from django.test import RequestFactory

from escalated.mail import sender_authentication as auth
from escalated.mail.adapters.imap import IMAPAdapter
from escalated.mail.adapters.mailgun import MailgunAdapter
from escalated.mail.adapters.postmark import PostmarkAdapter
from escalated.mail.adapters.ses import SESAdapter

GOOGLE_RESULTS = (
    "mx.google.com; dkim=pass header.i=@example.com header.s=s1 header.b=abc; "
    "spf=pass (google.com: domain of dana@example.com designates 192.0.2.1 as permitted sender) "
    "smtp.mailfrom=dana@example.com; "
    "dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=example.com"
)


def test_parses_an_authentication_results_header():
    result = auth.from_authentication_results(GOOGLE_RESULTS)

    assert result == {
        "source": "authentication-results",
        "authserv_id": "mx.google.com",
        "spf": "pass",
        "spf_domain": "example.com",
        "dkim": "pass",
        "dkim_domains": ["example.com"],
        "dmarc": "pass",
        "dmarc_domain": "example.com",
    }


def test_passes_when_dmarc_passes_for_the_from_domain():
    result = auth.from_authentication_results(GOOGLE_RESULTS)

    assert auth.passes(result, "example.com", ["mx.google.com"])
    assert not auth.passes(result, "other.test", ["mx.google.com"])


@pytest.mark.parametrize(
    "header,passes",
    [
        ("mx.test; spf=pass smtp.mailfrom=bounce.example.com; dkim=pass header.d=example.com; dmarc=none", True),
        ("mx.test; spf=pass smtp.mailfrom=example.com; dkim=pass header.d=esp.test; dmarc=none", False),
        ("mx.test; spf=pass smtp.mailfrom=esp.test; dkim=pass header.d=example.com", False),
        ("mx.test; spf=softfail smtp.mailfrom=example.com; dkim=pass header.d=example.com", False),
        ("mx.test; spf=pass smtp.mailfrom=example.com", False),
        (
            "mx.test; spf=fail smtp.mailfrom=example.com; dkim=fail header.d=example.com; "
            "dmarc=fail header.from=example.com",
            False,
        ),
        (
            "mx.test; dkim=fail header.d=esp.test; dkim=pass header.d=example.com; spf=pass smtp.mailfrom=example.com",
            True,
        ),
        ("mx.test; spf=pass smtp.mailfrom=notexample.com; dkim=pass header.d=notexample.com", False),
    ],
    ids=[
        "both aligned",
        "dkim for another domain",
        "spf for another domain",
        "spf softfail",
        "no dkim",
        "dmarc fail",
        "one of two signatures passes",
        "look-alike domain",
    ],
)
def test_passes_without_dmarc_only_when_spf_and_dkim_both_pass_aligned(header, passes):
    assert auth.passes(auth.from_authentication_results(header), "example.com", ["mx.test"]) is passes


def test_fails_closed_without_results():
    assert auth.evaluate(None, "example.com", ["mx.google.com"]) == auth.RESULT_FAIL
    assert auth.evaluate(None, "example.com") == auth.RESULT_NOT_CONFIGURED
    assert auth.from_authentication_results("") is None


def test_trusts_an_authentication_results_header_only_from_a_configured_authserv_id():
    result = auth.from_authentication_results(GOOGLE_RESULTS)

    # No list: nothing says the header is our own server's, so it never passes.
    assert auth.evaluate(result, "example.com") == auth.RESULT_NOT_CONFIGURED
    assert not auth.passes(result, "example.com")
    # Listed, but this header names another server.
    assert auth.evaluate(result, "example.com", ["mx.example.net"]) == auth.RESULT_FAIL
    assert auth.evaluate(result, "example.com", ["mx.example.net", "mx.google.com"]) == auth.RESULT_PASS


def test_uses_ses_verdicts_without_a_trusted_authserv_id():
    passed = auth.from_ses_receipt({"dmarcVerdict": {"status": "PASS"}}, "dana@example.com")
    failed = auth.from_ses_receipt({"dmarcVerdict": {"status": "FAIL"}}, "dana@example.com")

    assert auth.evaluate(passed, "example.com") == auth.RESULT_PASS
    assert auth.evaluate(failed, "example.com") == auth.RESULT_FAIL


def test_reads_ses_receipt_verdicts():
    result = auth.from_ses_receipt(
        {"spfVerdict": {"status": "PASS"}, "dkimVerdict": {"status": "PASS"}, "dmarcVerdict": {"status": "FAIL"}},
        "bounce@example.com",
        ["v=1; a=rsa-sha256; d=example.com; s=s1; b=abc"],
    )

    assert result["source"] == "ses"
    assert (result["spf"], result["dkim"], result["dmarc"]) == ("pass", "pass", "fail")
    assert result["spf_domain"] == "example.com"
    assert result["dkim_domains"] == ["example.com"]
    assert auth.passes(result, "example.com")


def test_does_not_guess_the_ses_dkim_domain_when_several_signatures_are_present():
    result = auth.from_ses_receipt(
        {"spfVerdict": {"status": "PASS"}, "dkimVerdict": {"status": "PASS"}, "dmarcVerdict": {"status": "GRAY"}},
        "bounce@example.com",
        ["v=1; d=example.com; b=a", "v=1; d=esp.test; b=b"],
    )

    assert result["dkim_domains"] == []
    assert not auth.passes(result, "example.com")


def test_an_ses_receipt_without_verdicts_gives_no_results():
    assert auth.from_ses_receipt({}, "dana@example.com") is None


def test_missing_ses_verdicts_are_reported_even_when_header_mail_has_a_trusted_server():
    result = SESAdapter.authentication({"mail": {"source": "dana@example.com"}, "receipt": {}})
    assert auth.evaluate(result, "example.com", ["mx.example.com"]) == auth.RESULT_NOT_CONFIGURED


def test_trusts_only_the_first_authentication_results_header_in_each_adapter():
    forged = "attacker.test; dmarc=pass header.from=example.com"
    real = "mx.receiver.test; dmarc=fail header.from=example.com"
    factory = RequestFactory()

    postmark = PostmarkAdapter().parse_request(
        factory.post(
            "/",
            data=json.dumps(
                {
                    "FromFull": {"Email": "dana@example.com"},
                    "ToFull": [{"Email": "support@d.test"}],
                    "Subject": "x",
                    "TextBody": "x",
                    "Headers": [
                        {"Name": "Authentication-Results", "Value": real},
                        {"Name": "Authentication-Results", "Value": forged},
                    ],
                }
            ),
            content_type="application/json",
        )
    )
    mailgun = MailgunAdapter().parse_request(
        factory.post(
            "/",
            data={
                "from": "dana@example.com",
                "recipient": "support@d.test",
                "subject": "x",
                "body-plain": "x",
                "message-headers": json.dumps([["Authentication-Results", real], ["Authentication-Results", forged]]),
            },
        )
    )
    imap = IMAPAdapter.authentication(
        "Authentication-Results: mx.receiver.test;\r\n\tdmarc=fail header.from=example.com\r\n"
        f"Authentication-Results: {forged}\r\nSubject: x\r\n"
    )

    for result in (postmark.authentication, mailgun.authentication, imap):
        assert result["dmarc"] == "fail"
        assert result["authserv_id"] == "mx.receiver.test"


def test_imap_messages_carry_the_topmost_results():
    raw = (
        "Authentication-Results: mx.receiver.test; dmarc=pass header.from=example.com\r\n"
        "Authentication-Results: attacker.test; dmarc=fail header.from=example.com\r\n"
        "From: Dana <dana@example.com>\r\nTo: support@d.test\r\nSubject: x\r\n\r\n"
        "Authentication-Results: in the body; dmarc=fail\r\n"
    )

    message = IMAPAdapter()._parse_raw_email(raw)

    assert message.authentication["authserv_id"] == "mx.receiver.test"
    assert message.authentication["dmarc"] == "pass"


def test_reads_ses_verdicts_from_a_notification_and_ignores_headers_inside_the_message():
    ses_message = {
        "mail": {
            "source": "dana@example.com",
            "destination": ["support@d.test"],
            "headers": [
                {"name": "Authentication-Results", "value": "attacker.test; dmarc=pass header.from=example.com"}
            ],
            "commonHeaders": {"from": ["dana@example.com"], "to": ["support@d.test"], "subject": "x"},
        },
        "receipt": {
            "spfVerdict": {"status": "PASS"},
            "dkimVerdict": {"status": "FAIL"},
            "dmarcVerdict": {"status": "FAIL"},
        },
    }
    request = RequestFactory().post(
        "/",
        data=json.dumps({"Type": "Notification", "Message": json.dumps(ses_message)}),
        content_type="application/json",
    )

    parsed = SESAdapter().parse_request(request)

    assert parsed.authentication["source"] == "ses"
    assert (parsed.authentication["spf"], parsed.authentication["dkim"], parsed.authentication["dmarc"]) == (
        "pass",
        "fail",
        "fail",
    )


def test_webhooks_refuse_a_signature_or_token_that_is_not_ascii(settings):
    settings.ESCALATED = {**settings.ESCALATED, "MAILGUN_SIGNING_KEY": "key", "POSTMARK_INBOUND_TOKEN": "token"}
    form = {"timestamp": str(int(time.time())), "token": "t", "signature": "é"}

    assert MailgunAdapter().verify_request(RequestFactory().post("/", form)) is False
    assert PostmarkAdapter().verify_request(RequestFactory().post("/?token=%C3%A9")) is False
