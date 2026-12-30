# Newsletters

## Newsletters (optional, disabled by default)

Admin-only broadcast feature for sending Markdown emails to contacts. Off by default — set `ESCALATED["enable_newsletters"] = True` to turn it on.

```python
# settings.py
ESCALATED = {
    "enable_newsletters": True,
    "app_url": "https://support.example.com",
    "newsletter_default_from": "hi@example.com",
    "newsletter_default_theme": "default",
    "newsletter_brand_accent": "#2563eb",
    "newsletter_brand_physical_address": "Acme Inc. · 123 Main St · Springfield USA",
    # Plug in a Markdown converter (markdown package, mistune, etc.)
    "newsletter_markdown_renderer": lambda md: __import__("markdown").markdown(md),
}
```

Schedule the dispatcher every minute (Celery beat, django-q, cron, etc.):

```python
from escalated.services.newsletter import NewsletterDispatcher

NewsletterDispatcher().dispatch_batch()
```

A newsletter can be edited while it is a draft or scheduled, and no longer
once sending has started. Changing a scheduled one needs the permission to send.

Links in sent mail go through `/n/c/...` to count clicks and carry a signature
made with `SECRET_KEY`. When you change the key, keep the old one in
`SECRET_KEY_FALLBACKS` so links in mail already sent keep working. Previews and
the view-in-browser page link straight to the target, so clicks there are not
counted.

Custom themes go in `escalated/templates/escalated/newsletter_themes/<slug>.html`. The context receives `subject`, `body` (pre-rendered safe HTML), `unsubscribe_url`, `view_in_browser_url`, and `brand`.
