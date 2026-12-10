"""
The MCP server's admin settings (Admin > Settings > MCP), read from the
settings store with ``ESCALATED["MCP"]`` as the fallback until an admin saves
them. Every setting is off-safe: an install that cannot read the settings
table gets the config values.
"""

from django.urls import NoReverseMatch, reverse

from escalated.conf import get_setting

ENABLED = "mcp_enabled"
ALLOW_CUSTOMER_REPLIES = "mcp_allow_customer_replies"
ALLOW_TICKET_UPDATES = "mcp_allow_ticket_updates"
KEYS = (ENABLED, ALLOW_CUSTOMER_REPLIES, ALLOW_TICKET_UPDATES)

# The token kind (ApiToken.kind) of tokens made on the connect page.
TOKEN_KIND = "mcp"
# Prefix of the names of those tokens.
TOKEN_NAME_PREFIX = "MCP: "


def config(name, default=None):
    value = (get_setting("MCP") or {}).get(name)
    return default if value is None else value


def _bool(key, default):
    from escalated.models import EscalatedSetting

    try:
        stored = EscalatedSetting.get(key)
    except Exception:  # noqa: BLE001 - the settings table may not exist yet
        return bool(default)
    if stored is None or stored == "":
        return bool(default)
    return str(stored).strip().lower() in ("1", "true", "yes", "on")


def enabled():
    return _bool(ENABLED, config("ENABLED", False))


def allow_customer_replies():
    return _bool(ALLOW_CUSTOMER_REPLIES, config("ALLOW_CUSTOMER_REPLIES", False))


def allow_ticket_updates():
    return _bool(ALLOW_TICKET_UPDATES, config("ALLOW_TICKET_UPDATES", True))


def all_settings():
    return {
        ENABLED: enabled(),
        ALLOW_CUSTOMER_REPLIES: allow_customer_replies(),
        ALLOW_TICKET_UPDATES: allow_ticket_updates(),
    }


def allowed_origins():
    origins = config("ALLOWED_ORIGINS", []) or []
    return [origins] if isinstance(origins, str) else list(origins)


def endpoint_url(request=None):
    """The endpoint URL an MCP client connects to."""
    try:
        path = reverse("escalated:api_mcp")
    except NoReverseMatch:
        path = "/" + str(get_setting("API_PREFIX") or "api/v1").strip("/") + "/mcp"
    return request.build_absolute_uri(path) if request is not None else path
