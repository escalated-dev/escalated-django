"""
Agent reply by email: a staff member answers a notification from their own
mailbox and the reply posts on the ticket as them (docs/agent-email-replies.md).
"""

import re
import uuid
from pathlib import Path

import pytest
from django.core import mail
from django.core.management import call_command

from escalated.mail import sender_authentication
from escalated.mail.inbound_message import InboundMessage
from escalated.mail.message_id_util import build_agent_reply_to, build_reply_to
from escalated.models import Attachment, Department, EscalatedSetting, InboundEmail, Permission, Reply, Role, Ticket
from escalated.services.inbound_email_service import InboundEmailService
from tests.factories import DepartmentFactory, TicketFactory, UserFactory

SECRET = "test-secret"
DOMAIN = "support.example.com"
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "email_replies"


@pytest.fixture
def reply_settings(settings):
    settings.ESCALATED = {
        **settings.ESCALATED,
        "NOTIFICATION_CHANNELS": ["email"],
        "EMAIL_DOMAIN": DOMAIN,
        "EMAIL_INBOUND_SECRET": SECRET,
        # The authserv-id dmarc_pass() writes: our own receiving server.
        "AGENT_REPLIES": {"ENABLED": True, "TRUSTED_AUTHSERV_IDS": ["mx.support.example.com"]},
    }
    return settings


def configure(settings, **agent_replies):
    settings.ESCALATED = {
        **settings.ESCALATED,
        "AGENT_REPLIES": {**settings.ESCALATED["AGENT_REPLIES"], **agent_replies},
    }


@pytest.fixture
def customer(db):
    return UserFactory(username="sam", email="sam@customer.test", first_name="Sam", last_name="Customer")


@pytest.fixture
def agent(db):
    user = UserFactory(username="dana", email="dana@example.com", first_name="Dana", last_name="Agent")
    DepartmentFactory().agents.add(user)
    return user


@pytest.fixture
def ticket(reply_settings, customer):
    return TicketFactory(requester=customer, subject="Printer on fire")


def dmarc_pass(domain="example.com"):
    return sender_authentication.from_authentication_results(f"mx.support.example.com; dmarc=pass header.from={domain}")


def agent_address(ticket, user):
    return build_agent_reply_to(ticket.pk, user.pk, SECRET, DOMAIN)


def agent_email(to, **overrides):
    attrs = {
        "from_email": "dana@example.com",
        "from_name": "Dana Agent",
        "to_email": to,
        "subject": "RE: Printer on fire",
        "body_text": "The replacement ships Monday.",
        "body_html": None,
        "message_id": f"<agent-{uuid.uuid4().hex}@example.com>",
        "authentication": dmarc_pass(),
    }
    attrs.update(overrides)
    return InboundMessage(**attrs)


def process(message):
    return InboundEmailService.process(message, adapter_name="postmark")


def rejection_notices_to(address):
    return [m for m in mail.outbox if m.to == [address] and "did not post" in m.subject]


def reply_mails_to(address):
    return [m for m in mail.outbox if m.to == [address] and "New reply on" in m.subject]


@pytest.mark.django_db
class TestPosting:
    def test_posts_an_agent_reply_on_the_ticket_and_mails_the_customer_once(self, ticket, agent):
        inbound = process(agent_email(agent_address(ticket, agent)))

        reply = Reply.objects.get()
        assert inbound.status == InboundEmail.Status.PROCESSED
        assert inbound.ticket_id == ticket.pk
        assert inbound.reply_id == reply.pk
        assert reply.ticket_id == ticket.pk
        assert reply.author == agent
        assert reply.is_internal_note is False
        assert reply.body == "The replacement ships Monday."
        assert Ticket.objects.count() == 1
        assert len(reply_mails_to("sam@customer.test")) == 1
        assert rejection_notices_to("dana@example.com") == []

    def test_finds_the_agent_address_in_delivered_to_when_the_adapter_reports_another_recipient(self, ticket, agent):
        inbound = process(
            agent_email(f"support@{DOMAIN}", headers={"Delivered-To": agent_address(ticket, agent)}),
        )

        assert inbound.status == InboundEmail.Status.PROCESSED
        assert Reply.objects.count() == 1

    def test_finds_the_agent_address_in_x_original_to(self, ticket, agent):
        inbound = process(
            agent_email(f"support@{DOMAIN}", headers={"X-Original-To": f"<{agent_address(ticket, agent)}>"}),
        )

        assert inbound.status == InboundEmail.Status.PROCESSED

    def test_keeps_todays_behaviour_for_an_agent_writing_to_the_requester_address(self, ticket, agent):
        inbound = process(agent_email(build_reply_to(ticket.pk, SECRET, DOMAIN)))

        assert inbound.status == InboundEmail.Status.PROCESSED
        assert inbound.ticket_id != ticket.pk
        assert Ticket.objects.count() == 2
        assert Reply.objects.filter(ticket=ticket).count() == 0

    def test_accepts_an_admin_who_is_not_in_a_department(self, ticket):
        admin = UserFactory(username="boss", email="boss@example.com", is_staff=True)

        inbound = process(agent_email(agent_address(ticket, admin), from_email="boss@example.com"))

        assert inbound.status == InboundEmail.Status.PROCESSED
        assert Reply.objects.get().author == admin


@pytest.mark.django_db
class TestRejections:
    def test_rejects_a_reply_from_another_from_address_and_tells_the_agent_at_their_stored_address(self, ticket, agent):
        inbound = process(agent_email(agent_address(ticket, agent), from_email="attacker@evil.test"))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == InboundEmailService.REJECT_SENDER_MISMATCH
        assert inbound.ticket_id == ticket.pk
        assert Ticket.objects.count() == 1
        assert Reply.objects.count() == 0
        assert len(rejection_notices_to("dana@example.com")) == 1
        assert rejection_notices_to("attacker@evil.test") == []
        assert reply_mails_to("sam@customer.test") == []

    def test_a_redelivered_rejected_message_is_not_processed_twice(self, ticket, agent):
        message = agent_email(agent_address(ticket, agent), from_email="attacker@evil.test")
        first = process(message)

        again = process(message)

        assert again.pk == first.pk
        assert again.status == InboundEmail.Status.REJECTED
        assert InboundEmail.objects.count() == 1
        assert len(rejection_notices_to("dana@example.com")) == 1

    def test_the_notice_is_auto_generated_and_has_no_reply_to(self, ticket, agent):
        process(agent_email(agent_address(ticket, agent), from_email="attacker@evil.test"))

        [notice] = rejection_notices_to("dana@example.com")
        assert notice.extra_headers["Auto-Submitted"] == "auto-generated"
        assert notice.reply_to == []
        assert ticket.reference in notice.subject
        assert "does not match your account" in notice.body

    def test_rejects_a_reply_that_fails_dmarc_while_authentication_is_required(self, ticket, agent):
        failed = sender_authentication.from_authentication_results(
            "mx.support.example.com; spf=fail smtp.mailfrom=example.com; dkim=none; dmarc=fail header.from=example.com"
        )

        inbound = process(agent_email(agent_address(ticket, agent), authentication=failed))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == InboundEmailService.REJECT_NOT_AUTHENTICATED
        assert Reply.objects.count() == 0
        assert Ticket.objects.count() == 1
        assert len(rejection_notices_to("dana@example.com")) == 1

    def test_rejects_a_reply_with_no_authentication_results_while_authentication_is_required(self, ticket, agent):
        inbound = process(agent_email(agent_address(ticket, agent), authentication=None))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == "not_authenticated"

    def test_rejects_header_results_while_no_trusted_authserv_id_is_configured(self, settings, ticket, agent):
        configure(settings, TRUSTED_AUTHSERV_IDS=[])

        # A passing header, as the sender could have written it themselves.
        inbound = process(agent_email(agent_address(ticket, agent)))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == InboundEmailService.REJECT_AUTHENTICATION_NOT_CONFIGURED
        assert Reply.objects.count() == 0
        assert Ticket.objects.count() == 1
        [notice] = rejection_notices_to("dana@example.com")
        assert "An administrator needs to finish the setup" in notice.body

    def test_accepts_header_results_from_a_trusted_authserv_id_set_on_the_settings_page(self, settings, ticket, agent):
        configure(settings, TRUSTED_AUTHSERV_IDS=[])
        EscalatedSetting.set("agent_replies_trusted_authserv_ids", "mx.other.test, MX.Support.Example.com")

        inbound = process(agent_email(agent_address(ticket, agent)))

        assert inbound.status == InboundEmail.Status.PROCESSED
        assert Reply.objects.count() == 1

    def test_rejects_header_results_from_an_authserv_id_that_is_not_trusted(self, ticket, agent):
        forged = sender_authentication.from_authentication_results(
            "mx.attacker.test; dmarc=pass header.from=example.com"
        )

        inbound = process(agent_email(agent_address(ticket, agent), authentication=forged))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == InboundEmailService.REJECT_NOT_AUTHENTICATED
        assert Reply.objects.count() == 0

    def test_accepts_ses_verdicts_with_no_trusted_authserv_id_configured(self, settings, ticket, agent):
        configure(settings, TRUSTED_AUTHSERV_IDS=[])
        ses = sender_authentication.from_ses_receipt(
            {"spfVerdict": {"status": "PASS"}, "dkimVerdict": {"status": "PASS"}, "dmarcVerdict": {"status": "PASS"}},
            "dana@example.com",
        )

        inbound = process(agent_email(agent_address(ticket, agent), authentication=ses))

        assert inbound.status == InboundEmail.Status.PROCESSED
        assert Reply.objects.count() == 1

    def test_accepts_an_unauthenticated_reply_when_authentication_is_not_required(self, settings, ticket, agent):
        configure(settings, REQUIRE_AUTHENTICATION=False)

        inbound = process(agent_email(agent_address(ticket, agent), authentication=None))

        assert inbound.status == InboundEmail.Status.PROCESSED
        assert Reply.objects.count() == 1

    @pytest.mark.parametrize("tamper", ["mac", "user", "ticket"])
    def test_rejects_a_tampered_or_re_pointed_address_without_a_notice(self, ticket, agent, tamper):
        other = UserFactory(username="other", email="other@example.com")
        DepartmentFactory().agents.add(other)
        address = agent_address(ticket, agent)
        if tamper == "mac":
            address = re.sub(r"\.[a-f0-9]{16}@", ".0123456789abcdef@", address)
        elif tamper == "user":
            address = address.replace(f".a{agent.pk}.", f".a{other.pk}.")
        else:
            address = address.replace(f"reply+{ticket.pk}.", f"reply+{ticket.pk + 1}.")

        inbound = process(agent_email(address))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == InboundEmailService.REJECT_INVALID_ADDRESS
        assert Ticket.objects.count() == 1
        assert Reply.objects.count() == 0
        assert [m for m in mail.outbox if "did not post" in m.subject] == []

    def test_rejects_a_signed_address_for_a_user_who_no_longer_exists_without_a_notice(self, ticket):
        address = build_agent_reply_to(ticket.pk, 999999, SECRET, DOMAIN)

        inbound = process(agent_email(address))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == InboundEmailService.REJECT_UNKNOWN_USER
        assert [m for m in mail.outbox if "did not post" in m.subject] == []

    def test_rejects_a_signed_address_for_a_ticket_that_no_longer_exists(self, ticket, agent):
        address = build_agent_reply_to(ticket.pk + 100, agent.pk, SECRET, DOMAIN)

        inbound = process(agent_email(address))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == InboundEmailService.REJECT_TICKET_NOT_FOUND
        assert Ticket.objects.count() == 1
        assert len(rejection_notices_to("dana@example.com")) == 1

    def test_rejects_a_reply_from_an_agent_who_lost_access_to_the_tickets_department(self, settings, ticket, agent):
        settings.ESCALATED = {**settings.ESCALATED, "VISIBILITY": "department"}
        department = DepartmentFactory()
        ticket.department = department
        ticket.save()

        inbound = process(agent_email(agent_address(ticket, agent)))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == InboundEmailService.REJECT_NO_ACCESS
        assert Reply.objects.count() == 0
        assert len(rejection_notices_to("dana@example.com")) == 1

        # Back in the department, the same kind of reply posts.
        department.agents.add(agent)
        assert process(agent_email(agent_address(ticket, agent))).status == InboundEmail.Status.PROCESSED

    def test_rejects_a_reply_from_someone_who_is_no_longer_staff(self, ticket, agent):
        for department in Department.objects.filter(agents=agent):
            department.agents.remove(agent)

        inbound = process(agent_email(agent_address(ticket, agent)))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == "no_access"

    def test_rejects_a_reply_from_a_deactivated_account(self, ticket, agent):
        agent.is_active = False
        agent.save()

        inbound = process(agent_email(agent_address(ticket, agent)))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == "no_access"

    def test_rejects_a_reply_from_a_domain_that_is_not_allowed(self, settings, ticket, agent):
        configure(settings, ALLOWED_DOMAINS=["corp.example.net"])

        inbound = process(agent_email(agent_address(ticket, agent)))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == "domain_not_allowed"

        EscalatedSetting.set("agent_replies_allowed_domains", "example.com, corp.example.net")
        assert process(agent_email(agent_address(ticket, agent))).status == InboundEmail.Status.PROCESSED

    def test_rejects_an_agent_reply_with_nothing_above_the_quote(self, ticket, agent):
        inbound = process(
            agent_email(
                agent_address(ticket, agent),
                body_text=(
                    "On Tue, Dec 9, 2026 at 10:15 AM Acme <x@y.test> wrote:\n> ##- Reply above this line -##\n> old"
                ),
            )
        )

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == "empty_body"
        assert Reply.objects.count() == 0

    def test_rate_limits_rejection_notices_per_person(self, ticket, agent):
        for i in range(5):
            process(agent_email(agent_address(ticket, agent), from_email=f"spoof{i}@evil.test"))

        assert InboundEmail.objects.filter(status=InboundEmail.Status.REJECTED).count() == 5
        assert len(rejection_notices_to("dana@example.com")) == 3

    def test_sends_no_rejection_notice_when_notices_are_turned_off(self, ticket, agent):
        EscalatedSetting.set("agent_replies_notify_on_rejection", "0")

        inbound = process(agent_email(agent_address(ticket, agent), from_email="x@evil.test"))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert [m for m in mail.outbox if "did not post" in m.subject] == []

    def test_ignores_an_out_of_office_reply_from_an_agent_without_a_notice(self, ticket, agent):
        inbound = process(
            agent_email(
                agent_address(ticket, agent),
                headers={"Auto-Submitted": "auto-replied"},
                body_text="I am out of the office until Monday.",
                authentication=None,
            )
        )

        assert inbound.status == InboundEmail.Status.IGNORED
        assert Reply.objects.count() == 0
        assert Ticket.objects.count() == 1
        assert [m for m in mail.outbox if "did not post" in m.subject] == []

    def test_refuses_a_note_from_an_agent_without_the_internal_note_permission(self, settings, ticket, agent):
        call_command("seed_permissions", verbosity=0)
        settings.ESCALATED = {**settings.ESCALATED, "ACCESS": {"roles_permissions": True}}
        role = Role.objects.create(name="Replier", slug="replier")
        role.permissions.set(Permission.objects.filter(slug="reply.create"))
        role.users.add(agent)

        note = process(agent_email(agent_address(ticket, agent), body_text="#note\nChecked the logs."))
        reply = process(agent_email(agent_address(ticket, agent)))

        assert note.status == InboundEmail.Status.REJECTED
        assert note.error_message == "no_access"
        assert reply.status == InboundEmail.Status.PROCESSED

    def test_refuses_a_reply_from_an_agent_without_the_reply_permission(self, settings, ticket, agent):
        call_command("seed_permissions", verbosity=0)
        settings.ESCALATED = {**settings.ESCALATED, "ACCESS": {"roles_permissions": True}}

        inbound = process(agent_email(agent_address(ticket, agent)))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == "no_access"


@pytest.mark.django_db
class TestBody:
    @pytest.mark.parametrize(
        "fixture,expected",
        [
            ("gmail.txt", "I've reset the printer queue. Can you try again and let me know?\n\nDana"),
            ("outlook.txt", "Hi Sam,\n\nThe replacement ships Monday.\n\nRegards,\nDana Agent"),
            ("apple-macos.txt", "Will do, I'll send the label today."),
        ],
        ids=["Gmail", "Outlook", "Apple Mail"],
    )
    def test_saves_only_the_new_text_of_an_agent_reply_with_quoted_history(self, ticket, agent, fixture, expected):
        body = (FIXTURES / fixture).read_bytes().decode("utf-8")

        process(agent_email(agent_address(ticket, agent), body_text=body))

        assert Reply.objects.get().body == expected

    def test_saves_only_the_new_markup_of_an_html_only_agent_reply(self, ticket, agent):
        html = (FIXTURES / "outlook.html").read_text(encoding="utf-8")

        process(agent_email(agent_address(ticket, agent), body_text=None, body_html=html))

        body = Reply.objects.get().body
        assert "<i>Monday</i>" in body
        assert "From:" not in body
        assert "Reply above this line" not in body

    def test_saves_a_note_reply_as_an_internal_note_and_does_not_mail_the_customer(self, ticket, agent):
        process(
            agent_email(
                agent_address(ticket, agent),
                body_text=(
                    "\n#note\nCustomer is on the legacy plan, check billing first.\n\n"
                    "On Tue, Dec 9, 2026 at 10:15 AM Acme <x@y.test> wrote:\n> old"
                ),
            )
        )

        reply = Reply.objects.get()
        assert reply.is_internal_note is True
        assert reply.body == "Customer is on the legacy plan, check billing first."
        assert reply.author == agent
        assert [m for m in mail.outbox if m.to == ["sam@customer.test"]] == []

    def test_reads_note_case_insensitively(self, ticket, agent):
        process(agent_email(agent_address(ticket, agent), body_text="  #NOTE  \nChecked."))

        assert Reply.objects.get().is_internal_note is True

    def test_reads_note_in_an_html_only_reply(self, ticket, agent):
        process(
            agent_email(
                agent_address(ticket, agent),
                body_text=None,
                body_html="<div>#note<br></div><div>Checked the <b>logs</b>.</div>",
            )
        )

        reply = Reply.objects.get()
        assert reply.is_internal_note is True
        assert "#note" not in reply.body
        assert "<b>logs</b>" in reply.body

    def test_treats_note_only_as_an_exact_first_line(self, ticket, agent):
        process(agent_email(agent_address(ticket, agent), body_text="See #note below\n#note"))

        assert Reply.objects.get().is_internal_note is False

    def test_stores_attachments_on_the_agent_reply(self, settings, tmp_path, ticket, agent):
        settings.MEDIA_ROOT = str(tmp_path)

        process(
            agent_email(
                agent_address(ticket, agent),
                attachments=[
                    {"filename": "label.pdf", "content_type": "application/pdf", "size": 9, "data": b"pdf bytes"}
                ],
            )
        )

        reply = Reply.objects.get()
        assert Attachment.objects.filter(object_id=reply.pk).count() == 1


@pytest.mark.django_db
class TestSwitch:
    def test_reserves_agent_addresses_while_the_feature_is_off(self, settings, ticket, agent):
        configure(settings, ENABLED=False)

        inbound = process(agent_email(agent_address(ticket, agent)))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == InboundEmailService.REJECT_INVALID_ADDRESS
        assert Ticket.objects.count() == 1
        assert Reply.objects.filter(ticket=ticket).count() == 0

    def test_reserves_agent_addresses_without_an_inbound_secret(self, settings, ticket, agent):
        settings.ESCALATED = {**settings.ESCALATED, "EMAIL_INBOUND_SECRET": ""}

        inbound = process(agent_email(agent_address(ticket, agent)))

        assert inbound.status == InboundEmail.Status.REJECTED
        assert inbound.error_message == InboundEmailService.REJECT_INVALID_ADDRESS
        assert Ticket.objects.count() == 1
        assert Reply.objects.count() == 0

    def test_lets_the_admin_setting_switch_agent_replies_on_over_config(self, settings, ticket, agent):
        configure(settings, ENABLED=False)
        EscalatedSetting.set("agent_replies_enabled", "1")

        assert process(agent_email(agent_address(ticket, agent))).status == InboundEmail.Status.PROCESSED
        assert Reply.objects.count() == 1

    def test_leaves_a_resolved_ticket_resolved_after_an_agent_reply_by_default(self, ticket, agent):
        Ticket.objects.filter(pk=ticket.pk).update(status=Ticket.Status.RESOLVED)

        process(agent_email(agent_address(ticket, agent)))

        assert Ticket.objects.get(pk=ticket.pk).status == Ticket.Status.RESOLVED
