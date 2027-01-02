# Access control: roles & permissions, two-factor, SSO

Escalated's roles & permissions, two-factor authentication and single sign-on
are **install-level switches**, off by default
([ADR 2026-10-29](https://github.com/escalated-dev/escalated-developer-context/blob/main/decisions/2026-10-29-configurable-access-features.md)).
While a switch is off its screens and routes answer 404 and nothing is
enforced; Escalated's admin check (`is_staff` / `is_superuser`) and agent check
(department membership) decide who may do what, exactly as before. While it is
on, the feature is enforced.

The switches are read from `ESCALATED["ACCESS"]` in your settings, else the
environment. No admin screen or stored setting changes them.

| Feature | Setting | Env var |
|---|---|---|
| Roles & permissions | `ESCALATED["ACCESS"]["roles_permissions"]` | `ESCALATED_ROLES_PERMISSIONS` |
| Two-factor authentication | `ESCALATED["ACCESS"]["two_factor"]` | `ESCALATED_TWO_FACTOR` |
| Single sign-on | `ESCALATED["ACCESS"]["sso"]` | `ESCALATED_SSO` |

```python
ESCALATED = {
    # ...
    "ACCESS": {"roles_permissions": True},
}
```

## Staff-only installs

By default the customer portal (`tickets/...`) and the customer knowledge base
(`kb/...`) accept any signed-in user, and the guest portal and the widget's
public API are registered for anyone. Where only staff use Escalated, close
all four:

```python
ESCALATED = {
    # ...
    # Guards around every customer and customer-KB view, first entry outermost.
    "CUSTOMER_ROUTE_DECORATORS": ["escalated.permissions.staff_only"],
    "GUEST_ROUTES_ENABLED": False,  # or ESCALATED_GUEST_ROUTES=false
    "WIDGET_ENABLED": False,  # or ESCALATED_WIDGET_ENABLED=false
}
```

- `CUSTOMER_ROUTE_DECORATORS` (default `[]`) is a list of view decorators, or
  their dotted import paths, wrapped around every customer and customer-KB view
  (escalated-laravel's `routes.customer_middleware`). The shipped
  `escalated.permissions.staff_only` sends visitors who are not signed in to the
  login page (even on a public knowledge base) and answers 403 to signed-in
  users who are neither agents nor admins. Any decorator of your own works too,
  such as `user_passes_test(...)` or `permission_required(...)` assigned to a
  name in your project. An entry that cannot be imported fails at startup.
- `GUEST_ROUTES_ENABLED` (default `True`): `False` registers none of the guest
  portal's URLs (`guest/...`) nor the mobile guest API (`api/v1/mobile/guest/...`).
  While it is on, Admin > Settings > guest tickets still switches the portal
  off at runtime (404).
- `WIDGET_ENABLED` (default `True`): `False` registers none of the widget's
  URLs (`widget/...`, `widget/chat/...`, `widget/embed.js`).

The cloud -> site webhook (`cloud/webhook/`) is registered only once
`HOSTED_SIGNING_SECRET` is set. The settings are read when the URL conf loads,
so restart after changing them.

## Roles & permissions

### What is enforced

With the switch on, every admin, agent and staff API view needs a permission
**in addition to** the admin or agent check for that area. A user's
permissions are the union of their Escalated roles' permissions. Nothing else
grants one: `is_staff` or `is_superuser` gives no permissions by itself. Give
users who should have everything the `admin` role.

- The URL name to permission map is `escalated/access.py`
  (escalated-laravel's `RoutePermissions`). A staff URL missing from it is
  refused, and a test walks the URL conf so a new one cannot ship unguarded or
  unmapped. A write (POST and the like) to a screen whose read needs
  `<group>.view` needs `<group>.manage`.
- A status change needs `ticket.edit`, plus `ticket.close` when the new status
  is `resolved`, `closed` or `reopened`.
- Bulk actions need the permission of the action: `assign` needs
  `ticket.assign`, `delete` needs `ticket.delete`, `close` needs `ticket.close`,
  the rest `ticket.edit`.
- Applying a macro needs, besides the route's own permissions, the permission
  of every action in it (`ticket.assign` to assign, `ticket.close` to resolve or
  close, `reply.create` to reply, `reply.create_internal` for a note). One that
  is missing refuses the whole macro.
- An internal API reply needs `reply.create_internal`.
- API tokens act as their owner, so the staff API checks the owner's
  permissions as well as the token's abilities. Whether or not this switch is
  on, staff API routes need the `agent` ability (or `*`) and deleting a ticket
  needs `admin` (or `*`); abilities are not hierarchical. The owner must still
  be an agent or admin, and an admin for admin routes. The API views check the
  Bearer token themselves, so `escalated.api_middleware.AuthenticateApiToken`
  is optional.
- The newsletter screens check `newsletters.manage` and `newsletters.send`, and
  plugin menu items and widgets check their `permission`, only while the switch
  is on.
- Your own two-factor screens need no permission.

Failing a permission answers 403.

### Seeded roles

`python manage.py seed_permissions` creates the permissions and three system
roles:

| Role | Permissions |
|---|---|
| `admin` | all |
| `agent` | `ticket.*`, `reply.*`, `kb.view`, `report.view`, `macro.view`, `macro.create`, `tag.view`, `custom_field.view`, `audit.view` |
| `light_agent` | `ticket.view`, `reply.create`, `reply.create_internal`, `kb.view`, `macro.view`, `tag.view` |

Custom roles are made in **Admin > Roles**, which exists while the switch is on.

### Giving users roles from Admin > Users

While the switch is on, **Admin > Users** shows each user's roles and an admin
with `role.manage` can tick and untick them. The screen saves with
`PUT C:/Program Files/Git/support/admin/users/<id>/roles/` and `{ "role_ids": [...] }`, which replaces the user's roles with
exactly that set, as escalated-laravel. The ids must be existing roles (422
otherwise), and you cannot take away your own `role.manage` ("You cannot remove
your own role management."). While the switch is off the route answers 404 and
the screen shows no roles.

### Turning it on

1. `python manage.py seed_permissions`
2. Give every staff user a role, starting with yourself:
   `python manage.py assign_role you@example.com admin` (email, username or id).
3. Set `ESCALATED["ACCESS"] = {"roles_permissions": True}` or
   `ESCALATED_ROLES_PERMISSIONS=true`.

Staff without a role can still reach their personal screens and nothing else.

### Shared props

Every page gets `escalated.features.roles_permissions` (boolean) and
`escalated.permissions`: the user's slugs while on, `['*']` for staff while
off, `[]` for everyone else.

## Two-factor authentication

### What is enforced

With `ESCALATED_TWO_FACTOR=true` (after `python manage.py migrate escalated`):

- TOTP is RFC 6238 (SHA-1, 6 digits, 30 s) through `pyotp`, with one step of
  drift either side. A code's time step is recorded when it is accepted, and
  that step or an earlier one is refused afterwards.
- A staff user with a confirmed enrolment who opens any admin or agent view
  without having passed the challenge in this session is redirected to
  `GET /support/two-factor/challenge/` (`Escalated/Auth/TwoFactorChallenge`,
  props `action` and `error`). JSON requests get
  `403 {"two_factor_required": true}`.
- The challenge posts `code` or `recovery_code` to the same URL. Success
  cycles the session key, marks the session for that user and returns to the
  page they asked for. Failure is a validation error on the field sent.
- The challenge, `confirm/` and `disable/` share a limit of five attempts per
  user per minute (Django's cache); then 429.
- Every login is challenged again: the mark is cleared on Django's
  `user_logged_in` and `user_logged_out` signals.
- Eight single-use recovery codes are issued at setup; a code that signs
  someone in is removed. Secrets and recovery codes are sealed at rest with a
  key derived from `SECRET_KEY`; enrolments stored before are read as they are.
- Enrolment (`/support/admin/settings/two-factor/`, and `setup/`, `confirm/`,
  `disable/`) is open to every staff user, not only admins, and needs no
  permission. Confirming marks the session as passed. `disable/` takes a
  `code` or `recovery_code` and removes the enrolment. An unfinished setup is
  removed without one.
- The token API is not session-based and is not challenged.

### Requiring it

`ESCALATED["TWO_FACTOR"] = {"REQUIRED": True}` (`ESCALATED_TWO_FACTOR_REQUIRED`),
or the `two_factor_required` setting (posted to `admin/settings/update/`; the
setting wins once saved). When required, a staff user without an enrolment is
sent to enrol and can use nothing else until they do. Pages get
`escalated.two_factor_required`.

### Lost device

`python manage.py reset_two_factor user@example.com` removes a user's
enrolment.

### While it is off

The enrolment and challenge routes answer 404 and nobody is challenged.
Enrolments are kept.

## Single sign-on

### Turning it on

1. `python manage.py migrate escalated` (0038 creates `escalated_sso_message_ids`).
2. Choose the provider in **Admin > Settings > SSO** and give the identity
   provider the endpoints that page lists.
3. Set `ESCALATED["ACCESS"]["sso"] = True` or `ESCALATED_SSO=true`.

Users are signed in with Django's `login()` on the first
`AUTHENTICATION_BACKENDS` entry.

| `ESCALATED["SSO"]` key | Env var | Default |
|---|---|---|
| `sp_entity_id` | `ESCALATED_SSO_SP_ENTITY_ID` | the SP metadata URL |
| `allow_idp_initiated` | `ESCALATED_SSO_ALLOW_IDP_INITIATED` | false |
| `jwt_audience` | `ESCALATED_SSO_JWT_AUDIENCE` | the site root URL |
| `clock_skew` | `ESCALATED_SSO_CLOCK_SKEW` | 120 (max 300) |
| `create_users` | `ESCALATED_SSO_CREATE_USERS` | false |
| `sync_roles` | `ESCALATED_SSO_SYNC_ROLES` | false |
| `redirect_to` | `ESCALATED_SSO_REDIRECT_TO` | the agent dashboard |

### Routes

| Route | Use |
|---|---|
| `GET /support/sso/login/` | Start sign-in with the configured provider (404 while it is `none`) |
| `GET /support/sso/saml/metadata/` | SP metadata; its URL is the default SP entity ID |
| `POST /support/sso/saml/acs/` | SAML assertion consumer (HTTP-POST binding) |
| `GET /support/sso/complete/` | Finish a SAML sign-in in the browser that started it |
| `GET /support/sso/oauth/callback/` | OAuth 2 / OIDC redirect URI |
| `GET\|POST /support/sso/jwt/callback/` | JWT hand-off (`jwt` parameter) |

Every route answers 404 while SSO is off or serves a provider other than the
chosen one. Every refusal answers a generic 403 and logs the reason.

### What is checked

- **SAML** (signatures through `signxml`): the IdP certificate must be
  configured; the single assertion must carry a signature by it (a key in
  `KeyInfo` is never trusted, a signed Response alone is not enough, and the
  user is read from the signed XML); `EncryptedAssertion` is refused; Issuer,
  Audience (the SP entity ID), Destination and the bearer Recipient (the ACS
  URL) and the validity windows are checked; `InResponseTo` must name an
  AuthnRequest issued in the last 10 minutes, stored in the database and
  consumed on use (unsolicited responses only with `allow_idp_initiated`); the
  assertion ID is used once. The user is signed in only in the browser that
  opened `sso/login/`: the ACS redirects to `sso/complete/` with the checked
  identity, encrypted and valid for two minutes, and that page looks for the
  request in the session. IdP-initiated responses answer no request, so they
  are not tied to a browser.
- **OAuth 2 / OIDC** (`Authlib`): authorization code with a single-use `state`
  kept in the session and PKCE (`S256`); the code is exchanged server to server
  and the profile read from the userinfo URL. A missing or mismatched `state`,
  an IdP `error`, or `email_verified: false` is refused.
- **JWT** (`PyJWT`): the algorithm is pinned to the configured one (so `none`
  and algorithm switching are refused); `exp`, `aud` and `jti` are required;
  `aud` must name this install; a `jti` is used once.

### Users and roles

The email comes from the configured attribute or claim (SAML falls back to an
email-shaped NameID) and is matched to a user case-insensitively. One that
matches several users, in different letter case, is refused. An unknown
email is refused unless `create_users` is on, which creates a user with that
email and an unusable random password. With roles & permissions on and
`sync_roles`, an asserted role naming an existing Escalated role slug replaces
the user's roles; an unknown one changes nothing. SSO never makes anyone an
admin or agent. Signing in through SSO clears the two-factor mark, so it does
not skip the challenge.
