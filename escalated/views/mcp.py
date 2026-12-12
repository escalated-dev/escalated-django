"""
The MCP server (docs/mcp.md): the endpoint at {API_PREFIX}/mcp, the agent's
"Connect an AI assistant" page and Admin > Settings > MCP.

The endpoint is Streamable HTTP, stateless: one JSON-RPC 2.0 message per POST
and one JSON answer (no SSE stream, no session id). GET and DELETE answer 405,
as the transport allows for a server that offers neither a server-to-client
stream nor sessions. Notifications and client responses are accepted with 202
and no body. A body that is not JSON, not a JSON-RPC 2.0 message, or a batch
answers 400 with a JSON-RPC error. Method errors (unknown method or tool, bad
params) answer 200 with the error in the body, as JSON-RPC does.
"""

import json
from urllib.parse import urlsplit

from django.conf import settings as django_settings
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.http import HttpResponse, HttpResponseNotAllowed, HttpResponseRedirect, JsonResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt

from escalated.api_middleware import authenticate_bearer, check_token_ability
from escalated.conf import get_setting
from escalated.mcp import server
from escalated.mcp import settings as mcp_settings
from escalated.models import ApiToken, EscalatedSetting
from escalated.rendering import invalid
from escalated.request_data import is_json, request_data
from escalated.views.admin import _require_admin
from escalated.views.admin_settings_pages import FLASH_SESSION_KEY, _show
from escalated.views.agent import _require_agent

NAME_MAX = 64


def _not_found():
    return JsonResponse({"message": "Not found."}, status=404)


# ---------------------------------------------------------------------------
# The endpoint
# ---------------------------------------------------------------------------


@csrf_exempt
def endpoint(request):
    """
    Guards, in order: 404 while MCP is off; 403 for a browser Origin that is
    not this site's or listed in ALLOWED_ORIGINS; the Bearer token (an agent
    token, `agent` ability); the staff API rate limit for the token.
    """
    if not mcp_settings.enabled():
        return _not_found()

    origin = request.META.get("HTTP_ORIGIN")
    if origin is not None and not _origin_allowed(origin, request):
        return JsonResponse({"message": "This origin may not use the MCP endpoint."}, status=403)

    refused = authenticate_bearer(request, allow_mcp=True) or check_token_ability(request, "agent")
    if refused is not None:
        if refused.status_code == 401:
            refused["WWW-Authenticate"] = 'Bearer realm="escalated"'
        return refused

    limited = _rate_limited(request)
    if limited is not None:
        return limited

    return _handle(request)


# AuthenticateApiToken (when a host installs it) would answer 401 before the
# 404 and Origin checks above; the view authenticates the token itself.
endpoint._escalated_api_public = True


def _origin_allowed(origin, request):
    """This site's origin, the configured ESCALATED_APP_URL, or one in ALLOWED_ORIGINS."""
    origin = origin.strip().lower().rstrip("/")
    candidates = [
        f"{request.scheme}://{request.get_host()}",
        str(getattr(django_settings, "ESCALATED_APP_URL", "") or ""),
        *mcp_settings.allowed_origins(),
    ]
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate:
            continue
        try:
            parts = urlsplit(candidate)
            port = parts.port
        except ValueError:
            continue
        if not parts.scheme or not parts.hostname:
            continue
        normalised = f"{parts.scheme}://{parts.hostname}" + (f":{port}" if port is not None else "")
        if normalised.lower() == origin:
            return True
    return False


def _rate_limited(request):
    """
    The staff API's per-token limit: API_RATE_LIMIT requests a minute, on the
    same cache key as ApiRateLimit (escalated_api:<token id>), so MCP and REST
    calls with one token share one budget. Counted here whether or not the
    host installed ApiRateLimit, which skips this endpoint so it is not
    counted twice.
    """
    maximum = get_setting("API_RATE_LIMIT")
    key = f"escalated_api:{request.api_token.pk}"
    current = cache.get(key)
    if current is not None and current >= maximum:
        retry_after = cache.ttl(key) if hasattr(cache, "ttl") else 60
        response = JsonResponse({"message": "Too many requests.", "retry_after": retry_after}, status=429)
        response["Retry-After"] = str(retry_after)
        response["X-RateLimit-Limit"] = str(maximum)
        response["X-RateLimit-Remaining"] = "0"
        return response

    if current is None:
        cache.set(key, 1, 60)
    else:
        try:
            cache.incr(key)
        except ValueError:
            cache.set(key, 1, 60)
    return None


def _json(data, status=200):
    return JsonResponse(data, status=status, json_dumps_params={"ensure_ascii": False, "separators": (",", ":")})


def _error(message_id, error, status=200):
    return _json({"jsonrpc": "2.0", "id": message_id, "error": error.to_error()}, status)


def _accepted():
    return HttpResponse(status=202)


def _handle(request):
    if request.method != "POST":
        response = HttpResponse(status=405)
        response["Allow"] = "POST"
        return response

    try:
        message = json.loads(request.body or b"")
    except (ValueError, UnicodeDecodeError):
        return _error(None, server.JsonRpcError(server.PARSE_ERROR, "Parse error: the body is not valid JSON."), 400)

    if not isinstance(message, dict) or not message:
        text = (
            "Batch requests are not supported: send one JSON-RPC message per request."
            if isinstance(message, list) and message
            else "Invalid Request: expected a JSON-RPC 2.0 message object."
        )
        return _error(None, server.JsonRpcError(server.INVALID_REQUEST, text), 400)

    has_id = "id" in message
    message_id = message.get("id")
    valid_id = isinstance(message_id, str) or (isinstance(message_id, int) and not isinstance(message_id, bool))
    reply_id = message_id if valid_id else None

    if message.get("jsonrpc") != "2.0" or (has_id and not valid_id):
        return _error(
            reply_id,
            server.JsonRpcError(
                server.INVALID_REQUEST, 'Invalid Request: expected "jsonrpc": "2.0" and a string or number id.'
            ),
            400,
        )

    method = message.get("method")
    if method is None:
        # A client's response to a server request. This server sends none, so
        # there is nothing to match it to: accept and drop it.
        if has_id and ("result" in message or "error" in message):
            return _accepted()
        return _error(reply_id, server.JsonRpcError(server.INVALID_REQUEST, "Invalid Request: no method."), 400)

    if not isinstance(method, str) or method == "":
        return _error(
            reply_id, server.JsonRpcError(server.INVALID_REQUEST, "Invalid Request: method must be a string."), 400
        )

    # A notification (no id): notifications/initialized, cancelled, ...
    if not has_id:
        return _accepted()

    version = request.META.get("HTTP_MCP_PROTOCOL_VERSION")
    if method != "initialize" and version is not None and not server.supports_version(version):
        return _error(
            message_id,
            server.JsonRpcError(
                server.INVALID_REQUEST,
                f"Unsupported MCP-Protocol-Version: {version}.",
                {"supported": list(server.PROTOCOL_VERSIONS)},
            ),
            400,
        )

    params = message.get("params", {})
    if params is None or params == []:
        params = {}
    if not isinstance(params, dict):
        return _error(
            message_id, server.JsonRpcError(server.INVALID_PARAMS, "Invalid params: params must be an object.")
        )

    try:
        result = server.call(method, params, request.user, request)
    except server.JsonRpcError as error:
        return _error(message_id, error)
    except Exception:
        server.logger.exception("Escalated MCP request failed")
        return _error(message_id, server.JsonRpcError(server.INTERNAL_ERROR, "Internal error."))

    return _json({"jsonrpc": "2.0", "id": message_id, "result": result})


# ---------------------------------------------------------------------------
# Agent: Connect an AI assistant
# ---------------------------------------------------------------------------


def _own_tokens(user):
    return ApiToken.objects.filter(
        tokenable_content_type=ContentType.objects.get_for_model(user),
        tokenable_object_id=str(user.pk),
        kind=mcp_settings.TOKEN_KIND,
    )


def _present(token):
    name = token.name
    if name.startswith(mcp_settings.TOKEN_NAME_PREFIX):
        name = name[len(mcp_settings.TOKEN_NAME_PREFIX) :]
    return {
        "id": token.pk,
        "name": name,
        "created_at": token.created_at.isoformat() if token.created_at else None,
        "last_used_at": token.last_used_at.isoformat() if token.last_used_at else None,
        "expires_at": token.expires_at.isoformat() if token.expires_at else None,
    }


@login_required
def connect_index(request):
    """GET: the agent's own MCP tokens and the endpoint URL. 404 while MCP is off."""
    if check := _require_agent(request):
        return check
    if not mcp_settings.enabled():
        return _not_found()
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    revoke = reverse("escalated:agent_mcp_tokens_destroy", args=[0])
    return _show(
        request,
        "Escalated/Agent/ConnectAiAssistant",
        {
            "mcp_url": mcp_settings.endpoint_url(request),
            "tokens": [_present(token) for token in _own_tokens(request.user).order_by("-created_at", "-id")],
            "create_url": reverse("escalated:agent_mcp_tokens_store"),
            "revoke_url_template": revoke[: revoke.rindex("/0/")] + "/__ID__/",
            "settings": {
                "allow_customer_replies": mcp_settings.allow_customer_replies(),
                "allow_ticket_updates": mcp_settings.allow_ticket_updates(),
            },
        },
    )


@login_required
def connect_tokens_store(request):
    """
    POST {name}: a new MCP token, answered once in plain text (only its hash
    is kept). A staff API token of kind `mcp` with the `agent` ability, named
    "MCP: <name>", that works only on the MCP endpoint.
    """
    if check := _require_agent(request):
        return check
    if not mcp_settings.enabled():
        return _not_found()
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    data = request_data(request)
    name = data.raw.get("name") if is_json(request) else data.get("name")
    if not isinstance(name, str) or not name.strip():
        return _invalid_name("The name field is required.")
    if len(name) > NAME_MAX:
        return _invalid_name(f"The name field must not be greater than {NAME_MAX} characters.")

    created = ApiToken.create_token(
        request.user,
        mcp_settings.TOKEN_NAME_PREFIX + name.strip(),
        ["agent"],
        None,
        kind=mcp_settings.TOKEN_KIND,
    )
    response = JsonResponse(
        {
            "token": _present(created["token"]),
            "plain_text_token": created["plain_text_token"],
            "mcp_url": mcp_settings.endpoint_url(request),
        },
        status=201,
    )
    response["Cache-Control"] = "no-store"
    return response


def _invalid_name(message):
    return JsonResponse({"message": message, "errors": {"name": [message]}}, status=422)


@login_required
def connect_tokens_destroy(request, token_id):
    """DELETE: revoke one of the agent's own MCP tokens. Another user's token, or a non-MCP token, is a 404."""
    if check := _require_agent(request):
        return check
    if not mcp_settings.enabled():
        return _not_found()
    if request.method != "DELETE":
        return HttpResponseNotAllowed(["DELETE"])

    token = _own_tokens(request.user).filter(pk=token_id).first()
    if token is None:
        return _not_found()
    token.delete()

    if "application/json" in request.META.get("HTTP_ACCEPT", "") and not request.META.get("HTTP_X_INERTIA"):
        return JsonResponse({"message": "Token revoked."})
    response = HttpResponseRedirect(reverse("escalated:agent_mcp_index"))
    response.status_code = 303
    return response


# The view tells DELETE apart itself (see escalated.url_helpers).
connect_tokens_destroy.escalated_accepts = ("DELETE",)


# ---------------------------------------------------------------------------
# Admin > Settings > MCP
# ---------------------------------------------------------------------------


@login_required
def admin_settings(request):
    """GET renders the page; POST saves the three switches."""
    if check := _require_admin(request):
        return check
    if request.method == "POST":
        return _update_settings(request)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET", "POST"])

    return _show(
        request,
        "Escalated/Admin/Settings/Mcp",
        {
            "settings": mcp_settings.all_settings(),
            "mcp_url": mcp_settings.endpoint_url(request),
            "connect_url": reverse("escalated:agent_mcp_index"),
            "update_url": reverse("escalated:admin_settings_mcp_update"),
        },
    )


def _update_settings(request):
    data = request_data(request)
    values, errors = {}, {}
    for key in mcp_settings.KEYS:
        raw = (data.raw.get(key) if is_json(request) else data.get(key)) if key in data else None
        value = _boolean(raw)
        if raw is None or raw == "":
            errors[key] = f"The {key.replace('_', ' ')} field is required."
        elif value is None:
            errors[key] = f"The {key.replace('_', ' ')} field must be true or false."
        else:
            values[key] = value
    if errors:
        return invalid(request, errors, reverse("escalated:admin_settings_mcp"))

    for key, value in values.items():
        EscalatedSetting.set(key, "1" if value else "0")
    request.session[FLASH_SESSION_KEY] = {"success": "MCP settings updated."}
    return HttpResponseRedirect(reverse("escalated:admin_settings_mcp"))


def _boolean(value):
    if isinstance(value, bool):
        return value
    if value in (1, "1", "true", "on"):
        return True
    if value in (0, "0", "false", "off"):
        return False
    return None


def setting_pages():
    """Settings pages of their own, linked from Admin > Settings: ``[{key, label, description, url}]``."""
    return [
        {
            "key": "mcp",
            "label": "MCP server",
            "description": (
                "Let agents connect AI assistants such as Claude, Cursor or VS Code to work tickets as themselves."
            ),
            "url": reverse("escalated:admin_settings_mcp"),
        }
    ]
