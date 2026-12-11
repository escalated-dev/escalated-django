"""The agent Reply-To address: reply+{ticket}.a{user}.{mac16}@domain (docs/agent-email-replies.md)."""

import hashlib
import hmac
import re

import pytest

from escalated.mail.message_id_util import (
    build_agent_reply_to,
    build_reply_to,
    is_agent_reply_to,
    verify_agent_reply_to,
    verify_reply_to,
)


def test_builds_an_agent_reply_to_bound_to_the_ticket_and_the_user():
    address = build_agent_reply_to(42, 7, "secret", "support.example.com")
    expected_mac = hmac.new(b"secret", b"42|7|agent", hashlib.sha256).hexdigest()[:16]

    assert address == f"reply+42.a7.{expected_mac}@support.example.com"
    assert verify_agent_reply_to(address, "secret") == (42, "7")
    assert is_agent_reply_to(address)


@pytest.mark.parametrize("user_id", ["9b2f3c1e-2d4a-4b8e-9f00-1a2b3c4d5e6f", "01HZX3M4N5P6Q7R8S9T0VWXYZA"])
def test_accepts_uuid_and_ulid_user_ids_and_keeps_their_spelling(user_id):
    address = build_agent_reply_to(5, user_id, "secret", "d.test")

    assert verify_agent_reply_to(address, "secret") == (5, user_id)


def test_refuses_a_user_id_that_cannot_be_written_into_an_address():
    assert build_agent_reply_to(5, "a.b@c", "secret", "d.test") is None
    assert build_agent_reply_to(5, "x" * 65, "secret", "d.test") is None


def test_rejects_a_tampered_or_re_pointed_agent_reply_to():
    address = build_agent_reply_to(42, 7, "secret", "d.test")
    mac = address.split("@")[0][-16:]

    assert verify_agent_reply_to(f"reply+42.a8.{mac}@d.test", "secret") is None
    assert verify_agent_reply_to(f"reply+43.a7.{mac}@d.test", "secret") is None
    assert verify_agent_reply_to("reply+42.a7.0000000000000000@d.test", "secret") is None
    assert verify_agent_reply_to(address, "other-secret") is None
    assert verify_agent_reply_to(address, "") is None
    # Shortened MACs are not accepted.
    assert verify_agent_reply_to(f"reply+42.a7.{mac[:8]}@d.test", "secret") is None


def test_accepts_an_upper_cased_mac_as_some_servers_change_case():
    address = build_agent_reply_to(42, 7, "secret", "d.test")

    assert verify_agent_reply_to(address.upper(), "secret") == (42, "7")


def test_keeps_the_requester_format_and_the_agent_format_apart():
    requester = build_reply_to(42, "secret", "d.test")
    agent = build_agent_reply_to(42, 7, "secret", "d.test")

    assert not is_agent_reply_to(requester)
    assert verify_agent_reply_to(requester, "secret") is None
    assert verify_reply_to(agent, "secret") is None
    assert verify_reply_to(requester, "secret") == 42


def test_the_mac_is_sixteen_lower_case_hex_characters():
    address = build_agent_reply_to(1, "AbC-9", "secret", "d.test")

    assert re.fullmatch(r"reply\+1\.aAbC-9\.[0-9a-f]{16}@d\.test", address)
