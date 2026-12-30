import os

from django.conf import settings


def env_bool(name, default):
    """A boolean from the environment: 1/true/yes/on, 0/false/no/off; unset or blank is ``default``."""
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


DEFAULTS = {
    "VISIBILITY": "all",
    "ACCOUNTS": {"ENABLED": False, "SCOPE_AGENTS": False, "RESOLVER": None},
    "MODE": "self_hosted",
    # Seconds the agent panel's inbox counts (the `inbox` prop) are cached per
    # agent and queue in Django's cache. 0 recomputes them on every request.
    "AGENT_INBOX_CACHE_SECONDS": 10,
    # Agent pages show a customer as online when the customer portal or the
    # widget saw them within this many seconds (ADR 2026-11-05-agent-panel-data).
    "PRESENCE_ONLINE_WINDOW_SECONDS": int(os.environ.get("ESCALATED_PRESENCE_ONLINE_WINDOW", "120") or 120),
    # The agents' in-app notifications feed and bell. False turns it off.
    "AGENT_NOTIFICATIONS": True,
    "USER_MODEL": None,  # Falls back to settings.AUTH_USER_MODEL
    "TABLE_PREFIX": "escalated_",
    # The database alias Escalated's own tables live on, as named in
    # settings.DATABASES. None means the project's "default" database, which is
    # the historical behaviour and what almost every host wants.
    #
    # Setting this also requires adding escalated.routers.EscalatedRouter to
    # DATABASE_ROUTERS -- Django has no per-model connection setting, so routing
    # is the mechanism.
    #
    # This does NOT move your user table. That belongs to the project, and
    # Escalated's foreign keys to it are declared db_constraint=False precisely
    # so the two can live on different databases.
    "DATABASE": None,
    "ROUTE_PREFIX": "support",
    "UI_ENABLED": True,
    # Optional public routes (docs/access-control.md#staff-only-installs).
    # False: none of the guest portal's URLs (guest/...) are registered. The
    # admin's "guest tickets" setting still switches the portal at runtime
    # while this is on.
    "GUEST_ROUTES_ENABLED": env_bool("ESCALATED_GUEST_ROUTES", True),
    # False: none of the widget's URLs (widget/..., widget/chat/...,
    # widget/embed.js) are registered.
    "WIDGET_ENABLED": env_bool("ESCALATED_WIDGET_ENABLED", True),
    # Extra guards for the customer portal and customer knowledge base
    # (escalated-laravel's routes.customer_middleware). Each entry is a view
    # decorator, or its dotted import path, wrapped around every customer and
    # customer-KB view, first entry outermost. Empty (the default): any
    # signed-in user may use the portal. "escalated.permissions.staff_only"
    # limits it to agents and admins.
    "CUSTOMER_ROUTE_DECORATORS": [],
    "UI_RENDERER": None,
    # Per-name overrides of the route() table shared as the `ziggy` prop
    # (escalated.route_list): {"login": "/accounts/login/", "<name>": None}.
    "ROUTES": {},
    "HOSTED_API_URL": "https://cloud.escalated.dev/api/v1",
    "HOSTED_API_KEY": None,
    # Verifies X-Escalated-Signature on cloud → site webhooks (Synced mode)
    "HOSTED_SIGNING_SECRET": None,
    "ALLOW_CUSTOMER_CLOSE": True,
    "AUTO_CLOSE_RESOLVED_AFTER_DAYS": 7,
    "MAX_ATTACHMENTS": 5,
    "MAX_ATTACHMENT_SIZE_KB": 10240,
    # Minutes a serialized attachment download link stays valid (1 to 60).
    # See docs/private-attachments.md.
    "ATTACHMENT_DOWNLOAD_TTL_MINUTES": 10,
    "DEFAULT_PRIORITY": "medium",
    # Host-defined custom ticket actions. A list of action config dicts:
    #   {"key", "label", "variant", "visible", "enabled", "confirmation", "metadata"}
    # where visible/enabled/confirmation/metadata may be values or callables
    # taking (ticket, user).
    "TICKET_ACTIONS": [],
    # Host models a ticket can be *about* (Project, Customer, asset, …).
    # Allowlist for agent/API attach; leave empty to disable API attach only.
    "TICKET_SUBJECT_TYPES": [],
    "SLA": {
        "ENABLED": True,
        "TARGETED": False,
        "BUSINESS_HOURS_ONLY": False,
        "BUSINESS_HOURS": {
            "START": "09:00",
            "END": "17:00",
            "TIMEZONE": "UTC",
            "DAYS": [1, 2, 3, 4, 5],
        },
    },
    "NOTIFICATION_CHANNELS": ["email"],
    "WEBHOOK_URL": None,
    # Email threading — domain for Message-IDs, secret for signed Reply-To
    "EMAIL_DOMAIN": None,  # falls back to DEFAULT_FROM_EMAIL host
    "EMAIL_INBOUND_SECRET": "",  # empty → Reply-To skipped
    # Inbound email settings
    "INBOUND_EMAIL_ENABLED": False,
    "INBOUND_EMAIL_ADAPTER": "mailgun",
    "INBOUND_EMAIL_ADDRESS": "support@example.com",
    # Mailgun
    "MAILGUN_SIGNING_KEY": None,
    # Postmark
    "POSTMARK_INBOUND_TOKEN": None,
    # AWS SES
    "SES_REGION": "us-east-1",
    "SES_TOPIC_ARN": None,
    "SES_S3_BUCKET": None,
    "SES_S3_REGION": None,
    "SES_S3_KEY": None,
    "SES_S3_SECRET": None,
    "SES_S3_SESSION_TOKEN": None,
    # IMAP
    "IMAP_HOST": None,
    "IMAP_PORT": 993,
    "IMAP_ENCRYPTION": "ssl",
    "IMAP_USERNAME": None,
    "IMAP_PASSWORD": None,
    "IMAP_MAILBOX": "INBOX",
    # Agent reply by email (docs/agent-email-replies.md). Staff answer a
    # ticket by replying to its notification; off by default. Needs
    # EMAIL_INBOUND_SECRET. Each key is also an admin setting on the Settings
    # page, and a saved value there wins over this. Keys left out keep these
    # defaults.
    "AGENT_REPLIES": {
        "ENABLED": env_bool("ESCALATED_AGENT_EMAIL_REPLIES", False),
        "REQUIRE_AUTHENTICATION": True,
        # Sender domains allowed to post, e.g. ["example.com"]. Empty: any.
        "ALLOWED_DOMAINS": [],
        "NOTIFY_ON_REJECTION": True,
        # Authentication-Results authserv-ids written by your own receiving
        # mail server. Empty: no header is trusted (SES verdicts need none).
        "TRUSTED_AUTHSERV_IDS": os.environ.get("ESCALATED_AGENT_EMAIL_REPLIES_TRUSTED_AUTHSERV_IDS", ""),
    },
    # What an emailed reply does to a resolved or closed ticket: "always"
    # (reopen resolved and closed), "resolved_only" or "never".
    "REOPEN_ON_REPLY": {
        "REQUESTER": os.environ.get("ESCALATED_REOPEN_ON_REQUESTER_REPLY") or "always",
        "AGENT": os.environ.get("ESCALATED_REOPEN_ON_AGENT_REPLY") or "never",
    },
    # Cut quoted history from a requester's emailed reply. An agent's emailed
    # reply is always cut.
    "STRIP_QUOTED_REQUESTER_REPLIES": False,
    # REST API settings
    "API_ENABLED": False,
    "API_RATE_LIMIT": 60,
    "API_TOKEN_EXPIRY_DAYS": None,
    # Relative to where escalated.urls is included (which carries the route
    # prefix): path("support/", include("escalated.urls")) serves the API at
    # /support/api/v1/.
    "API_PREFIX": "api/v1",
    # Per-client-IP limits on the unauthenticated guest endpoints (widget and
    # guest-form ticket submission, guest replies). Over the limit: 429 with
    # Retry-After. Tickets and replies are counted separately over a 60s
    # window; the mobile guest API also counts every request against
    # REQUESTS_PER_MINUTE. Keys set here are merged over these defaults.
    #   ENABLED: set False only when the host already throttles upstream.
    #   CACHE: the django.core.cache alias holding the counters. Use a shared
    #     backend (Redis, Memcached, database) when running several processes.
    # The client IP is REMOTE_ADDR. Behind a reverse proxy, set REMOTE_ADDR
    # from your trusted proxies, or every guest shares the proxy's address.
    "GUEST_RATE_LIMIT": {
        "ENABLED": True,
        "TICKETS_PER_MINUTE": 5,
        "REPLIES_PER_MINUTE": 10,
        "REQUESTS_PER_MINUTE": 60,
        "CACHE": "default",
    },
    # Verified guest access (docs/guest-access.md): email codes and expiring
    # grants for guest tickets. TTL_MINUTES is clamped to 5..10080. Leave
    # LEGACY_TOKENS off: it lets the permanent pre-0.8 guest links keep working.
    "GUEST_ACCESS": {
        "TTL_MINUTES": 1440,
        "CHALLENGES_PER_CLIENT_PER_HOUR": 3,
        "CHALLENGES_PER_MAILBOX_PER_HOUR": 10,
        "LEGACY_TOKENS": False,
    },
    # Host-app authentication callbacks for the general JSON API auth
    # endpoints (consumed by the Flutter app). Each is a callable (or a dotted
    # import path) the host provides; None means the endpoint responds 501.
    # Escalated owns no credentials, so it ships no password-hashing dependency.
    # See escalated/views/api_auth.py.
    "API_AUTHENTICATOR": None,  # (params: dict) -> dict | None  (login)
    "API_REGISTRAR": None,  # (params: dict) -> dict | None  (register)
    "API_TOKEN_REFRESHER": None,  # (token: str) -> dict | None
    "API_PROFILE_UPDATER": None,  # (user, attrs: dict) -> dict | None
    "API_LOGOUT": None,  # (token: str) -> None
    # Sites that may embed the widget from another origin (see
    # docs/embedding-the-widget.md). A list, or a comma-separated string, of
    # origins ("https://shop.example.com", "http://localhost:5173") and
    # subdomain patterns ("https://*.example.com"). Combined with the admin
    # setting `widget_allowed_origins`. Empty: no cross-origin access.
    "WIDGET_ALLOWED_ORIGINS": [],
    # Seconds browsers may cache an allowed preflight answer.
    "WIDGET_PREFLIGHT_MAX_AGE": 600,
    # Mount {prefix}/widget/embed.js. Set False when serving the bundle from a CDN.
    "WIDGET_SERVE_SCRIPT": True,
    # MCP server (docs/mcp.md): an endpoint at {API_PREFIX}/mcp so an agent's
    # own AI assistant (Claude Code, Claude Desktop, Cursor, VS Code, ...) can
    # read and work tickets as that agent, with a token the agent creates on
    # the "Connect an AI assistant" page. It does not need API_ENABLED.
    #
    # These are fallbacks: an admin's choice on Admin > Settings > MCP (the
    # mcp_enabled, mcp_allow_customer_replies and mcp_allow_ticket_updates
    # settings) wins once saved. While it is off the endpoint and the agent
    # page answer 404. Keys set here are merged over these defaults.
    #
    # ALLOWED_ORIGINS lists extra browser origins (scheme://host[:port])
    # allowed to call the endpoint. Requests without an Origin header (every
    # desktop and command-line client) and from this site's own origin are
    # always allowed.
    "MCP": {
        "ENABLED": env_bool("ESCALATED_MCP_ENABLED", False),
        "ALLOW_CUSTOMER_REPLIES": env_bool("ESCALATED_MCP_ALLOW_CUSTOMER_REPLIES", False),
        "ALLOW_TICKET_UPDATES": env_bool("ESCALATED_MCP_ALLOW_TICKET_UPDATES", True),
        "ALLOWED_ORIGINS": [],
    },
    # AI assist (docs/ai-assist.md): Suggest reply, Summarize and Rewrite on
    # the agent ticket page, through a provider connection an admin adds on
    # Admin > Settings > AI assist. Off by default: while ENABLED is false no
    # AI URL answers (404) and nothing is sent anywhere.
    #
    # Every key except TIMEOUT and MAX_CONTEXT_CHARACTERS is also an admin
    # setting (ai_<key in lower case>, e.g. ai_enabled). A value saved on the
    # admin page wins; these are the fallbacks until one is saved. Keys set
    # here are merged over these defaults.
    "AI": {
        "ENABLED": env_bool("ESCALATED_AI_ENABLED", False),
        "DEFAULT_CONNECTION_ID": None,
        "FEATURE_SUGGEST_REPLY": True,
        "FEATURE_SUMMARIZE": True,
        "FEATURE_REWRITE": True,
        # Added to every prompt: tone, company facts, sign-off rules.
        "INSTRUCTIONS": "",
        "INCLUDE_INTERNAL_NOTES": False,
        "INCLUDE_CUSTOMER_EMAIL": False,
        # Up to 3 matching published articles in the suggest-reply context.
        "KNOWLEDGE_BASE": True,
        "MAX_OUTPUT_TOKENS": 800,
        "TEMPERATURE": 0.3,
        # Per agent.
        "REQUESTS_PER_MINUTE": 10,
        # Store prompt and response text in the usage log (encrypted). Off
        # keeps metadata only: who, when, which feature, tokens, duration.
        "LOG_CONTENT": False,
        # Seconds to wait for the provider (10 more to connect).
        "TIMEOUT": int(os.environ.get("ESCALATED_AI_TIMEOUT", "60") or 60),
        # Ticket context sent to the provider; oldest messages go first.
        "MAX_CONTEXT_CHARACTERS": 24000,
    },
    # Plugin system settings
    "PLUGINS_ENABLED": True,
    "PLUGINS_PATH": None,  # Defaults to <BASE_DIR>/plugins/escalated at runtime
    # Outbound webhooks reject loopback/private destinations by default.
    "ALLOW_PRIVATE_WEBHOOK_URLS": False,
    # SDK plugin bridge (Node.js runtime) — opt-in
    "SDK_ENABLED": False,
    "RUNTIME_COMMAND": "node node_modules/@escalated-dev/plugin-runtime/build/bin/escalated-plugins.js",
    "RUNTIME_CWD": None,  # Defaults to settings.BASE_DIR at runtime
    # Newsletters (opt-in; routes register only when True)
    "enable_newsletters": False,
    "app_url": "http://localhost",
    "newsletter_default_from": None,
    "newsletter_default_reply_to": None,
    "newsletter_default_theme": "default",
    "newsletter_rate_limit_per_minute": 60,
    "newsletter_batch_size": 50,
    "newsletter_tracking_enabled": True,
    "newsletter_auto_pause_bounce_rate": 0.05,
    "newsletter_auto_pause_threshold": 100,
    "newsletter_claim_timeout_minutes": 10,
    "newsletter_brand_accent": "#2563eb",
    "newsletter_brand_logo_url": None,
    "newsletter_brand_physical_address": None,
}


# The old default API_PREFIX, which doubled the route prefix
# (/support/support/api/v1/). Served as an alias for one release while
# API_PREFIX is not configured.
LEGACY_API_PREFIX = "support/api/v1"


def api_prefix_configured():
    """Whether the host set ESCALATED["API_PREFIX"] itself."""
    return "API_PREFIX" in (getattr(settings, "ESCALATED", None) or {})


def get_setting(name):
    """
    Retrieve a setting from the ESCALATED dict in Django settings,
    falling back to DEFAULTS if not provided.
    """
    user_settings = getattr(settings, "ESCALATED", {})
    value = user_settings.get(name, DEFAULTS.get(name))

    # Special case: USER_MODEL defaults to AUTH_USER_MODEL
    if name == "USER_MODEL" and value is None:
        value = settings.AUTH_USER_MODEL

    # Special case: PLUGINS_PATH defaults to BASE_DIR/plugins/escalated
    if name == "PLUGINS_PATH" and value is None:
        base_dir = getattr(settings, "BASE_DIR", None)
        if base_dir:
            value = os.path.join(str(base_dir), "plugins", "escalated")
        else:
            value = os.path.join(os.getcwd(), "plugins", "escalated")

    # Deep-merge dicts (one level) for SLA settings
    if name == "SLA" and isinstance(value, dict):
        merged = {**DEFAULTS["SLA"]}
        merged.update(value)
        if "BUSINESS_HOURS" in value and isinstance(value["BUSINESS_HOURS"], dict):
            merged["BUSINESS_HOURS"] = {
                **DEFAULTS["SLA"]["BUSINESS_HOURS"],
                **value["BUSINESS_HOURS"],
            }
        return merged

    if name == "GUEST_RATE_LIMIT" and isinstance(value, dict):
        return {**DEFAULTS["GUEST_RATE_LIMIT"], **value}
    if name == "GUEST_ACCESS" and isinstance(value, dict):
        return {**DEFAULTS["GUEST_ACCESS"], **value}
    if name in ("AGENT_REPLIES", "REOPEN_ON_REPLY") and isinstance(value, dict):
        return {**DEFAULTS[name], **value}
    if name == "MCP" and isinstance(value, dict):
        return {**DEFAULTS["MCP"], **{str(key).upper(): item for key, item in value.items()}}
    if name == "AI" and isinstance(value, dict):
        return {**DEFAULTS["AI"], **{str(key).upper(): item for key, item in value.items()}}

    return value


def customer_route_decorators():
    """ESCALATED["CUSTOMER_ROUTE_DECORATORS"], each entry resolved to a callable."""
    from django.core.exceptions import ImproperlyConfigured
    from django.utils.module_loading import import_string

    configured = get_setting("CUSTOMER_ROUTE_DECORATORS") or []
    if isinstance(configured, str) or callable(configured):
        configured = [configured]
    decorators = []
    for entry in configured:
        if isinstance(entry, str):
            try:
                entry = import_string(entry)
            except ImportError as error:
                raise ImproperlyConfigured(
                    f'ESCALATED["CUSTOMER_ROUTE_DECORATORS"]: cannot import {entry!r} ({error}).'
                ) from error
        if not callable(entry):
            raise ImproperlyConfigured(
                f'ESCALATED["CUSTOMER_ROUTE_DECORATORS"] entries must be view decorators; got {entry!r}.'
            )
        decorators.append(entry)
    return decorators


def get_table_name(suffix):
    """Return a fully-prefixed table name."""
    prefix = get_setting("TABLE_PREFIX")
    return f"{prefix}{suffix}"
