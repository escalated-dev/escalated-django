import functools

from django.core.cache import cache
from django.http import JsonResponse
from django.utils import timezone

from escalated.conf import get_setting
from escalated.models import ApiToken

STAFF_ABILITIES = ("agent", "admin")

# ApiToken.kind of the tokens agents make on the "Connect an AI assistant"
# page (docs/mcp.md). They work only on the MCP endpoint.
MCP_TOKEN_KIND = "mcp"
MCP_ONLY_MESSAGE = "This token only works with the MCP endpoint."


def authenticate_bearer(request, allow_mcp=False):
    """
    Authenticate the request's Bearer token.

    On success sets request.user and request.api_token and returns None;
    otherwise returns the 401 JsonResponse to send. An MCP token answers 403
    unless ``allow_mcp`` (only the MCP endpoint passes it), so an assistant
    holding one cannot go around the admin's MCP settings through the REST API.
    """
    auth_header = request.META.get("HTTP_AUTHORIZATION", "")
    if not auth_header.startswith("Bearer "):
        return JsonResponse({"message": "Unauthenticated."}, status=401)

    plain_text = auth_header[7:]
    if not plain_text:
        return JsonResponse({"message": "Unauthenticated."}, status=401)

    api_token = ApiToken.find_by_plain_text(plain_text)
    if api_token is None:
        return JsonResponse({"message": "Invalid token."}, status=401)

    if api_token.is_expired:
        return JsonResponse({"message": "Token has expired."}, status=401)

    if api_token.kind == MCP_TOKEN_KIND and not allow_mcp:
        return JsonResponse({"message": MCP_ONLY_MESSAGE}, status=403)

    user = api_token.tokenable
    if user is None:
        return JsonResponse({"message": "Token owner not found."}, status=401)

    # A deactivated account keeps its rows; its tokens must stop working.
    if getattr(user, "is_active", True) is False:
        return JsonResponse({"message": "Token owner is inactive."}, status=401)

    api_token.last_used_at = timezone.now()
    api_token.last_used_ip = _get_client_ip(request)
    api_token.save(update_fields=["last_used_at", "last_used_ip", "updated_at"])

    request.user = user
    request.api_token = api_token
    return None


def check_token_ability(request, ability):
    """
    Check an authenticated request's token against a route ability.

    Abilities are not hierarchical: `agent` routes need `agent` or `*`,
    `admin` routes need `admin` or `*`. For both, the token's owner must still
    be an agent or admin, and for `admin` routes still an admin. Returns the
    403 JsonResponse to send, or None.
    """
    from escalated.permissions import is_admin, is_agent

    if not ability:
        return None
    api_token = request.api_token
    if not api_token.has_ability(ability):
        return JsonResponse({"message": "Insufficient permissions."}, status=403)
    if ability in STAFF_ABILITIES:
        user = request.user
        if not (is_agent(user) or is_admin(user)):
            return JsonResponse({"message": "User no longer has agent access."}, status=403)
        if ability == "admin" and not is_admin(user):
            return JsonResponse({"message": "Insufficient permissions."}, status=403)
    return None


def api_token_required(ability=None):
    """
    Protect an API view with Bearer-token authentication and an ability.

    Works whether or not the host installed AuthenticateApiToken: when the
    middleware has not already authenticated the request, the view does it
    itself, so the API never answers without a valid token.
    """

    def decorator(view):
        @functools.wraps(view)
        def wrapped(request, *args, **kwargs):
            if getattr(request, "api_token", None) is None:
                refused = authenticate_bearer(request)
                if refused is not None:
                    return refused
            elif getattr(request.api_token, "kind", None) == MCP_TOKEN_KIND:
                return JsonResponse({"message": MCP_ONLY_MESSAGE}, status=403)
            refused = check_token_ability(request, ability)
            if refused is not None:
                return refused
            return view(request, *args, **kwargs)

        wrapped.escalated_api_ability = ability
        return wrapped

    return decorator


class AuthenticateApiToken:
    """
    Middleware that authenticates API requests using Bearer tokens.

    Extracts the token from the Authorization header, hashes it with SHA-256,
    looks up the token in the database, checks expiration, resolves the user,
    and updates last_used_at / last_used_ip. The API views check the token
    themselves too (api_token_required), so installing this is optional.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        # Public auth endpoints (login/register/refresh/logout) carry no token
        # yet, so they opt out of token authentication.
        if getattr(view_func, "_escalated_api_public", False):
            return None

        return authenticate_bearer(request)


class ApiRateLimit:
    """
    Per-token rate limiting middleware for API requests.

    Uses Django's cache framework with a sliding window per minute.
    Adds X-RateLimit-Limit and X-RateLimit-Remaining headers to responses.
    Returns 429 with Retry-After header when limit is exceeded.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        # Django calls process_view on a new-style middleware but never
        # process_response, so count the request here. The MCP endpoint counts
        # on the same key itself.
        if getattr(request, "_escalated_rate_limit_checked", False) and not _is_mcp_endpoint(request):
            response = self.process_response(request, response)
        return response

    def process_view(self, request, view_func, view_args, view_kwargs):
        if not _is_api_request(request):
            return None
        request._escalated_rate_limit_checked = True
        max_attempts = get_setting("API_RATE_LIMIT")

        # Determine rate-limit key (by token ID or IP)
        api_token = getattr(request, "api_token", None)
        if api_token:
            key = f"escalated_api:{api_token.pk}"
        else:
            key = f"escalated_api:{_get_client_ip(request)}"

        # Get current hit count
        current = cache.get(key)

        if current is not None and current >= max_attempts:
            # Calculate retry_after: TTL remaining on the cache key
            retry_after = cache.ttl(key) if hasattr(cache, "ttl") else 60

            response = JsonResponse(
                {"message": "Too many requests.", "retry_after": retry_after},
                status=429,
            )
            response["Retry-After"] = str(retry_after)
            response["X-RateLimit-Limit"] = str(max_attempts)
            response["X-RateLimit-Remaining"] = "0"
            return response

        return None

    def process_response(self, request, response):
        # Only add rate-limit headers to API responses
        if not _is_api_request(request):
            return response

        max_attempts = get_setting("API_RATE_LIMIT")

        api_token = getattr(request, "api_token", None)
        if api_token:
            key = f"escalated_api:{api_token.pk}"
        else:
            key = f"escalated_api:{_get_client_ip(request)}"

        # Increment the counter (60-second window)
        current = cache.get(key)
        if current is None:
            cache.set(key, 1, 60)
            current = 1
        else:
            try:
                current = cache.incr(key)
            except ValueError:
                cache.set(key, 1, 60)
                current = 1

        remaining = max(0, max_attempts - current)
        # Report the tighter quota when the endpoint also enforces its own limit.
        if hasattr(request, "_extension_quota") and request._extension_quota[1] <= remaining:
            return response
        response["X-RateLimit-Limit"] = str(max_attempts)
        response["X-RateLimit-Remaining"] = str(remaining)

        return response


def _is_api_request(request):
    """A request the staff API rate limit covers: a bearer token was used, or an API route."""
    if hasattr(request, "api_token"):
        return True
    match = getattr(request, "resolver_match", None)
    return match is not None and "escalated_api" in match.namespaces


def _is_mcp_endpoint(request):
    match = getattr(request, "resolver_match", None)
    return match is not None and match.url_name == "api_mcp"


def _get_client_ip(request):
    """Extract the client IP from the request."""
    x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
    if x_forwarded_for:
        return x_forwarded_for.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "")
