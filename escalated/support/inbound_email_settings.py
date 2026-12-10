"""
Inbound email options an admin can change on the Settings page. A port of
escalated-laravel's ``Support\\InboundEmailSettings``.

Each one reads the stored ``EscalatedSetting`` first and falls back to
``settings.ESCALATED``, so a host that never opens the Settings page keeps
whatever its config says.

Setting key                           ESCALATED key
agent_replies_enabled                 AGENT_REPLIES["ENABLED"]
agent_replies_require_authentication  AGENT_REPLIES["REQUIRE_AUTHENTICATION"]
agent_replies_allowed_domains         AGENT_REPLIES["ALLOWED_DOMAINS"]
agent_replies_notify_on_rejection     AGENT_REPLIES["NOTIFY_ON_REJECTION"]
agent_replies_trusted_authserv_ids    AGENT_REPLIES["TRUSTED_AUTHSERV_IDS"]
reopen_on_requester_reply             REOPEN_ON_REPLY["REQUESTER"]
reopen_on_agent_reply                 REOPEN_ON_REPLY["AGENT"]
strip_quoted_requester_replies        STRIP_QUOTED_REQUESTER_REPLIES
"""

from __future__ import annotations

import re

from escalated.conf import get_setting

#: Reopen a resolved or closed ticket.
REOPEN_ALWAYS = "always"
#: Reopen a resolved ticket; leave a closed one closed.
REOPEN_RESOLVED_ONLY = "resolved_only"
#: Never change the status.
REOPEN_NEVER = "never"

REOPEN_MODES = (REOPEN_ALWAYS, REOPEN_RESOLVED_ONLY, REOPEN_NEVER)

# Defaults when neither a setting nor config gives a valid value.
_REOPEN_DEFAULTS = {"requester": REOPEN_ALWAYS, "agent": REOPEN_NEVER}

AGENT_REPLY_KEYS = (
    "agent_replies_enabled",
    "agent_replies_require_authentication",
    "agent_replies_allowed_domains",
    "agent_replies_notify_on_rejection",
    "agent_replies_trusted_authserv_ids",
)
REPLY_HANDLING_KEYS = ("reopen_on_requester_reply", "reopen_on_agent_reply", "strip_quoted_requester_replies")


def _stored(key):
    from escalated.models import EscalatedSetting

    return EscalatedSetting.get(key)


def _stored_bool(key, default: bool) -> bool:
    value = _stored(key)
    if value is None:
        return bool(default)
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _agent_config(key, default):
    config = get_setting("AGENT_REPLIES") or {}
    return config.get(key, default) if isinstance(config, dict) else default


def agent_replies_enabled() -> bool:
    return _stored_bool("agent_replies_enabled", _agent_config("ENABLED", False))


def agent_replies_require_authentication() -> bool:
    return _stored_bool("agent_replies_require_authentication", _agent_config("REQUIRE_AUTHENTICATION", True))


def agent_replies_notify_on_rejection() -> bool:
    return _stored_bool("agent_replies_notify_on_rejection", _agent_config("NOTIFY_ON_REJECTION", True))


def agent_replies_allowed_domains() -> list[str]:
    """Sender domains allowed to post agent replies, lower-cased. Empty means any domain.

    Stored as text separated by commas, spaces or new lines; config gives a
    list (a string is accepted too).
    """
    stored = _stored("agent_replies_allowed_domains")
    return parse_domains(stored if stored is not None else _agent_config("ALLOWED_DOMAINS", []))


def trusted_authserv_ids() -> list[str]:
    """Authentication-Results authserv-ids to trust, lower-cased.

    The names your own receiving mail server writes. Empty means no header is
    trusted, so agent replies through Postmark, Mailgun or IMAP cannot pass
    sender authentication. SES verdicts do not need it.
    """
    stored = _stored("agent_replies_trusted_authserv_ids")
    return parse_domains(stored if stored is not None else _agent_config("TRUSTED_AUTHSERV_IDS", []))


def reopen_on_reply(kind: str) -> str:
    """How an emailed reply changes a resolved or closed ticket: always, resolved_only or never.

    ``kind`` is ``"requester"`` or ``"agent"``.
    """
    default = _REOPEN_DEFAULTS.get(kind, REOPEN_NEVER)
    config = get_setting("REOPEN_ON_REPLY") or {}
    configured = config.get(kind.upper(), default) if isinstance(config, dict) else default
    configured = configured if configured in REOPEN_MODES else default

    stored = _stored(f"reopen_on_{kind}_reply")
    return stored if stored in REOPEN_MODES else configured


def strip_quoted_requester_replies() -> bool:
    """Whether quoted history is cut from a requester's emailed reply. An agent's is always cut."""
    return _stored_bool("strip_quoted_requester_replies", bool(get_setting("STRIP_QUOTED_REQUESTER_REPLIES")))


def reply_marker_enabled() -> bool:
    """Whether notifications carry the "reply above this line" marker.

    Only when something cuts at it, so mail is unchanged for installs that use
    neither option.
    """
    return agent_replies_enabled() or strip_quoted_requester_replies()


def parse_domains(value) -> list[str]:
    """A list, or text separated by commas, semicolons or white space, as unique lower-cased names."""
    if isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = re.split(r"[\s,;]+", str(value or ""))
    names = []
    for item in items:
        name = str(item).strip(" \t\n\r\0\x0b@.").lower()
        if name and name not in names:
            names.append(name)
    return names
