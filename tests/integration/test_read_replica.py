"""Reads go to a replica and writes to the primary: what is written must not refer to a replica's objects."""

import json
from contextlib import suppress

import pytest
from django.db import connections
from django.test import Client
from django.urls import reverse

from escalated.models import Contact, EscalatedSetting, Ticket
from tests.factories import DepartmentFactory
from tests.guest_proof import proof

pytestmark = pytest.mark.django_db

EMAIL = "ann@example.com"


class ReadReplica:
    def db_for_read(self, model, **hints):
        return "replica"

    def db_for_write(self, model, **hints):
        return "default"


@pytest.fixture
def use_replica(settings):
    """Call it once the data exists. The replica is the same database under a second name."""

    def start():
        connections["replica"] = connections["default"]
        settings.DATABASE_ROUTERS = [ReadReplica()]

    yield start
    settings.DATABASE_ROUTERS = []
    with suppress(AttributeError):
        del connections["replica"]


@pytest.mark.parametrize("surface", ["guest", "widget", "mobile", "chat"])
def test_a_guest_opens_a_ticket(use_replica, surface):
    department = DepartmentFactory()
    contact = Contact.objects.create(email=EMAIL, name="Ann")
    for key in ("widget_enabled", "chat_enabled"):
        EscalatedSetting.set(key, "1")
    urls = {
        "guest": reverse("escalated:guest_ticket_store"),
        "widget": reverse("escalated:widget_contract_tickets"),
        "mobile": "/support/api/v1/mobile/guest/tickets",
        "chat": reverse("escalated:widget_contract_chat_start"),
    }
    body = {
        **{"name": "Ann", "email": EMAIL, "subject": "Help", "description": "Broken"},
        **proof(EMAIL, "chat" if surface == "chat" else "ticket"),
        "department_id": department.pk,
    }
    use_replica()
    response = Client().post(urls[surface], json.dumps(body), content_type="application/json")
    assert response.status_code in (201, 302)
    ticket = Ticket.unrestricted.get()
    assert ticket.department_id == department.pk
    assert ticket.contact_id == (None if surface == "chat" else contact.pk)
