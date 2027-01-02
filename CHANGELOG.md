# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

## [0.8.9] - 2027-01-01

### Security

- Workflows, automations and escalation rules assign a ticket only to active staff who may see it. An action that names somebody else is skipped and logged, and the other actions run.
- Confirming a two-factor setup counts towards the limit of five attempts per user per minute.

### Fixed

- A newsletter is no longer sent to a contact who opts out, is deleted, or whose address bounces or complains after sending has started. The delivery is marked suppressed. A deleted contact also stopped `dispatch_newsletters`.
- With a read replica, the list of bounced newsletter addresses is read from the primary database, so a recent bounce is neither missed nor lost.
- With a read replica, an assignee is checked against the ticket, users and departments in the primary database, so a new or just moved ticket can be assigned, also to a new agent.
- Guest, widget, chat and customer requests with a department, priority, name or subject that cannot be used get a validation error, and a knowledge base category that does not exist shows no articles. Many of these answered 500, and the widget and ticket forms stored any priority. Characters in JSON requests that a database cannot store are replaced or left out.
- The OAuth callback, the widget ticket lookup and the Mailgun and Postmark webhooks refuse a state, reference, signature or token with accented or other non-ASCII characters. They answered 500.
- Amazon SES events for newsletters are matched to their delivery. SES reports its own message id, so opens, clicks, bounces and complaints were ignored.
- A workflow that moves a ticket to a department that no longer exists still runs its other actions.
- The preview of a workflow shows a move or an assignment that would be refused as not executed.
- The escalation entry in the ticket history lists only the actions of the rule that changed the ticket.
- A workflow no longer undoes a change somebody makes to the ticket while it runs: each action saves only its own field.
- An escalation rule acts on the ticket as it is when the rule runs. It could undo a move, or escalate a ticket that had just been closed.
- With a read replica, guest, widget, chat and mobile tickets with a department or a known contact are created. Objects read from the replica were used in writes, which Django refuses.
- A mail that SendGrid drops because of its content or the account no longer suppresses the address. Only drops because of the address do.
- A SendGrid bounce of type `bounce` suppresses the address, and a temporary block (`blocked`) no longer does. They were the wrong way round.
- Marking mentions read with a body that is not a list of ids gets a 422, and the mention search takes 10 for a `limit` that is not a number. Both answered 500.
- Newsletter tracking webhooks ignore a body or event of an unexpected shape. They answered 500.
- The `locale` extra is gone. It named a package that is not on PyPI, so `pip install "escalated-django[locale]"` failed. Translations are bundled; the docs have the command to install another release of them.

### Upgrading

- While ticket visibility is limited, put the department change before the assignment in a workflow: an assignee is checked against the ticket as it is when the assignment runs.

## [0.8.8] - 2026-12-30

### Security

- Plugin pages and endpoints ask for the two-factor challenge like the built-in screens. Public plugin webhooks do not.
- The plugin bridge no longer passes the `Cookie`, `Authorization`, `Proxy-*` and CSRF headers of a request on to plugins.
- API tokens can be made only for staff and, with roles and permissions on, not for somebody with permissions you lack. The same applies to adding abilities to a token.
- A SAML sign-in finishes only in the browser that started it.
- Single sign-on refuses an email address that matches several users.
- HTML in incoming mail is cleaned with a list of allowed elements, attributes and link types.
- Customer and guest ticket pages receive only the fields customers may see. Staff appear by name.
- Purging a ticket also empties the logged emails it came from.
- Newsletter click links are signed, and only signed links or links found in that newsletter redirect.
- Webhooks connect to the address that was checked, without looking the name up a second time.
- Tickets and chats can be assigned only to active staff who may see the ticket.
- With roles and permissions on, a macro needs the permission of each of its actions. If one is missing, nothing changes.
- Incoming mail with several addresses in From, or none, is no longer matched to a user or contact. It opens a ticket without a requester.
- With roles and permissions on, status changes, bulk actions and internal notes need the same permissions whatever content type the request has.
- Text cells in CSV exports that start with `=`, `+`, `-`, `@`, a tab or a carriage return get a leading `'`, so spreadsheets do not run them.

### Fixed

- `poll_imap` marks a message read only after its outcome is saved, so mail is no longer lost when the database or connection fails. It handles up to 50 messages per run; `--limit` changes that. A message that cannot be read is logged as failed and does not hold up the rest. A refusal by the server to mark mail read is reported.
- An incoming message whose processing was interrupted is not posted twice. The inbound log says when its attachments may be missing.
- A newsletter cannot be changed once sending has started, and a scheduled one is read again just before it is sent.
- When two agents accept the same chat, only the first one gets it.
- A reader's vote on a knowledge base article counts once, and simultaneous votes all count.
- Incoming HTML mail with malformed `<![...]>` sections is accepted. It was recorded as failed.
- With roles and permissions on, applying a macro needs `macro.view`, `ticket.edit` and the permission of each action, as documented. It asked for `macro.manage`, which the Agent role does not have.

- Inbound mail webhooks answer 500 on a temporary database error and 503 while the same message is still being processed, so the mail provider tries again. The mail was recorded as failed before.
- Mail that the IMAP server does not hand over stays unread for a later poll.
- Plugins built with the plugin SDK load. Before, the bridge did not read the runtime's plugin list, started it from a path that does not exist, and could not register their endpoints and webhooks. Those can set the status and headers of their response and get path parameters, the query string, headers, the raw body and the client address.
- An SDK plugin can use the bridge only as itself, not in another plugin's name. What it does on a timer is done as no user.
- A deactivated SDK plugin no longer runs: no hooks, filters, cron, badges, pages, endpoints or webhooks.
- Threads of one process take turns calling SDK plugins, so a plugin call never runs as another request's user. A plugin that does not answer in time no longer blocks the process on Windows, and its late answer is ignored.
- What SDK plugins write to stderr goes to the `escalated.bridge` log. A plugin that wrote a lot there stopped answering.
- A newsletter that was paused, also after too many bounces, is no longer mailed, and overlapping `dispatch_newsletters` runs do not send the same message twice.
- A draft newsletter that starts sending while it is being deleted is kept.
- A newsletter sent right after it is written is saved together with its deliveries, so `dispatch_newsletters` cannot mark it sent before they exist.
- Each `poll_imap` run goes on after the last message of the run before and then starts again at the oldest, so mail that stays unread no longer holds up the rest. The place is kept in the cache, which has to be shared between processes (Redis, Memcached or the database cache).
- `escalated_plugin_cron` runs nothing while `PLUGINS_ENABLED` is off.
- A macro that assigns a ticket to a user who no longer exists is refused and changes nothing. It ran its other actions before.
- Chats are routed only to active staff, and the widget shows chat as available only when one of them is online.
- `dispatch_newsletters` with a read replica sends a newsletter as it was last saved, and marks it sent only when no delivery is left. Inbound mail that is taken over from an interrupted worker is handled the same way.
- An emailed reply and the reopening of its ticket are saved together. A workflow that runs on the reply no longer closes the ticket again. The reopening is announced before the reply.
- A plugin runtime that stops reading what it is sent is stopped and started again. It blocked every later plugin call of the process.
- `poll_imap` reports how many messages are really left unread.
- A vote on an article is counted in the database the article was loaded from.
- A newsletter that cannot be started no longer holds up the others. `dispatch_newsletters` logs it, sends the rest and ends with an error.

### Upgrading

- This release adds no database migrations and no required settings.
- With `SDK_ENABLED` on, installed SDK plugins start running with this release. One that was never activated or deactivated counts as active.
- Plugin endpoints and webhooks need `@escalated-dev/plugin-runtime` with version 1 of the plugin HTTP contract; older runtimes answer 503. The URL holds the slug of the plugin's name, such as `acme--plugin-crm`.
- Plugins that read the withheld headers need another way to identify the caller.
- `ChatSessionService.assign_agent()` raises `ChatNotWaiting` when the chat is no longer waiting.
- With roles and permissions on, custom statuses in the solved category need `ticket.close`.
- SAML sign-ins that are in progress during the upgrade have to be started again.
- Inbound mail webhooks answer 500 on a temporary database error, so the mail provider sends the message again. It was recorded as failed.
- Keep the old key in `SECRET_KEY_FALLBACKS` when you change `SECRET_KEY`, so links in sent newsletters keep working. Links sent before this release work while the newsletter still contains their target.
- Custom versions of the customer and guest ticket pages no longer receive staff-only fields such as metadata and SLA data.
- With a large unread mailbox, `poll_imap` needs several runs.

## [0.8.7] - 2026-12-30

### Security

- Django 5.2.17 to 5.2.19, 6.0.8 to 6.0.10 and 6.1.1 to 6.1.3 can no longer be installed with this package. They are affected by Django security advisories fixed in 5.2.20, 6.0.11 and 6.1.4. Upgrade Django within its series first; later 5.2 releases are still supported.

## [0.8.6] - 2026-12-29

### Security

- The chat widget keeps only known-safe HTML elements and attributes in replies and knowledge base articles. The bundle is built from `@escalated-dev/escalated` 0.12.16.
- Turning two-factor off needs an authenticator or recovery code. Attempts count towards the sign-in challenge's limit.
- A recovery code can be used only once, also by two sign-ins at the same moment.

### Fixed

- A two-factor or recovery code with non-ASCII characters other than spaces is refused as not valid. It caused a server error.

### Upgrading

- Update the published UI assets together with this version. Older ones do not ask for the code that turning two-factor off now needs.

## [0.8.5] - 2026-12-19

### Added

- Read SES mail stored in S3 when the `ses-s3` extra and `SES_S3_BUCKET` are configured. See [setup](https://github.com/escalated-dev/escalated-django/blob/v0.8.5/docs/agent-email-replies.md#ses-mail-stored-in-s3).

### Fixed

- Decode Base64 SNS messages before parsing MIME and pass SES attachments through the inbound filters.

- Suppress ticket creation and reply emails during live chats. Webhooks continue to run, and follow-up replies after the chat ends send email again.

### Upgrading

- This patch adds no database migrations.
- Use `@escalated-dev/escalated` 0.12.14 or later for shared pages.
- SES verifies SNS signatures. Inactive owners' tokens are refused on REST, MCP and attachment requests. MCP tokens cannot download attachments. Mentions respect staff ticket visibility, and internal note text stays out of notification mail.
- Django keeps its existing mail settings. The shared frontend's `notify_agents_by_email` and `notify_requesters_by_email` switches are used by other ports. Django workflow `send_notification` writes a log entry.
- S3 retrieval stays off unless you configure a bucket. Allow the reader to access only the mail prefix.
- AI assist (`ai_enabled`), the MCP server (`mcp_enabled`) and agent replies by email (`agent_replies_enabled`) remain off by default. Each has its own admin setting.

## [0.8.4] - 2026-12-14

### Added

- Connect a browser extension through agent consent, a single-use PKCE code and a revocable token.
- Check staff API requests, mail retries, MCP and admin pages against the shared compatibility suite in CI.

### Fixed

- Keep the opening message visible in MCP ticket conversations with more than 100 replies and notes.
- Reserve staff reply addresses even when email replies are disabled. A rejected reply cannot open a new customer ticket.
- Apply host staff permissions to REST and MCP actions when built-in roles are off.
- Prevent duplicate tickets and replies when an inbound provider retries the same delivery.
- Limit AI provider responses to 8 MiB.

### Upgrading

- Run `python manage.py migrate` to apply `0043_extension_consent`.
- Use `@escalated-dev/escalated` 0.12.14 or later for the shared admin and agent pages.
- AI assist (`ai_enabled`), the MCP server (`mcp_enabled`) and agent replies by email (`agent_replies_enabled`) remain off by default. Enable each separately in admin settings.
- SES verifies SNS signatures. Inactive owners' tokens are refused on REST, MCP and attachment requests. MCP tokens cannot download attachments. Mentions respect staff ticket visibility, and internal note text stays out of notification mail.
- Django keeps its existing mail settings. The shared frontend's `notify_agents_by_email` and `notify_requesters_by_email` switches are used by other ports. Django workflow `send_notification` writes a log entry.

## [0.8.3] - 2026-12-12

AI assist (`ai_enabled`), the MCP server (`mcp_enabled`) and agent replies by email (`agent_replies_enabled`) are off by default. Enable each separately in the admin settings.

The shared agent and admin pages require `@escalated-dev/escalated` 0.12.14 or later. Run Django migrations `0040_ai_assist`, `0041_api_token_kind` and `0042_inbound_email_rejected_ignored`.

SES verifies SNS signatures. Inactive owners' tokens are refused on REST, MCP and attachment requests. MCP tokens cannot download attachments. Mentions respect staff ticket visibility, and internal note text stays out of notification mail.

Django keeps its existing mail settings. The shared frontend's `notify_agents_by_email` and `notify_requesters_by_email` switches are used by other ports. Django workflow `send_notification` writes a log entry.

### Added
- **AI assist (off by default).** Agents can draft a reply, summarize a ticket and rewrite their own text with an AI provider the admin connects. Suggest reply puts a draft in the composer and never sends it; Summarize is shown on demand and not saved; Rewrite improves, shortens, changes the tone, proofreads or translates the composer text. Admins add connections under **Settings > AI assist**: an `openai_compatible` driver (OpenAI, OpenRouter, Google Gemini, Mistral, Groq, DeepSeek, xAI, Ollama, LM Studio, Azure and other compatible servers) and a native `anthropic` driver, both on `requests` with no provider SDK. API keys are encrypted, never sent back to the browser, and never sent to a different server without being typed again. Settings (`ai_*`, with `ESCALATED["AI"]` as the fallback) cover the feature switches, the admin's instructions, whether internal notes, the customer's email and knowledge base articles are sent, output tokens, temperature, a per-agent rate limit and whether request text is logged (encrypted). Ticket text is passed as data the model is told not to obey. Every request is logged with tokens and duration; the admin page shows the last 100. New tables `ai_connections` and `ai_requests` (migration `0040_ai_assist`, additive); the agent ticket page gets an `ai` prop that is null while the feature is off, and the new URLs answer 404 until it is on. See `docs/ai-assist.md`.
- **MCP server: connect an AI assistant.** Agents can connect Claude Code, Claude Desktop, Cursor, VS Code and other MCP clients to work tickets as themselves, at `{API_PREFIX}/mcp` (`escalated:api_mcp`, route name `escalated.api.mcp`; Streamable HTTP, stateless JSON-RPC 2.0, protocol revisions 2025-06-18 and 2025-03-26). Tools: `list_tickets`, `get_ticket`, `search_knowledge_base`, `list_canned_responses`, `add_internal_note`, `update_ticket` and, only when an admin allows it, `reply_to_customer`. Tools respect ticket visibility, department scoping, the ticket permission checks and roles and permissions, and write through `TicketService` like the agent UI; replies and notes made this way carry `metadata.source = "mcp"`. Off by default: until an admin turns it on (Admin > Settings > MCP server: `mcp_enabled`, `mcp_allow_customer_replies` off, `mcp_allow_ticket_updates` on; config fallback `ESCALATED["MCP"]`), the endpoint and the new agent URLs answer 404. It does not need `API_ENABLED`. See docs/mcp.md.
- **"Connect an AI assistant" agent page** (`GET {prefix}/agent/ai-assistants/`, `escalated.agent.mcp.*`): creates a token (kind `mcp`, ability `agent`, named `MCP: <name>`) shown once, lists the agent's connections with last-used times and revokes them. Its URL is shared to agents as `escalated.mcp_connect_url` while MCP is on. The admin settings page gets a `setting_pages` prop linking to Admin > Settings > MCP server.
- **`ApiToken.kind`** (migration `0041_api_token_kind`, additive, nullable). `ApiToken.create_token()` takes an optional `kind`.
- **Agent reply by email, off by default** (`ESCALATED["AGENT_REPLIES"] = {"ENABLED": True}`, `ESCALATED_AGENT_EMAIL_REPLIES`, or Admin > Settings). Staff answer a ticket notification from their own mailbox: each staff copy carries a Reply-To signed for that person (`reply+{ticket}.a{user}.{mac16}@domain`), and a reply to it posts on the ticket as them, or as an internal note when its first line is `#note`. The From address must be the user's own, the user must still be staff with access to the ticket, and sender authentication (DMARC, or aligned SPF and DKIM) must pass: SES receipt verdicts count, and an `Authentication-Results` header counts only from an authserv-id listed in `TRUSTED_AUTHSERV_IDS`. Rejected replies are kept with status `rejected` and the agent is told at their stored address, at most three times an hour. Quoted history is cut from agent replies. docs/agent-email-replies.md has the details.
- `ESCALATED["REOPEN_ON_REPLY"]` (`REQUESTER`, `AGENT`: `always`, `resolved_only` or `never`) and `ESCALATED["STRIP_QUOTED_REQUESTER_REPLIES"]`, also on the Settings page. The defaults keep today's behaviour: requester replies reopen a resolved or closed ticket, and requester replies are saved whole.
- The admin Settings page gets these options in `supported_settings` and an `agent_replies_notice` prop, which explains that `EMAIL_INBOUND_SECRET` must be set before agent replies can be turned on.

### Changed
- Staff API tokens of kind `mcp` are refused (403) everywhere but the MCP endpoint, including attachment downloads. No existing token has that kind.
- Notifications start with a "Reply above this line" marker while agent replies or requester stripping are on, and then no longer say "Please do not reply directly to this email". With both off, outgoing mail is unchanged.
- `InboundEmail` statuses gain `rejected` and `ignored`. Migration 0042 only updates the field's choices; it runs no SQL.

### Security
- **Django 6.0.0 to 6.0.7 and 6.1.0 can no longer be installed with this package.** They are affected by this year's Django security advisories, fixed in 6.0.8 and 6.1.1. Django 5.2.17 and later 5.2 releases are still supported.

## [0.8.2] - 2026-11-25
### Security
- **The staff API now checks each token's abilities and owner.** Staff routes need a token with the `agent` ability (or `*`), and deleting a ticket needs `admin` (or `*`); abilities are not hierarchical, as in escalated-laravel. The token's owner must still be an agent or admin, and an admin for admin routes. Before, any valid token could use every staff route, including delete.
- **The staff API checks the Bearer token itself.** It no longer depends on the host installing `escalated.api_middleware.AuthenticateApiToken`: without it, the API views answer 401 to a request with no valid token instead of running. The middleware still works if installed. `auth/me` and `auth/profile` also need a valid token (any ability).

## [0.8.1] - 2026-11-25

### Upgrading
- **The cloud -> site webhook (`cloud/webhook/`) is registered only once `HOSTED_SIGNING_SECRET` is set**, as escalated-laravel does. Before, it answered 503 without one. Synced installs that set the secret see no change.

### Added
- **`GUEST_ROUTES_ENABLED`** (default `True`, env `ESCALATED_GUEST_ROUTES`) and **`WIDGET_ENABLED`** (default `True`, env `ESCALATED_WIDGET_ENABLED`): `False` registers none of the guest portal's routes (with the mobile guest API) or none of the widget's routes. The admin's guest-tickets setting still switches the portal at runtime.
- **`CUSTOMER_ROUTE_DECORATORS`** (default `[]`): view decorators, or their dotted paths, wrapped around every customer and customer knowledge-base view. `escalated.permissions.staff_only` limits the portal to agents and admins. See docs/access-control.md#staff-only-installs.
- **Recurring-jobs heartbeat.** `check_sla` records when it ran. While that is missing or more than 15 minutes old, Admin > Settings and the admin reports pages send a `scheduler` prop (`{healthy, last_run_at, message, commands}`) the shared frontend shows as a warning, a warning is logged (`escalated.scheduler`), and `manage.py check --database default` reports `escalated.W003`. The docs gain a "Required: schedule the recurring jobs" section.
- **Setup check.** `python manage.py install` ends by reporting a user model Escalated cannot gate, no admin users, no agents, roles nobody holds while roles & permissions is on, and recurring jobs that are not running.

### Fixed
- **Delayed workflow actions never ran:** nothing called `WorkflowEngine.process_delayed_actions()`. The new `python manage.py process_delayed_actions` command runs the due ones; schedule it every minute (escalated-laravel's `escalated:process-delayed-actions`). It is in the scheduler warning's command list and the docs.
- A custom user model with neither `is_staff` nor `is_superuser` failed on the first staff page with a bare `AttributeError`. It now raises `escalated.permissions.UserModelNotSupported`, which names the model and how to fix it, and `manage.py check` warns about it (`escalated.W004`).

## [0.8.0] - 2026-11-07

### Upgrading
- **Django 5.2.17 or newer is now required** (was 4.2). This is a minor release (0.8.0) because it drops Django 4.2, 5.0 and 5.1: a host on one of those must upgrade Django to 5.2.17 or newer (or 6.0.8+) first; until then pip keeps it on 0.7.x. Django 4.2, 5.0 and 5.1 are past end of life and get no security fixes; 5.2.17 and 6.0.8 are the first releases clear of the August 2026 advisories (GHSA-wvqv-fj8w-qmhm and others). CI now runs Django 5.2, 6.0 and 6.1 (6.x on Python 3.12+).

### Security
- **Raised the other dependency floors past known advisories:** `cryptography>=50.0.0` (GHSA-g6cj-pr64-35w5, GHSA-jwv3-5hgf-82ww, GHSA-537c-gmf6-5ccf), `Authlib>=1.9.1` (GHSA-8m4g-j4wp-wgcg, GHSA-c73q-w75p-j82v), `PyJWT>=2.15.0` (GHSA-pxh4-856f-4h89, GHSA-42vr-xj54-vc7v), `requests>=2.33.0` (GHSA-gc5v-m9x4-r6x2) and `signxml>=4.0.4` (GHSA-6vx8-pcwv-xhf4). Hosts on current releases see no change.

## [0.7.15] - 2026-11-05

### Upgrading
- **The REST API no longer repeats the route prefix.** `API_PREFIX` is relative to where `escalated.urls` is included, and its default is now `"api/v1"`: for `path("support/", include("escalated.urls"))` the API is at `/support/api/v1/...`, as escalated-laravel serves it. The old default (`"support/api/v1"`) put it at `/support/support/api/v1/...`. If you have not set `ESCALATED["API_PREFIX"]`, the doubled path still answers as a deprecated alias for this release (same views, same auth) and will be removed in the next one; move API clients, mobile apps and tokens' base URLs to `/support/api/v1/`. `reverse()` and the install summary give the new path. An `API_PREFIX` you set yourself is mounted where it always was and gets no alias; if you set it to `"support/api/v1"`, change it to `"api/v1"` to drop the doubled segment.
- **SDK plugin URLs no longer repeat the route prefix.** Plugin pages, endpoints and webhooks are now at `{include}/admin/plugins/...`, `{include}/api/plugins/...` and `{include}/webhooks/plugins/...` (for `path("support/", include("escalated.urls"))`: `/support/admin/plugins/...`), as documented and as escalated-laravel serves them. They were at `/support/support/...`. Update any webhook URL you registered with a third party at the doubled path.
- **New migration `0039_agent_panel_data`:** `tickets.last_customer_activity_at` and the `ticket_reads`, `customer_presence` and `notifications` tables. Run `python manage.py migrate`. Existing tickets get no activity, so none of them turn unread.
- **Assigning a ticket to yourself no longer emails you** (and creates no in-app notification). The `ticket.assigned` webhook is unchanged.
- **Agents get in-app notifications** (`ESCALATED["AGENT_NOTIFICATIONS"] = False` turns them off). A `ticket_reply` notification is sent only for customer-side replies; other agents' replies are not in the feed.
- **Optional: embed the admin in your own admin panel (off by default; no change unless configured).** With no `ESCALATED["EMBED"]` setting every URL, page, shared prop, template, header and gate is unchanged; a test compares the whole URL table (paths, names, views and Escalated's guards) with the one from before this change. See docs/embedding-admin.md.

### Fixed
- SDK plugin page, endpoint and webhook URLs were doubled to `/support/support/...` when the admin was not embedded.
- The newsletter admin redirected to hard-coded `/admin/newsletters/...` paths after saving, deleting or importing, ignoring where `escalated.urls` is included; it now redirects to its named URLs.

### Added
- **@mention notifications**, as escalated-laravel: an agent mentioned in an agent's reply or internal note (`@{Full Name}` or `@name`, matched to staff by full name, username or email) gets a `Mention` row, a `mention` notification in the feed and an email (`escalated/emails/mention.html`, while `email` is in `NOTIFICATION_CHANNELS`). The composer's mention picker searches agents at `admin/agents/search/` (`escalated.admin.agents.search`, admin gate, `ticket.view`). `MentionService.search_agents` now lists staff only.
- **Agent panel data** (ADR 2026-11-05-agent-panel-data, see docs/agent-panel.md): `escalated.agent.status` (PUT/POST) for every agent, stored in `AgentProfile.chat_status` with `agent/chat/status/` kept as an alias (it now also answers `agent_status`), and the shared `escalated.agent_status` / `agent_statuses`; `escalated.agent.kb.search`; per-agent unread markers (`is_unread`, `inbox.unread`, `escalated.agent.tickets.read` / `.unread`, bulk `mark_read` / `mark_unread`, opening a ticket marks it read); customer online status on agent pages only (`requester_online`, `requester_last_seen_at`, `ESCALATED["PRESENCE_ONLINE_WINDOW_SECONDS"]`); the notifications feed (`ticket_assigned`, `ticket_reply`, `sla_warning`, `sla_breached`, `chat_transferred`, three routes, shared `escalated.notifications.unread_count`, redaction, `notification.created` on `escalated.agents.{id}` while broadcasting is on).
- **Embedding the admin in your own admin panel** (optional; ADR 2026-11-05-embeddable-admin). `ESCALATED["EMBED"]` (`ENABLED`, `MODE`, `PREFIX`, `MIDDLEWARE`, `REPLACE_ADMIN_GATE`, `LAYOUT`, `ROOT_VIEW`, `FRAME_ANCESTORS`; env `ESCALATED_EMBED`, `ESCALATED_EMBED_MODE`, `ESCALATED_EMBED_PREFIX`, `ESCALATED_EMBED_FRAME_ANCESTORS`), or `escalated.embed.embed_admin(...)` to build it, with `escalated.embed_urls` included at the site root:
  - the admin URLs (admin screens, plugin admin, API tokens, import, settings) and SDK plugin admin pages move from `{ROUTE_PREFIX}/admin/` under the host's `PREFIX`, through the host's view decorators (`MIDDLEWARE`), with the same URL names, so the `ziggy` route table follows; the old URLs answer 404. Escalated's admin gate stays unless `REPLACE_ADMIN_GATE` is set (which needs `MIDDLEWARE`); two-factor and route permissions always apply. Agent, customer, guest, widget, API, SSO, two-factor and newsletter URLs do not move;
  - every Inertia page shares `escalated.embed` (`enabled` on embedded pages only, `mode`, `layout`, `route`, `base_url`, `allowed_origins`) and `escalated.navigation`, the admin menu filtered by the admin gate, feature switches and route permissions, with plugin admin items; `escalated.embed.admin_navigation(user, request)` and `{% escalated_admin_navigation %}` (`{% load escalated_embed %}`) return the same for templates;
  - `ROOT_VIEW` renders embedded pages in the host's own template;
  - iframe mode sends `Content-Security-Policy: frame-ancestors 'self' <origins>` and drops `X-Frame-Options` on embedded responses only; `escalated.middleware.EscalatedEmbedMiddleware`, first in `MIDDLEWARE`, re-applies it after every other middleware. System checks `escalated.W001` (admin not mounted) and `escalated.W002` (iframe mode without that middleware first).

## [0.7.14] - 2026-11-04

### Upgrading
- **The agent ticket pages send the agent panel's optional `inbox` and `queue` props** (shared frontend `docs/agent-panel.md`). Each page view runs a few extra count queries (3 counts, 5 built-in views, 4 stats and one per saved view, up to 50 views), cached in Django's cache per agent and queue for `ESCALATED["AGENT_INBOX_CACHE_SECONDS"]` (default 10; 0 turns the cache off), so counts can lag a change by that long. Older frontends ignore the props.
- **The agent ticket list now leaves snoozed tickets out**, as escalated-laravel's list does, so the list and the counts that label it agree. `snoozed=1` lists only snoozed tickets and `include_snoozed=1` lists both.
- **`agents` on `Escalated/Agent/TicketShow` is now `[{ id, name }]` of the agents and admins the ticket can be assigned to.** It used to list every member of an active department (with `email`), left out admins who are in no department, and ignored department visibility and account scoping. It now holds active department members plus `is_staff` / superuser users, the first 500 by id, keeping only those who may see the ticket. `email` is no longer sent; the shared frontend does not read it.
- **A ticket's `last_reply_at` and `last_reply_author` now come from its latest public reply.** They used to include internal notes, so a list (the customer's too) could show a note's time and author. Internal notes are never used.

### Added
- **`inbox` on `Escalated/Agent/TicketIndex` and `Escalated/Agent/TicketShow`** (not in cloud mode, where tickets are not stored locally): `{ counts: { mine, unassigned, all }, views: [{ id, name, count, filters }], stats: { open, urgent, sla_at_risk, resolved_today } }`. Every number is a count through the ticket list's own filters and the ticket visibility scope (department visibility, account scoping), so it is what the agent sees by opening that list.
  - `counts` and view counts are of unresolved (not resolved or closed), unsnoozed tickets, unless a view's filters name a status.
  - `views` are the built-in views `urgent` (`priority=urgent&open=1`), `sla_at_risk` (`sla_at_risk=1`), `waiting_on_me` (assigned to the agent, `status=waiting_on_agent`), `waiting_on_customer` (assigned to the agent, `status=waiting_on_customer`) and `recently_updated` (`open=1&updated_within_hours=24&sort_by=updated_at`), then the agent's own and shared saved views (`SavedView`), by position.
  - `stats` are for the current queue: the queue's filters plus `status=open`; `priority=urgent` (unresolved); `sla_at_risk=1`; `status=resolved&resolved_today=1`.
- **`queue` on both pages:** `{ key, title }`, with `key` `mine` (`assigned_to=<agent>`, or `assigned=me` / `assigned_to=me`), `unassigned` (`unassigned=1`), `all`, or `view:<id>` for a view picked with `view=<id>` or by sending exactly its filters. An unknown view id, or another agent's private view, selects nothing. The ticket page gets the queue last opened in the list (kept in the session), or `all`.
- New agent ticket list filters, under the names the shared frontend sends: `assigned_to`, `unassigned`, `department_id`, `sla_breached`, `sla_at_risk=1` (unresolved, with an SLA breached or a first response still unsent or resolution due within 60 minutes), `resolved_today=1` (resolved since the start of today), `open=1` (not resolved or closed), `updated_within_hours=<1..8760>`, `view=<id>`, and `sort_by` (`created_at`, `updated_at`, `priority`) with `sort_dir`. The list's own `assigned`, `department`, `tag` and `sort` keep working. A malformed value, or half of the `account_type`/`account_id` pair on either ticket list (accounts enabled), sends a page visit (Inertia or browser) back to the referring page (else the list) with the field errors in the next page's `errors` prop (session key `escalated_errors`, read by the next page rendered), as escalated-laravel's `$request->validate()` does; a JSON client (`Accept: application/json`, no `X-Inertia`) gets a 422 with `message` and `errors`. A raw 422 is what the Inertia client shows as an error modal.
- `latest_reply` (`{ id, body, created_at }`) on agent list rows: the latest public reply, never an internal note, for the list's one-line preview.
- **`requester_tickets` on the agent ticket page's `ticket`:** the requester's five most recent other tickets (`id`, `reference`, `subject`, `status`, `created_at`, `updated_at`), newest first, matched as `requester_ticket_count` is (the requester, or a guest's email) and through the ticket visibility scope. `[]` when the ticket has no known requester. The agent panel lists them as previous conversations. `related_tickets` is unchanged and still means linked tickets.
- **Agents can snooze and unsnooze from the agent panel:** `POST {prefix}/agent/tickets/{ticket}/snooze/` (`snoozed_until`, required, a date strictly in the future; otherwise 422 with field errors) and `POST {prefix}/agent/tickets/{ticket}/unsnooze/`, URL names `agent_ticket_snooze` / `agent_ticket_unsnooze`, served to the frontend as `escalated.agent.tickets.snooze` / `escalated.agent.tickets.unsnooze`. They behave as the admin snooze does (the ticket's status is kept in `status_before_snooze` and restored on unsnooze), need the agent gate and a ticket update, answer 404 for a ticket outside the agent's visibility, and need `ticket.edit` when roles and permissions are on, as the admin routes do. Both redirect back to the ticket.
- The vendored frontend page manifest (`tests/fixtures/escalated-pages.json`) is refreshed to `@escalated-dev/escalated` 0.12.7, which declares `agents` on `Escalated/Agent/TicketShow`.
- The queue and built-in view names go through `gettext`; their translations belong in the central `escalated-locale` catalogues.

### Not sent
- `is_unread` and `requester_online`: Escalated tracks no per-agent read state or customer presence, so the list rows carry neither. Live chat tickets are still marked through `is_live_chat`.

### Changed
- The bundled widget is now `@escalated-dev/escalated` 0.12.8. The widget's source did not change in 0.12.8; the bundle is rebuilt with Vue 3.5.44, so it behaves as before.

## [0.7.13] - 2026-10-30

### Upgrading
- **An Inertia visit to an Escalated route that ends in 403, 404, 419, 429, 500 or 503 now gets the shared `Escalated/Error` page** (props `status` and a generic `message`, as Rails and Laravel send them) instead of Django's or the view's own error body, which the Inertia client could only show in a modal. `EscalatedInertiaShareMiddleware` does it, so installs that already list it need no change; installs that do not list it keep the old behaviour. Full page loads, JSON requests (no `X-Inertia`), responses that are already Inertia pages, unmatched URLs and the host's own routes are untouched. A view's or exception's own message never reaches the page (a refused CSRF check is a 403 here, as Django answers it). While `DEBUG` is on, a 500 is left to Django's technical page. Off while `UI_ENABLED` is false.
- **No more hand-mapped `window.route` shim.** Hosts that mapped Escalated's names themselves can delete the shim and add `{% escalated_route_helper %}`; if you keep it, it still wins (the helper only installs when `window.route` is not already a function), and a `ziggy` prop you share is merged over Escalated's name by name.
- **Ticket URLs accept the ticket reference** as well as the id (`/support/agent/tickets/ESC-A1B2C3/`), since the shared pages link tickets by reference. An unknown reference is a 404. Views still receive the ticket's id.
- **The admin form views take the verbs the shared pages send**: `PUT`/`PATCH` on the edit/update paths (departments, SLA policies, escalation rules, tags, canned responses, macros, statuses, business hours, roles, custom fields, KB articles and categories, capacity, webhooks, automations, custom objects and records, saved views, agent ticket update) and `DELETE` on their delete paths (plus ticket links and plugins). Before, a `PUT` rendered the edit page and saved nothing and a `DELETE` was refused. They are handled exactly as the `POST` they already accepted, which keeps working.

### Added
- **Built-in `route()` table.** Every Escalated page now carries a `ziggy` Inertia prop (`{url, port, defaults, routes: {name: {uri, methods}}, location}`) mapping the names the shared frontend calls (`escalated.agent.tickets.show`, `escalated.admin.departments.update`, ...) to this package's real paths, reversed from `escalated.urls` so they follow your `include()` prefix. `{% load escalated_routes %}{% escalated_route_helper %}` in the Inertia layout installs a matching `window.route()` unless one exists. Names the frontend calls that this backend has no feature for: `escalated.agent.tickets.snooze`, `escalated.agent.tickets.unsnooze`, `escalated.admin.workflows.logs`.
- `ESCALATED["ROUTES"]` overrides single names (a path, `{"uri", "methods"}`, or `None` to drop one). `login` defaults to `settings.LOGIN_URL`.

## [0.7.12] - 2026-10-30

### Upgrading
- **Plugin `ctx.tickets.create`, `ctx.tickets.update` and `ctx.replies.create` now go through `TicketService`** (plugin contract, The plugin context), so a plugin's ticket or reply behaves like one written over the API. Before, they wrote the models directly and no signal fired. Now a new ticket (`TicketService.create_for_system`, written like a guest or widget ticket) gets the default priority and type, the default SLA and the created activity, and `ticket_created` reaches workflows, webhooks, notifications and plugins; a `status` on create or update is a status change (activity, `ticket_status_changed` and the resolved/closed/reopened/escalated signals); subject, description, metadata, type, priority and department changes are logged and announced (`ticket.updated`, `ticket.priority_changed`, `ticket.department_changed`); a reply or note goes through `TicketService.reply`, so it is logged, announced (`reply.created` / `note.created`) and moves the status like an API reply. The author and causer is the signed-in user of the request the plugin is serving, or nobody. While a plugin action is being delivered, the same action raised by a plugin's own write (or `ctx.emit`) is not delivered to plugins again, and nesting stops at three, so a `ticket.created` handler that opens a ticket no longer triggers itself; webhooks and workflows still see every event.

## [0.7.11] - 2026-10-30

### Upgrading
- **`ctx.replies.create`, `ctx.tickets.create`, `ctx.tickets.update`, `ctx.contacts.create` and `ctx.tags.create` only accept the plugin contract's fields** (plugin contract, The plugin context). They passed the plugin's data straight to `objects.create(**data)` / `setattr`, so a plugin could set a reply's author or flags, a ticket's requester, assignee or SLA fields, or create a host user with `is_superuser`/`is_staff`. Any other key is now a `ValueError` naming it. Replies: `ticket_id` (an existing ticket), `body`, `is_internal` (true makes a note); the author is the acting user, or nobody. Tickets: `subject`/`title`, `body`/`description`, `priority`, `status`, `department_id`, `ticket_type`, `metadata`, and on create `channel` (default `api`) and `contact_id` or `requester_email`/`requester_name` (a contact, found or created, also set as the guest name and email); never a requester, assignee, reference or SLA field. Unknown choices, departments and contacts are errors. Contacts: `name`, `email` (the user's username is the email when the user model has one, and `name` goes to `name` or `first_name`). Tags: `name`, `slug` (from the name when absent), `color`. Plugins that sent other keys must drop them.

## [0.7.10] - 2026-10-30

### Upgrading
- **Single sign-on is an install-level switch, off by default**
  (`ESCALATED["ACCESS"]["sso"]`, env `ESCALATED_SSO`; ADR
  2026-10-29-configurable-access-features). Nothing ever signed anyone in
  through SSO, so off is how every install already behaved; while it is off
  Admin > Settings > SSO and every `/support/sso/*` route answer 404. To turn
  it on: `python manage.py migrate escalated` (0038), give the IdP the
  endpoints from the SSO page, make sure a SAML install has the IdP
  certificate, decide on `ESCALATED["SSO"]["create_users"]` and
  `["sync_roles"]`, then set the switch. See `docs/access-control.md`.
- `escalated.services.sso_service.SsoService` is rewritten on `signxml`,
  `Authlib` and `PyJWT` (new dependencies): `validate_saml_assertion` and
  `validate_jwt_token` are replaced by `validate_saml_response` and
  `validate_jwt`, which check far more (see below). The SSO settings page now
  validates the fields each provider needs and lists the endpoints for the IdP.
- **Two-factor authentication is now an install-level switch, off by default**
  (`ESCALATED["ACCESS"]["two_factor"]`, env `ESCALATED_TWO_FACTOR`; ADR
  2026-10-29-configurable-access-features). Nothing ever asked for the code, so
  off is how every install already behaved; while it is off the enrolment
  screen answers 404. Run `python manage.py migrate escalated` (0037 adds
  `last_used_step` and stores the secret and recovery codes sealed), then set
  the switch. Users who enrolled before are challenged from their next visit.
  Set `ESCALATED_TWO_FACTOR_REQUIRED=true` (or the setting) only after telling
  staff. See `docs/access-control.md`.
- The enrolment endpoints (`admin/settings/two-factor/setup|confirm|disable/`)
  now answer the shared page with a redirect and flash, and JSON to API
  clients (`Accept: application/json`), as escalated-laravel does; they were
  JSON only, and admin only.
- New dependency: `pyotp` (TOTP); the hand-rolled HMAC is gone.
- **Roles & permissions is now an install-level switch, off by default**
  (`ESCALATED["ACCESS"]["roles_permissions"]`, env
  `ESCALATED_ROLES_PERMISSIONS`; ADR 2026-10-29-configurable-access-features).
  Roles were stored but only the newsletter screens checked them, so off is how
  almost every install already behaved. While it is off the roles screens
  (`/support/admin/roles/*`) answer 404, and the newsletter screens and plugin
  item `permission`s no longer check roles (the admin check decides). Installs
  that relied on those must turn the switch on. To enforce roles: run
  `python manage.py seed_permissions`, give every staff user a role
  (`python manage.py assign_role you@example.com admin`), then turn the switch
  on. An admin without a role is refused everywhere but their own two-factor
  screen. See `docs/access-control.md`.
- The shared `escalated.permissions` prop is `['*']` for staff while the switch
  is off, and `escalated.features` carries `roles_permissions`, `two_factor`
  and `sso`.
- With SDK plugins on (`ESCALATED['SDK_ENABLED']`), run
  `python manage.py escalated_plugin_cron` every minute (cron, Celery Beat,
  django-crontab) so SDK plugins' `cron` schedules run. Without it they never
  run; nothing else changes.
- Run `python manage.py migrate escalated`. The `knowledge_base_public`
  setting now defaults **on**, as in escalated-laravel, so a new install
  serves its knowledge base (customer pages and widget articles) to guests.
  Migration `0036_knowledge_base_public_default_on` keeps existing installs
  as they were: if the install already has Escalated data (any ticket,
  department, article, article category or chat session, or `0001_initial`
  applied more than an hour earlier) and no stored `knowledge_base_public`,
  it stores `0`, so the knowledge base stays private. A value an admin already
  saved is left alone. To open the knowledge base to guests afterwards, turn
  on "public knowledge base" in the admin Settings page.
- **Plugin UI extensions are shared as `escalated.plugins`** (`menuItems`,
  `pageComponents`, `dashboardWidgets`), the shape the shared frontend reads.
  Before, nothing was shared, so plugin menus, widgets and slots never
  appeared, and `EscalatedInertiaShareMiddleware` called inertia-django's
  `share()` with positional arguments, which it refuses. Admin menu items go
  to admins only, items whose permission the viewer lacks are left out, and
  SDK plugins' `widgets` and `components` are included. `{}` when there is
  nothing to show.
- **Plugins receive the canonical domain events.** `ticket.created`,
  `reply.created`, `note.created`, `ticket.status_changed` and the rest of
  the event vocabulary go, once the change commits, to Python plugins
  (`add_action("ticket.created", lambda payload: ...)`) and SDK plugins, with
  the plugin contract's payload: the ticket flat and under `ticket`, plus the
  event's extras; replies flat plus `reply` and `ticket`. SDK plugins used to
  get only ten of them, with `ticket_id` instead of the ticket. The Python hook
  names (`ticket_created`, ...) still fire for Python plugins. A failing
  plugin is logged and never fails the change.
- **`ctx.tickets.query` and `ctx.replies.query` only accept the plugin
  contract's filter keys.** Tickets: `id`, `reference`, `status`, `priority`,
  `channel`, `ticket_type`, `department_id`, `requester_id`, `contact_id`,
  `assigned_to`. Replies: `ticket_id`, `is_internal`, `type`. Any other key
  (including Django lookups such as `pk__gt` or `assigned_to__email`), or a
  non-scalar value, raises instead of reaching `objects.filter()`. Results are
  capped at 500 rows.

### Added
- **Admin > Users roles picker.** While roles & permissions is on, the users
  screen sends `roles` (`{id, name, slug}`, by name) and each user's role slugs,
  and `PUT C:/Program Files/Git/support/admin/users/<id>/roles/` (`{role_ids: [...]}`, needs `role.manage`) replaces a user's
  roles, as escalated-laravel's `escalated.admin.users.roles`. 404 while the
  switch is off.
- **Sign-in through SSO when switched on**, with the provider chosen in Admin >
  Settings > SSO. SAML checks the assertion signature against the configured
  certificate, Issuer, Audience, Destination/Recipient, validity windows,
  InResponseTo against requests issued in the last 10 minutes, and replay;
  OAuth uses a session-bound state and PKCE; JWT pins the algorithm and
  requires `exp`, `aud` and a single-use `jti`. Users are matched by email,
  created only with `create_users`, and given the asserted role only with
  roles on and `sync_roles`.
- **Two-factor authentication is enforced when switched on.** A staff user
  with a confirmed enrolment must pass `Auth/TwoFactorChallenge`
  (`/support/two-factor/challenge/`; TOTP code or single-use recovery code;
  replayed codes refused; 5 attempts per minute) in their session before any
  admin or agent view; JSON requests get `403 {two_factor_required: true}`.
  Enrolment is open to agents as well as admins. Admins can require enrolment
  (`ESCALATED["TWO_FACTOR"]["REQUIRED"]` or the `two_factor_required`
  setting), and `python manage.py reset_two_factor <user>` clears a lost
  device. Pages get `escalated.two_factor_required`.
- **Roles & permissions are enforced when switched on.** Every admin, agent and
  staff API view needs its permission from the user's Escalated roles as well
  as the admin or agent check (map in `escalated/access.py`; unmapped staff URLs
  are refused and a test checks every one is mapped). Status changes to
  `resolved`/`closed`/`reopened` also need `ticket.close`, bulk actions need
  each action's permission, internal API replies need `reply.create_internal`,
  and API tokens are checked as their owner. Failing answers 403.
- `python manage.py assign_role <user> <role>`.
- **SDK plugin cron schedules run.** `python manage.py escalated_plugin_cron`
  (every minute; `--at` picks the minute) sends `cron {plugin, schedule}` to
  the plugin runtime for each schedule in a plugin's manifest `cronSchedules`
  that is due that minute: five-field expressions in UTC (or `@hourly`,
  `@daily`, ...). Each runs as no user within 30 s; a failing schedule is
  logged and never stops the others, and one that cannot be read is logged
  and skipped. As with actions, every SDK plugin the runtime loaded takes part.
- **SDK widget badges.** An SDK widget with a `badge` function (manifest
  `hasBadge: true`) carries `badge` in `escalated.plugins.dashboardWidgets`:
  the plugin's answer to `badge {plugin, component}`, asked as the viewer
  (`ctx.currentUser` is the signed-in user during that call) within 5 s; a
  number or a string, `null` when it fails. Widgets without one carry no
  `badge` key.

### Changed
- `knowledge_base_public` defaults on for new installs (was off), and the
  admin Settings page shows it on when nothing is stored.

### Security
- Plugin ticket and reply queries passed the filter to `objects.filter()`, so
  an SDK plugin could filter on any field or follow relations (such as the
  assignee's password hash). Keys are now whitelisted.
- `ctx.emit` drops hook names that would impersonate a canonical event, a
  legacy alias of one, or a plugin lifecycle action.

## [0.7.9] - 2026-10-28

### Upgrading
- Clients of `POST widget/chat/start/` that checked for `200`, or for `400` on
  bad input, should accept `201` and `422`. The answer keeps every field it had
  (`session_id` included), so code reading those fields needs no change.
- Run `python manage.py migrate escalated`: migration `0035_chat_token_expiry`
  adds a nullable `ChatSession.customer_token_expires_at`. Chats already in
  progress keep working: the next widget request with their token stores the
  token's hash in place of the plain value and gives it a full lifetime.
- Widget chat tokens now expire `ESCALATED["GUEST_ACCESS"]["TTL_MINUTES"]`
  after the chat starts (default 1440, clamped to 5 minutes .. 7 days), as in
  escalated-laravel. After that every chat route answers 404 and the visitor
  starts a new chat.
- `ChatSession.customer_session_id` now holds the token's SHA-256. Code that
  started a chat through `ChatSessionService.start_chat` reads the token once
  from `session.visitor_token`. Agent chat payloads no longer carry the
  visitor's token.

### Added
- **Mobile guest ticket routes.** With `API_ENABLED`, the REST API now serves
  `POST <API_PREFIX>/mobile/guest/tickets`,
  `GET <API_PREFIX>/mobile/guest/tickets/<grant>` and
  `POST <API_PREFIX>/mobile/guest/tickets/<grant>/replies` beside the existing
  mobile `verification` and `lookup`, per the shared contract
  (escalated-developer-context `domain-model/mobile-guest-api.md`). They reuse
  the emailed codes, expiring grants, guest identity policy, attachment links
  and per-IP guest budgets of the browser and widget routes, so a grant from
  any surface opens the others; a bad or expired grant is a 404. See
  docs/guest-access.md.
- **`GUEST_RATE_LIMIT["REQUESTS_PER_MINUTE"]`** (default 60): every mobile
  guest request counts against it, on top of the ticket or reply bucket.

### Changed
- **The older `POST widget/chat/start/` (trailing slash) now answers exactly
  like the widget's `POST widget/chat/start`**, as escalated-laravel does: it
  is served by the same view and returns `201` with `id` and `session_id`
  (both the chat token), `expires_at`, `ticket_reference`, `status`,
  `queue_position`, `agent_name`, `agent` and `messages`. Validation failures
  and a bad verification code are now `422` with list-valued `errors` (were
  `400` with string values).
- Guest answers now send `Cache-Control: private, no-store` (was
  `no-store, private`; same meaning). The five mobile guest routes send it and
  `Referrer-Policy: no-referrer` on every answer, errors included.

### Security
- **Widget chat tokens are stored hashed and expire.** The token returned by
  `chat/start` (`id`, `session_id`) was stored in plain text and never expired.
  Only its SHA-256 is stored now, the start answers carry `expires_at`, and an
  unknown or expired token is a 404 on `chat/<token>/...` and on the older
  body-`session_id` routes. The guest's websocket chat check uses the same
  lookup.

## [0.7.8] - 2026-10-22

### Added
- **`escalated.middleware.EscalatedCsrfMiddleware`.** The shared pages send
  the CSRF token as `X-XSRF-TOKEN` (Inertia visits, read from an `XSRF-TOKEN`
  cookie) or `X-CSRF-TOKEN` (`fetch` calls such as the chat bar, reply
  composer and saved views, read from a `csrf-token` meta tag). Django's
  `CsrfViewMiddleware` reads only `X-CSRFToken` by default, so on a default
  host every such POST was refused with 403; setting
  `CSRF_HEADER_NAME`/`CSRF_COOKIE_NAME` the inertia-django way fixed Inertia
  visits but still refused the `fetch` calls. The new middleware accepts
  either header in place of `CSRF_HEADER_NAME` (only when that header is
  absent) and sets a JavaScript-readable `XSRF-TOKEN` cookie; a missing or
  wrong token is still refused. It is opt-in. Upgrade: add it to
  `MIDDLEWARE` directly after `django.middleware.csrf.CsrfViewMiddleware`,
  and add `<meta name="csrf-token" content="{{ csrf_token }}">` to your
  `INERTIA_LAYOUT` template (see the README's CSRF section).

## [0.7.7] - 2026-10-22

### Fixed
- **Chat transfer reads `department_id`.** `POST
  /agent/chat/<id>/transfer/` took only `agent_id`, so the shared ticket
  view's Transfer menu (which offers departments and posts
  `{"department_id"}`) was refused with 400. It now reads `agent_id` and/or
  `department_id`, as escalated-laravel does: a department takes the ticket,
  and without an agent the chat goes back to the queue (unassigned, waiting)
  and routing runs again for that department. The older `{"type", "id"}` body
  is read too, and `agent_id` alone behaves as before. An unknown department
  is a 404. `chat.transferred` now carries `to_department_id`, and the
  `chat_transferred` signal sends a `to_department` keyword (receivers taking
  `**kwargs` are unaffected).

## [0.7.6] - 2026-10-22

### Added
- The basic report sub-screens, at escalated-laravel's paths: `Admin/Reports/AgentMetrics`
  (`admin/reports/agents/`), `Admin/Reports/SlaReport` (`admin/reports/sla/`) and
  `Admin/Reports/CsatReport` (`admin/reports/csat/`), with the props its
  `Admin\ReportController` passes: per-agent tickets, resolved and average
  first response and resolution hours; SLA compliance overall and per active
  policy with the latest 100 breaches; and the CSAT average, response rate,
  per-agent ratings and daily averages. They read `days` (default 30).
- `tests/test_page_name_parity.py` keeps a `NOT_YET_RENDERED` ledger of the
  shipped pages this package does not render yet.
- The customer knowledge base pages, as escalated-laravel's
  `Customer/KnowledgeBaseController`: `Customer/KnowledgeBase/Index` at `kb/`
  (published articles, newest first, 15 a page, `search` and `category`
  filters, root categories with their published article counts) and
  `Customer/KnowledgeBase/Article` at `kb/<slug>/` (counts the view, up to five
  related articles), with helpful / not helpful feedback posted to
  `kb/<slug>/feedback/` (404 when feedback is off). The knowledge base answers
  404 when `knowledge_base_enabled` is off and 403 to visitors who are not
  signed in unless `knowledge_base_public` is on. Articles shown to readers
  leave out the author.
- `Admin/Reports/AgentDetail` at `admin/reports/agent/<id>/detail/`
  (`admin_reports_agent_detail`), admins only, with the props the shared page
  declares: `period_days`, `agent {id, name, email}`, `total_tickets`,
  `resolved_tickets`, `avg_frt`, `avg_resolution`, `csat_score` (null without
  ratings), `response_percentiles {p50..p99}`, `productivity` (per day
  `{label, value, values: [public replies, resolved]}`), `workload` (tickets
  created per day), `csat_breakdown` (`N stars` counts), and `prev_*` for the
  same number of days before. It reads `days` (default 30).

### Fixed
- **The reports overview and dashboard show figures.** `Admin/Reports` was sent
  `stats`, `by_department` and `csat.breakdown` keyed 1..5, and
  `Admin/Reports/Dashboard` was sent `ticket_volume` and `{status, count}` /
  `{priority, count}` rows; the shared screens read none of those, so both
  rendered zeroes and empty charts. They now carry escalated-laravel's
  `Admin\ReportController` props and read `days` (default 30): the overview
  sends `period_days`, `total_tickets`, `resolved_tickets`,
  `avg_first_response_hours`, `sla_breach_count`, `by_status` / `by_priority`
  maps and `csat {average, total, breakdown}`; the dashboard sends
  `period_days`, `volume`, `by_status`, `by_priority` (`{label, value}` rows),
  `avg_response_hours`, `avg_resolution_hours` (from `first_response_at` and
  `resolved_at`), `sla_compliance` (from the breach flags), `csat_average`
  and `agent_performance`. `ReportingService` itself is unchanged.

## [0.7.5] - 2026-10-22

### Upgrading
- Retention settings default to `never`, so `purge_expired_data` removes
  nothing new until an admin chooses a period. When one is set, closed tickets
  past it are deleted permanently (no soft delete in this package) with their
  replies, attachments and stored files; schedule the command daily.
- A CSAT or guest-policy save with an invalid value is now rejected instead of
  being coerced to a default.
- Run the migrations (`0034_import_job_user` adds a nullable `user` column).
- `POST admin/import/<id>/run/` now queues the run instead of running it inside
  the request. `admin/import/create/` shows the Index screen.
- Saving a webhook with the secret field left blank (or not sent) now keeps
  the stored secret, because the form no longer receives it. Send
  `clear_secret: true` to remove it. The webhook pages read `has_secret`
  instead of `secret`.
- The SSO settings page posts the mask (`********`) back for a secret the
  admin did not change, and it is ignored; any other value replaces the stored
  secret, as before. The older `abc*****` mask is still recognised, here and on
  the general Settings page.

### Added
- Admin Settings sub-pages render the shared `Escalated/Admin/Settings/*`
  screens with escalated-laravel's props and validation:
  - `DataRetention` (`admin/settings/data-retention/`): retention for closed
    tickets, attachments and audit logs, the GDPR flag, and a purge preview.
  - `DatabaseConnection` (`admin/settings/database/`): read-only status of
    every `settings.DATABASES` alias (reachable, migrated, ticket count),
    marking the one `ESCALATED["DATABASE"]` routes to. Switching is refused;
    `admin/settings/database/test/` probes one alias as JSON.
  - `EmailSettings` (`admin/settings/email/`): the email channel's addresses
    and default reply address (`email_addresses`, `default_reply_address`
    settings; stored only).
- `purge_expired_data` applies the Data Retention settings.
- The admin Import wizard, on escalated-laravel's paths and props:
  `Admin/Import/Index` (`admin/import/`), `Connect`
  (`admin/import/<platform>/connect/`, with `POST .../test-connection/`
  answering `{success[, error]}`), `Mapping` (`.../mapping/`), `Review`
  (`POST .../review/`, which writes nothing), `start` (`POST .../start/`) and
  `Progress` (`admin/import/progress/<id>/`, polled through
  `admin/import/status/<id>/`, with `POST admin/import/{pause,resume,cancel}/<id>/`).
  Sources are still the adapters registered on the `import.adapters` filter;
  core ships none. Tested credentials wait in the session, encrypted, until the
  import starts, and are never sent to the browser.
- Imports run in the background: after the starting transaction commits, in a
  thread by default, or through your task queue by registering the
  `import.run_async` action and calling `escalated.services.import_runner.run_job`.
- Import jobs record the admin who started them (`ImportJob.user`).

### Changed
- `CsatSettings` and `PublicTickets` validate their input, redirect back to
  their own page with a success flash (and field errors on a rejected save),
  and `PublicTickets` also accepts PUT. CSAT `csat_delay_hours` is sent as an
  integer. Each sub-page also answers its `admin_settings_<page>_update` name.

### Fixed
- Imports wrote no tickets. Contacts failed on any user model without a `name`
  field, which includes Django's own; every ticket failed on a `requester_id`
  the ticket has no field for; a source timestamp broke the save; and an
  attachment was written to fields the model does not have. Replies then had
  no ticket to attach to.
- An imported ticket's status or priority this package does not know is now
  saved as open / medium, as escalated-laravel does, and a ticket with no
  description takes its subject.
- Import mode now also holds back SLA policy attachment and breach checks,
  escalation rules and automations, as escalated-laravel's ImportContext does.
- The Index, Mapping and Progress screens were sent props the shared pages do
  not read; they now get Laravel's.

### Security
- **Stored secrets are no longer sent to admin pages.** The SSO settings page
  received `sso_jwt_secret` in plain text, and the general Settings page, which
  sends every stored setting, carried the SSO secrets in plain text too; both
  now show `********` (an empty string when unset). The general Settings page
  also showed the first three characters of the Mailgun signing key, Postmark
  inbound token and IMAP password; they are now masked completely. Saving a
  webhook with the secret left blank silently removed the stored signing
  secret; it now keeps it, and the webhook pages get `has_secret` instead of
  `secret`. Import job pages already left credentials out; they are now built
  from an explicit field list with the last 50 errors. 2FA secrets, recovery
  codes and API token hashes were already kept out of every page; a test now
  guards all of these surfaces.

## [0.7.4] - 2026-10-21

### Upgrading
- Run the migrations (`0032_verified_guest_access`) and configure outbound
  email. Use a shared cache across workers for the code budgets.
- Existing permanent guest links (`guest/<guest_token>/`, the widget's old
  `guest_token`) stop working. Guests renew them with the lookup form (email
  code plus ticket reference). `ESCALATED["GUEST_ACCESS"]["LEGACY_TOKENS"] =
  True` keeps the old links working during a transition.
- Clients that do not send `verification_id` and `verification_code` can no
  longer create guest tickets or start widget chats. The widget's create
  responses now carry the grant (with `expires_at`) where they carried the
  permanent token.
- The new URL does not make files already in MEDIA private. Stop your web
  server or CDN from serving `MEDIA_ROOT/escalated/attachments/` publicly; see
  `docs/private-attachments.md`. Links expire, so clients that cached
  attachment URLs must refetch the ticket.
- Webhooks saved under the old names keep receiving those events, now under
  the new names in the delivery's `event` field and `X-Escalated-Event`
  header. Receivers that switch on the event name should accept the new
  names. The edit form shows (and saving stores) the canonical names.
- Stored names are read as aliases, not rewritten: `ticket.replied`,
  `internal_note.added`, `internal_note.created`, `tag.added`,
  `ticket.tagged`, `tag.removed`, `ticket.untagged`, `chat.session_started`
  and `chat.session_ended`. A workflow saved with the `ticket.replied`
  trigger is stored and shown as `reply.created` and keeps firing on replies.

### Added
- Live chat events (ADR 2026-10-21): `chat.started`, `chat.assigned`,
  `chat.transferred`, `chat.message` and `chat.ended` are now sent to
  outbound webhooks and run workflows, and the webhook form and the workflow
  builder offer them. Before this, chat events reached neither. The webhook
  payload is `{"chat": {"session_id", "ticket_id", "status", "agent_id",
  "department_id"}}`, plus `from_agent_id`/`to_agent_id`/`to_department_id`
  (always `null`; transfers are agent to agent) for a transfer,
  `reply_id`/`author_type` (`agent` or `visitor`) for a message and
  `ended_by` (`agent` or `customer`) for an end. It never carries the
  visitor's chat token (`customer_session_id`), the visitor's email or the
  message body. Workflows on chat events run against the chat's ticket. A new
  `chat_assigned` signal is sent when an agent takes a chat (accepted from the
  queue or routed at start). Webhooks and workflows saved under
  `chat.session_started` / `chat.session_ended` receive `chat.started` /
  `chat.ended`. **Upgrade:** run `python manage.py migrate escalated`
  (`0033_workflow_chat_triggers` only updates the trigger choices; no schema
  change).

### Security
- Verified guest access, as in escalated-laravel (`docs/guest-access.md`).
  Guest tickets (browser and widget), widget live chats and ticket lookup now
  need an eight-digit code emailed to the guest (10-minute expiry, five
  guesses, single use; at most 3 codes per mailbox per client IP and 10 per
  mailbox per hour). `POST verification` and `POST lookup` are served under
  `guest/`, `widget/` and `<API_PREFIX>/mobile/guest/`. New tickets get an
  expiring grant (default 24 hours, `GUEST_ACCESS["TTL_MINUTES"]`) whose nonce
  is stored only as a hash, instead of the permanent `guest_token`.
  `/widget/config` sends `guest_verification_required: true` and
  `status_lookup_enabled: true`, and `GET widget/tickets/<reference>` returns
  the ticket's status for a matching `Authorization: Bearer <grant>`.
  `Guest/Create` receives `verification_url` and `lookup_url`, and the guest
  ticket page no longer carries ticket or reply `metadata`, the requester
  record or agent emails.
- Attachments are delivered privately, as in escalated-laravel. Serialized
  attachments (`AttachmentSerializer`, `ApiAttachmentSerializer`) no longer
  carry the file's MEDIA URL. Their `url` is a signed link to the new
  `escalated:attachment_download` view (`<prefix>/attachments/<id>/`), valid
  for `ATTACHMENT_DOWNLOAD_TTL_MINUTES` (default 10). The view checks current
  ticket access: agents and admins who can view the ticket, the requester for
  attachments on the ticket and its public replies, and guests holding a link
  issued by their guest page (bound to the ticket's active guest grant, so
  renewing or revoking the grant revokes them). Internal-note attachments are only served to agents
  and admins. Responses are `Content-Disposition: attachment` with a safe
  filename, `application/octet-stream` except for a few inert types,
  `X-Content-Type-Options: nosniff` and `Cache-Control: private, no-store`.
  API clients send their Escalated bearer token with the download.

### Changed
- Webhooks use the shared event vocabulary (escalated-developer-context ADR
  2026-10-21): internal notes go out as `note.created` (was
  `internal_note.added`) and tag changes as `ticket.tag_added` /
  `ticket.tag_removed` (were `tag.added` / `tag.removed`). The admin Webhooks
  form offers only the canonical names. The names live in
  `escalated/event_names.py`.

## [0.7.3] - 2026-10-20

### Fixed
- Forms on the shared frontend post JSON (Inertia). Views now read a JSON body
  through `escalated.request_data.request_data()`, which falls back to
  `request.POST` for form posts. Saving the admin Settings page no longer
  turns off guest tickets, customer close, inbound email and the powered-by
  badge, and `widget_allowed_origins` can be saved from the UI. A JSON save
  only changes the keys it sends.
- The Settings page receives typed values and `supported_settings`, and saves
  the Support Widget settings (`widget_enabled`, `widget_color`,
  `widget_position`, `widget_greeting`, `widget_departments`), `chat_enabled`
  and the knowledge-base switches.
- Widget, guest-portal and live-chat tickets send `ticket_created`, so they
  get SLA, the created activity, notifications, the `ticket.created` webhook
  and workflows.
- Assign and unassign work on hosts with UUID user keys (activity
  `properties` use `DjangoJSONEncoder`); bulk, macro, workflow and automation
  assign convert user ids with the user model's key field instead of `int()`.
- Customer ticket, admin ticket and agent ticket screens send the props the
  shared pages read: `ticket.replies` (public replies only for customers),
  `ticket.activities`, `ticket.pinned_notes`, `ticket.satisfaction_rating`,
  `cannedResponses`; the canned-responses screen gets `responses`.
- `/widget/config` lists only the `widget_departments` and reads `widget_color`.

### Security
- The widget skips CSRF only for requests from an allowed embedding origin;
  other cross-site and same-origin posts go through the host's
  `CsrfViewMiddleware`.
- Widget article search and articles honour `knowledge_base_enabled` and
  `knowledge_base_public`.
- Widget live chat requires `widget_enabled` and the new `chat_enabled`.

### Changed
- The bundled widget is now `@escalated-dev/escalated` 0.12.3. It keeps its script settings when `embed.js` is placed in the page `<head>`, and Enter no longer picks a stale mention suggestion.
- `widget_enabled` and `chat_enabled` default to off, as in the other hosts.
  Migration `0031` keeps both on for installs that already existed.

## [0.7.2] - 2026-10-19

### Fixed
- The package can be published to PyPI again. It no longer depends on
  `escalated-locale` through a git URL, which PyPI rejects
  (`400 Can't have direct dependency`).
- Translations are bundled: the escalated-locale v0.1.8 gettext catalogues
  ship inside the package at `escalated/_central_locale/locale/`, and
  `get_central_locale_path()` falls back to them when the `escalated_locale`
  package is not installed. `pip install escalated-django[locale]` installs
  the standalone package, which still wins when present.
  `scripts/sync_central_locale.py <tag>` refreshes the bundled copy.

## [0.7.1] - 2026-10-19

### Changed
- The bundled widget is now `@escalated-dev/escalated` 0.12.2. It hides its Check Status tab when `/config` returns `status_lookup_enabled: false`.

### Security
- Removed `GET /widget/tickets/lookup/?reference=&email=`. It returned the
  ticket's `guest_token` to anyone who knew the reference and claimed the
  guest's email address. Behaviour change: the email lookup no longer exists
  (it now answers `404`); guests open their ticket from the link in their
  confirmation email.

### Fixed
- The shared widget (`@escalated-dev/escalated`) now works against this
  backend. Its paths are added without trailing slashes beside the original
  routes, which keep their shapes: `GET /widget/config` adds `color`,
  `greeting`, `position`, `departments`, `kb_enabled`, `guest_tickets_enabled`
  and `status_lookup_enabled: false`; `GET /widget/articles?q=`,
  `GET /widget/articles/<slug>` (top-level fields), `POST /widget/tickets`
  (`201` with top-level `reference`), and token-addressed chat:
  `POST /widget/chat/start` returns the session token as `id`, used by
  `GET`/`POST /widget/chat/<id>/messages`, `/typing`, `/end` and `/rate`.
  Widget tickets and chats accept `department_id` (active departments only),
  and chat start accepts an opening `message`. Chat session tokens are now
  256-bit random values.
- Compare account identities exactly on MySQL, including trailing spaces, in visibility, filters, and routing.

### Added

- **Embed the widget on other sites.** List the sites in
  `ESCALATED["WIDGET_ALLOWED_ORIGINS"]` or the `widget_allowed_origins` admin
  setting (origins such as `https://shop.example.com`, or
  `https://*.example.com` for subdomains). For those origins the widget and
  widget chat routes answer CORS preflights, add `Access-Control-Allow-Origin`
  to every response (including 400, 403 and 429), and run as an anonymous
  guest even when the browser is signed in. Other origins and same-origin
  requests are unchanged. `GET /support/widget/embed.js` serves the standalone
  bundle (`WIDGET_SERVE_SCRIPT`). Widget tickets and chats store the page's
  sanitised `metadata`, with `embedded_on` set from the request's Origin, and
  `/widget/config/` returns `accepts_metadata: true`. See
  `docs/embedding-the-widget.md`.
- Opt-in department and account ticket visibility across HTTP/API queries,
  policies, reports, bulk actions, widgets, chat and notification recipients.
- Nullable polymorphic account identities with host resolver hooks, account
  filters, and account/type conditions in routing rules.
- Optional department/type SLA targets with deterministic selection and
  unchanged deadlines when a ticket moves departments.

## [0.7.0] - 2026-10-08

### Upgrading

- **Only the requester can reply by email.** A matched message is a reply only
  when `From` is the ticket's guest email or the requester's `email`
  (case-insensitive), and it is posted as the requester. Mail from anyone else,
  an agent's address included, opens a new ticket, so agents reply in the app.
- **Set `ESCALATED["EMAIL_INBOUND_SECRET"]`.** With it set, only the signed
  Reply-To address links mail to a ticket; `In-Reply-To`, `References` and
  subject references no longer do.
- **Accepted email replies reopen resolved and closed tickets.**
- **Guest endpoints are rate-limited per client IP** (5 tickets and 10 replies
  a minute) through `ESCALATED["GUEST_RATE_LIMIT"]`. The widget ticket endpoint
  drops from 10 to 5 a minute. Behind a proxy, set `REMOTE_ADDR` from your
  trusted proxies or every guest shares one limit. Point `CACHE` at a shared
  cache when you run more than one process.

### Added
- **Per-IP rate limit on guest ticket creation and replies.** The widget and guest-form ticket
  endpoints allow 5 submissions and the guest reply endpoint 10 replies per client IP per minute,
  counted separately; over the limit the response is `429` with `Retry-After`. The reply limit is
  checked before the guest token, so wrong-token requests count. Configure with
  `ESCALATED["GUEST_RATE_LIMIT"]` (`ENABLED`, `TICKETS_PER_MINUTE`, `REPLIES_PER_MINUTE`, `CACHE`).
  The widget ticket endpoint previously allowed 10 per minute. Behind a proxy, set `REMOTE_ADDR`
  from your trusted proxies or all guests share one limit.

### Fixed
- **Inbound replies come only from the ticket's requester.** With `EMAIL_INBOUND_SECRET` set, only
  the signed Reply-To address links mail to a ticket. A matched email is a reply only when `From`
  is the ticket's guest or requester email, and it is posted as the requester; any other sender
  gets a new ticket. Accepted replies reopen resolved or closed tickets.

## [0.6.4] - 2026-09-15

### Added
- **Cloud → site webhook receiver.** `POST /support/cloud/webhook/` applies `ticket.updated` and
  `ticket.status_changed` from cloud.escalated.dev to the local ticket (matched by `reference`),
  verified with the new `HOSTED_SIGNING_SECRET` and deduplicated by `event_id`. Synced mode is
  now two-way, as it already was for the Laravel package (v1.8.4).

## [0.6.3] - 2026-09-15

### Fixed
- **Synced mode never reached the cloud.** `HostedApiClient.emit()` posted to
  `/sync/events`, a route cloud.escalated.dev does not serve, so every
  `ticket.*` / `reply.created` event from the `SyncedDriver` was a 404 that the
  driver logged and dropped. Events now go to `POST /events` with a stable
  `event_id` and timestamp so the cloud can project them and ignore
  redeliveries.

## [0.6.2] - 2026-09-13

### Fixed
- **Webhooks configured in the admin never received anything.**
  `WebhookDispatcher.dispatch()` had no caller outside the manual retry view, so
  a webhook saved on the Webhooks page got no deliveries. A new
  `escalated.webhook_handlers` module connects a receiver for every event the
  webhook form offers. Delivery runs inside the signal, as the `WEBHOOK_URL`
  delivery already did. A failure is logged and never interrupts the change
  that raised the event, and nothing is sent during an import (#76).
- **Some models only existed once the URL conf had been imported.**
  `Workflow`, `WorkflowLog`, `DelayedAction`, `Mention`, `PluginStoreRecord`
  and `EscalatedPlugin` lived in modules nothing imported at `django.setup()`.
  In a Celery worker, a shell or a management command, deleting a ticket
  failed on the `workflow_logs` foreign key, and `makemigrations` treated the
  models as deleted. The models module now imports them.
  - Migration 0029 aligns the migration state with the models. It adds the
    `ticket_type` index the model always declared, renames
    `escalated_automation_active_idx` to `escalated_auto_active_idx` (Django
    rejects index names over 30 characters), and drops the database foreign key
    from mentions to the host user table, which 0028 missed. Everything else is
    state only.
  - CI now fails when `makemigrations --check` finds drift (#79).
- **Real-time broadcasting was never connected.** `connect_signals()` was
  documented as something `AppConfig.ready()` calls, and nothing did. It is
  called at startup now, and each handler returns at once unless
  `ESCALATED_BROADCASTING_ENABLED` is set (#75).
- **Python plugins never received ticket events.** The ticket actions
  `hook_registry` documents were never fired. Every documented action with a
  matching signal now fires through `do_action()`, and SDK plugins still get
  each event once, through the bridge (#77).
- **Escalation rules changed tickets silently.** A rule that set the priority,
  assignee or department saved the ticket without sending
  `ticket_priority_changed`, `ticket_assigned` or `department_changed`, so the
  assigned agent got no email and workflows and webhooks never heard. The
  signals are sent once the ticket is saved (#78).
- **Import jobs failed on a clean install.** Import job credentials are
  encrypted with `cryptography`, which was never declared.
  `cryptography>=44.0.1` is now a dependency (#74).

## [0.6.1] - 2026-09-13

### Fixed
- **Thirty-four screens rendered blank, and six lists were always empty.** The
  views rendered page names with no component behind them in
  `@escalated-dev/escalated`, and Inertia resolves such a name to nothing rather
  than to an error, so each returned 200 and an empty panel. Twenty-two are
  renamed to the component the frontend ships, mostly `Create`/`Edit` pairs
  collapsing into one `Form` and `Admin/KB/...` becoming
  `Admin/KnowledgeBase/...`. `CustomFields/Form` now gets `field`, and the CSAT
  and SSO settings screens get `settings`, which is what they read. Tags, macros
  and canned responses are edited inline on their index screens, so a rejected
  save there landed on a blank page; each now re-renders its index with the
  errors attached. The six advanced reports stay blank: their views pass
  `{data, filters}` where the components take flat props.

  Separately, the admin, agent and customer ticket queues, the audit log, the
  knowledge-base article list and the webhook delivery log handed their
  components a bare list and a sibling `pagination` dict. The components read
  `records.data` and page through `records.links`, so all six rendered
  permanently empty, and an empty ticket queue reads as a quiet day rather than
  a fault. `paginated()` in `escalated/rendering.py` now builds the shape they
  were written against.

- **The shared workflow builder could not save a workflow, and reply workflows
  never ran.** `POST admin/workflows/` re-rendered the index and saved nothing,
  `create/` answered with a JSON 201 an Inertia form cannot consume, `PUT` and
  `DELETE` were ignored, and a workflow with no name, trigger or actions was
  saved anyway. The reply handler fired `ticket.replied`, so a `reply.created`
  workflow saved from the builder never ran.

  The views now follow escalated-developer-context
  `domain-model/workflow-admin-contract.md`. `POST` creates, and `PUT` and
  `DELETE` update and delete with a `303`; toggle, reorder (`workflow_ids`) and
  delete redirect to the index; `name`, `trigger_event` and at least one action
  are required, and errors come back as the Form's `errors` prop. The Form gets
  `workflow`, `trigger_events`, `action_types` and `operators`, and
  `trigger_events` is exactly what the handlers fire. The reply handler fires
  `reply.created`, and workflows stored under `ticket.replied` still run. The
  engine executes `insert_canned_reply`, `add_tag` gives a new tag a slug (the
  second new tag used to fail on the unique `slug`), and empty or omitted
  conditions match every ticket. The old `create/`, update and `delete/` URLs
  keep working.

### Changed
- **The test suite runs on PostgreSQL and MySQL as well as SQLite.** It had only
  ever seen SQLite, which is the one backend no host deploys on and the one that
  enforces the least: no foreign keys unless asked, no complaint about comparing
  a boolean to an integer, and its own answers for LIKE case sensitivity and
  aggregate return types.

  `tests/settings.py` reads `ESCALATED_TEST_ENGINE` (`sqlite`, `postgres` or
  `mysql`), defaulting to SQLite so running the suite locally still needs
  nothing installed. An unrecognised value raises rather than falling back,
  because a CI leg that quietly ran SQLite would report green having tested
  nothing the matrix exists for — and `tests/test_database_engine.py` asserts
  the connection is on the backend that was asked for and can actually be
  queried.

  All 831 tests pass on all three. Nothing needed fixing, which is what the
  Django ORM is for.

### Added
- **`tests/test_page_name_parity.py`**, asserting every page name this package
  renders resolves to a component. It diffs them against the manifest the
  frontend publishes, vendored at `tests/fixtures/escalated-pages.json`, and
  fails if its list of known-blank names still excuses one that has since been
  fixed, so that list can only shrink.

## [0.6.0] - 2026-09-12

### Added
- **Configurable database connection.** `ESCALATED["DATABASE"]` names the database alias Escalated's own tables live on, wired through the new `escalated.routers.EscalatedRouter`. `None` uses the project's `default` database, which is the historical behaviour; the router returns "no opinion" for everything when nothing is configured, so adding it to a project that has not set `DATABASE` changes nothing.

  `allow_migrate` keeps Escalated's tables on that database **and only there** — without the second half they would be created on the configured database and left behind on `default` too, diverging silently. Your user table is deliberately not routed: it stays wherever the project keeps it.

### Changed
- **Escalated's foreign keys to `AUTH_USER_MODEL` are now `db_constraint=False`** (migration `0028_drop_host_user_fk_constraints`). Django cannot create a foreign key across databases, so while those constraints existed the setting above could not work at all — `migrate` failed on the first user-referencing table.

  This runs on every install, including single-database ones, and **does not change Django's behaviour**: `on_delete` is implemented in Python by the deletion collector, not by a database `ON DELETE` clause, and Django never emits one. What is given up is the database's own referential check against direct SQL writes that bypass the ORM.

### Notes
- A **join** cannot span two databases. Single-object traversal (`ticket.assigned_to`) is resolved with a second query and works; a queryset that joins *through* the user model (`select_related("assigned_to")`, `filter(assigned_to__email=...)`) does not, when the two are separated. Filter on the key and load users separately.

### Added
- Central translations sourced from the `escalated-locale` PyPI package
  via `escalated.locale_paths.get_locale_paths()`; the plugin-local
  `escalated/locale/` directory remains as the override layer that wins
  over the central catalogue
- Missing admin views for automations, articles, and side-conversations
- Inertia UI optional with `UI_ENABLED` setting
- Plugin system with service layer and admin views
- Django structural alignment with Laravel
- Ticket type categorization field with filtering
- `seed_permissions` management command with default roles
- Plugin bridge for Django backend
- Import framework ported to Django backend
- `show_powered_by` setting and Inertia share middleware
- Platform parity Phases 1-5: audit logs, custom statuses, business hours, roles and permissions, custom fields, ticket linking, merging, side conversations, knowledge base, agent routing, automations, webhooks, 2FA, custom objects, reports
- Multi-language (i18n) support with EN, ES, FR, DE translations
- WordPress-style plugin/extension system
- REST API layer with token auth, rate limiting, and full ticket CRUD
- PyPI trusted publishing workflow
- GitHub Actions test pipeline

### Fixed
- Test patches updated from `render` to `render_page` after rendering refactor
- Merge conflicts between api and plugins branches resolved
- Replay protection and strengthened SES webhook verification
- 12 failing CI tests: URL namespace, factory, SLA, and status transitions
- Django settings configured via pyproject.toml for pytest

## [0.4.0] - 2026-02-09

### Added
- Bulk actions: assign, change status/priority, add tags, close, or delete multiple tickets
- Macros: reusable multi-step automations
- Ticket followers with notification support
- Satisfaction ratings (1-5 star CSAT with optional comments)
- Pinned internal notes
- Presence indicators for real-time ticket viewing
- Enhanced dashboard with CSAT metrics, resolution times, SLA breach tracking

## [0.1.9] - 2026-02-08

### Security
- Fix SSRF, XSS, auth bypass, and credential exposure vulnerabilities

## [0.1.8] - 2026-02-08

### Added
- Inbound email system with adapters
- Guest reply fixes
- Cloud driver fixes

## [0.1.7] - 2026-02-08

### Added
- Admin ticket management and configurable reference prefix
- `EscalatedSettings` model and guest ticket support
- Frontend assets moved to `@escalated-dev/escalated` npm package
- Initial release of Escalated Django app
