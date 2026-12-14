"""
URL configuration for the Escalated REST API.

All routes are mounted under the configured API_PREFIX, relative to where
escalated.urls is included (default: api/v1, so /support/api/v1/).
Authentication and rate limiting are handled by middleware.
"""

from escalated.access import guard_patterns
from escalated.ticket_access import path
from escalated.views import admin_api_tokens, api, api_auth, browser_extension, mobile_guest

app_name = "escalated_api"

# API v1 routes (mounted under API_PREFIX by the consumer project)
api_patterns = [
    path("meta", browser_extension.meta, name="meta"),
    path("auth/exchange", browser_extension.exchange, name="auth_exchange"),
    path("auth/revoke", browser_extension.revoke, name="auth_revoke"),
    # Staff API v1 clients send these paths without trailing slashes. A redirect
    # can lose the request body. Use unique names to preserve existing reverse() URLs.
    path("auth/validate", api.auth_validate, name="v1_auth_validate"),
    path("dashboard", api.dashboard, name="v1_dashboard"),
    path("tickets", api.ticket_collection, name="ticket_collection"),
    path("tickets/<str:reference>", api.ticket_show, name="v1_ticket_show"),
    path("tickets/<str:reference>/reply", api.ticket_reply, name="v1_ticket_reply"),
    path("tickets/<str:reference>/status", api.ticket_status, name="v1_ticket_status"),
    path("tickets/<str:reference>/priority", api.ticket_priority, name="v1_ticket_priority"),
    path("tickets/<str:reference>/assign", api.ticket_assign, name="v1_ticket_assign"),
    path("tickets/<str:reference>/macro", api.ticket_apply_macro, name="v1_ticket_macro"),
    path("agents", api.resource_agents, name="v1_agents"),
    path("departments", api.resource_departments, name="v1_departments"),
    path("canned-responses", api.resource_canned_responses, name="v1_canned_responses"),
    path("macros", api.resource_macros, name="v1_macros"),
    # Auth
    path("auth/validate/", api.auth_validate, name="auth_validate"),
    path("auth/login/", api_auth.api_auth_login, name="auth_login"),
    path("auth/register/", api_auth.api_auth_register, name="auth_register"),
    path("auth/logout/", api_auth.api_auth_logout, name="auth_logout"),
    path("auth/refresh/", api_auth.api_auth_refresh, name="auth_refresh"),
    path("auth/me/", api_auth.api_auth_me, name="auth_me"),
    path("auth/profile/", api_auth.api_auth_profile, name="auth_profile"),
    # Mobile guests (docs/guest-access.md; contract: escalated-developer-context
    # domain-model/mobile-guest-api.md). <token> is the guest grant.
    path("mobile/guest/verification", mobile_guest.verification, name="mobile_guest_verification"),
    path("mobile/guest/lookup", mobile_guest.lookup, name="mobile_guest_lookup"),
    path("mobile/guest/tickets", mobile_guest.tickets, name="mobile_guest_tickets"),
    path("mobile/guest/tickets/<str:token>", mobile_guest.ticket_show, name="mobile_guest_ticket_show"),
    path("mobile/guest/tickets/<str:token>/replies", mobile_guest.ticket_reply, name="mobile_guest_ticket_reply"),
    # Dashboard
    path("dashboard/", api.dashboard, name="dashboard"),
    # Tickets - list & create
    path("tickets/", api.ticket_list, name="ticket_list"),
    path("tickets/create/", api.ticket_create, name="ticket_create"),
    # Tickets - detail & actions (by reference or ID)
    path("tickets/<str:reference>/", api.ticket_show, name="ticket_show"),
    path("tickets/<str:reference>/reply/", api.ticket_reply, name="ticket_reply"),
    path("tickets/<str:reference>/status/", api.ticket_status, name="ticket_status"),
    path("tickets/<str:reference>/priority/", api.ticket_priority, name="ticket_priority"),
    path("tickets/<str:reference>/assign/", api.ticket_assign, name="ticket_assign"),
    path("tickets/<str:reference>/follow/", api.ticket_follow, name="ticket_follow"),
    path("tickets/<str:reference>/macro/", api.ticket_apply_macro, name="ticket_macro"),
    path(
        "tickets/<str:reference>/actions/<str:action>/",
        api.ticket_custom_action,
        name="ticket_custom_action",
    ),
    path("tickets/<str:reference>/tags/", api.ticket_tags, name="ticket_tags"),
    path("tickets/<str:reference>/subjects/", api.ticket_subjects_store, name="ticket_subjects_store"),
    path(
        "tickets/<str:reference>/subjects/<int:subject_id>/",
        api.ticket_subjects_destroy,
        name="ticket_subjects_destroy",
    ),
    path("tickets/<str:reference>/delete/", api.ticket_destroy, name="ticket_destroy"),
    # Resources
    path("agents/", api.resource_agents, name="agents"),
    path("departments/", api.resource_departments, name="departments"),
    path("tags/", api.resource_tags, name="tags"),
    path("canned-responses/", api.resource_canned_responses, name="canned_responses"),
    path("macros/", api.resource_macros, name="macros"),
    path("realtime/config/", api.resource_realtime_config, name="realtime_config"),
]

# Admin token management routes
admin_api_token_patterns = [
    path(
        "admin/api-tokens/",
        admin_api_tokens.api_tokens_index,
        name="admin_api_tokens_index",
    ),
    path(
        "admin/api-tokens/create/",
        admin_api_tokens.api_tokens_create,
        name="admin_api_tokens_create",
    ),
    path(
        "admin/api-tokens/<int:token_id>/update/",
        admin_api_tokens.api_tokens_update,
        name="admin_api_tokens_update",
    ),
    path(
        "admin/api-tokens/<int:token_id>/delete/",
        admin_api_tokens.api_tokens_destroy,
        name="admin_api_tokens_destroy",
    ),
]

urlpatterns = api_patterns + admin_api_token_patterns


# Roles & permissions: staff API views need the token owner's permission too.
# Mobile guests and the token-less auth endpoints are not staff routes.
guard_patterns(
    [
        p
        for p in api_patterns
        if not (p.name or "").startswith("mobile_guest_")
        and p.name not in ("auth_login", "auth_register", "auth_logout", "auth_refresh", "meta", "auth_exchange")
    ],
    "api",
    prefix="api:",
)
guard_patterns(admin_api_token_patterns, "admin")
