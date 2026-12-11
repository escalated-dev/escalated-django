"""
AI assist settings (docs/ai-assist.md).

Each ``ai_<key>`` admin setting lives in the settings store
(``EscalatedSetting``); until an admin saves one, ``ESCALATED["AI"][KEY]`` is
the fallback. The keys and defaults are the same in every Escalated backend.
"""

from escalated.conf import get_setting

FEATURES = ("suggest_reply", "summarize", "rewrite")

# Setting key => (type, default). The default applies when config has no value either.
KEYS = {
    "ai_enabled": ("bool", False),
    "ai_default_connection_id": ("int_or_null", None),
    "ai_feature_suggest_reply": ("bool", True),
    "ai_feature_summarize": ("bool", True),
    "ai_feature_rewrite": ("bool", True),
    "ai_instructions": ("string", ""),
    "ai_include_internal_notes": ("bool", False),
    "ai_include_customer_email": ("bool", False),
    "ai_knowledge_base": ("bool", True),
    "ai_max_output_tokens": ("int", 800),
    "ai_temperature": ("float", 0.3),
    "ai_requests_per_minute": ("int", 10),
    "ai_log_content": ("bool", False),
}

TRUE_TEXT = {"1", "true", "yes", "on"}


def config(name, default=None):
    """``ESCALATED["AI"][name]``: the config fallback and the config-only keys."""
    value = (get_setting("AI") or {}).get(name)
    return default if value is None else value


def _cast(kind, value):
    if kind == "bool":
        return value if isinstance(value, bool) else str(value).strip().lower() in TRUE_TEXT
    if kind == "int":
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return 0
    if kind == "float":
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0
    if kind == "int_or_null":
        if value is None or value == "":
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    return "" if value is None else str(value)


def get(key):
    """One setting, typed: the saved value, else the config value, else the default."""
    from escalated.models import EscalatedSetting

    if key not in KEYS:
        raise KeyError(f"Unknown AI setting [{key}].")
    kind, default = KEYS[key]
    stored = EscalatedSetting.get(key)
    value = stored if stored is not None else config(key[3:].upper(), default)
    return _cast(kind, value)


def all_settings():
    """Every setting, typed."""
    return {key: get(key) for key in KEYS}


def save(values):
    """Store the known keys as text: booleans as 1/0, None as an empty string."""
    from escalated.models import EscalatedSetting

    for key, value in values.items():
        if key not in KEYS:
            continue
        if isinstance(value, bool):
            text = "1" if value else "0"
        elif value is None:
            text = ""
        else:
            text = str(value)
        EscalatedSetting.set(key, text)


def enabled():
    return get("ai_enabled")


def feature_enabled(feature):
    return enabled() and feature in FEATURES and get(f"ai_feature_{feature}")


def connection():
    """
    The connection every feature uses: the admin's default when it is active,
    otherwise (no default chosen) the oldest active connection. A default that
    was switched off is not replaced by another connection.
    """
    from escalated.models import AiConnection

    connection_id = get("ai_default_connection_id")
    if connection_id is not None:
        return AiConnection.objects.filter(pk=connection_id, is_active=True).first()
    return AiConnection.objects.filter(is_active=True).order_by("id").first()


def page_prop():
    """
    The ticket page's ``ai`` prop: None unless AI assist is on and has a
    connection to use, so the page shows no AI controls otherwise.
    """
    try:
        if not enabled() or connection() is None:
            return None
    except Exception:  # noqa: BLE001 - the tables may not be migrated yet
        return None
    return {"enabled": True, "features": {feature: bool(get(f"ai_feature_{feature}")) for feature in FEATURES}}
