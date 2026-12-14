"""Run the shared HTTP tests against a disposable Django installation."""

import base64
import hashlib
import os
import secrets
import shutil
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from wsgiref.simple_server import make_server

import django
from django.conf import settings
from django.core.management import call_command
from django.core.wsgi import get_wsgi_application
from django.test import Client
from django.utils import timezone


def seed():
    from escalated.models import ApiToken, ExtensionCode
    from tests.factories import (
        AgentProfileFactory,
        CannedResponseFactory,
        DepartmentFactory,
        MacroFactory,
        TicketFactory,
        UserFactory,
    )

    agent, other = UserFactory(), UserFactory()
    admin = UserFactory(is_staff=True, is_superuser=True)
    browser = Client()
    browser.force_login(admin)
    department = DepartmentFactory()
    department.agents.add(agent, other, admin)
    for staff in (agent, other, admin):
        AgentProfileFactory(user=staff)
    customer = UserFactory(email="customer@conformance.test")
    for assignee in (None, None, other):
        TicketFactory(requester=customer, department=department, assigned_to=assignee)
    CannedResponseFactory(created_by=admin)
    MacroFactory(created_by=admin, actions=[{"type": "set_priority", "value": "high"}])

    def token(user, abilities, kind=None):
        return ApiToken.create_token(user, "Conformance", abilities, kind=kind)["plain_text_token"]

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    extension_id = "a" * 32
    callback = f"https://{extension_id}.chromiumapp.org/"

    def grant():
        value = secrets.token_urlsafe(32)
        ExtensionCode.objects.create(
            digest=hashlib.sha256(value.encode()).hexdigest(),
            user_id=str(agent.pk),
            challenge=challenge,
            redirect_uri=callback,
            extension_id=extension_id,
            expires_at=timezone.now() + timedelta(seconds=60),
        )
        return value

    return {
        "WEB_SESSION": f"{settings.SESSION_COOKIE_NAME}={browser.session.session_key}",
        "WEB_PREFIX": "/support",
        "PAGES": str(Path(__file__).parent.resolve() / "fixtures" / "escalated-pages.json"),
        "TOKEN": token(agent, ["agent"]),
        "ADMIN_TOKEN": token(admin, ["agent", "admin"]),
        "MCP_TOKEN": token(agent, ["agent"], "mcp"),
        "REVOCABLE_TOKEN": token(agent, ["agent"]),
        "CONNECT_CODE": grant(),
        "CONNECT_CODE_2": grant(),
        "CONNECT_REDIRECT_URI": callback,
        "CONNECT_VERIFIER": verifier,
        "POSTMARK_AUTH": "postmark-inbound",
        "POSTMARK_TOKEN": settings.ESCALATED["POSTMARK_INBOUND_TOKEN"],
        "POSTMARK_PATH": "/support/inbound/postmark/",
        "FORBIDDEN_TRANSITION": "open:live",
    }


def run(suite, directory):
    os.environ["DJANGO_SETTINGS_MODULE"] = "tests.settings"
    os.environ["ESCALATED_MCP_ENABLED"] = "true"
    settings.DEBUG = False
    settings.ALLOWED_HOSTS = ["127.0.0.1"]
    settings.DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": Path(directory) / "suite.db"}}
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, "escalated.api_middleware.ApiRateLimit"]
    settings.ESCALATED.update(
        INBOUND_EMAIL_ENABLED=True,
        POSTMARK_INBOUND_TOKEN=secrets.token_hex(32),
        EMAIL_INBOUND_SECRET=secrets.token_hex(32),
    )
    django.setup()
    call_command("migrate", interactive=False, verbosity=0)
    with make_server("127.0.0.1", 0, get_wsgi_application()) as server:
        values = seed()
        values["URL"] = f"http://127.0.0.1:{server.server_port}/support/api/v1"
        env = os.environ.copy()
        for key, value in values.items():
            if os.environ.get("GITHUB_ACTIONS") and (
                "TOKEN" in key or key.startswith("CONNECT_") or key == "WEB_SESSION"
            ):
                print(f"::add-mask::{value}", flush=True)
            env["ESCALATED_CONFORMANCE_" + key] = value
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            results = [
                subprocess.run([shutil.which("npm"), "run", command], cwd=suite, env=env).returncode
                for command in ("test", "test:mail", "test:mcp", "test:ui")
            ]
            return int(any(results))
        finally:
            server.shutdown()
            worker.join()
            django.db.connections.close_all()


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        sys.exit(run(sys.argv[1], directory))
