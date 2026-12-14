# Connect a browser extension

Use the shared frontend 0.12.14 or later, enable `API_ENABLED`, and run `python manage.py migrate` before serving requests. Configure Django's login URL, CSRF protection and session middleware. Use a shared Django cache with atomic add and increment operations across all workers to enforce IP quotas.

Discover the absolute consent and ticket URLs with `GET <API_PREFIX>/meta`. The extension opens the consent page with a random state, an S256 challenge, and its HTTPS Chromium callback. Validate state before exchanging the returned code at `POST <API_PREFIX>/auth/exchange`. A code expires after 60 seconds. A failed verification consumes it, and a replay can revoke the issued token.

Agents can review and revoke their connections at `agent/browser-extensions` under the web mount. The extension can send its own bearer token to `POST <API_PREFIX>/auth/revoke` to disconnect. Keep tokens and verifier values out of application logs.
