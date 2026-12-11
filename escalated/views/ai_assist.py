"""
AI assist (docs/ai-assist.md): the agent endpoints (Suggest reply, Summarize,
Rewrite) and Admin > Settings > AI assist (settings, provider connections,
Test connection, Fetch models and the usage log).

Each agent endpoint answers 404 while AI assist or its feature is off, before
anything else is read or sent; then 404 for a ticket the agent cannot see, 403
when the ticket policy refuses, 429 over the per-agent rate limit and 422 with
a readable message when the provider fails. Nothing is saved on the ticket.

API keys go in and never come out: the admin page sees ``api_key_set`` only,
a blank (or masked) key on edit keeps the stored one, and a saved key is never
sent to a different scheme, host or port unless it is typed again.
"""

import time
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.http import HttpResponseNotAllowed, HttpResponseRedirect, JsonResponse
from django.urls import reverse
from django.utils.translation import gettext as _

from escalated.models import AiConnection, AiRequest, Ticket
from escalated.permissions import can_view_ticket
from escalated.rendering import invalid
from escalated.request_data import is_json, request_data
from escalated.services.ai import assist
from escalated.services.ai import settings as ai_settings
from escalated.services.ai.context import display_name
from escalated.services.ai.drivers import AiProviderError, driver_for
from escalated.support import secret_mask
from escalated.views.admin import _require_admin
from escalated.views.admin_settings_pages import FLASH_SESSION_KEY, _show
from escalated.views.agent import _require_agent

USAGE_LIMIT = 100
KEY_AGAIN = "Enter the API key again when you change the server it is sent to."
BOOLEAN_SETTINGS = (
    "ai_enabled",
    "ai_feature_suggest_reply",
    "ai_feature_summarize",
    "ai_feature_rewrite",
    "ai_include_internal_notes",
    "ai_include_customer_email",
    "ai_knowledge_base",
    "ai_log_content",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fields(request):
    """The posted fields as Python values (a JSON body keeps booleans and numbers)."""
    data = request_data(request)
    if is_json(request):
        return dict(data.raw)
    return {key: data.get(key) for key in data}


def _not_found():
    return JsonResponse({"message": "Not found."}, status=404)


def _unprocessable(errors):
    listed = {field: [message] for field, message in errors.items()}
    return JsonResponse({"message": next(iter(errors.values())), "errors": listed}, status=422)


def _boolean(value):
    """True, False, or None when the value is not a boolean (true/false, 1/0, "1"/"0", "true"/"false")."""
    if isinstance(value, bool):
        return value
    if value in (1, "1", "true"):
        return True
    if value in (0, "0", "false"):
        return False
    return None


def _integer(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _label(field):
    return field.replace("_", " ")


def _blank(value):
    return value is None or (isinstance(value, str) and value.strip() == "")


def _settings_url():
    return reverse("escalated:admin_settings_ai")


def _back(request, message):
    """Back to the AI assist page with a flash message; 303 after PUT/PATCH/DELETE, as Inertia needs."""
    request.session[FLASH_SESSION_KEY] = {"success": message}
    response = HttpResponseRedirect(_settings_url())
    if request.method not in ("GET", "POST"):
        response.status_code = 303
    return response


def _invalid(request, errors):
    response = invalid(request, errors, _settings_url())
    if isinstance(response, HttpResponseRedirect) and request.method not in ("GET", "POST"):
        response.status_code = 303
    return response


# ---------------------------------------------------------------------------
# Agent endpoints
# ---------------------------------------------------------------------------


def _answer(request, ticket, call):
    """The shared order: visibility, policy, rate limit, then the provider."""
    if ticket is not None and not can_view_ticket(request.user, ticket):
        return JsonResponse({"message": _("You cannot view this ticket.")}, status=403)

    if not assist.attempt(request.user):
        response = JsonResponse({"message": "Too many AI requests. Try again in a minute."}, status=429)
        response["Retry-After"] = str(assist.retry_after(request.user))
        return response

    try:
        return JsonResponse(call())
    except AiProviderError as error:
        return JsonResponse({"message": str(error)}, status=422)


def _ticket_endpoint(request, ticket_id, feature, key, run):
    if check := _require_agent(request):
        return check
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if not ai_settings.feature_enabled(feature):
        return _not_found()

    # Ticket.objects applies the agent's visibility, so a ticket they may not
    # see is the same 404 as one that does not exist.
    ticket = Ticket.objects.select_related("department").filter(pk=ticket_id).first()
    if ticket is None:
        return _not_found()

    return _answer(request, ticket, lambda: {key: run(ticket, request.user, request)})


@login_required
def ticket_suggest_reply(request, ticket_id):
    """POST {prefix}/agent/tickets/{ticket}/ai/suggest-reply/ -> {draft}"""
    return _ticket_endpoint(request, ticket_id, "suggest_reply", "draft", assist.suggest_reply)


@login_required
def ticket_summarize(request, ticket_id):
    """POST {prefix}/agent/tickets/{ticket}/ai/summarize/ -> {summary}"""
    return _ticket_endpoint(request, ticket_id, "summarize", "summary", assist.summarize)


@login_required
def rewrite(request):
    """POST {prefix}/agent/ai/rewrite/ {text, action, language?} -> {text}"""
    if check := _require_agent(request):
        return check
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if not ai_settings.feature_enabled("rewrite"):
        return _not_found()

    data = _fields(request)
    text, action, language = data.get("text"), data.get("action"), data.get("language")
    errors = {}
    if _blank(text) or not isinstance(text, str):
        errors["text"] = "The text field is required."
    elif len(text) > assist.MAX_REWRITE_CHARACTERS:
        errors["text"] = f"The text field must not be greater than {assist.MAX_REWRITE_CHARACTERS} characters."
    if _blank(action) or not isinstance(action, str):
        errors["action"] = "The action field is required."
    elif action not in assist.REWRITE_ACTIONS:
        errors["action"] = "The selected action is invalid."
    if action == "translate" and _blank(language):
        errors["language"] = "The language field is required when action is translate."
    elif not _blank(language) and (not isinstance(language, str) or len(language) > 60):
        errors["language"] = "The language field must be a string of at most 60 characters."
    if errors:
        return _unprocessable(errors)

    return _answer(
        request,
        None,
        lambda: {"text": assist.rewrite(text, action, None if _blank(language) else language, request.user)},
    )


# ---------------------------------------------------------------------------
# Admin > Settings > AI assist
# ---------------------------------------------------------------------------


@login_required
def settings_ai(request):
    """GET renders the page; POST saves the settings."""
    if check := _require_admin(request):
        return check
    if request.method == "POST":
        return _update_settings(request)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET", "POST"])

    return _show(
        request,
        "Escalated/Admin/Settings/AiAssist",
        {
            "settings": ai_settings.all_settings(),
            "connections": [connection.to_admin_dict() for connection in AiConnection.objects.order_by("id")],
            "drivers": list(AiConnection.DRIVERS),
            "usage": _usage_rows(),
        },
    )


def _update_settings(request):
    data = _fields(request)
    errors = {}
    values = {}

    for key in BOOLEAN_SETTINGS:
        if key in data:
            value = _boolean(data[key])
            if value is None:
                errors[key] = f"The {_label(key)} field must be true or false."
            else:
                values[key] = value

    if "ai_default_connection_id" in data:
        raw = data["ai_default_connection_id"]
        if _blank(raw):
            values["ai_default_connection_id"] = None
        elif _integer(raw) is None:
            errors["ai_default_connection_id"] = "The ai default connection id field must be an integer."
        else:
            values["ai_default_connection_id"] = _integer(raw)

    if "ai_instructions" in data:
        raw = data["ai_instructions"]
        if raw is not None and not isinstance(raw, str):
            errors["ai_instructions"] = "The ai instructions field must be a string."
        elif raw is not None and len(raw) > 5000:
            errors["ai_instructions"] = "The ai instructions field must not be greater than 5000 characters."
        else:
            values["ai_instructions"] = raw or ""

    for key, low, high, kind in (
        ("ai_max_output_tokens", 50, 32000, "integer"),
        ("ai_temperature", 0, 2, "number"),
        ("ai_requests_per_minute", 1, 600, "integer"),
    ):
        if key not in data:
            continue
        value = _integer(data[key]) if kind == "integer" else _number(data[key])
        if value is None:
            errors[key] = f"The {_label(key)} field must be {'an integer' if kind == 'integer' else 'a number'}."
        elif not low <= value <= high:
            errors[key] = f"The {_label(key)} field must be between {low} and {high}."
        else:
            values[key] = value

    if errors:
        return _invalid(request, errors)

    default_id = values.get("ai_default_connection_id")
    if default_id is not None and not AiConnection.objects.filter(pk=default_id).exists():
        return _invalid(request, {"ai_default_connection_id": "Choose one of the connections below."})

    if values.get("ai_enabled") and not AiConnection.objects.filter(is_active=True).exists():
        return _invalid(request, {"ai_enabled": "Add an active connection before turning AI assist on."})

    ai_settings.save(values)
    return _back(request, "AI assist settings updated.")


def _validate_connection(data):
    """``(fields, errors)`` for a connection's form fields."""
    errors = {}
    name = data.get("name")
    if _blank(name) or not isinstance(name, str):
        errors["name"] = "The name field is required."
    elif len(name) > 100:
        errors["name"] = "The name field must not be greater than 100 characters."

    driver = data.get("driver")
    if _blank(driver):
        errors["driver"] = "The driver field is required."
    elif driver not in AiConnection.DRIVERS:
        errors["driver"] = "The selected driver is invalid."

    base_url = data.get("base_url")
    if _blank(base_url) or not isinstance(base_url, str):
        errors["base_url"] = "The base url field is required."
    elif len(base_url) > 500 or not _valid_url(base_url):
        errors["base_url"] = "The base url field must be a valid http or https URL."

    api_key = data.get("api_key")
    if api_key is not None and (not isinstance(api_key, str) or len(api_key) > 2000):
        errors["api_key"] = "The api key field must be a string of at most 2000 characters."

    model = data.get("model")
    if _blank(model) or not isinstance(model, str):
        errors["model"] = "The model field is required."
    elif len(model) > 200:
        errors["model"] = "The model field must not be greater than 200 characters."

    is_active = True
    if "is_active" in data:
        is_active = _boolean(data["is_active"])
        if is_active is None:
            errors["is_active"] = "The is active field must be true or false."

    if errors:
        return None, errors
    return {
        "name": name,
        "driver": driver,
        "base_url": base_url.rstrip("/"),
        "model": model.strip(),
        "is_active": is_active,
    }, {}


def _valid_url(value):
    try:
        URLValidator(schemes=["http", "https"])(value)
    except ValidationError:
        return False
    return True


def _key_from(data):
    """The key the admin typed, or '' for "keep the stored key"."""
    key = data.get("api_key")
    key = key.strip() if isinstance(key, str) else ""
    return "" if secret_mask.is_masked(key) else key


def _server(url):
    try:
        parts = urlsplit(str(url or ""))
        port = parts.port
    except ValueError:
        return ""
    return f"{parts.scheme.lower()}://{(parts.hostname or '').lower()}:{port if port is not None else ''}"


def _moves_key(old_url, new_url):
    """
    Whether a saved key would go to a different server than it was saved for.
    A key is never sent to a new scheme, host or port unless the admin types it
    again, so an admin who cannot read the key cannot redirect it somewhere
    they can.
    """
    return _server(old_url) != _server(new_url)


@login_required
def settings_ai_connections(request):
    """POST adds a connection."""
    if check := _require_admin(request):
        return check
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    data = _fields(request)
    fields, errors = _validate_connection(data)
    if errors:
        return _invalid(request, errors)

    connection = AiConnection(**fields)
    connection.api_key = _key_from(data) or None
    connection.save()
    return _back(request, "Connection added.")


@login_required
def settings_ai_connection(request, connection_id):
    """PUT/PATCH updates a connection (``clear_api_key`` removes its key); DELETE removes it."""
    if check := _require_admin(request):
        return check
    if request.method not in ("PUT", "PATCH", "DELETE"):
        return HttpResponseNotAllowed(["PUT", "PATCH", "DELETE"])

    connection = AiConnection.objects.filter(pk=connection_id).first()
    if connection is None:
        return _not_found()

    if request.method == "DELETE":
        if ai_settings.get("ai_default_connection_id") == connection.pk:
            ai_settings.save({"ai_default_connection_id": None})
        connection.delete()
        return _back(request, "Connection deleted.")

    data = _fields(request)
    fields, errors = _validate_connection(data)
    if errors:
        return _invalid(request, errors)

    saved_base_url = connection.base_url
    for field, value in fields.items():
        setattr(connection, field, value)

    key = _key_from(data)
    if _boolean(data.get("clear_api_key")):
        connection.api_key = None
    elif key:
        connection.api_key = key
    elif connection.has_api_key() and _moves_key(saved_base_url, connection.base_url):
        return _invalid(request, {"api_key": KEY_AGAIN})

    connection.save()
    return _back(request, "Connection updated.")


# The view tells PUT/PATCH/DELETE apart itself (see escalated.url_helpers).
settings_ai_connection.escalated_accepts = ("PUT", "PATCH", "DELETE")


def _connection_from_request(request, require_model):
    """
    A connection to test or list models with: a saved one (``connection_id``),
    the form's unsaved fields, or both (a blank key then uses the saved one).
    Never saved. Returns ``(connection, error_response)``.
    """
    data = _fields(request)
    errors = {}
    raw_id = data.get("connection_id")
    connection_id = None if _blank(raw_id) else _integer(raw_id)
    if not _blank(raw_id) and connection_id is None:
        errors["connection_id"] = "The connection id field must be an integer."

    for field in ("driver", "base_url", "model"):
        value = data.get(field)
        if not _blank(value) and not isinstance(value, str):
            errors[field] = f"The {_label(field)} field must be a string."
    if connection_id is None:
        if _blank(data.get("driver")):
            errors.setdefault("driver", "The driver field is required when connection id is not present.")
        if _blank(data.get("base_url")):
            errors.setdefault("base_url", "The base url field is required when connection id is not present.")
        if require_model and _blank(data.get("model")):
            errors.setdefault("model", "The model field is required when connection id is not present.")
    if not _blank(data.get("driver")) and data.get("driver") not in AiConnection.DRIVERS:
        errors.setdefault("driver", "The selected driver is invalid.")
    base_url = data.get("base_url")
    if isinstance(base_url, str) and base_url.strip() and (len(base_url) > 500 or not _valid_url(base_url)):
        errors.setdefault("base_url", "The base url field must be a valid http or https URL.")
    api_key = data.get("api_key")
    if api_key is not None and (not isinstance(api_key, str) or len(api_key) > 2000):
        errors["api_key"] = "The api key field must be a string of at most 2000 characters."
    if errors:
        return None, _unprocessable(errors)

    saved = None
    if connection_id is not None:
        saved = AiConnection.objects.filter(pk=connection_id).first()
        if saved is None:
            return None, _not_found()

    connection = AiConnection(
        name=saved.name if saved else "",
        driver=saved.driver if saved else "",
        base_url=saved.base_url if saved else "",
        api_key=saved.api_key if saved else None,
        model=saved.model if saved else "",
        is_active=saved.is_active if saved else True,
    )
    for field in ("driver", "base_url", "model"):
        value = data.get(field)
        if isinstance(value, str) and value.strip():
            setattr(connection, field, value.rstrip("/") if field == "base_url" else value.strip())

    key = _key_from(data)
    if key:
        connection.api_key = key
    elif saved is not None and saved.has_api_key() and _moves_key(saved.base_url, connection.base_url):
        return None, JsonResponse({"message": KEY_AGAIN}, status=422)
    if require_model and not str(connection.model or "").strip():
        return None, JsonResponse({"message": "Enter a model first."}, status=422)
    return connection, None


@login_required
def settings_ai_test(request):
    """POST: send a one-line prompt. Answers {ok, message, model?}; never logged."""
    if check := _require_admin(request):
        return check
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    connection, refused = _connection_from_request(request, require_model=True)
    if refused is not None:
        return refused

    started = time.monotonic()
    try:
        result = driver_for(connection).complete(
            connection,
            "You are checking that an API connection works. Answer with the single word OK.",
            "Reply with OK.",
            max(16, min(200, ai_settings.get("ai_max_output_tokens"))),
            ai_settings.get("ai_temperature"),
        )
    except AiProviderError as error:
        return JsonResponse({"ok": False, "message": str(error)})

    elapsed = int((time.monotonic() - started) * 1000)
    return JsonResponse(
        {
            "ok": True,
            "message": f"Connected. The model answered in {elapsed} ms.",
            "model": result.model or connection.model,
        }
    )


@login_required
def settings_ai_models(request):
    """POST: GET {base}/models, for the "Fetch models" button. Answers {models} or 422 {message}."""
    if check := _require_admin(request):
        return check
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    connection, refused = _connection_from_request(request, require_model=False)
    if refused is not None:
        return refused

    try:
        return JsonResponse({"models": driver_for(connection).models(connection)})
    except AiProviderError as error:
        return JsonResponse({"message": str(error)}, status=422)


@login_required
def settings_ai_usage(request):
    """GET: the last 100 requests, newest first, as {data}."""
    if check := _require_admin(request):
        return check
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    return JsonResponse({"data": _usage_rows()})


def _usage_rows():
    """The last 100 requests, newest first. Never the prompt or response text."""
    rows = list(
        AiRequest.objects.order_by("-id").only(
            "id",
            "created_at",
            "user_id",
            "feature",
            "ai_connection_id",
            "model",
            "input_tokens",
            "output_tokens",
            "duration_ms",
            "status",
            "error",
        )[:USAGE_LIMIT]
    )

    user_ids = {row.user_id for row in rows if row.user_id is not None}
    users = {}
    if user_ids:
        users = {str(user.pk): user for user in get_user_model().objects.filter(pk__in=user_ids)}
    connection_ids = {row.ai_connection_id for row in rows if row.ai_connection_id is not None}
    names = dict(AiConnection.objects.filter(pk__in=connection_ids).values_list("id", "name")) if connection_ids else {}

    return [
        {
            "id": row.pk,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "agent": (display_name(users.get(str(row.user_id))) or f"#{row.user_id}")
            if row.user_id is not None
            else None,
            "feature": row.feature,
            "connection": names.get(row.ai_connection_id),
            "model": row.model,
            "input_tokens": row.input_tokens,
            "output_tokens": row.output_tokens,
            "duration_ms": row.duration_ms,
            "status": row.status,
            "error": row.error,
        }
        for row in rows
    ]
