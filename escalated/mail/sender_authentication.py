"""
Sender-authentication results for an inbound message, and the rule an
agent's emailed reply must pass. A port of escalated-laravel's
``Mail\\SenderAuthentication``.

Adapters fill :attr:`InboundMessage.authentication` with the dict these
helpers build::

    {
        "source": "ses" | "authentication-results",
        "authserv_id": "mx.example.com" | None,  # header source only
        "spf": "pass" | "fail" | "softfail" | "neutral" | "none" | ... | None,
        "spf_domain": "bounce.example.com" | None,  # smtp.mailfrom domain
        "dkim": "pass" | "fail" | ... | None,
        "dkim_domains": ["example.com"],  # d= of passing signatures
        "dmarc": "pass" | "fail" | ... | None,
        "dmarc_domain": "example.com" | None,  # header.from
    }

Which results count (:func:`evaluate`): SES verdicts always; an
Authentication-Results header only when its authserv-id is on the
configured trusted list, so with no list set, header results never pass.

The rule: DMARC passes, or SPF and DKIM both pass for domains aligned with
the From domain. "Aligned" here is the From domain itself or a subdomain of
it, which is how DMARC's relaxed mode treats the common case without needing
the public suffix list.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

SOURCE_SES = "ses"
SOURCE_HEADER = "authentication-results"

#: The sender is proven for the From domain.
RESULT_PASS = "pass"

#: The results are trusted but do not prove the sender, or are missing.
RESULT_FAIL = "fail"

#: Header results (Postmark, Mailgun, IMAP) with no trusted authserv-id
#: configured: nothing says which Authentication-Results header our own side
#: wrote, so none is trusted.
RESULT_NOT_CONFIGURED = "not_configured"

_RESULT_PATTERN = re.compile(r"^([a-z0-9_-]+)\s*=\s*([a-z0-9_-]+)(.*)$", re.IGNORECASE | re.DOTALL)
_PROPERTY_PATTERN = re.compile(r"([a-z]+\.[a-z0-9_-]+)\s*=\s*(\"[^\"]*\"|[^\s;]+)", re.IGNORECASE)
_DKIM_SIGNATURE_DOMAIN = re.compile(r"(?:^|;)\s*d\s*=\s*([^;\s]+)", re.IGNORECASE)


def from_authentication_results(header: str | None) -> dict | None:
    """Parse one Authentication-Results header value (RFC 8601).

    Only pass the first such header on the message: the receiving MTA adds
    its own at the top, and anything below it came with the message and could
    have been written by the sender. Even the first one is only trusted once
    its authserv-id is configured (see :func:`evaluate`), because not every
    provider adds a header of its own.
    """
    if header is None or not header.strip():
        return None

    parts = [part.strip() for part in _strip_comments(header).split(";")]
    first = parts.pop(0).split() if parts else []
    authserv_id = first[0].lower() if first else ""

    result = {
        "source": SOURCE_HEADER,
        "authserv_id": authserv_id or None,
        "spf": None,
        "spf_domain": None,
        "dkim": None,
        "dkim_domains": [],
        "dmarc": None,
        "dmarc_domain": None,
    }

    for part in parts:
        match = _RESULT_PATTERN.match(part)
        if not match:
            continue
        method = match.group(1).lower()
        value = match.group(2).lower()
        properties = _properties(match.group(3))

        if method == "spf" and result["spf"] is None:
            result["spf"] = value
            result["spf_domain"] = domain_of(properties.get("smtp.mailfrom") or properties.get("smtp.helo"))
        elif method == "dkim":
            # A message can carry several signatures; any one that passes
            # counts, and its domain is what alignment checks.
            if value == "pass":
                domain = domain_of(properties.get("header.d") or properties.get("header.i"))
                if domain is not None:
                    result["dkim_domains"].append(domain)
                result["dkim"] = "pass"
            elif result["dkim"] is None:
                result["dkim"] = value
        elif method == "dmarc" and result["dmarc"] is None:
            result["dmarc"] = value
            result["dmarc_domain"] = domain_of(properties.get("header.from"))

    result["dkim_domains"] = list(dict.fromkeys(result["dkim_domains"]))
    return result


def from_ses_receipt(receipt: dict, envelope_from: str | None, dkim_signatures: list[str] | None = None) -> dict | None:
    """Build results from an SES receipt (``receipt.spfVerdict.status`` and so on).

    SES signs the SNS notification, so these verdicts are trusted. SES
    reports verdicts without domains: the SPF domain is taken from the
    envelope sender (``mail.source``), and a DKIM domain is recorded only
    when the message carries exactly one DKIM-Signature, so the passing
    signature is known to be that one.
    """
    receipt = receipt if isinstance(receipt, dict) else {}

    def status(key):
        verdict = receipt.get(key)
        value = verdict.get("status") if isinstance(verdict, dict) else None
        return value.lower() if isinstance(value, str) else None

    spf = status("spfVerdict")
    dkim = status("dkimVerdict")
    dmarc = status("dmarcVerdict")
    if spf is None and dkim is None and dmarc is None:
        return None

    dkim_domains = []
    signatures = list(dkim_signatures or [])
    if dkim == "pass" and len(signatures) == 1:
        match = _DKIM_SIGNATURE_DOMAIN.search(str(signatures[0]))
        if match:
            dkim_domains.append(match.group(1).rstrip(".").lower())

    return {
        "source": SOURCE_SES,
        "authserv_id": None,
        "spf": spf,
        "spf_domain": domain_of(envelope_from),
        "dkim": dkim,
        "dkim_domains": dkim_domains,
        "dmarc": dmarc,
        "dmarc_domain": None,
    }


def from_ordered_headers(ordered_headers: Iterable) -> dict | None:
    """Parse the first Authentication-Results header in ``(name, value)`` pairs, top of the message first."""
    for name, value in ordered_headers:
        if str(name).strip().lower() == "authentication-results":
            return from_authentication_results(str(value))
    return None


def evaluate(authentication: dict | None, from_domain: str, trusted_authserv_ids: list[str] | None = None) -> str:
    """Judge the sender of a message: one of the ``RESULT_*`` values.

    SES receipt verdicts come from Amazon in a signed notification and are
    always used. An Authentication-Results header is only trusted when
    ``trusted_authserv_ids`` (lower-cased) is set and names the header's
    authserv-id: a provider that adds no header of its own would otherwise
    pass on a header the sender wrote. With the list empty, header results
    (and missing results) give :data:`RESULT_NOT_CONFIGURED`.

    Passing means DMARC passed (for the From domain, when the result names
    one), or SPF and DKIM both passed with domains aligned to the From domain
    (equal, or a subdomain of it).
    """
    trusted = list(trusted_authserv_ids or [])
    if authentication and authentication.get("source") == SOURCE_SES:
        if all(authentication.get(method) is None for method in ("spf", "dkim", "dmarc")):
            return RESULT_NOT_CONFIGURED
    else:
        if not trusted:
            return RESULT_NOT_CONFIGURED
        if authentication is None or str(authentication.get("authserv_id") or "").lower() not in trusted:
            return RESULT_FAIL

    return RESULT_PASS if _results_pass(authentication, from_domain) else RESULT_FAIL


def passes(authentication: dict | None, from_domain: str, trusted_authserv_ids: list[str] | None = None) -> bool:
    """Shorthand for ``evaluate(...) == RESULT_PASS``."""
    return evaluate(authentication, from_domain, trusted_authserv_ids) == RESULT_PASS


def _results_pass(authentication: dict, from_domain: str) -> bool:
    from_domain = (from_domain or "").strip().lower()
    if not from_domain:
        return False

    if authentication.get("dmarc") == "pass":
        dmarc_domain = authentication.get("dmarc_domain")
        return dmarc_domain is None or aligned(dmarc_domain, from_domain)

    if authentication.get("spf") != "pass" or authentication.get("dkim") != "pass":
        return False

    spf_domain = authentication.get("spf_domain")
    if spf_domain is None or not aligned(spf_domain, from_domain):
        return False

    return any(aligned(str(domain), from_domain) for domain in authentication.get("dkim_domains") or [])


def aligned(authenticated_domain: str, from_domain: str) -> bool:
    """The authenticated domain is the From domain or a subdomain of it."""
    authenticated_domain = (authenticated_domain or "").strip().rstrip(".").lower()
    from_domain = (from_domain or "").strip().rstrip(".").lower()
    return bool(authenticated_domain and from_domain) and (
        authenticated_domain == from_domain or authenticated_domain.endswith("." + from_domain)
    )


def domain_of(value: str | None) -> str | None:
    """The domain part of an address, ``@domain``, or a bare domain."""
    value = str(value or "").strip(' \t"<>')
    if not value:
        return None
    domain = value.rsplit("@", 1)[1] if "@" in value else value
    domain = domain.rstrip(".").lower()
    return domain or None


def _properties(text: str) -> dict:
    """``property => value``, e.g. ``header.d => example.com``; the first of each wins."""
    properties = {}
    for match in _PROPERTY_PATTERN.finditer(text):
        properties.setdefault(match.group(1).lower(), match.group(2).strip('"'))
    return properties


def _strip_comments(value: str) -> str:
    """Remove RFC 5322 comments, e.g. ``(sender IP is 192.0.2.1)``."""
    out = []
    depth = 0
    quoted = False
    i = 0
    length = len(value)
    while i < length:
        char = value[i]
        if char == "\\" and i + 1 < length:
            if depth == 0:
                out.append(char + value[i + 1])
            i += 2
            continue
        if char == '"' and depth == 0:
            quoted = not quoted
        elif not quoted and char == "(":
            depth += 1
            i += 1
            continue
        elif not quoted and char == ")" and depth > 0:
            depth -= 1
            i += 1
            continue
        if depth == 0:
            out.append(char)
        i += 1
    return "".join(out)
