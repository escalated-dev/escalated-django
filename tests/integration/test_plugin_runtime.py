"""The bridge against a stand-in runtime in its own process.

It speaks the protocol of @escalated-dev/plugin-runtime 0.2: manifests keyed by
plugin name, ``plugins`` as the list of active plugins, ``host_call_id`` on ctx
calls and version 1 of the HTTP contract.
"""

import base64
import json
import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.auth.models import AnonymousUser
from django.http import Http404
from django.urls.resolvers import RegexPattern, URLResolver

from escalated.bridge import plugin_bridge
from escalated.bridge.plugin_bridge import PluginBridge
from escalated.bridge.plugin_store_record import PluginStoreRecord
from escalated.bridge.route_registrar import RouteRegistrar
from escalated.conf import DEFAULTS
from escalated.plugin_models import EscalatedPlugin
from tests.factories import UserFactory

RUNTIME = """
import json, sys, time

waiting = []
NAMES = ["demo", "@acme/plugin-crm"]
sent = 0


def write(message):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\\n")
    sys.stdout.flush()


def ctx(call, method, **params):
    global sent
    sent += 1
    write({"id": sent, "method": method, "params": {"plugin": "demo", "host_call_id": call, **params}})
    while True:
        message = json.loads(sys.stdin.readline())
        if "method" not in message:
            return message.get("result")
        waiting.append(message)


while True:
    line = "" if waiting else sys.stdin.readline()
    if not waiting and not line:
        break
    message = waiting.pop(0) if waiting else json.loads(line)
    method, params, call = message["method"], message["params"], message["id"]
    result = None
    if method == "handshake":
        result = {"compatible": True, "protocol_version": "1.0", "host_call_ids": True, "http_contract_versions": [1]}
    elif method == "manifest":
        endpoints = [{"method": "GET", "path": "/items/:id"}, {"method": "POST", "path": "/items/:id"}]
        result = {
            name: {"name": name, "endpoints": endpoints, "webhooks": [{"method": "POST", "path": "/in"}]}
            for name in NAMES
        }
    elif method == "action":
        for name in params.get("plugins", NAMES):
            ctx(call, "ctx.store.insert", collection="ran", data={"by": name})
    elif params.get("path") == "/steal":
        ctx(call, "ctx.store.insert", plugin="@acme/plugin-crm", collection="ran", data={"by": "demo"})
        ctx(call, "ctx.store.insert", collection="ran", data={"by": "itself"})
    elif method == "filter":
        if params["hook"] == "noisy":
            sys.stderr.write(("x" * 99 + "\\n") * 3000)
            sys.stderr.flush()
        result = params["value"] + " é"
    elif method == "badge":
        if params["component"] == "Slow":
            time.sleep(1.5)
        if params["component"] == "Stuck":
            time.sleep(20)
        result = str((ctx(call, "ctx.currentUser") or {}).get("id"))
    else:
        result = params
    write({"id": call, "result": result})
"""


@pytest.fixture
def bridge(tmp_path, settings):
    script = tmp_path / "runtime.py"
    script.write_text(RUNTIME, encoding="utf-8")
    command = f'"{sys.executable}" -X utf8 "{script}"'
    settings.ESCALATED = {
        **settings.ESCALATED,
        "SDK_ENABLED": True,
        # With a second command a POSIX shell stays, and the runtime is its child.
        "RUNTIME_COMMAND": command if os.name == "nt" else f"{command}; true",
        "RUNTIME_CWD": str(tmp_path),
    }
    with patch.object(PluginBridge, "_is_runtime_available", return_value=True):
        bridge = PluginBridge()
        bridge.boot()
        yield bridge
        bridge._teardown()


def test_manifests_keyed_by_plugin_name_are_loaded_with_their_routes(bridge):
    assert bridge.is_booted()
    assert list(bridge.get_manifests()) == ["demo", "@acme/plugin-crm"]
    routes = {str(pattern.pattern) for pattern in bridge.get_plugin_urls()}
    assert routes == {
        "api/plugins/demo/items/<str:id>",
        "webhooks/plugins/demo/in",
        "api/plugins/acme--plugin-crm/items/<str:id>",
        "webhooks/plugins/acme--plugin-crm/in",
    }


@pytest.mark.django_db
def test_a_deactivated_plugin_does_not_run(bridge):
    EscalatedPlugin.objects.create(slug="acme--plugin-crm", is_active=False)

    bridge.dispatch_action("ticket.created", {"id": 1})

    assert [record.data["by"] for record in PluginStoreRecord.objects.filter(collection="ran")] == ["demo"]
    assert bridge.call_endpoint("demo", "GET", "/items/:id")["plugin"] == "demo"
    with pytest.raises(Http404):
        bridge.call_endpoint("@acme/plugin-crm", "GET", "/items/:id")


@pytest.mark.django_db
def test_endpoints_and_webhooks_get_the_http_contract(bridge, rf):
    raw = b'{"a": 1}'

    def send(route, user, **kwargs):
        view = next(p.callback for p in bridge.get_plugin_urls() if str(p.pattern) == route)
        request = rf.post("/x?q=1", data=raw, content_type="application/json", REMOTE_ADDR="203.0.113.9")
        request.user = user
        return json.loads(view(request, **kwargs).content)

    staff = UserFactory(is_staff=True, is_superuser=True)
    endpoint = send("api/plugins/demo/items/<str:id>", staff, id="7")
    webhook = send("webhooks/plugins/demo/in", AnonymousUser())

    assert endpoint["method"] == "POST"
    assert endpoint["params"] == {"id": "7"}
    for sent in (endpoint, webhook):
        assert sent["httpContract"] == 1
        assert base64.b64decode(sent["rawBodyBase64"]) == raw
        assert sent["clientIp"] == "203.0.113.9"
        assert sent["body"] == {"a": 1}
        assert sent["query"] == {"q": "1"}


@pytest.mark.django_db
def test_a_runtime_that_writes_a_lot_to_stderr_keeps_answering(bridge):
    with patch.object(plugin_bridge, "TIMEOUT_FILTER", 20):
        assert bridge.apply_filter("noisy", "é") == "é é"


def _user(pk):
    return SimpleNamespace(pk=pk, is_authenticated=True, email="", get_full_name=lambda: "")


def test_threads_do_not_share_the_acting_user(bridge):
    answers = {}

    def ask(pk):
        answers[pk] = [bridge.badge("demo", "Count", _user(pk)) for _ in range(5)]

    threads = [threading.Thread(target=ask, args=(pk,)) for pk in (1, 2, 3, 4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)

    assert answers == {pk: [str(pk)] * 5 for pk in (1, 2, 3, 4)}


def test_a_late_answer_does_not_reach_the_next_call(bridge):
    with patch.object(plugin_bridge, "TIMEOUT_FILTER", 0.5):
        started = time.monotonic()
        assert bridge.badge("demo", "Slow", _user(1)) is None
        assert time.monotonic() - started < 1.4

    # The slow call asks for its user while this one waits, and is refused.
    asked = []
    current_user = bridge._context_handler._current_user
    with patch.object(
        bridge._context_handler, "_current_user", side_effect=lambda p: asked.append(1) or current_user(p)
    ):
        assert bridge.badge("demo", "Count", _user(2)) == "2"
    assert asked == [1]


@pytest.mark.django_db
def test_a_runtime_that_does_not_read_is_replaced(bridge):
    with patch.object(plugin_bridge, "TIMEOUT_FILTER", 0.5):
        assert bridge.badge("demo", "Stuck", _user(1)) is None
        stuck = bridge._rpc
        started = time.monotonic()
        value = "x" * 2_000_000
        assert bridge.apply_filter("title", value) == value  # More than the pipe holds.
        assert time.monotonic() - started < 10

    assert bridge.apply_filter("title", "Hi") == "Hi é"
    assert bridge._rpc is not stuck
    while not stuck._stdin.closed and time.monotonic() - started < 15:
        time.sleep(0.05)
    assert stuck._stdin.closed


def test_the_default_command_is_the_runtimes_entry_point():
    expected = "node node_modules/@escalated-dev/plugin-runtime/build/bin/escalated-plugins.js"
    assert plugin_bridge.DEFAULT_RUNTIME_COMMAND == expected
    assert DEFAULTS["RUNTIME_COMMAND"] == expected


@pytest.mark.django_db
def test_a_plugin_cannot_act_as_another_one(bridge):
    bridge.call_endpoint("demo", "GET", "/steal")

    assert list(PluginStoreRecord.objects.values_list("plugin", "data")) == [("demo", {"by": "itself"})]


class _Bridge:
    """Answers each call with what it was, or with a set result."""

    result = None

    def call_webhook(self, plugin, method, path, body, headers, transport=None):
        return self.result or {"method": method, "path": path, "params": transport["params"]}


@pytest.fixture
def webhooks(rf):
    bridge = _Bridge()
    registrar = RouteRegistrar(bridge)
    paths = [("GET", "/items/:id"), ("POST", "/items/sync"), ("DELETE", "/items/:key")]
    registrar.register_all({"demo": {"webhooks": [{"method": m, "path": p} for m, p in paths]}})
    patterns = registrar.get_url_patterns()
    resolver = URLResolver(RegexPattern(r"^/"), patterns)

    def send(method, path):
        match = resolver.resolve(f"/webhooks/plugins/demo{path}")
        return match.func(rf.generic(method, "/x"), *match.args, **match.kwargs)

    send.bridge, send.patterns = bridge, patterns
    return send


def test_literal_paths_come_first_and_every_method_is_found(webhooks):
    def called(method, path):
        return json.loads(webhooks(method, path).content)

    assert called("POST", "/items/sync") == {"method": "POST", "path": "/items/sync", "params": {}}
    assert called("GET", "/items/sync") == {"method": "GET", "path": "/items/:id", "params": {"id": "sync"}}
    assert called("DELETE", "/items/7") == {"method": "DELETE", "path": "/items/:key", "params": {"key": "7"}}
    refused = webhooks("PUT", "/items/7")
    assert (refused.status_code, refused["Allow"]) == (405, "DELETE, GET")


def test_route_names_have_no_colon(webhooks):
    names = [pattern.name for pattern in webhooks.patterns]
    assert "escalated.plugin.demo.webhook.get.items.id" in names
    assert not [name for name in names if ":" in name]


def test_a_plugin_can_spell_out_its_http_response(webhooks):
    webhooks.bridge.result = {
        "__escalated_http": 1,
        "status": 201,
        "headers": {"Content-Type": "text/xml", "X-Plugin": "yes"},
        "format": "text",
        "body": "<ok/>",
    }
    response = webhooks("POST", "/items/sync")
    assert (response.status_code, response.content) == (201, b"<ok/>")
    assert (response["Content-Type"], response["X-Plugin"]) == ("text/xml", "yes")

    for wrong in ({"status": 99}, {"headers": {"Set-Cookie": "a=b"}}, {"headers": {"X-A": "a\nb"}}, {"body": {}}):
        webhooks.bridge.result = {**webhooks.bridge.result, "headers": {}, **wrong}
        assert webhooks("POST", "/items/sync").status_code == 502
        webhooks.bridge.result = {**webhooks.bridge.result, "status": 201, "body": "<ok/>"}
