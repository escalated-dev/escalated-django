"""
ADR 2026-10-29-configurable-access-features: two-factor is an install-level
switch (ESCALATED["ACCESS"]["two_factor"] / ESCALATED_TWO_FACTOR). Off, the
enrolment and challenge routes answer 404 and nobody is challenged. On, a staff
user with a confirmed enrolment must pass Auth/TwoFactorChallenge in their
session before any admin or agent view, and admins can require everyone to enrol.
"""

import json
import time

import pyotp
import pytest
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.db import SessionStore
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.db.models.signals import pre_delete
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from escalated.access import mark_two_factor_passed
from escalated.bridge.route_registrar import RouteRegistrar
from escalated.models import EscalatedSetting, TwoFactor
from escalated.services.two_factor_service import TwoFactorService
from tests.factories import ApiTokenFactory, DepartmentFactory, TicketFactory, UserFactory

pytestmark = pytest.mark.django_db

CHALLENGE = "/support/two-factor/challenge/"
ENROL = "/support/admin/settings/two-factor/"
SHARE = "escalated.middleware.EscalatedInertiaShareMiddleware"

_seq = iter(range(10_000))


@pytest.fixture(autouse=True)
def setup(settings):
    cache.clear()
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, SHARE]


def turn_on(settings, **two_factor):
    settings.ESCALATED = {**settings.ESCALATED, "ACCESS": {"two_factor": True}, "TWO_FACTOR": two_factor}


def staff(kind="agent"):
    n = next(_seq)
    if kind == "admin":
        return UserFactory(username=f"tfadmin{n}", is_staff=True, is_superuser=True)
    user = UserFactory(username=f"tfagent{n}")
    DepartmentFactory().agents.add(user)
    return user


def enrol(user, recovery=("AAAA1111-BBBB2222", "CCCC3333-DDDD4444")):
    secret = pyotp.random_base32(32)
    TwoFactor.objects.create(user=user, secret=secret, recovery_codes=list(recovery), confirmed_at=timezone.now())
    return secret


def code(secret, offset=0):
    return pyotp.TOTP(secret).at(int(time.time()) + offset * 30)


def wrong_code(secret):
    """Six digits that are not a code for any step near now."""
    valid = {code(secret, offset) for offset in range(-2, 3)}
    return next(c for c in (str(n).zfill(6) for n in range(10)) if c not in valid)


def get(client, url):
    return client.get(url, HTTP_X_INERTIA="true")


def post(client, url, data, json_api=False):
    extra = {"HTTP_ACCEPT": "application/json"} if json_api else {"HTTP_X_INERTIA": "true"}
    return client.post(url, data=json.dumps(data), content_type="application/json", **extra)


# --- Switched off (the default) ----------------------------------------------


def test_does_not_challenge_and_hides_the_two_factor_routes_while_off(client):
    user = staff("admin")
    enrol(user)
    client.force_login(user)
    assert get(client, reverse("escalated:agent_dashboard")).status_code == 200
    assert get(client, ENROL).status_code == 404
    assert post(client, ENROL + "setup/", {}).status_code == 404
    assert get(client, CHALLENGE).status_code == 404
    assert post(client, CHALLENGE, {"code": "000000"}).status_code == 404


def test_shares_the_switch_off_and_ignores_the_requirement(client):
    EscalatedSetting.set("two_factor_required", "1")
    client.force_login(staff())
    props = get(client, reverse("escalated:agent_dashboard")).json()["props"]
    assert props["escalated"]["features"]["two_factor"] is False
    assert props["escalated"]["two_factor_required"] is False


def test_cannot_be_turned_on_from_the_settings_store(client):
    for key in ("two_factor", "access.two_factor", "ESCALATED_TWO_FACTOR"):
        EscalatedSetting.set(key, "1")
    user = staff()
    enrol(user)
    client.force_login(user)
    assert get(client, reverse("escalated:agent_dashboard")).status_code == 200


# --- Switched on ---------------------------------------------------------------


def test_sends_an_enrolled_user_to_the_challenge_from_agent_and_admin_pages(client, settings):
    turn_on(settings)
    user = staff("admin")
    enrol(user)
    client.force_login(user)
    for url in (reverse("escalated:agent_dashboard"), reverse("escalated:admin_departments_index")):
        response = get(client, url)
        assert response.status_code == 302
        assert response["Location"] == CHALLENGE
    response = client.get(reverse("escalated:agent_ticket_list"), HTTP_ACCEPT="application/json")
    assert response.status_code == 403
    assert response.json()["two_factor_required"] is True


def test_renders_the_shared_challenge_page_with_the_action(client, settings):
    turn_on(settings)
    user = staff()
    enrol(user)
    client.force_login(user)
    page = get(client, CHALLENGE).json()
    assert page["component"] == "Escalated/Auth/TwoFactorChallenge"
    assert page["props"]["action"] == f"http://testserver{CHALLENGE}"
    assert "error" in page["props"]


def test_accepts_a_valid_code_and_returns_to_the_page_asked_for(client, settings):
    turn_on(settings)
    user = staff()
    secret = enrol(user)
    ticket = TicketFactory()
    client.force_login(user)
    target = reverse("escalated:agent_ticket_show", args=[ticket.pk])

    assert get(client, target)["Location"] == CHALLENGE
    response = post(client, CHALLENGE, {"code": code(secret)})
    assert response.status_code == 303
    assert response["Location"] == target
    assert get(client, target).status_code == 200


def test_refuses_a_wrong_code_with_a_code_error(client, settings):
    turn_on(settings)
    user = staff()
    secret = enrol(user)
    client.force_login(user)
    response = post(client, CHALLENGE, {"code": wrong_code(secret)}, json_api=True)
    assert response.status_code == 422
    assert response.json()["errors"] == {"code": "That code is not valid."}
    assert get(client, reverse("escalated:agent_dashboard")).status_code == 302


def test_refuses_a_code_that_was_already_used_after_a_new_login(client, settings):
    turn_on(settings)
    user = staff()
    secret = enrol(user)
    once = code(secret)
    client.force_login(user)
    assert post(client, CHALLENGE, {"code": once}).status_code == 303

    client.force_login(user)  # a new login
    response = post(client, CHALLENGE, {"code": once}, json_api=True)
    assert response.status_code == 422
    assert "code" in response.json()["errors"]


def test_accepts_a_recovery_code_once(client, settings):
    turn_on(settings)
    user = staff()
    enrol(user)
    client.force_login(user)
    assert post(client, CHALLENGE, {"recovery_code": "aaaa1111-bbbb2222"}).status_code == 303
    assert get(client, reverse("escalated:agent_dashboard")).status_code == 200

    client.force_login(user)
    response = post(client, CHALLENGE, {"recovery_code": "AAAA1111-BBBB2222"}, json_api=True)
    assert response.status_code == 422
    assert "recovery_code" in response.json()["errors"]
    assert TwoFactor.objects.get(user=user).recovery_codes == ["CCCC3333-DDDD4444"]


def test_throttles_the_verify_route(client, settings, monkeypatch):
    now = timezone.now()
    monkeypatch.setattr("escalated.views.two_factor.timezone.now", lambda: now)
    turn_on(settings)
    user = staff()
    wrong = wrong_code(enrol(user))
    client.force_login(user)
    for _ in range(5):
        post(client, CHALLENGE, {"code": wrong}, json_api=True)
    assert post(client, CHALLENGE, {"code": wrong}, json_api=True).status_code == 429


def test_challenges_again_after_a_new_login(client, settings):
    turn_on(settings)
    user = staff()
    secret = enrol(user)
    client.force_login(user)
    post(client, CHALLENGE, {"code": code(secret)})
    assert get(client, reverse("escalated:agent_dashboard")).status_code == 200

    client.force_login(user)
    assert get(client, reverse("escalated:agent_dashboard"))["Location"] == CHALLENGE


def test_does_not_pass_a_session_for_one_user_on_to_another(client, settings):
    turn_on(settings)
    first, second = staff(), staff()
    secret = enrol(first)
    enrol(second)
    client.force_login(first)
    post(client, CHALLENGE, {"code": code(secret)})
    client.force_login(second)
    assert get(client, reverse("escalated:agent_dashboard"))["Location"] == CHALLENGE


def test_does_not_let_an_unchallenged_session_switch_two_factor_off(client, settings):
    turn_on(settings)
    user = staff()
    enrol(user)
    client.force_login(user)
    response = post(client, ENROL + "disable/", {})
    assert response.status_code == 303
    assert response["Location"] == CHALLENGE
    assert TwoFactor.objects.filter(user=user).exists()


# --- Turning it off --------------------------------------------------------------


def enrolled_client(client, settings):
    """A client that passed the challenge with a recovery code, so TOTP codes are unused."""
    turn_on(settings)
    user = staff()
    secret = enrol(user)
    client.force_login(user)
    assert post(client, CHALLENGE, {"recovery_code": "AAAA1111-BBBB2222"}).status_code == 303
    cache.clear()
    return user, secret


def test_an_authenticator_code_switches_two_factor_off(client, settings):
    user, secret = enrolled_client(client, settings)
    assert post(client, ENROL + "disable/", {"code": code(secret)}).status_code == 303
    assert not TwoFactor.objects.filter(user=user).exists()


def test_a_recovery_code_switches_two_factor_off(client, settings):
    user, _ = enrolled_client(client, settings)
    response = post(client, ENROL + "disable/", {"recovery_code": "cccc3333-dddd4444"}, json_api=True)
    assert response.status_code == 200
    assert response.json() == {"enabled": False}
    assert not TwoFactor.objects.filter(user=user).exists()


@pytest.mark.parametrize(
    ("data", "field"),
    [
        ({}, "code"),
        ({"code": ""}, "code"),
        ({"code": "abcdef"}, "code"),
        ({"code": ["123456"]}, "code"),
        ({"code": {"a": 1}}, "code"),
        ({"code": 123456}, "code"),
        ({"code": "1" * 17}, "code"),
        ({"code": "\u0661\u0662\u0663\u0664\u0665\u0666"}, "code"),
        ({"recovery_code": "EEEE5555-FFFF6666"}, "recovery_code"),
        ({"recovery_code": "AAAA1111-BBBB2222"}, "recovery_code"),
        ({"recovery_code": ["CCCC3333-DDDD4444"]}, "recovery_code"),
        ({"recovery_code": "\ud800"}, "recovery_code"),
    ],
)
def test_a_missing_or_wrong_code_does_not_switch_two_factor_off(client, settings, data, field):
    user, _ = enrolled_client(client, settings)
    response = post(client, ENROL + "disable/", data, json_api=True)
    assert response.status_code == 422
    assert list(response.json()["errors"]) == [field]

    assert post(client, ENROL + "disable/", data).status_code == 303
    # The session keeps the error, not what was sent.
    assert client.session["escalated_two_factor_errors"] == response.json()["errors"]
    page = get(client, ENROL).json()["props"]
    assert page["enabled"] is True
    assert list(page["errors"]) == [field]
    enrolment = TwoFactor.objects.get(user=user)
    assert enrolment.recovery_codes == ["CCCC3333-DDDD4444"]
    assert enrolment.last_used_step is None


def test_six_wrong_digits_do_not_switch_two_factor_off(client, settings):
    user, secret = enrolled_client(client, settings)
    assert post(client, ENROL + "disable/", {"code": wrong_code(secret)}, json_api=True).status_code == 422
    assert TwoFactor.objects.filter(user=user).exists()


def test_a_setup_confirmed_while_it_is_being_removed_stays(client, settings, monkeypatch):
    user, _ = enrolled_client(client, settings)
    # The row reads as unfinished, though it is confirmed by the time of the delete.
    monkeypatch.setattr(TwoFactor, "is_confirmed", lambda self: False)
    response = post(client, ENROL + "disable/", {}, json_api=True)
    assert response.status_code == 422
    assert list(response.json()["errors"]) == ["code"]
    assert TwoFactor.objects.filter(user=user).exists()


def test_a_recovery_code_is_refused_for_a_copy_read_before_it_was_used_or_removed():
    user = staff()
    enrol(user)
    service = TwoFactorService()
    first, second = TwoFactor.objects.get(user=user), TwoFactor.objects.get(user=user)
    assert service.use_recovery_code(first, "AAAA1111-BBBB2222") is True
    assert service.use_recovery_code(second, "AAAA1111-BBBB2222") is False
    assert TwoFactor.objects.get(user=user).recovery_codes == ["CCCC3333-DDDD4444"]

    TwoFactor.objects.filter(user=user).delete()
    assert service.use_recovery_code(second, "CCCC3333-DDDD4444") is False


def test_the_enrolment_is_written_before_it_is_read_under_the_lock(client, settings):
    # SQLite has no row locks: reading first makes simultaneous requests fail there.
    def statements(queries):
        return [q["sql"].split()[0] for q in queries if TwoFactor._meta.db_table in q["sql"]]

    user, _ = enrolled_client(client, settings)
    two_factor = TwoFactor.objects.get(user=user)
    with CaptureQueriesContext(connection) as queries:
        assert TwoFactorService().use_recovery_code(two_factor, "CCCC3333-DDDD4444")
    assert statements(queries) == ["UPDATE", "SELECT", "UPDATE"]

    TwoFactor.objects.filter(user=user).update(confirmed_at=None)
    with CaptureQueriesContext(connection) as queries:
        post(client, ENROL + "disable/", {})
    assert statements(queries)[-3:] == ["UPDATE", "SELECT", "DELETE"]


def test_a_code_used_at_the_challenge_does_not_switch_two_factor_off(client, settings):
    turn_on(settings)
    user = staff()
    once = code(enrol(user))
    client.force_login(user)
    assert post(client, CHALLENGE, {"code": once}).status_code == 303
    assert post(client, ENROL + "disable/", {"code": once}, json_api=True).status_code == 422
    assert TwoFactor.objects.filter(user=user).exists()


def test_an_unfinished_setup_is_removed_without_a_code(client, settings):
    turn_on(settings)
    user = staff()
    client.force_login(user)
    post(client, ENROL + "setup/", {})
    assert TwoFactor.objects.filter(user=user).exists()
    for _ in range(2):  # the second time there is none
        assert post(client, ENROL + "disable/", {}).status_code == 303
        assert not TwoFactor.objects.filter(user=user).exists()


def test_switching_off_and_the_challenge_share_one_limit(client, settings, monkeypatch):
    now = timezone.now()
    monkeypatch.setattr("escalated.views.two_factor.timezone.now", lambda: now)
    user, secret = enrolled_client(client, settings)
    for _ in range(3):
        assert post(client, ENROL + "disable/", {"code": "x"}, json_api=True).status_code == 422
    for _ in range(2):
        assert post(client, CHALLENGE, {"code": "x"}, json_api=True).status_code == 422
    assert post(client, ENROL + "disable/", {"code": code(secret)}, json_api=True).status_code == 429
    assert TwoFactor.objects.filter(user=user).exists()


def test_confirming_a_setup_has_the_same_limit(client, settings, monkeypatch):
    now = timezone.now()
    monkeypatch.setattr("escalated.views.two_factor.timezone.now", lambda: now)
    turn_on(settings)
    user = staff()
    client.force_login(user)
    post(client, ENROL + "setup/", {})
    secret = TwoFactor.objects.get(user=user).secret
    for _ in range(5):
        assert post(client, ENROL + "confirm/", {"code": wrong_code(secret)}, json_api=True).status_code == 422
    assert post(client, ENROL + "confirm/", {"code": code(secret)}, json_api=True).status_code == 429
    assert not TwoFactor.objects.get(user=user).is_confirmed()


@pytest.mark.parametrize("kind", ["code", "recovery_code"])
def test_a_failed_removal_does_not_use_up_the_code(client, settings, kind):
    user, secret = enrolled_client(client, settings)

    def fail(**kwargs):
        raise RuntimeError("delete failed")

    pre_delete.connect(fail, sender=TwoFactor)
    try:
        with pytest.raises(RuntimeError):
            post(client, ENROL + "disable/", {kind: code(secret) if kind == "code" else "CCCC3333-DDDD4444"})
    finally:
        pre_delete.disconnect(fail, sender=TwoFactor)
    enrolment = TwoFactor.objects.get(user=user)
    assert enrolment.last_used_step is None
    assert enrolment.recovery_codes == ["CCCC3333-DDDD4444"]


def test_a_removal_that_removes_nothing_does_not_use_up_the_code(client, settings, monkeypatch):
    user, _ = enrolled_client(client, settings)
    monkeypatch.setattr("django.db.models.query.QuerySet.delete", lambda self: (0, {}))
    response = post(client, ENROL + "disable/", {"recovery_code": "CCCC3333-DDDD4444"}, json_api=True)
    monkeypatch.undo()
    assert response.status_code == 422
    assert TwoFactor.objects.get(user=user).recovery_codes == ["CCCC3333-DDDD4444"]


def test_a_recovery_code_with_a_character_that_uppercases_to_ascii_is_refused():
    user = staff()
    enrol(user, recovery=("FFFF3333-DDDD4444",))
    # U+FB00 uppercases to "FF".
    assert TwoFactorService().use_recovery_code(TwoFactor.objects.get(user=user), "\ufb00FF3333-DDDD4444") is False


def test_lets_an_agent_enrol_with_the_secret_sealed_at_rest(client, settings):
    turn_on(settings)
    agent = staff()
    client.force_login(agent)
    page = get(client, ENROL).json()
    assert page["component"] == "Escalated/Admin/Settings/TwoFactor"
    assert page["props"]["enabled"] is False and page["props"]["required"] is False
    assert page["props"]["disable_requires_code"] is True

    assert post(client, ENROL + "setup/", {}).status_code == 303
    shown = get(client, ENROL).json()["props"]
    data = shown["flash"]["two_factor_setup"]
    assert len(data["recovery_codes"]) == 8
    secret = TwoFactor.objects.get(user=agent).secret
    assert len(secret) >= 32
    assert f"secret={secret}" in data["qr_uri"]
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT secret, recovery_codes FROM {TwoFactor._meta.db_table} WHERE user_id = %s", [agent.pk])
        raw_secret, raw_codes = cursor.fetchone()
    assert secret not in raw_secret
    assert data["recovery_codes"][0] not in str(raw_codes)

    assert post(client, ENROL + "confirm/", {"code": code(secret)}).status_code == 303
    after = get(client, ENROL).json()["props"]
    assert after["enabled"] is True
    assert after["flash"]["two_factor_confirmed"]["recovery_codes"] == data["recovery_codes"]
    # Confirming proves the second factor for this session.
    assert get(client, reverse("escalated:agent_dashboard")).status_code == 200


def test_sends_staff_without_an_enrolment_to_enrol_when_required(client, settings):
    turn_on(settings, REQUIRED=True)
    agent = staff()
    client.force_login(agent)
    assert get(client, reverse("escalated:agent_dashboard"))["Location"] == ENROL
    page = get(client, ENROL).json()
    assert page["props"]["required"] is True
    assert page["props"]["escalated"]["two_factor_required"] is True
    assert post(client, ENROL + "setup/", {}).status_code == 303
    assert TwoFactor.objects.filter(user=agent).exists()


def test_lets_an_admin_require_two_factor_at_runtime_with_a_partial_post(client, settings):
    turn_on(settings)
    EscalatedSetting.set("guest_tickets_enabled", "1")
    admin = staff("admin")
    client.force_login(admin)
    assert get(client, reverse("escalated:agent_dashboard")).status_code == 200

    post(client, reverse("escalated:admin_settings_update"), {"two_factor_required": True})
    assert EscalatedSetting.get("two_factor_required") == "1"
    assert EscalatedSetting.get("guest_tickets_enabled") == "1"
    assert get(client, reverse("escalated:agent_dashboard"))["Location"] == ENROL


def test_does_not_challenge_the_token_api(client, settings):
    from django.contrib.contenttypes.models import ContentType

    turn_on(settings)
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, "escalated.api_middleware.AuthenticateApiToken"]
    user = staff()
    enrol(user)
    token = ApiTokenFactory()
    token.tokenable_content_type = ContentType.objects.get_for_model(user)
    token.tokenable_object_id = user.pk
    token.save()
    response = client.get(
        reverse("escalated:escalated_api:ticket_list"), HTTP_AUTHORIZATION=f"Bearer {token.plain_text}"
    )
    assert response.status_code == 200


def test_reads_an_enrolment_stored_before_secrets_were_sealed(client, settings):
    turn_on(settings)
    user = staff()
    secret = pyotp.random_base32(32)
    enrolment = TwoFactor.objects.create(user=user, secret="x", confirmed_at=timezone.now())
    with connection.cursor() as cursor:
        cursor.execute(f"UPDATE {TwoFactor._meta.db_table} SET secret = %s WHERE id = %s", [secret, enrolment.pk])
    client.force_login(user)
    assert post(client, CHALLENGE, {"code": code(secret)}).status_code == 303
    assert get(client, reverse("escalated:agent_dashboard")).status_code == 200


def test_reset_command_removes_an_enrolment():
    user = staff()
    enrol(user)
    call_command("reset_two_factor", user.username)
    assert not TwoFactor.objects.filter(user=user).exists()


# --- SDK plugin pages and endpoints ------------------------------------------------


class _PluginBridge:
    def __init__(self):
        self.calls = []

    def call_endpoint(self, plugin, method, path, request):
        self.calls.append(request)
        return {"ok": True}

    def call_webhook(self, plugin, method, path, body, headers, transport=None):
        self.calls.append({"headers": headers})
        return {"ok": True}


def _plugin_views(bridge):
    registrar = RouteRegistrar(bridge)
    registrar.register_all(
        {
            "crm": {
                "pages": [{"route": "settings", "component": "Settings"}],
                "endpoints": {"GET /contacts": {}},
                "webhooks": {"GET /incoming": {}},
            }
        }
    )
    return [pattern.callback for pattern in registrar.get_url_patterns()]


def _plugin_request(rf, user, **headers):
    request = rf.get("/support/plugin", HTTP_ACCEPT="application/json", **headers)
    request.user = user
    request.session = SessionStore()
    return request


def test_plugin_pages_and_endpoints_ask_for_the_challenge(rf, settings):
    turn_on(settings)
    user = staff("admin")
    enrol(user)
    bridge = _PluginBridge()
    page, endpoint, webhook = _plugin_views(bridge)

    for view in (page, endpoint):
        response = view(_plugin_request(rf, user))
        assert response.status_code == 403
        assert json.loads(response.content)["two_factor_required"] is True
    assert bridge.calls == []

    request = _plugin_request(rf, user)
    mark_two_factor_passed(request, user)
    assert endpoint(request).status_code == 200
    # Webhooks are public: other services call them.
    assert webhook(_plugin_request(rf, AnonymousUser())).status_code == 200


def test_plugins_do_not_get_the_callers_credentials(rf):
    bridge = _PluginBridge()
    _, endpoint, webhook = _plugin_views(bridge)
    headers = {"HTTP_COOKIE": "sessionid=abc", "HTTP_AUTHORIZATION": "Bearer abc", "HTTP_X_SIGNATURE": "kept"}
    endpoint(_plugin_request(rf, staff("admin"), **headers))
    webhook(_plugin_request(rf, AnonymousUser(), **headers))

    for call in bridge.calls:
        assert call["headers"]["X-Signature"] == "kept"
        assert not {"Cookie", "Authorization"} & set(call["headers"])
    assert len(bridge.calls) == 2
