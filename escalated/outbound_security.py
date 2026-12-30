import ipaddress
import socket
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from escalated.conf import get_setting


class UnsafeOutboundUrl(ValueError):
    """Raised when an outbound integration URL targets an unsafe destination."""


def validate_outbound_webhook_url(url: str) -> None:
    """
    Reject webhook URLs that can target local or private network resources.

    Outbound webhooks are often configured by privileged users, but treating
    their destination as trusted creates an SSRF path when workflow/admin
    access is compromised or delegated too broadly.

    To send the request too, use :func:`post_webhook`: it connects to the
    address checked here.
    """
    _checked_addresses(url)


def _checked_addresses(url: str) -> list[str] | None:
    """The public addresses the URL's host resolves to, or None when private ones are allowed."""
    if not isinstance(url, str) or not url.strip():
        raise UnsafeOutboundUrl("Webhook URL is required.")

    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise UnsafeOutboundUrl("Webhook URL must use http or https.")

    if not parsed.hostname:
        raise UnsafeOutboundUrl("Webhook URL must include a hostname.")

    if parsed.username or parsed.password:
        raise UnsafeOutboundUrl("Webhook URL must not include credentials.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeOutboundUrl("Webhook URL includes an invalid port.") from exc

    allow_private = bool(get_setting("ALLOW_PRIVATE_WEBHOOK_URLS"))
    if allow_private:
        return None

    hostname = parsed.hostname.rstrip(".")
    try:
        addresses = [ipaddress.ip_address(hostname)]
    except ValueError:
        try:
            addrinfo = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise UnsafeOutboundUrl("Webhook URL hostname could not be resolved.") from exc
        addresses = [ipaddress.ip_address(item[4][0]) for item in addrinfo]

    # ::ffff:127.0.0.1 is an IPv4 address.
    unsafe_addresses = [addr for addr in addresses if not (getattr(addr, "ipv4_mapped", None) or addr).is_global]
    if unsafe_addresses:
        raise UnsafeOutboundUrl("Webhook URL resolves to a non-public address.")
    return list(dict.fromkeys(str(addr) for addr in addresses))


def post_webhook(url: str, **kwargs) -> requests.Response:
    """
    Check the URL and POST to it, connecting only to an address that was
    checked: a second lookup could answer with another one. The Host header,
    SNI and certificate check keep the URL's hostname. Behind an HTTP proxy
    the proxy resolves the name itself.
    """
    addresses = _checked_addresses(url)
    with requests.Session() as session:
        if addresses is not None:
            adapter = _PinnedAdapter(addresses)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
        return session.post(url, allow_redirects=False, **kwargs)


class _PinnedAdapter(HTTPAdapter):
    """Connects to the given addresses instead of resolving the hostname again."""

    def __init__(self, addresses):
        self._addresses = addresses
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": self._pinned(HTTPConnectionPool),
            "https": self._pinned(HTTPSConnectionPool),
        }

    def _pinned(self, pool_class):
        addresses = self._addresses

        class Connection(pool_class.ConnectionCls):
            def _new_conn(self):
                hostname = self._dns_host
                error = None
                for address in addresses:
                    # Only while the socket opens: TLS checks the hostname after.
                    self._dns_host = address
                    try:
                        return super()._new_conn()
                    except Exception as exc:
                        error = exc
                    finally:
                        self._dns_host = hostname
                raise error

        return type("Pinned" + pool_class.__name__, (pool_class,), {"ConnectionCls": Connection})
