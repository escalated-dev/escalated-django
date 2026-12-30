from django.urls import include
from django.urls import path as django_path

from escalated.access import guard_patterns
from escalated.conf import customer_route_decorators, get_setting
from escalated.services.agent_panel import record_customer_presence
from escalated.ticket_access import path, ticket_access_view
from escalated.url_helpers import delete, put
from escalated.views import (
    admin,
    admin_plugins,
    admin_settings_pages,
    advanced_reports,
    agent,
    agent_panel,
    ai_assist,
    attachments,
    chat,
    cloud_webhook,
    customer,
    customer_kb,
    guest,
    import_views,
    inbound,
    mcp,
    mentions,
    sso,
    two_factor,
    widget,
    widget_chat,
    workflows,
)
from escalated.widget_embed import widget_cors

app_name = "escalated"

# <esc_ticket:...> (escalated.url_helpers): a ticket by reference or id, as
# the shared pages link tickets by reference. put()/delete() let POST-only
# form views take the verbs those pages send.

# Customer-facing URLs
customer_patterns = [
    path("tickets/", customer.ticket_list, name="customer_ticket_list"),
    path("tickets/create/", customer.ticket_create, name="customer_ticket_create"),
    path("tickets/store/", customer.ticket_store, name="customer_ticket_store"),
    path("tickets/<esc_ticket:ticket_id>/", customer.ticket_show, name="customer_ticket_show"),
    path("tickets/<esc_ticket:ticket_id>/reply/", customer.ticket_reply, name="customer_ticket_reply"),
    path("tickets/<esc_ticket:ticket_id>/close/", customer.ticket_close, name="customer_ticket_close"),
    path("tickets/<esc_ticket:ticket_id>/reopen/", customer.ticket_reopen, name="customer_ticket_reopen"),
    path("tickets/<esc_ticket:ticket_id>/rate/", customer.ticket_rate, name="customer_ticket_rate"),
    # Knowledge base (Customer/KnowledgeBase/*): public when the setting allows.
    path("kb/", customer_kb.index, name="customer_kb_index"),
    path("kb/<slug:slug>/", customer_kb.show, name="customer_kb_show"),
    path("kb/<slug:slug>/feedback/", customer_kb.feedback, name="customer_kb_feedback"),
]

# The customer is on the site: agent pages show them online (ADR
# 2026-11-05-agent-panel-data). Staff browsing the portal are skipped.
for _pattern in customer_patterns:
    if _pattern.name.startswith("customer_ticket_"):
        _pattern.callback = record_customer_presence(_pattern.callback)

# The host's extra guards for the portal and its knowledge base
# (ESCALATED["CUSTOMER_ROUTE_DECORATORS"]): outermost, so a refused visitor
# never counts as present.
_customer_guards = customer_route_decorators()
for _pattern in customer_patterns:
    for _guard in reversed(_customer_guards):
        _pattern.callback = _guard(_pattern.callback)

# Agent-facing URLs
agent_patterns = [
    path("agent/", agent.dashboard, name="agent_dashboard"),
    path("agent/tickets/", agent.ticket_list, name="agent_ticket_list"),
    path("agent/tickets/bulk/", agent.ticket_bulk_action, name="agent_ticket_bulk"),
    # AI assist rewrite of composer text (docs/ai-assist.md). 404 while off.
    path("agent/ai/rewrite/", ai_assist.rewrite, name="agent_ai_rewrite"),
    # The agent panel's data (ADR 2026-11-05-agent-panel-data).
    path("agent/status/", put(agent_panel.status), name="agent_status"),
    path("agent/kb/search/", agent_panel.kb_search, name="agent_kb_search"),
    path("agent/notifications/", agent_panel.notification_index, name="agent_notifications"),
    # Connect an AI assistant (MCP). Every URL answers 404 until an admin turns
    # MCP on; see docs/mcp.md.
    path("agent/ai-assistants/", mcp.connect_index, name="agent_mcp_index"),
    path("agent/ai-assistants/tokens/", mcp.connect_tokens_store, name="agent_mcp_tokens_store"),
    path(
        "agent/ai-assistants/tokens/<int:token_id>/",
        mcp.connect_tokens_destroy,
        name="agent_mcp_tokens_destroy",
    ),
    path("agent/notifications/read-all/", agent_panel.notification_read_all, name="agent_notifications_read_all"),
    path(
        "agent/notifications/<str:notification_id>/read/",
        agent_panel.notification_read,
        name="agent_notification_read",
    ),
    path("agent/tickets/<esc_ticket:ticket_id>/read/", agent_panel.ticket_read, name="agent_ticket_read"),
    path("agent/tickets/<esc_ticket:ticket_id>/unread/", agent_panel.ticket_unread, name="agent_ticket_unread"),
    path("agent/tickets/<esc_ticket:ticket_id>/", agent.ticket_show, name="agent_ticket_show"),
    path("agent/tickets/<esc_ticket:ticket_id>/update/", put(agent.ticket_update), name="agent_ticket_update"),
    path("agent/tickets/<esc_ticket:ticket_id>/reply/", agent.ticket_reply, name="agent_ticket_reply"),
    path("agent/tickets/<esc_ticket:ticket_id>/note/", agent.ticket_note, name="agent_ticket_note"),
    path("agent/tickets/<esc_ticket:ticket_id>/assign/", agent.ticket_assign, name="agent_ticket_assign"),
    path("agent/tickets/<esc_ticket:ticket_id>/status/", agent.ticket_status, name="agent_ticket_status"),
    path("agent/tickets/<esc_ticket:ticket_id>/priority/", agent.ticket_priority, name="agent_ticket_priority"),
    path("agent/tickets/<esc_ticket:ticket_id>/tags/", agent.ticket_tags, name="agent_ticket_tags"),
    path(
        "agent/tickets/<esc_ticket:ticket_id>/subjects/",
        agent.ticket_subjects_store,
        name="agent_ticket_subjects_store",
    ),
    path(
        "agent/tickets/<esc_ticket:ticket_id>/subjects/<int:subject_id>/",
        agent.ticket_subjects_destroy,
        name="agent_ticket_subjects_destroy",
    ),
    path("agent/tickets/<esc_ticket:ticket_id>/department/", agent.ticket_department, name="agent_ticket_department"),
    path("agent/tickets/<esc_ticket:ticket_id>/macro/", agent.ticket_apply_macro, name="agent_ticket_macro"),
    path(
        "agent/tickets/<esc_ticket:ticket_id>/actions/<str:action>/",
        agent.ticket_custom_action,
        name="agent_ticket_custom_action",
    ),
    path("agent/tickets/<esc_ticket:ticket_id>/snooze/", agent.ticket_snooze, name="agent_ticket_snooze"),
    path("agent/tickets/<esc_ticket:ticket_id>/unsnooze/", agent.ticket_unsnooze, name="agent_ticket_unsnooze"),
    path("agent/tickets/<esc_ticket:ticket_id>/follow/", agent.ticket_follow, name="agent_ticket_follow"),
    path("agent/tickets/<esc_ticket:ticket_id>/presence/", agent.ticket_presence, name="agent_ticket_presence"),
    path("agent/tickets/<esc_ticket:ticket_id>/<int:reply_id>/pin/", agent.ticket_pin_reply, name="agent_ticket_pin"),
    # AI assist (docs/ai-assist.md). 404 while off.
    path(
        "agent/tickets/<esc_ticket:ticket_id>/ai/suggest-reply/",
        ai_assist.ticket_suggest_reply,
        name="agent_ticket_ai_suggest_reply",
    ),
    path(
        "agent/tickets/<esc_ticket:ticket_id>/ai/summarize/",
        ai_assist.ticket_summarize,
        name="agent_ticket_ai_summarize",
    ),
    # Mentions
    path("agent/mentions/", mentions.mention_list, name="agent_mentions"),
    path("agent/mentions/mark-read/", mentions.mention_mark_read, name="agent_mentions_mark_read"),
    path("agent/mentions/search-agents/", mentions.search_agents, name="agent_mentions_search_agents"),
]

# Admin-facing URLs
admin_patterns = [
    path("admin/agents/search/", admin.agents_search, name="admin_agents_search"),
    path("admin/reports/", admin.reports, name="admin_reports"),
    # Tickets
    path("admin/tickets/", admin.tickets_index, name="admin_tickets_index"),
    path("admin/tickets/bulk/", admin.tickets_bulk_action, name="admin_tickets_bulk"),
    path("admin/tickets/merge-search/", admin.ticket_merge_search, name="admin_ticket_merge_search"),
    path("admin/tickets/<esc_ticket:ticket_id>/", admin.tickets_show, name="admin_tickets_show"),
    path("admin/tickets/<esc_ticket:ticket_id>/reply/", admin.tickets_reply, name="admin_tickets_reply"),
    path("admin/tickets/<esc_ticket:ticket_id>/note/", admin.tickets_note, name="admin_tickets_note"),
    path("admin/tickets/<esc_ticket:ticket_id>/assign/", admin.tickets_assign, name="admin_tickets_assign"),
    path("admin/tickets/<esc_ticket:ticket_id>/status/", admin.tickets_status, name="admin_tickets_status"),
    path("admin/tickets/<esc_ticket:ticket_id>/priority/", admin.tickets_priority, name="admin_tickets_priority"),
    path("admin/tickets/<esc_ticket:ticket_id>/tags/", admin.tickets_tags, name="admin_tickets_tags"),
    path(
        "admin/tickets/<esc_ticket:ticket_id>/subjects/",
        admin.tickets_subjects_store,
        name="admin_tickets_subjects_store",
    ),
    path(
        "admin/tickets/<esc_ticket:ticket_id>/subjects/<int:subject_id>/",
        admin.tickets_subjects_destroy,
        name="admin_tickets_subjects_destroy",
    ),
    path("admin/tickets/<esc_ticket:ticket_id>/department/", admin.tickets_department, name="admin_tickets_department"),
    path("admin/tickets/<esc_ticket:ticket_id>/macro/", admin.tickets_apply_macro, name="admin_tickets_macro"),
    path("admin/tickets/<esc_ticket:ticket_id>/follow/", admin.tickets_follow, name="admin_tickets_follow"),
    path("admin/tickets/<esc_ticket:ticket_id>/presence/", admin.tickets_presence, name="admin_tickets_presence"),
    path("admin/tickets/<esc_ticket:ticket_id>/<int:reply_id>/pin/", admin.tickets_pin_reply, name="admin_tickets_pin"),
    # Ticket Links
    path("admin/tickets/<esc_ticket:ticket_id>/links/", admin.ticket_links_index, name="admin_ticket_links_index"),
    path(
        "admin/tickets/<esc_ticket:ticket_id>/links/store/", admin.ticket_links_store, name="admin_ticket_links_store"
    ),
    path(
        "admin/tickets/<esc_ticket:ticket_id>/links/<int:link_id>/delete/",
        delete(admin.ticket_links_destroy),
        name="admin_ticket_links_destroy",
    ),
    # Ticket Merging
    path("admin/tickets/<esc_ticket:ticket_id>/merge/", admin.ticket_merge, name="admin_ticket_merge"),
    # Saved Views
    path("admin/saved-views/", admin.saved_views_index, name="admin_saved_views_index"),
    path("admin/saved-views/store/", admin.saved_views_store, name="admin_saved_views_store"),
    path("admin/saved-views/<int:view_id>/update/", put(admin.saved_views_update), name="admin_saved_views_update"),
    path("admin/saved-views/<int:view_id>/delete/", delete(admin.saved_views_delete), name="admin_saved_views_delete"),
    path("admin/saved-views/reorder/", admin.saved_views_reorder, name="admin_saved_views_reorder"),
    # Ticket Snooze
    path("admin/tickets/<esc_ticket:ticket_id>/snooze/", admin.ticket_snooze, name="admin_ticket_snooze"),
    path("admin/tickets/<esc_ticket:ticket_id>/unsnooze/", admin.ticket_unsnooze, name="admin_ticket_unsnooze"),
    # Ticket Splitting
    path("admin/tickets/<esc_ticket:ticket_id>/split/", admin.ticket_split, name="admin_ticket_split"),
    # Side Conversations
    path(
        "admin/tickets/<esc_ticket:ticket_id>/side-conversations/",
        admin.side_conversations_index,
        name="admin_side_conversations_index",
    ),
    path(
        "admin/tickets/<esc_ticket:ticket_id>/side-conversations/store/",
        admin.side_conversations_store,
        name="admin_side_conversations_store",
    ),
    path(
        "admin/tickets/<esc_ticket:ticket_id>/side-conversations/<int:conversation_id>/reply/",
        admin.side_conversations_reply,
        name="admin_side_conversations_reply",
    ),
    path(
        "admin/tickets/<esc_ticket:ticket_id>/side-conversations/<int:conversation_id>/close/",
        admin.side_conversations_close,
        name="admin_side_conversations_close",
    ),
    # Departments
    path("admin/departments/", admin.departments_index, name="admin_departments_index"),
    path("admin/departments/create/", admin.departments_create, name="admin_departments_create"),
    path("admin/departments/<int:department_id>/edit/", put(admin.departments_edit), name="admin_departments_edit"),
    path(
        "admin/departments/<int:department_id>/delete/",
        delete(admin.departments_delete),
        name="admin_departments_delete",
    ),
    # SLA Policies
    path("admin/sla-policies/", admin.sla_policies_index, name="admin_sla_policies_index"),
    path("admin/sla-policies/create/", admin.sla_policies_create, name="admin_sla_policies_create"),
    path("admin/sla-policies/<int:policy_id>/edit/", put(admin.sla_policies_edit), name="admin_sla_policies_edit"),
    path(
        "admin/sla-policies/<int:policy_id>/delete/",
        delete(admin.sla_policies_delete),
        name="admin_sla_policies_delete",
    ),
    # Escalation Rules
    path("admin/escalation-rules/", admin.escalation_rules_index, name="admin_escalation_rules_index"),
    path("admin/escalation-rules/create/", admin.escalation_rules_create, name="admin_escalation_rules_create"),
    path(
        "admin/escalation-rules/<int:rule_id>/edit/",
        put(admin.escalation_rules_edit),
        name="admin_escalation_rules_edit",
    ),
    path(
        "admin/escalation-rules/<int:rule_id>/delete/",
        delete(admin.escalation_rules_delete),
        name="admin_escalation_rules_delete",
    ),
    # Tags
    path("admin/tags/", admin.tags_index, name="admin_tags_index"),
    path("admin/tags/create/", admin.tags_create, name="admin_tags_create"),
    path("admin/tags/<int:tag_id>/edit/", put(admin.tags_edit), name="admin_tags_edit"),
    path("admin/tags/<int:tag_id>/delete/", delete(admin.tags_delete), name="admin_tags_delete"),
    # Canned Responses
    path("admin/canned-responses/", admin.canned_responses_index, name="admin_canned_responses_index"),
    path("admin/canned-responses/create/", admin.canned_responses_create, name="admin_canned_responses_create"),
    path(
        "admin/canned-responses/<int:response_id>/edit/",
        put(admin.canned_responses_edit),
        name="admin_canned_responses_edit",
    ),
    path(
        "admin/canned-responses/<int:response_id>/delete/",
        delete(admin.canned_responses_delete),
        name="admin_canned_responses_delete",
    ),
    # Macros
    path("admin/macros/", admin.macros_index, name="admin_macros_index"),
    path("admin/macros/create/", admin.macros_create, name="admin_macros_create"),
    path("admin/macros/<int:macro_id>/edit/", put(admin.macros_edit), name="admin_macros_edit"),
    path("admin/macros/<int:macro_id>/delete/", delete(admin.macros_delete), name="admin_macros_delete"),
    # Settings
    path("admin/settings/", admin.settings_index, name="admin_settings"),
    path("admin/settings/update/", admin.settings_update, name="admin_settings_update"),
    # Audit Logs
    path("admin/audit-logs/", admin.audit_logs_index, name="admin_audit_logs_index"),
    # Statuses
    path("admin/statuses/", admin.statuses_index, name="admin_statuses_index"),
    path("admin/statuses/create/", admin.statuses_create, name="admin_statuses_create"),
    path("admin/statuses/<int:status_id>/edit/", put(admin.statuses_edit), name="admin_statuses_edit"),
    path("admin/statuses/<int:status_id>/delete/", delete(admin.statuses_delete), name="admin_statuses_delete"),
    # Business Hours
    path("admin/business-hours/", admin.business_hours_index, name="admin_business_hours_index"),
    path("admin/business-hours/create/", admin.business_hours_create, name="admin_business_hours_create"),
    path(
        "admin/business-hours/<int:schedule_id>/edit/", put(admin.business_hours_edit), name="admin_business_hours_edit"
    ),
    path(
        "admin/business-hours/<int:schedule_id>/delete/",
        delete(admin.business_hours_delete),
        name="admin_business_hours_delete",
    ),
    # Roles
    path("admin/roles/", admin.roles_index, name="admin_roles_index"),
    path("admin/roles/create/", admin.roles_create, name="admin_roles_create"),
    path("admin/roles/<int:role_id>/edit/", put(admin.roles_edit), name="admin_roles_edit"),
    path("admin/roles/<int:role_id>/delete/", delete(admin.roles_delete), name="admin_roles_delete"),
    # Custom Fields
    path("admin/custom-fields/", admin.custom_fields_index, name="admin_custom_fields_index"),
    path("admin/custom-fields/create/", admin.custom_fields_create, name="admin_custom_fields_create"),
    path("admin/custom-fields/<int:field_id>/edit/", put(admin.custom_fields_edit), name="admin_custom_fields_edit"),
    path(
        "admin/custom-fields/<int:field_id>/delete/",
        delete(admin.custom_fields_delete),
        name="admin_custom_fields_delete",
    ),
    path("admin/custom-fields/reorder/", admin.custom_fields_reorder, name="admin_custom_fields_reorder"),
    # Knowledge Base - Articles
    path("admin/kb/articles/", admin.articles_index, name="admin_articles_index"),
    path("admin/kb/articles/create/", admin.articles_create, name="admin_articles_create"),
    path("admin/kb/articles/<int:article_id>/edit/", put(admin.articles_edit), name="admin_articles_edit"),
    path("admin/kb/articles/<int:article_id>/delete/", delete(admin.articles_delete), name="admin_articles_delete"),
    # Knowledge Base - Categories
    path("admin/kb/categories/", admin.kb_categories_index, name="admin_kb_categories_index"),
    path("admin/kb/categories/store/", admin.kb_categories_store, name="admin_kb_categories_store"),
    path(
        "admin/kb/categories/<int:category_id>/update/",
        put(admin.kb_categories_update),
        name="admin_kb_categories_update",
    ),
    path(
        "admin/kb/categories/<int:category_id>/delete/",
        delete(admin.kb_categories_delete),
        name="admin_kb_categories_delete",
    ),
    # Plugins
    path("admin/plugins/", admin_plugins.plugin_list, name="admin_plugins_index"),
    path("admin/plugins/upload/", admin_plugins.plugin_upload, name="admin_plugins_upload"),
    path("admin/plugins/<slug:slug>/activate/", admin_plugins.plugin_activate, name="admin_plugins_activate"),
    path("admin/plugins/<slug:slug>/deactivate/", admin_plugins.plugin_deactivate, name="admin_plugins_deactivate"),
    path("admin/plugins/<slug:slug>/delete/", delete(admin_plugins.plugin_delete), name="admin_plugins_delete"),
    # Skills
    path("admin/skills/", admin.skills_index, name="admin_skills_index"),
    path("admin/skills/create/", admin.skills_create, name="admin_skills_create"),
    path("admin/skills/store/", admin.skills_store, name="admin_skills_store"),
    path("admin/skills/<int:skill_id>/edit/", admin.skills_edit, name="admin_skills_edit"),
    path("admin/skills/<int:skill_id>/update/", admin.skills_update, name="admin_skills_update"),
    path("admin/skills/<int:skill_id>/delete/", admin.skills_delete, name="admin_skills_delete"),
    path("admin/skills/<int:skill_id>/", admin.skills_destroy, name="admin_skills_destroy"),
    # Capacity
    path("admin/capacity/", admin.capacity_index, name="admin_capacity_index"),
    path("admin/capacity/<int:capacity_id>/update/", put(admin.capacity_update), name="admin_capacity_update"),
    # Webhooks
    path("admin/webhooks/", admin.webhooks_index, name="admin_webhooks_index"),
    path("admin/webhooks/create/", admin.webhooks_create, name="admin_webhooks_create"),
    path("admin/webhooks/<int:webhook_id>/edit/", put(admin.webhooks_edit), name="admin_webhooks_edit"),
    path("admin/webhooks/<int:webhook_id>/delete/", delete(admin.webhooks_delete), name="admin_webhooks_delete"),
    path("admin/webhooks/<int:webhook_id>/deliveries/", admin.webhooks_deliveries, name="admin_webhooks_deliveries"),
    path("admin/webhooks/deliveries/<int:delivery_id>/retry/", admin.webhooks_retry, name="admin_webhooks_retry"),
    # Automations
    path("admin/automations/", admin.automations_index, name="admin_automations_index"),
    path("admin/automations/create/", admin.automations_create, name="admin_automations_create"),
    path("admin/automations/<int:automation_id>/edit/", put(admin.automations_edit), name="admin_automations_edit"),
    path(
        "admin/automations/<int:automation_id>/delete/",
        delete(admin.automations_delete),
        name="admin_automations_delete",
    ),
    # Settings sub-pages. Each page and its save share one path; the second
    # name matches the "<page>.update" route the shared frontend calls.
    path("admin/settings/csat/", admin_settings_pages.settings_csat, name="admin_settings_csat"),
    path("admin/settings/csat/", admin_settings_pages.settings_csat, name="admin_settings_csat_update"),
    path(
        "admin/settings/public-tickets/",
        admin_settings_pages.settings_public_tickets,
        name="admin_settings_public_tickets",
    ),
    path(
        "admin/settings/public-tickets/",
        admin_settings_pages.settings_public_tickets,
        name="admin_settings_public_tickets_update",
    ),
    path(
        "admin/settings/data-retention/",
        admin_settings_pages.settings_data_retention,
        name="admin_settings_data_retention",
    ),
    path(
        "admin/settings/data-retention/",
        admin_settings_pages.settings_data_retention,
        name="admin_settings_data_retention_update",
    ),
    path("admin/settings/database/", admin_settings_pages.settings_database, name="admin_settings_database"),
    path("admin/settings/database/", admin_settings_pages.settings_database, name="admin_settings_database_update"),
    path(
        "admin/settings/database/test/",
        admin_settings_pages.settings_database_test,
        name="admin_settings_database_test",
    ),
    path("admin/settings/email/", admin_settings_pages.settings_email, name="admin_settings_email"),
    path("admin/settings/email/", admin_settings_pages.settings_email, name="admin_settings_email_update"),
    # MCP server (connect an AI assistant), docs/mcp.md
    path("admin/settings/mcp/", mcp.admin_settings, name="admin_settings_mcp"),
    path("admin/settings/mcp/", mcp.admin_settings, name="admin_settings_mcp_update"),
    # AI assist (docs/ai-assist.md). The page stays reachable while the feature
    # is off, so an admin can set it up and turn it on.
    path("admin/settings/ai/", ai_assist.settings_ai, name="admin_settings_ai"),
    path("admin/settings/ai/", ai_assist.settings_ai, name="admin_settings_ai_update"),
    path("admin/settings/ai/usage/", ai_assist.settings_ai_usage, name="admin_settings_ai_usage"),
    path("admin/settings/ai/test/", ai_assist.settings_ai_test, name="admin_settings_ai_test"),
    path("admin/settings/ai/models/", ai_assist.settings_ai_models, name="admin_settings_ai_models"),
    path(
        "admin/settings/ai/connections/",
        ai_assist.settings_ai_connections,
        name="admin_settings_ai_connections_store",
    ),
    path(
        "admin/settings/ai/connections/<int:connection_id>/",
        ai_assist.settings_ai_connection,
        name="admin_settings_ai_connection",
    ),
    # Settings - SSO, 2FA
    path("admin/settings/sso/", admin.settings_sso, name="admin_settings_sso"),
    # Two-factor enrolment, for every staff user; 404 while two-factor is off.
    path("admin/settings/two-factor/", two_factor.settings_two_factor, name="admin_settings_two_factor"),
    path("admin/settings/two-factor/setup/", two_factor.two_factor_setup, name="admin_two_factor_setup"),
    path("admin/settings/two-factor/confirm/", two_factor.two_factor_confirm, name="admin_two_factor_confirm"),
    path("admin/settings/two-factor/disable/", two_factor.two_factor_disable, name="admin_two_factor_disable"),
    # Custom Objects
    path("admin/custom-objects/", admin.custom_objects_index, name="admin_custom_objects_index"),
    path("admin/custom-objects/create/", admin.custom_objects_create, name="admin_custom_objects_create"),
    path(
        "admin/custom-objects/<int:object_id>/edit/", put(admin.custom_objects_edit), name="admin_custom_objects_edit"
    ),
    path(
        "admin/custom-objects/<int:object_id>/delete/",
        delete(admin.custom_objects_delete),
        name="admin_custom_objects_delete",
    ),
    path(
        "admin/custom-objects/<int:object_id>/records/", admin.custom_object_records, name="admin_custom_object_records"
    ),
    path(
        "admin/custom-objects/<int:object_id>/records/store/",
        admin.custom_object_records_store,
        name="admin_custom_object_records_store",
    ),
    path(
        "admin/custom-objects/<int:object_id>/records/<int:record_id>/update/",
        put(admin.custom_object_records_update),
        name="admin_custom_object_records_update",
    ),
    path(
        "admin/custom-objects/<int:object_id>/records/<int:record_id>/delete/",
        delete(admin.custom_object_records_delete),
        name="admin_custom_object_records_delete",
    ),
    # Reports
    path("admin/reports/dashboard/", admin.reports_dashboard, name="admin_reports_dashboard"),
    path("admin/reports/agents/", advanced_reports.agent_metrics, name="admin_reports_agents"),
    path("admin/reports/sla/", advanced_reports.sla_report, name="admin_reports_sla"),
    path("admin/reports/csat/", advanced_reports.csat_report, name="admin_reports_csat"),
    path(
        "admin/reports/agent/<int:agent_id>/detail/",
        advanced_reports.agent_detail,
        name="admin_reports_agent_detail",
    ),
    # Users management
    path("admin/users/", admin.users_index, name="admin_users_index"),
    path("admin/users/<int:user_id>/role/", admin.users_role, name="admin_users_role"),
    path("admin/users/<int:user_id>/roles/", admin.users_roles, name="admin_users_roles"),
    # Workflows
    path("admin/workflows/", workflows.workflow_list, name="admin_workflows"),
    path("admin/workflows/create/", workflows.workflow_create, name="admin_workflow_create"),
    path("admin/workflows/reorder/", workflows.workflow_reorder, name="admin_workflow_reorder"),
    path("admin/workflows/<int:workflow_id>/", workflows.workflow_update, name="admin_workflow_update"),
    path("admin/workflows/<int:workflow_id>/delete/", workflows.workflow_delete, name="admin_workflow_delete"),
    path("admin/workflows/<int:workflow_id>/toggle/", workflows.workflow_toggle, name="admin_workflow_toggle"),
    path("admin/workflows/<int:workflow_id>/logs/", workflows.workflow_logs, name="admin_workflow_logs"),
    path("admin/workflows/<int:workflow_id>/dry-run/", workflows.workflow_dry_run, name="admin_workflow_dry_run"),
    # Advanced Reports
    path("admin/reports/advanced/sla-trends/", advanced_reports.sla_trends, name="admin_reports_sla_trends"),
    path(
        "admin/reports/advanced/frt-distribution/",
        advanced_reports.frt_distribution,
        name="admin_reports_frt_distribution",
    ),
    path("admin/reports/advanced/frt-trends/", advanced_reports.frt_trends, name="admin_reports_frt_trends"),
    path("admin/reports/advanced/frt-by-agent/", advanced_reports.frt_by_agent, name="admin_reports_frt_by_agent"),
    path(
        "admin/reports/advanced/resolution-distribution/",
        advanced_reports.resolution_distribution,
        name="admin_reports_resolution_distribution",
    ),
    path(
        "admin/reports/advanced/resolution-trends/",
        advanced_reports.resolution_trends,
        name="admin_reports_resolution_trends",
    ),
    path(
        "admin/reports/advanced/response-times/",
        advanced_reports.response_times,
        name="admin_reports_response_times",
    ),
    path(
        "admin/reports/advanced/resolution-times/",
        advanced_reports.resolution_times,
        name="admin_reports_resolution_times",
    ),
    path("admin/reports/advanced/cohorts/", advanced_reports.cohorts, name="admin_reports_cohorts"),
    path("admin/reports/advanced/agent-ranking/", advanced_reports.agent_ranking, name="admin_reports_agent_ranking"),
    path("admin/reports/advanced/cohort/", advanced_reports.cohort, name="admin_reports_cohort"),
    path("admin/reports/advanced/comparison/", advanced_reports.comparison, name="admin_reports_comparison"),
    path("admin/reports/advanced/export/", advanced_reports.export, name="admin_reports_export"),
    # Import
    path("admin/import/", import_views.import_index, name="admin_import_index"),
    path("admin/import/create/", import_views.import_create, name="admin_import_create"),
    path("admin/import/store/", import_views.import_store, name="admin_import_store"),
    path("admin/import/<uuid:job_uuid>/", import_views.import_show, name="admin_import_show"),
    path(
        "admin/import/<uuid:job_uuid>/authenticate/", import_views.import_authenticate, name="admin_import_authenticate"
    ),
    path("admin/import/<uuid:job_uuid>/mapping/", import_views.import_mapping, name="admin_import_mapping"),
    path(
        "admin/import/<uuid:job_uuid>/mapping/save/", import_views.import_mapping_save, name="admin_import_mapping_save"
    ),
    path("admin/import/<uuid:job_uuid>/run/", import_views.import_run, name="admin_import_run"),
    path("admin/import/<uuid:job_uuid>/pause/", import_views.import_pause, name="admin_import_pause"),
    path("admin/import/<uuid:job_uuid>/progress/", import_views.import_progress, name="admin_import_progress"),
    path("admin/import/<uuid:job_uuid>/delete/", import_views.import_delete, name="admin_import_delete"),
    # Import wizard, on escalated-laravel's paths (escalated.admin.import.*)
    path(
        "admin/import/progress/<uuid:job_uuid>/", import_views.import_progress_page, name="admin_import_progress_page"
    ),
    path("admin/import/status/<uuid:job_uuid>/", import_views.import_status, name="admin_import_status"),
    path("admin/import/pause/<uuid:job_uuid>/", import_views.import_pause_job, name="admin_import_pause_job"),
    path("admin/import/resume/<uuid:job_uuid>/", import_views.import_resume, name="admin_import_resume"),
    path("admin/import/cancel/<uuid:job_uuid>/", import_views.import_cancel, name="admin_import_cancel"),
    path("admin/import/<str:platform>/connect/", import_views.import_connect, name="admin_import_connect"),
    path(
        "admin/import/<str:platform>/test-connection/",
        import_views.import_test_connection,
        name="admin_import_test_connection",
    ),
    path(
        "admin/import/<str:platform>/mapping/",
        import_views.import_platform_mapping,
        name="admin_import_platform_mapping",
    ),
    path("admin/import/<str:platform>/review/", import_views.import_review, name="admin_import_review"),
    path("admin/import/<str:platform>/start/", import_views.import_start, name="admin_import_start"),
]

# Guest-facing URLs (no authentication required)
guest_patterns = [
    path("guest/create/", guest.ticket_create, name="guest_ticket_create"),
    path("guest/store/", guest.ticket_store, name="guest_ticket_store"),
    # Email codes and link renewal (docs/guest-access.md). No trailing slash,
    # as the shared Guest/Create page posts JSON to the URLs it is given.
    path("guest/verification", guest.verification, name="guest_verification"),
    path("guest/lookup", guest.lookup, name="guest_lookup"),
    path("guest/<str:token>/", guest.ticket_show, name="guest_ticket_show"),
    path("guest/<str:token>/reply/", guest.ticket_reply, name="guest_ticket_reply"),
    path("guest/<str:token>/rate/", guest.ticket_rate, name="guest_ticket_rate"),
]

# Agent chat URLs
chat_patterns = [
    path("agent/chat/active/", chat.active_chats, name="agent_chat_active"),
    path("agent/chat/queue/", chat.chat_queue, name="agent_chat_queue"),
    path("agent/chat/<int:session_id>/accept/", chat.accept_chat, name="agent_chat_accept"),
    path("agent/chat/<int:session_id>/end/", chat.end_chat, name="agent_chat_end"),
    path("agent/chat/<int:session_id>/transfer/", chat.transfer_chat, name="agent_chat_transfer"),
    path("agent/chat/status/", chat.update_status, name="agent_chat_status"),
    path("agent/chat/<int:session_id>/message/", chat.send_message, name="agent_chat_message"),
    path("agent/chat/<int:session_id>/typing/", chat.update_typing, name="agent_chat_typing"),
]


def widget_path(route, view, name):
    """A widget route: CORS for allowed embedding sites, outside the access context."""
    return django_path(route, widget_cors(ticket_access_view(view)), name=name)


# Widget public API (no authentication)
widget_patterns = [
    widget_path("widget/config/", widget.widget_config, name="widget_config"),
    widget_path("widget/articles/search/", widget.widget_article_search, name="widget_article_search"),
    widget_path("widget/articles/<int:article_id>/", widget.widget_article_detail, name="widget_article_detail"),
    widget_path("widget/tickets/create/", widget.widget_create_ticket, name="widget_create_ticket"),
    # The shared widget's paths (@escalated-dev/escalated): no trailing slash, so
    # POSTs never meet an APPEND_SLASH redirect. See docs/embedding-the-widget.md.
    widget_path("widget/config", widget.widget_config, name="widget_contract_config"),
    widget_path("widget/articles", widget.widget_article_search, name="widget_contract_articles"),
    widget_path("widget/articles/<slug:slug>", widget.widget_article_by_slug, name="widget_contract_article"),
    widget_path("widget/tickets", widget.widget_tickets, name="widget_contract_tickets"),
    widget_path("widget/tickets/<str:reference>", widget.widget_ticket_status, name="widget_contract_ticket_status"),
    widget_path("widget/verification", widget.widget_verification, name="widget_verification"),
    widget_path("widget/lookup", widget.widget_lookup, name="widget_lookup"),
]

# Widget chat API (no authentication)
widget_chat_patterns = [
    widget_path("widget/chat/availability/", widget_chat.chat_availability, name="widget_chat_availability"),
    widget_path("widget/chat/start/", widget_chat.chat_start, name="widget_chat_start"),
    widget_path("widget/chat/message/", widget_chat.send_message, name="widget_chat_message"),
    widget_path("widget/chat/typing/", widget_chat.update_typing, name="widget_chat_typing"),
    widget_path("widget/chat/end/", widget_chat.end_chat, name="widget_chat_end"),
    widget_path("widget/chat/rate/", widget_chat.rate_chat, name="widget_chat_rate"),
    # The shared widget's chat paths, addressed by the token chat/start returns as `id`.
    widget_path("widget/chat/availability", widget_chat.chat_availability, name="widget_contract_chat_availability"),
    widget_path("widget/chat/start", widget_chat.chat_start, name="widget_contract_chat_start"),
    widget_path("widget/chat/<str:token>/messages", widget_chat.chat_messages, name="widget_contract_chat_messages"),
    widget_path("widget/chat/<str:token>/typing", widget_chat.chat_typing, name="widget_contract_chat_typing"),
    widget_path("widget/chat/<str:token>/end", widget_chat.chat_end, name="widget_contract_chat_end"),
    widget_path("widget/chat/<str:token>/rate", widget_chat.chat_rate, name="widget_contract_chat_rate"),
]

# The standalone widget bundle, loaded with a <script> tag on any site.
if get_setting("WIDGET_SERVE_SCRIPT"):
    widget_patterns.insert(0, django_path("widget/embed.js", widget.widget_embed_script, name="widget_embed_script"))

# Inbound email webhook (no authentication — external services POST here)
inbound_patterns = [
    path("inbound/<str:adapter_name>/", inbound.inbound_webhook, name="inbound_webhook"),
]

# Cloud → site ticket webhook (Synced mode). Verified by X-Escalated-Signature,
# so it is registered only once HOSTED_SIGNING_SECRET is set: without it there
# is nothing to verify a request against.
cloud_webhook_patterns = []
if get_setting("HOSTED_SIGNING_SECRET"):
    cloud_webhook_patterns.append(path("cloud/webhook/", cloud_webhook.cloud_webhook, name="cloud_webhook"))

# The widget's public API, only while ESCALATED["WIDGET_ENABLED"] is on.
if not get_setting("WIDGET_ENABLED"):
    widget_patterns = []
    widget_chat_patterns = []

# The guest portal, only while ESCALATED["GUEST_ROUTES_ENABLED"] is on.
if not get_setting("GUEST_ROUTES_ENABLED"):
    guest_patterns = []

# Access-checked attachment downloads (always registered, like the widget):
# serialized attachments link here, so API and guest clients need it too.
attachment_patterns = [
    path("attachments/<int:attachment_id>/", attachments.attachment_download, name="attachment_download"),
]

# Core routes (always registered)
urlpatterns = (
    list(attachment_patterns)
    + list(inbound_patterns)
    + list(cloud_webhook_patterns)
    + list(widget_patterns)
    + list(widget_chat_patterns)
)

from escalated.newsletter_urls import (  # noqa: E402
    admin_newsletter_patterns,
    public_newsletter_patterns,
    webhook_newsletter_patterns,
)

urlpatterns = list(public_newsletter_patterns) + list(webhook_newsletter_patterns) + urlpatterns

# Roles & permissions (ADR 2026-10-29-configurable-access-features): every
# admin and agent view also needs its permission (escalated.access) while the
# switch is on, after the host gate.
guard_patterns(agent_patterns, "agent")
guard_patterns(chat_patterns, "agent")
guard_patterns(admin_patterns, "admin")
guard_patterns(admin_newsletter_patterns, "admin")

# The two-factor challenge after the host's login (ADR 2026-10-29); 404 while
# two-factor is off.
two_factor_patterns = guard_patterns(
    [path("two-factor/challenge/", two_factor.challenge, name="two_factor_challenge")],
    "staff",
)
urlpatterns = list(urlpatterns) + two_factor_patterns

# Single sign-on for guests (ADR 2026-10-29); 404 while SSO is off or for a
# provider other than the chosen one.
urlpatterns += [
    django_path("sso/login/", sso.login_view, name="sso_login"),
    django_path("sso/saml/metadata/", sso.saml_metadata, name="sso_saml_metadata"),
    django_path("sso/saml/acs/", sso.saml_acs, name="sso_saml_acs"),
    django_path("sso/complete/", sso.complete, name="sso_complete"),
    django_path("sso/oauth/callback/", sso.oauth_callback, name="sso_oauth_callback"),
    django_path("sso/jwt/callback/", sso.jwt_callback, name="sso_jwt_callback"),
]

# Embedding the admin in the host's own admin panel (optional; ADR
# 2026-11-05-embeddable-admin, escalated.embed). While it is on, the admin
# URLs below are collected in embedded_admin_patterns instead of urlpatterns:
# escalated.embed_urls mounts them under the host's prefix with the same
# names. Off (the default), nothing here changes.
from escalated import embed as _embed  # noqa: E402

_embedding = _embed.enabled()
embedded_admin_patterns = []

# UI routes (only when UI is enabled)
if get_setting("UI_ENABLED"):
    if _embedding:
        embedded_admin_patterns += [p for p in admin_patterns if p.name not in _embed.STAYING_ADMIN_URLS]
        admin_patterns = [p for p in admin_patterns if p.name in _embed.STAYING_ADMIN_URLS]
    admin_patterns = list(admin_newsletter_patterns) + list(admin_patterns)
    urlpatterns = customer_patterns + agent_patterns + chat_patterns + admin_patterns + guest_patterns + urlpatterns

# Inject plugin bridge routes (pages, API endpoints, webhooks) if the SDK
# bridge has booted and registered patterns from plugin manifests.
try:
    from escalated.bridge.plugin_bridge import get_bridge as _get_bridge

    _bridge = _get_bridge()
    _plugin_urls = _bridge.get_plugin_urls()
    if _plugin_urls and _embedding:
        # SDK plugin admin pages sit beside the admin, so they move with it.
        embedded_admin_patterns += [p for p in _plugin_urls if getattr(p, "escalated_admin_page", False)]
        _plugin_urls = [p for p in _plugin_urls if not getattr(p, "escalated_admin_page", False)]
    if _plugin_urls:
        urlpatterns = list(urlpatterns) + _plugin_urls
except Exception:
    pass

# The MCP server (docs/mcp.md), at {API_PREFIX}/mcp. Registered whether or
# not the staff API is on; the view answers 404 until an admin turns MCP on,
# and checks the agent's token itself.
urlpatterns += [path(f"{get_setting('API_PREFIX').strip('/')}/mcp", mcp.endpoint, name="api_mcp")]

# Conditionally include API URLs when API is enabled
if get_setting("API_ENABLED"):
    from escalated.api_urls import admin_api_token_patterns, api_patterns
    from escalated.conf import LEGACY_API_PREFIX, api_prefix_configured
    from escalated.views import browser_extension

    extension_patterns = [
        path("agent/connect-extension", browser_extension.connect, name="agent_extension_connect"),
        path(
            "agent/connect-extension/approve",
            browser_extension.connect,
            {"decision": "approve"},
            name="agent_extension_approve",
        ),
        path(
            "agent/connect-extension/deny", browser_extension.connect, {"decision": "deny"}, name="agent_extension_deny"
        ),
        path("agent/browser-extensions", browser_extension.tokens, name="agent_extensions"),
        path("agent/browser-extensions/<int:token_id>", browser_extension.tokens, name="agent_extension_destroy"),
    ]
    guard_patterns(extension_patterns, "agent")
    for pattern in extension_patterns:
        if pattern.name in {"agent_extension_connect", "agent_extension_approve", "agent_extension_deny"}:
            pattern.callback = browser_extension.protect_connect(pattern.callback)
    urlpatterns += extension_patterns

    # API_PREFIX is relative to where escalated.urls is included, which
    # already carries the route prefix: the default serves the API at
    # {include}/api/v1/ (/support/api/v1/), as escalated-laravel does.
    api_prefix = get_setting("API_PREFIX").strip("/")

    # The mobile guest API is the guest portal's, and goes with it.
    if not get_setting("GUEST_ROUTES_ENABLED"):
        api_patterns = [p for p in api_patterns if not (p.name or "").startswith("mobile_guest_")]

    urlpatterns += [
        path(f"{api_prefix}/", include((api_patterns, "escalated_api"))),
    ]

    if not api_prefix_configured():
        # Deprecated alias: the old default (support/api/v1) put the API at
        # {include}/support/api/v1/ (/support/support/api/v1/). It still
        # answers there for one release; reverse() never returns it.
        urlpatterns += [
            path(f"{LEGACY_API_PREFIX}/", include((api_patterns, "escalated_api_legacy"))),
        ]

    # Admin API token management (under the main admin prefix)
    if _embedding:
        embedded_admin_patterns += admin_api_token_patterns
    else:
        urlpatterns += admin_api_token_patterns

if _embedding:
    embedded_admin_patterns = _embed.mount_admin(embedded_admin_patterns)
