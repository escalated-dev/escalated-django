"""Fields of the wrong type or size on public and customer routes are refused, never a server error."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client
from django.urls import reverse

from escalated.models import Article, ArticleCategory, EscalatedSetting, Reply, SatisfactionRating, Ticket
from escalated.request_data import load_json
from tests.factories import DepartmentFactory, TicketFactory, UserFactory
from tests.guest_proof import grant, proof

pytestmark = pytest.mark.django_db

EMAIL = "ann@example.com"
FIELDS = {"name": "Ann", "email": EMAIL, "subject": "Help", "description": "Broken"}
LONE_SURROGATE = "a\ud800b"
UNUSABLE = [
    ("department_id", ["a"]),
    ("department_id", {"a": 1}),
    ("department_id", float("inf")),
    ("department_id", 10**30),
    ("department_id", True),
    ("department_id", "²"),
    ("department_id", 999999),
    ("priority", ["high"]),
    ("priority", float("inf")),
    ("priority", "x" * 30),
    ("name", "x" * 256),
    ("subject", "x" * 501),
]
SURFACES = ["guest", "widget", "mobile", "chat", "customer"]
# Not a field of that form.
NOT_ASKED = {("chat", "priority"), ("chat", "subject"), ("customer", "name")}
CASES = [
    (surface, field, value) for surface in SURFACES for field, value in UNUSABLE if (surface, field) not in NOT_ASKED
]


@pytest.fixture(autouse=True)
def _guest_surfaces():
    for key in ("widget_enabled", "chat_enabled", "guest_tickets_enabled"):
        EscalatedSetting.set(key, "1")
    cache.clear()


@pytest.fixture
def customer(client):
    user = UserFactory(username="customer")
    client.force_login(user)
    return user


def send(client, url, body):
    return client.post(url, json.dumps(body), content_type="application/json", headers={"X-Inertia": "true"})


@pytest.mark.parametrize(("surface", "field", "value"), CASES)
def test_ticket_fields_that_cannot_be_used_are_refused(client, surface, field, value, customer):
    DepartmentFactory(pk=1)  # True must not be read as 1.
    urls = {
        "guest": reverse("escalated:guest_ticket_store"),
        "widget": reverse("escalated:widget_contract_tickets"),
        "mobile": "/support/api/v1/mobile/guest/tickets",
        "chat": reverse("escalated:widget_contract_chat_start"),
        "customer": reverse("escalated:customer_ticket_store"),
    }
    body = {**FIELDS, **proof(EMAIL, "chat" if surface == "chat" else "ticket"), field: value}
    response = send(client if surface == "customer" else Client(), urls[surface], body)
    if surface in ("guest", "customer"):
        assert response.status_code == 200
        errors = response.json()["props"]["errors"]
        assert ("guest_name" if (surface, field) == ("guest", "name") else field) in errors
    else:
        assert response.status_code == 422
        assert field in response.json()["errors"]
    assert not Ticket.unrestricted.exists()


@pytest.mark.parametrize("surface", ["guest", "customer"])
def test_an_active_department_and_an_empty_priority_are_accepted(client, surface, customer):
    department = DepartmentFactory()
    url = reverse(f"escalated:{surface}_ticket_store")
    body = {**FIELDS, **proof(EMAIL), "department_id": str(department.pk), "priority": ""}
    assert send(client, url, body).status_code == 302
    ticket = Ticket.unrestricted.get()
    assert (ticket.department, ticket.priority) == (department, "medium")


def test_text_no_database_can_store_is_cleaned(client, customer):
    ticket = TicketFactory(guest_email=EMAIL)
    token = grant(ticket)
    url = reverse("escalated:guest_ticket_reply", args=[token])
    assert send(Client(), url, {"body": LONE_SURROGATE}).status_code == 302
    Ticket.objects.filter(pk=ticket.pk).update(
        status="closed",
        requester_content_type=ContentType.objects.get_for_model(customer),
        requester_object_id=customer.pk,
    )
    url = reverse("escalated:customer_ticket_rate", args=[ticket.pk])
    assert send(client, url, {"rating": 5, "comment": LONE_SURROGATE}).status_code == 302
    body = {**FIELDS, "subject": LONE_SURROGATE, **proof(EMAIL)}
    assert send(Client(), reverse("escalated:widget_contract_tickets"), body).status_code == 201
    body = {"email": EMAIL, "reference": LONE_SURROGATE, **proof(EMAIL, "lookup")}
    assert send(Client(), reverse("escalated:widget_lookup"), body).json() == {"data": []}

    stored = [Reply.objects.get().body, SatisfactionRating.objects.get().comment, Ticket.objects.latest("pk").subject]
    assert all(text.startswith("a") and text.endswith("b") and text.isprintable() for text in stored)


def test_load_json():
    assert load_json('{"a\\u0000": ["b\\u0000c", "\\ud83d\\ude00", 1, null]}') == {"a": ["bc", "\U0001f600", 1, None]}
    with pytest.raises(ValueError):
        load_json("[" * 200000)


def test_json_nested_too_deeply_is_a_bad_request():
    url = reverse("escalated:widget_contract_tickets")
    assert Client().post(url, "[" * 200000, content_type="application/json").status_code == 400


@pytest.mark.parametrize("category", ["²", "9" * 30, "9" * 5000, "-1", "x"])
def test_an_unknown_knowledge_base_category_shows_no_articles(client, customer, category):
    EscalatedSetting.set("knowledge_base_enabled", "1")
    Article.objects.create(title="A", slug="a", body="b", status="published")
    response = client.get(reverse("escalated:customer_kb_index"), {"category": category}, headers={"X-Inertia": "true"})
    assert response.status_code == 200
    assert response.json()["props"]["articles"]["data"] == []


def test_the_cloud_checks_the_department_of_its_own_tickets(client, settings):
    settings.ESCALATED = {**settings.ESCALATED, "MODE": "cloud"}
    client.force_login(UserFactory(username="cloudy"))
    data = {"subject": "S", "description": "D", "department_id": "987654"}
    with patch("escalated.views.customer.TicketService") as service:
        service.return_value.create.return_value = SimpleNamespace(pk=1, reference="ESC-1")
        client.post(reverse("escalated:customer_ticket_store"), data)
    assert service.return_value.create.call_args.args[1]["department_id"] == "987654"


def test_a_knowledge_base_category_may_have_any_key(client, customer):
    EscalatedSetting.set("knowledge_base_enabled", "1")
    category = ArticleCategory.objects.create(pk=10**18, name="C", slug="c")
    Article.objects.create(title="A", slug="a", body="b", status="published", category=category)
    url = reverse("escalated:customer_kb_index")
    response = client.get(url, {"category": str(category.pk)}, headers={"X-Inertia": "true"})
    assert [article["slug"] for article in response.json()["props"]["articles"]["data"]] == ["a"]
