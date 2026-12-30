"""
Reads plugin manifests returned by the runtime and generates Django URL
patterns.

Three route categories are generated per plugin:

  - Pages      → HTML views: admin/plugins/{plugin}/{route}
  - Endpoints  → JSON API:   api/plugins/{plugin}/{path}
  - Webhooks   → Public:     webhooks/plugins/{plugin}/{path}

All patterns are collected lazily (after the manifest exchange during bridge
boot) and injected into the main urlconf via include() in urls.py.
"""

import base64
import json
import logging
import re

from django.http import Http404, HttpResponse, HttpResponseNotAllowed, JsonResponse
from django.urls import path
from django.views.decorators.csrf import csrf_exempt

logger = logging.getLogger("escalated.bridge")

# Credentials of the caller, which never reach plugin code.
WITHHELD_HEADERS = {"cookie", "authorization", "x-csrftoken", "x-csrf-token", "x-xsrf-token"}


def _plugin_headers(request) -> dict:
    """The request's headers as a plugin gets them, without the caller's credentials."""
    return {
        name: value
        for name, value in request.headers.items()
        if name.lower() not in WITHHELD_HEADERS and not name.lower().startswith("proxy-")
    }


def _plugin_request(request, params: dict) -> dict:
    """The request as a plugin gets it: version 1 of the plugin HTTP contract."""
    raw = request.body
    try:
        body = json.loads(raw) if raw else {}
    except ValueError:
        body = request.POST.dict()
    return {
        "httpContract": 1,
        "rawBodyBase64": base64.b64encode(raw).decode(),
        "body": body,
        "params": params,
        "query": request.GET.dict(),
        "headers": _plugin_headers(request),
        "clientIp": request.META.get("REMOTE_ADDR") or "",
    }


def _definitions(declared) -> list:
    """
    A manifest's endpoints or webhooks as ``(signature, definition)`` pairs.

    The SDK writes a list of ``{method, path, capability}``; a map keyed by
    ``"METHOD /path"`` is accepted too.
    """
    if isinstance(declared, dict):
        return list(declared.items())
    return [
        (f"{definition['method']} {definition['path']}", definition)
        for definition in declared
        if isinstance(definition, dict) and definition.get("method") and definition.get("path")
    ]


def _django_route(plugin_path: str) -> str:
    """A plugin path as a Django route: ``/items/:id`` is ``items/<str:id>``."""
    return re.sub(r"(?<=/):([A-Za-z_][A-Za-z0-9_]*)(?=/|$)", r"<str:\1>", plugin_path).lstrip("/")


def _merged(route: str, routes: list):
    """
    The view of one plugin *route*. Django stops at the first route that
    matches a URL, so this one looks through all of the plugin's *routes*,
    ``(pattern, method, view)`` with literal paths first, for the method.
    """

    @csrf_exempt
    def view(request, **kwargs):
        url = re.sub(r"<str:(\w+)>", lambda part: kwargs[part[1]], route)
        found = [(match, method, chosen) for pattern, method, chosen in routes if (match := pattern.resolve(url))]
        for match, method, chosen in found:
            if method == request.method.upper():
                return chosen(request, **match.kwargs)
        return HttpResponseNotAllowed(sorted({method for _, method, _ in found}))

    return view


# Set by the server, or not for a plugin to set.
BLOCKED_RESPONSE_HEADERS = {
    "connection",
    "content-length",
    "transfer-encoding",
    "keep-alive",
    "upgrade",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "set-cookie",
}


def _plugin_response(result) -> HttpResponse | None:
    """
    The response a plugin spelled out as ``{__escalated_http: 1, status,
    headers, format, body}``, or None for a result that is plain data. A
    malformed one is a 502.
    """
    if not isinstance(result, dict) or "__escalated_http" not in result:
        return None

    status, headers, kind, body = (result.get(key) for key in ("status", "headers", "format", "body"))
    valid = (
        result["__escalated_http"] == 1
        and type(status) is int
        and 200 <= status <= 599
        and kind in ("json", "text")
        and isinstance(headers, dict)
        and "body" in result
        and (kind == "json" or isinstance(body, str))
    )
    if not valid:
        return JsonResponse({"detail": "Invalid plugin HTTP response."}, status=502)

    if kind == "json":
        response = JsonResponse(body, status=status, safe=False)
    else:
        response = HttpResponse(body, status=status, content_type="text/plain; charset=utf-8")
    seen = set()
    for name, value in headers.items():
        lower = name.lower()
        if (
            not re.fullmatch(r"[!#$%&'*+.^_`|~0-9a-z-]+", lower)
            or lower in BLOCKED_RESPONSE_HEADERS
            or lower in seen
            or not isinstance(value, str)
            or re.search(r"[\x00-\x1f\x7f]", value)
        ):
            return JsonResponse({"detail": "Invalid plugin response header."}, status=502)
        seen.add(lower)
        response[name] = value
    return response


VALID_HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


class RouteRegistrar:
    """
    Builds and stores Django URL patterns derived from plugin manifests.

    The patterns are stored on the instance and retrieved via
    get_url_patterns(), which is called by PluginBridge.get_plugin_urls()
    and ultimately included in the main URL configuration.
    """

    def __init__(self, bridge):
        self._bridge = bridge
        self._url_patterns: list = []

    def register_all(self, manifests: dict[str, dict]) -> None:
        """Generate URL patterns for every plugin in *manifests*."""
        for plugin_name, manifest in manifests.items():
            self._register_plugin(plugin_name, manifest)

    def get_url_patterns(self) -> list:
        """Return the accumulated URL patterns."""
        return list(self._url_patterns)

    # ------------------------------------------------------------------
    # Per-plugin registration
    # ------------------------------------------------------------------

    @staticmethod
    def _slug(plugin_name: str) -> str:
        """The plugin's name in URLs: ``@acme/plugin-crm`` is ``acme--plugin-crm``."""
        from escalated.plugin_ui_service import PluginUIService

        return PluginUIService.slug(plugin_name)

    def _register_plugin(self, plugin_name: str, manifest: dict) -> None:
        self._register_pages(plugin_name, manifest.get("pages") or [])
        self._register_endpoints(plugin_name, manifest.get("endpoints") or {})
        self._register_webhooks(plugin_name, manifest.get("webhooks") or {})

    # ------------------------------------------------------------------
    # Pages — rendered HTML views (Inertia or plain template)
    # ------------------------------------------------------------------

    def _register_pages(self, plugin_name: str, pages: list) -> None:
        if not pages:
            return
        slug = self._slug(plugin_name)

        for page in pages:
            route = (page.get("route") or "").lstrip("/")
            component = page.get("component", "")
            layout = page.get("layout", "admin")
            capability = page.get("capability")

            if not route or not component:
                logger.warning(
                    "Escalated PluginBridge: skipping page with missing route or component for plugin '%s': %s",
                    plugin_name,
                    page,
                )
                continue

            # Inside include("escalated.urls"), which already carries the
            # prefix; while the admin is embedded, under the host's prefix
            # with it (escalated.embed_urls).
            url_pattern = f"admin/plugins/{slug}/{route}"
            view = self._make_page_view(plugin_name, component, layout, capability)
            name = f"escalated.plugin.{slug}.page.{route.replace('/', '.')}"

            pattern = path(url_pattern, view, name=name)
            pattern.escalated_admin_page = True
            self._url_patterns.append(pattern)
            logger.debug(
                "Escalated PluginBridge: registered page route GET /%s (plugin %s)",
                url_pattern,
                plugin_name,
            )

    def _make_page_view(
        self,
        plugin_name: str,
        component: str,
        layout: str,
        capability: str | None,
    ):
        """Return a Django view function for a plugin page."""
        bridge = self._bridge

        def page_view(request):
            from django.http import HttpResponseForbidden

            if not request.user.is_authenticated:
                from django.contrib.auth.views import redirect_to_login

                return redirect_to_login(request.get_full_path())

            from escalated.permissions import admin_gate_replaced

            if not getattr(request.user, "is_staff", False) and not admin_gate_replaced(request):
                return HttpResponseForbidden("Admin access required.")

            from escalated.access import enforce_two_factor

            refused = enforce_two_factor(request, "")
            if refused is not None:
                return refused

            if capability and not request.user.has_perm(capability):
                return HttpResponseForbidden(f"Missing permission: {capability}")

            # Fetch initial props from the plugin's GET endpoint (best-effort)
            props = {}
            try:
                props = bridge.call_endpoint(plugin_name, "GET", f"/{component}", {})
            except Http404:
                raise
            except Exception:
                pass  # No matching endpoint — props remain empty

            # Try to use django-inertia if available; fall back to JsonResponse
            try:
                from inertia import render as inertia_render

                return inertia_render(
                    request,
                    "Escalated/Plugin/Page",
                    props={
                        "plugin": plugin_name,
                        "component": component,
                        "layout": layout,
                        "props": props,
                    },
                )
            except ImportError:
                pass

            return JsonResponse(
                {
                    "plugin": plugin_name,
                    "component": component,
                    "layout": layout,
                    "props": props,
                }
            )

        page_view.__name__ = f"plugin_{plugin_name}_{component}_page"
        return page_view

    # ------------------------------------------------------------------
    # Endpoints — authenticated JSON API
    # ------------------------------------------------------------------

    def _register_endpoints(self, plugin_name: str, endpoints: dict | list) -> None:
        def make_view(http_method, ep_path, definition):
            capability = definition.get("capability") if isinstance(definition, dict) else None
            return self._make_endpoint_view(plugin_name, http_method, ep_path, capability)

        self._register_routes("api", "endpoint", plugin_name, endpoints, make_view)

    def _register_routes(self, prefix: str, kind: str, plugin_name: str, declared: dict | list, make_view) -> None:
        """Register a plugin's endpoints or webhooks, literal paths before those with parameters."""
        slug = self._slug(plugin_name)
        found = []
        for signature, definition in _definitions(declared):
            http_method, plugin_path = self._parse_signature(signature)
            if http_method is not None:
                view = make_view(http_method, plugin_path, definition)
                found.append((_django_route(plugin_path), http_method, plugin_path, view))
        found.sort(key=lambda item: ["<" in part for part in item[0].split("/")])

        routes = [(path(route, view), http_method, view) for route, http_method, _, view in found]
        for route, http_method, plugin_path, _ in found:
            url_pattern = f"{prefix}/plugins/{slug}/{route}"
            # A colon in a URL name separates namespaces.
            name = f"{http_method.lower()}{plugin_path.replace('/', '.').replace(':', '')}"
            self._url_patterns.append(
                path(url_pattern, _merged(route, routes), name=f"escalated.plugin.{slug}.{kind}.{name}")
            )
            logger.debug(
                "Escalated PluginBridge: registered %s %s /%s (plugin %s)", kind, http_method, url_pattern, plugin_name
            )

    def _make_endpoint_view(
        self,
        plugin_name: str,
        http_method: str,
        ep_path: str,
        capability: str | None,
    ):
        bridge = self._bridge

        @csrf_exempt
        def endpoint_view(request, **kwargs):
            from django.http import HttpResponseForbidden

            if request.method.upper() != http_method:
                return HttpResponseNotAllowed([http_method])

            if not request.user.is_authenticated:
                return JsonResponse({"detail": "Authentication required."}, status=401)

            if not getattr(request.user, "is_staff", False):
                return HttpResponseForbidden("Admin access required.")

            from escalated.access import enforce_two_factor

            refused = enforce_two_factor(request, "")
            if refused is not None:
                return refused

            if capability and not request.user.has_perm(capability):
                return HttpResponseForbidden(f"Missing permission: {capability}")

            try:
                result = bridge.call_endpoint(
                    plugin_name,
                    http_method,
                    ep_path,
                    _plugin_request(request, kwargs),
                )
                return _plugin_response(result) or JsonResponse(
                    result if isinstance(result, (dict, list)) else {"result": result}, safe=False
                )
            except Http404:
                raise
            except RuntimeError as exc:
                return JsonResponse({"detail": str(exc)}, status=503)
            except Exception as exc:
                logger.exception(
                    "Escalated PluginBridge: endpoint %s %s raised: %s",
                    http_method,
                    ep_path,
                    exc,
                )
                return JsonResponse({"detail": "Internal plugin error."}, status=500)

        endpoint_view.__name__ = f"plugin_{plugin_name}_{http_method.lower()}_{ep_path.replace('/', '_')}_endpoint"
        return endpoint_view

    # ------------------------------------------------------------------
    # Webhooks — public (no auth)
    # ------------------------------------------------------------------

    def _register_webhooks(self, plugin_name: str, webhooks: dict | list) -> None:
        def make_view(http_method, wh_path, _definition):
            return self._make_webhook_view(plugin_name, http_method, wh_path)

        self._register_routes("webhooks", "webhook", plugin_name, webhooks, make_view)

    def _make_webhook_view(self, plugin_name: str, http_method: str, wh_path: str):
        bridge = self._bridge

        @csrf_exempt
        def webhook_view(request, **kwargs):
            if request.method.upper() != http_method:
                return HttpResponseNotAllowed([http_method])

            try:
                transport = _plugin_request(request, kwargs)
                result = bridge.call_webhook(
                    plugin_name,
                    http_method,
                    wh_path,
                    transport["body"],
                    transport["headers"],
                    transport,
                )
                return _plugin_response(result) or JsonResponse(
                    result if isinstance(result, (dict, list)) else (result or {}),
                    safe=False,
                )
            except Http404:
                raise
            except RuntimeError as exc:
                return JsonResponse({"detail": str(exc)}, status=503)
            except Exception as exc:
                logger.exception(
                    "Escalated PluginBridge: webhook %s %s raised: %s",
                    http_method,
                    wh_path,
                    exc,
                )
                return JsonResponse({"detail": "Internal plugin error."}, status=500)

        webhook_view.__name__ = f"plugin_{plugin_name}_{http_method.lower()}_{wh_path.replace('/', '_')}_webhook"
        return webhook_view

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_signature(signature: str) -> tuple[str | None, str]:
        """
        Parse an endpoint signature like "GET /settings" into (method, path).

        Returns (None, "/") if the signature is invalid.
        """
        parts = signature.strip().split(" ", 1)
        if len(parts) != 2:
            logger.warning(
                "Escalated PluginBridge: could not parse endpoint signature '%s'",
                signature,
            )
            return None, "/"

        method = parts[0].upper()
        ep_path = parts[1]

        if method not in VALID_HTTP_METHODS:
            logger.warning(
                "Escalated PluginBridge: unsupported HTTP method '%s' in '%s'",
                method,
                signature,
            )
            return None, ep_path

        return method, ep_path
