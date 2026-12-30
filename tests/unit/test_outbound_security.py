"""A webhook connects to the address that was checked, not to a second lookup."""

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest

from escalated import outbound_security
from escalated.outbound_security import UnsafeOutboundUrl, post_webhook, validate_outbound_webhook_url


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "*")


@pytest.fixture
def server():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.headers["Host"])
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_port, seen
    httpd.shutdown()
    httpd.server_close()


def test_connects_to_the_checked_address_with_the_urls_host(server):
    port, seen = server
    # hook.invalid never resolves, so a second lookup would fail.
    with patch.object(outbound_security, "_checked_addresses", return_value=["127.0.0.1"]):
        response = post_webhook(f"http://hook.invalid:{port}/x", data=b"{}", timeout=5)

    assert response.status_code == 204
    assert seen == [f"hook.invalid:{port}"]


def test_tls_is_checked_against_the_hostname():
    adapter = outbound_security._PinnedAdapter(["127.0.0.1"])
    connection = adapter.poolmanager.connection_from_url("https://hook.invalid/").ConnectionCls("hook.invalid", 443)
    used = []
    with patch("urllib3.util.connection.create_connection", side_effect=lambda address, *a, **k: used.append(address)):
        connection._new_conn()

    assert used == [("127.0.0.1", 443)]
    assert connection.host == "hook.invalid"


@pytest.mark.parametrize("url", ["http://[::ffff:127.0.0.1]/", "http://169.254.169.254/", "http://10.0.0.1/"])
def test_private_addresses_are_refused(url):
    with pytest.raises(UnsafeOutboundUrl):
        validate_outbound_webhook_url(url)
