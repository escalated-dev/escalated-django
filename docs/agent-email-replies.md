# Agent reply by email

Staff can answer a ticket notification from their own mailbox. The reply
posts on the ticket as them, and the customer is emailed as for a reply
typed in the app. Off by default.

This is a port of escalated-laravel's feature of the same name; the address
format, checks, rejection codes and settings are the same in every backend.

## Turning it on

```python
# settings.py
ESCALATED = {
    "INBOUND_EMAIL_ENABLED": True,
    "EMAIL_INBOUND_SECRET": os.environ["ESCALATED_EMAIL_INBOUND_SECRET"],  # a long random string
    "EMAIL_DOMAIN": "support.example.com",  # the domain your inbound provider receives
    "AGENT_REPLIES": {"ENABLED": True},
}
```

or set `ESCALATED_AGENT_EMAIL_REPLIES=true` in the environment.

The inbound secret signs the reply addresses, so without it no agent address
is issued and the agent reply switches on the Settings page are hidden with a
note. The options can be set in `ESCALATED` or on **Admin > Settings >
Replies by Email**; a value saved there wins over `ESCALATED`. Once the page
has been saved, changing the setting or env value has no effect until the
option is changed back on the page.

| Setting key | `ESCALATED` key | Env | Default |
|---|---|---|---|
| `agent_replies_enabled` | `AGENT_REPLIES["ENABLED"]` | `ESCALATED_AGENT_EMAIL_REPLIES` | `False` |
| `agent_replies_require_authentication` | `AGENT_REPLIES["REQUIRE_AUTHENTICATION"]` | | `True` |
| `agent_replies_allowed_domains` | `AGENT_REPLIES["ALLOWED_DOMAINS"]` | | `[]` (any domain) |
| `agent_replies_notify_on_rejection` | `AGENT_REPLIES["NOTIFY_ON_REJECTION"]` | | `True` |
| `agent_replies_trusted_authserv_ids` | `AGENT_REPLIES["TRUSTED_AUTHSERV_IDS"]` | `ESCALATED_AGENT_EMAIL_REPLIES_TRUSTED_AUTHSERV_IDS` (comma-separated) | `[]` (no header trusted) |
| `reopen_on_requester_reply` | `REOPEN_ON_REPLY["REQUESTER"]` | `ESCALATED_REOPEN_ON_REQUESTER_REPLY` | `"always"` |
| `reopen_on_agent_reply` | `REOPEN_ON_REPLY["AGENT"]` | `ESCALATED_REOPEN_ON_AGENT_REPLY` | `"never"` |
| `strip_quoted_requester_replies` | `STRIP_QUOTED_REQUESTER_REPLIES` | | `False` |

`AGENT_REPLIES` and `REOPEN_ON_REPLY` are merged over these defaults, so a
host that sets only some keys keeps the defaults for the rest. An unknown
reopen value in `ESCALATED` falls back to the default; the Settings page
refuses one. Domain and authserv-id lists can be given as a list or as text
separated by commas, semicolons or spaces.

## What changes in outgoing mail

While the option is on, every ticket notification sent to a staff member (an
agent or an admin) who is not the ticket's requester carries a Reply-To bound
to that person:

```
reply+{ticketId}.a{userId}.{mac}@{domain}
mac = first 16 hex characters of HMAC-SHA256("{ticketId}|{userId}|agent", EMAIL_INBOUND_SECRET)
```

Customers, and staff who are the requester, keep the ticket's Reply-To
(`reply+{ticketId}.{hmac8}@{domain}`), unchanged. With the option off, every
notification keeps exactly the Reply-To it had before. This covers every
email `NotificationService` sends with a ticket: new ticket, reply, assigned,
mention, status changed, SLA breach, escalated and resolved.

Notifications also start with a marker line, `##- Reply above this line -##`
(translated), and staff copies add: "Reply to this email to answer the
customer, or start with #note for an internal note." While either is shown,
the footer no longer says "Please do not reply directly to this email", and
staff copies of the SLA breach and escalation mail include the ticket
description, so there is something to answer. The marker is added only while
agent replies or requester stripping are on; with both off the mail is
unchanged.

User ids are written into the address as they are, so they must match
`[A-Za-z0-9-]{1,64}`; a user whose id does not keeps the ticket's Reply-To.
With UUID ids the local part is about 70 characters, over the 64 that RFC
5321 allows. Many servers accept longer local parts, but this has not been
checked against each provider: send a test reply through your inbound
provider and your agents' mail clients before relying on it.

## What happens to an incoming reply

A message whose adapter recipient, To, Delivered-To or X-Original-To has the
agent address shape is handled here and never opens a ticket. An
out-of-office or other automatic reply (`Auto-Submitted` other than `no`,
`Precedence: bulk/junk/auto_reply`, `X-Autoreply`, `X-Autorespond`) is
ignored first: it is kept with status `ignored` and no notice is sent. Then,
in order:

| Check | Rejection reason | Notice |
|---|---|---|
| The address MAC verifies | `invalid_address` | no |
| The user it names exists | `unknown_user` | no |
| The ticket it names exists | `ticket_not_found` | yes |
| `From` equals the user's stored email (case-insensitive) | `sender_mismatch` | yes |
| The user is active, is an agent or admin, and may reply to the ticket (department visibility and account scoping apply; with roles and permissions on, `reply.create`) | `no_access` | yes |
| The `From` domain is in `allowed_domains`, when the list is set | `domain_not_allowed` | yes |
| Sender authentication passes, when `require_authentication` is on | `not_authenticated`, or `authentication_not_configured` for header results with no trusted authserv-id set | yes |
| Text is left after the quoted history is cut | `empty_body` | yes |

Identity comes from the signed address. `From` and sender authentication only
confirm it.

A rejected message is kept in the inbound emails table with status
`rejected` and the reason in `error_message`, and is logged as a warning on
the `escalated` logger. The notice goes to the address stored on the user's
account, never to the `From` address, at most three per person per hour
(counted in Django's default cache), and only while `notify_on_rejection` is
on. It is marked `Auto-Submitted: auto-generated` and has no Reply-To, so
answering it cannot post anything.

An accepted reply is posted through the ticket driver's `add_reply`, so
`reply_created` fires and the requester is emailed as usual. Attachments are
stored on the reply with the usual limits. The ticket's status then follows
`reopen_on_reply` for agents (default `never`).

### Internal notes

If the first non-empty line of the reply is `#note` (on its own, any case),
that line is removed and the rest is saved as an internal note. That needs
the internal-note permission too (`reply.create_internal` while roles and
permissions are on; `no_access` otherwise). Notes fire
`internal_note_added`, notify no customer and never reopen the ticket.

### An agent writing to the ticket's address

A staff member who replies to the ticket's own Reply-To (for example a copy
they received before the option was on) gets the behaviour from before: the
message opens a new ticket. Only the agent address posts.

## Reopening on an emailed reply

`reopen_on_reply` decides what an accepted emailed reply does to a resolved
or closed ticket, separately for requester and agent replies:

| Value | Resolved ticket | Closed ticket |
|---|---|---|
| `always` | reopened | reopened |
| `resolved_only` | reopened | left closed |
| `never` | left resolved | left closed |

Requester replies default to `always`, which is how every emailed requester
reply behaved before.

## Sender authentication

The rule: DMARC passes for the `From` domain, or SPF and DKIM both pass for
domains aligned with it. "Aligned" is taken as the `From` domain itself or a
subdomain of it (DMARC's relaxed mode without the public suffix list).

Which results count:

- **SES receipt verdicts** always count. They come in the SNS notification,
  which AWS signs.
- **An `Authentication-Results` header** (Postmark, Mailgun, IMAP) counts only
  when its authserv-id, the name at the start of the header, is listed in
  `trusted_authserv_ids`. Only the first such header on the message is read.
  With the list empty no header counts: while `require_authentication` is on,
  those replies are rejected as `authentication_not_configured` and the agent
  is told an administrator has to finish the setup.

This fails closed on purpose. A provider that does not add an
`Authentication-Results` header of its own passes on the headers that came
with the message, so the first one can be one the sender wrote, saying
`dmarc=pass`.

Where each adapter gets the results:

| Adapter | Source |
|---|---|
| SES | The receipt verdicts in the SNS notification (`receipt.spfVerdict`, `dkimVerdict`, `dmarcVerdict`). The SPF domain is the envelope sender (`mail.source`); a DKIM domain is known only when the message has exactly one `DKIM-Signature`, so in practice SES replies pass on DMARC. |
| Postmark | The first `Authentication-Results` in the payload's `Headers` list. |
| Mailgun | The first `Authentication-Results` in `message-headers`. |
| IMAP | The topmost `Authentication-Results` header of the stored message. |

### Setting up sender checks

- **SES:** works as it is, using the verdicts in the receipt. If a
  notification arrives with no SPF, DKIM or DMARC verdict at all, the reply
  is rejected as `authentication_not_configured`.
- **IMAP:** open a message in the mailbox Escalated polls and look at its
  topmost `Authentication-Results` header. The first word, before the `;`,
  is your mail server's authserv-id (for example `mx.google.com` for Google
  Workspace, or your own host name). Enter it under Trusted Mail Servers on
  the Settings page, or in `AGENT_REPLIES["TRUSTED_AUTHSERV_IDS"]`.
- **Postmark and Mailgun:** they may not add an `Authentication-Results`
  header that can be trusted. Postmark's documented inbound payload has
  `Received-SPF` and SpamAssassin headers but no `Authentication-Results`;
  Mailgun documents `X-Mailgun-Spf` and `X-Mailgun-Dkim-Check-Result` only
  when spam marking is on, and Escalated does not read those. Either put a
  receiving mail server of your own in front that writes
  `Authentication-Results` and list its authserv-id, or keep
  `require_authentication` on and take agent replies through SES or IMAP.
  Turning `require_authentication` off leaves the signed address and the
  `From` check as the only protection.

## Quoted history

An agent's emailed reply is always cut at the quoted message. A requester's
is cut when `strip_quoted_requester_replies` is on; new tickets are never cut,
so a forwarded message keeps its history.

The cut is made at the first of:

1. the marker line (any line between `##-` and `-##`, so every language works);
2. `-----Original Message-----`;
3. `On <date>, <name> wrote:`, also wrapped over two or three lines or quoted with `>`;
4. Outlook's `From:` line followed within four lines by `Sent:` or `Date:`, with the `____` rule above it.

Items 2 to 4 are also recognised in German, French, Spanish, Dutch and
Italian. HTML-only replies are cut at Gmail's `gmail_quote`, Apple Mail's
`blockquote type="cite"`, Outlook's `divRplyFwdMsg` / `appendonsend` or
border-top header block, or text matching the lines above; markup above the
cut is kept. If nothing is left above the cut, a requester's reply is kept
whole and an agent's is rejected (`empty_body`).

## Where the code is

- `escalated/mail/message_id_util.py`: `build_agent_reply_to`, `verify_agent_reply_to`, `is_agent_reply_to`.
- `escalated/mail/sender_authentication.py`: header and SES parsing, and `evaluate()`.
- `escalated/mail/quoted_reply.py`: the cut rules. Tests use the fixtures in `tests/fixtures/email_replies`.
- `escalated/support/inbound_email_settings.py`: setting key, `ESCALATED` key and default for every option.
- `escalated/services/inbound_email_service.py`: `_process_agent_reply`, the checks in the order above, the rejection codes and the notice rate limit.
- `escalated/mail/threading.py`: `get_agent_reply_to`, which `NotificationService._send_email` uses with the recipient user.

## SES mail stored in S3

Install `escalated-django[ses-s3]` to enable the optional boto3 reader.
For an SES receipt rule that stores raw MIME in S3, send its notifications to the
configured SNS topic. Restrict who can publish to that topic. Grant the reader
`s3:GetObject` only on the mail prefix. Use a dedicated bucket with no unrelated
files. The reader expects raw MIME and cannot decrypt SES client-side encryption.

Set `ESCALATED_SES_S3_BUCKET` to that exact bucket and `ESCALATED_SES_S3_REGION`
to its region. Use `ESCALATED_SES_S3_KEY`, `ESCALATED_SES_S3_SECRET` and optionally
`ESCALATED_SES_S3_SESSION_TOKEN`, or the standard `AWS_ACCESS_KEY_ID`,
`AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN`. Keep credentials outside source control.

Inline content takes precedence. With no bucket or a different bucket, the
adapter makes no S3 request and retains its previous behavior. For the configured
bucket, a failed, incomplete, empty or oversized read (over 40 MiB) returns HTTP
500 so SNS can retry before a ticket is created.
