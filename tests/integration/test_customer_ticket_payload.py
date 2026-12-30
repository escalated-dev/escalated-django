"""What a requester gets of a ticket: named fields, and staff by name only."""

import json

import pytest
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse

from tests.factories import ReplyFactory, TagFactory, TicketFactory, UserFactory

pytestmark = pytest.mark.django_db


def test_customer_pages_carry_no_staff_data(client):
    customer = UserFactory(username="customer", email="customer@example.com", first_name="Cora", last_name="")
    agent = UserFactory(username="agent", email="agent@staff.example", first_name="Ada", last_name="")
    ticket = TicketFactory(requester=customer, assigned_to=agent, metadata={"crm": "vip-notes"})
    ticket.tags.add(TagFactory(name="Billing"))
    ReplyFactory(ticket=ticket, author=agent, body="Answer", metadata={"macro": "secret-macro"})
    ReplyFactory(ticket=ticket, author=customer, body="Thanks")
    ReplyFactory(ticket=ticket, author=agent, body="internal words", is_internal_note=True)
    assert ticket.requester_content_type == ContentType.objects.get_for_model(customer)
    client.force_login(customer)

    index = client.get(reverse("escalated:customer_ticket_list"), HTTP_X_INERTIA="true").json()["props"]
    show = client.get(reverse("escalated:customer_ticket_show", args=[ticket.pk]), HTTP_X_INERTIA="true").json()[
        "props"
    ]

    for data in (index["tickets"], show["ticket"]):
        text = json.dumps(data)
        for private in ("agent@staff.example", "vip-notes", "secret-macro", "internal words", "sla_policy"):
            assert private not in text
    row = index["tickets"]["data"][0]
    assert row["assigned_to"] == {"name": "Ada"}
    assert row["requester_email"] == "customer@example.com"
    authors = {reply["body"]: reply["author"] for reply in show["ticket"]["replies"]}
    assert authors["Answer"] == {"name": "Ada"}
    assert authors["Thanks"]["id"] == customer.pk
