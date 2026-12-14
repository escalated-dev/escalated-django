"""Browser extension consent, one-time PKCE grants and staff API discovery."""

import base64
import hashlib
import json
import re
import secrets
from datetime import timedelta
from functools import wraps
from importlib.metadata import PackageNotFoundError, version
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.contrib.auth.views import redirect_to_login
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import transaction
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.middleware.csrf import get_token
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from escalated.api_middleware import api_token_required, authenticate_bearer
from escalated.conf import get_setting
from escalated.models import ApiToken, ExtensionCode
from escalated.permissions import is_admin, is_agent
from escalated.rendering import render_page

KIND = "browser_extension"


def _staff(user):
    return user and user.is_authenticated and getattr(user, "is_active", True) and (is_agent(user) or is_admin(user))


def _private(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        response["Content-Security-Policy"] = "frame-ancestors 'none'"
        response["X-Frame-Options"] = "DENY"
        response["Referrer-Policy"] = "no-referrer"
        if hasattr(request, "_extension_quota"):
            maximum, remaining = request._extension_quota
            response["X-RateLimit-Limit"] = str(maximum)
            response["X-RateLimit-Remaining"] = str(remaining)
        return response

    wrapped._escalated_api_public = True  # Bearer middleware must leave session consent and discovery alone.
    return wrapped


def _limit(request, name, maximum):
    key = f"escalated:extension:{name}:{request.META.get('REMOTE_ADDR', '')}"
    try:
        count = 1 if cache.add(key, 1, 60) else cache.incr(key)
    except ValueError:  # The window expired between add and incr.
        count = 1 if cache.add(key, 1, 60) else cache.incr(key)
    request._extension_quota = (maximum, max(0, maximum - count))
    if count <= maximum:
        return None
    return JsonResponse({"message": "Too many requests.", "retry_after": 60}, status=429, headers={"Retry-After": "60"})


def _absolute(request, name):
    return request.build_absolute_uri(reverse("escalated:" + name))


@_private
@require_GET
def meta(request):
    limited = _limit(request, "meta", get_setting("API_RATE_LIMIT"))
    if limited:
        patch_vary_headers(limited, ["Authorization"])
        return limited
    path = reverse("escalated:agent_ticket_show", args=["EXTREF"])
    data = {
        "api_version": "1.0",
        "backend": "django",
        "features": [
            "tickets.create",
            "tickets.macro",
            "tickets.open_filter",
            "tickets.updated_since",
            "tickets.last_customer_reply_at",
            "canned_responses",
            "macros",
            "auth.exchange",
            "auth.revoke",
        ],
        "connect_url": _absolute(request, "agent_extension_connect"),
        "web_url_template": request.build_absolute_uri(path).replace("EXTREF", "{reference}"),
    }
    if authenticate_bearer(request) is None and _staff(request.user):
        try:
            data["backend_version"] = version("escalated-django")
        except PackageNotFoundError:
            data["backend_version"] = "dev"
    response = JsonResponse(data)
    patch_vary_headers(response, ["Authorization"])
    return response


def _data(request):
    if request.method == "GET":
        return request.GET
    if request.content_type != "application/json":
        return request.POST
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _back(request, uri, **params):
    url = uri + "?" + urlencode({k: v for k, v in params.items() if v})
    if request.headers.get("X-Inertia"):
        return HttpResponse(status=409, headers={"X-Inertia-Location": url})
    return HttpResponseRedirect(url)


def _session(request):
    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    if not _staff(request.user):
        return HttpResponse("Agent access required.", status=403)
    return None


def protect_connect(view):
    """Validate before any staff guard can redirect to sign-in or two-factor."""

    @_private
    @wraps(view)
    def checked(request, *args, **kwargs):
        data = _data(request)
        uri = data.get("redirect_uri")
        match = isinstance(uri, str) and re.fullmatch(r"https://([a-p]{32})\.chromiumapp\.org/", uri)
        if not match:
            return HttpResponse("Invalid extension redirect.", status=400)
        request.extension_consent = (data, uri, match[1])
        return view(request, *args, **kwargs)

    return checked


@csrf_protect
def connect(request, decision=None):
    data, uri, extension_id = request.extension_consent
    if request.method != ("POST" if decision else "GET"):
        return HttpResponse(status=405)
    refused = _session(request)
    if refused:
        return refused
    state = data.get("state")
    challenge = data.get("code_challenge")
    if (
        not isinstance(state, str)
        or not 1 <= len(state) <= 512
        or not isinstance(challenge, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge)
        or data.get("code_challenge_method") != "S256"
    ):
        return _back(
            request, uri, error="invalid_request", state=state if isinstance(state, str) and len(state) <= 512 else ""
        )
    name = data.get("client_name")
    name = name[:64] if isinstance(name, str) else ""
    if decision == "deny":
        return _back(request, uri, error="access_denied", state=state)
    if decision == "approve":
        now = timezone.now()
        ExtensionCode.objects.filter(expires_at__lt=now).delete()
        code = secrets.token_urlsafe(32)
        ExtensionCode.objects.create(
            digest=hashlib.sha256(code.encode()).hexdigest(),
            user_id=request.user.pk,
            challenge=challenge,
            redirect_uri=uri,
            client_name=name,
            extension_id=extension_id,
            expires_at=now + timedelta(seconds=60),
        )
        return _back(request, uri, code=code, state=state)
    get_token(request)
    return render_page(
        request,
        "Escalated/Agent/ConnectExtension",
        props={
            "client_name": name,
            "extension_id": extension_id,
            "origin_host": uri[8:-1],
            "approve_url": _absolute(request, "agent_extension_approve"),
            "deny_url": _absolute(request, "agent_extension_deny"),
            "params": {
                "redirect_uri": uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
                "client_name": name,
            },
        },
    )


def _invalid():
    return JsonResponse({"message": "Invalid or expired code."}, status=400)


@_private
@csrf_exempt
@require_POST
def exchange(request):
    limited = _limit(request, "exchange", 10)
    if limited:
        return limited
    data = _data(request)
    errors = {
        k: ["A string is required."]
        for k in ("code", "code_verifier", "redirect_uri")
        if not isinstance(data.get(k), str)
    }
    if errors:
        return JsonResponse({"message": "Invalid request.", "errors": errors}, status=422)
    digest = hashlib.sha256(data["code"].encode("utf-8", "replace")).hexdigest()
    with transaction.atomic():
        rows = ExtensionCode.objects.filter(digest=digest)
        # Claim before validation. Even a wrong verifier must burn a known code.
        if not rows.filter(used=False).update(used=True):
            token_id = rows.values_list("issued_token_id", flat=True).first()
            if token_id:
                ApiToken.objects.filter(pk=token_id, kind=KIND).delete()
            return _invalid()
        row = rows.get()
        verifier = data["code_verifier"]
        if row.expires_at <= timezone.now() or row.redirect_uri != data["redirect_uri"]:
            return _invalid()
        if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier):
            return _invalid()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        if not secrets.compare_digest(row.challenge, challenge):
            return _invalid()
        user = get_user_model().objects.filter(pk=row.user_id).first()
        if not _staff(user):
            return _invalid()
        days = get_setting("API_TOKEN_EXPIRY_DAYS")
        expires = timezone.now() + timedelta(days=int(days)) if days else None
        name = "Browser extension" + (f" ({row.client_name})" if row.client_name else "")
        issued = ApiToken.create_token(user, name, ["agent"], expires, kind=KIND)
        token = issued["token"]
        token.extension_id = row.extension_id
        token.save(update_fields=["extension_id"])
        rows.update(issued_token=token)
    return JsonResponse(
        {
            "token": issued["plain_text_token"],
            "token_type": "Bearer",
            "expires_at": expires,
            "user": {
                "id": user.pk,
                "name": getattr(user, "get_full_name", lambda: "")() or str(user),
                "email": getattr(user, "email", ""),
            },
        }
    )


@_private
@csrf_exempt
@require_POST
@api_token_required()
def revoke(request):
    request.api_token.delete()
    return HttpResponse(status=204)


@_private
@csrf_protect
@require_http_methods(["GET", "DELETE"])
def tokens(request, token_id=None):
    refused = _session(request)
    if refused:
        return refused
    owned = ApiToken.objects.filter(
        kind=KIND,
        tokenable_content_type=ContentType.objects.get_for_model(request.user),
        tokenable_object_id=request.user.pk,
    )
    if token_id is not None:
        if request.method != "DELETE":
            return HttpResponse(status=405)
        if not owned.filter(pk=token_id).delete()[0]:
            return HttpResponse(status=404)
        return HttpResponseRedirect(reverse("escalated:agent_extensions"))
    if request.method != "GET":
        return HttpResponse(status=405)
    get_token(request)
    url = reverse("escalated:agent_extension_destroy", args=[0])
    return render_page(
        request,
        "Escalated/Agent/BrowserExtensions",
        props={
            "tokens": list(owned.values("id", "name", "extension_id", "created_at", "last_used_at", "expires_at")),
            "revoke_url_template": request.build_absolute_uri(url.rsplit("/", 1)[0] + "/__ID__"),
        },
    )
