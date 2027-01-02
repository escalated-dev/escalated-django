"""
Two-factor authentication screens (ADR 2026-10-29-configurable-access-features),
404 while ESCALATED["ACCESS"]["two_factor"] is off.

Enrolment (Admin/Settings/TwoFactor) is about the signed-in user's own
account, so every staff user reaches it, not only admins. The challenge
(Auth/TwoFactorChallenge) sits between the host's login and the admin and
agent areas; the staff guard in escalated.access sends people to it.
"""

import json
import logging

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db import router, transaction
from django.db.models import F
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone

from escalated.access import feature_required, mark_two_factor_passed, take_intended_url, two_factor_passed
from escalated.models import TwoFactor
from escalated.permissions import is_admin, is_agent
from escalated.rendering import render_page
from escalated.services.two_factor_service import TwoFactorService

logger = logging.getLogger("escalated")

FLASH_SESSION_KEY = "escalated_two_factor_flash"
ERRORS_SESSION_KEY = "escalated_two_factor_errors"
VERIFY_LIMIT = 5
VERIFY_WINDOW = 60


def _staff(request):
    user = request.user
    return user.is_authenticated and (is_agent(user) or is_admin(user))


def _data(request):
    if "json" in request.META.get("CONTENT_TYPE", ""):
        try:
            body = json.loads(request.body or b"{}")
            return body if isinstance(body, dict) else {}
        except ValueError:
            return {}
    return request.POST.dict()


def _wants_json(request):
    return request.headers.get("X-Inertia") is None and "json" in request.headers.get("Accept", "")


def _back(request, *, flash=None, errors=None):
    if flash:
        request.session[FLASH_SESSION_KEY] = {**request.session.get(FLASH_SESSION_KEY, {}), **flash}
    if errors:
        request.session[ERRORS_SESSION_KEY] = errors
    response = redirect(reverse("escalated:admin_settings_two_factor"))
    response.status_code = 303
    return response


# ---- Enrolment ---------------------------------------------------------------


@feature_required("two_factor")
@login_required
def settings_two_factor(request):
    if not _staff(request):
        return HttpResponseForbidden("Agent access required.")
    two_factor = TwoFactor.objects.filter(user=request.user).first()
    props = {
        "enabled": bool(two_factor and two_factor.is_confirmed()),
        "pending": bool(two_factor and not two_factor.is_confirmed()),
        "required": TwoFactorService.required(),
        "disable_requires_code": True,
        "flash": request.session.pop(FLASH_SESSION_KEY, {}),
        "errors": request.session.pop(ERRORS_SESSION_KEY, {}),
    }
    return render_page(request, "Escalated/Admin/Settings/TwoFactor", props=props)


@feature_required("two_factor")
@login_required
def two_factor_setup(request):
    if not _staff(request):
        return HttpResponseForbidden("Agent access required.")
    if request.method != "POST":
        return HttpResponse(status=405)
    if TwoFactorService.confirmed_for(request.user):
        return _back(request, flash={"error": "Two-factor authentication is already enabled. Disable it first."})

    service = TwoFactorService()
    TwoFactor.objects.filter(user=request.user, confirmed_at__isnull=True).delete()
    secret = service.generate_secret()
    recovery_codes = service.generate_recovery_codes()
    TwoFactor.objects.create(user=request.user, secret=secret, recovery_codes=recovery_codes)
    data = {"qr_uri": service.generate_qr_uri(secret, request.user.email), "recovery_codes": recovery_codes}
    if _wants_json(request):
        return JsonResponse(data)
    return _back(request, flash={"two_factor_setup": data})


@feature_required("two_factor")
@login_required
def two_factor_confirm(request):
    if not _staff(request):
        return HttpResponseForbidden("Agent access required.")
    if request.method != "POST":
        return HttpResponse(status=405)
    if _throttled(request):
        return _too_many_attempts()
    code = str(_data(request).get("code", "")).strip()
    two_factor = TwoFactor.objects.filter(user=request.user, confirmed_at__isnull=True).first()
    if len(code) != 6 or two_factor is None or not TwoFactorService().verify_and_consume(two_factor, code):
        message = "No pending two-factor setup found." if two_factor is None else "Invalid verification code."
        if _wants_json(request):
            return JsonResponse({"errors": {"code": message}}, status=422)
        return _back(request, errors={"code": message})

    two_factor.confirmed_at = timezone.now()
    two_factor.save(update_fields=["confirmed_at", "updated_at"])
    # The code just entered proves the second factor for this session.
    mark_two_factor_passed(request, request.user)
    data = {"recovery_codes": list(two_factor.recovery_codes or [])}
    if _wants_json(request):
        return JsonResponse({"enabled": True, **data})
    return _back(request, flash={"success": "Two-factor authentication enabled.", "two_factor_confirmed": data})


@feature_required("two_factor")
@login_required
def two_factor_disable(request):
    """Turn two-factor off. A confirmed enrolment needs an authenticator or recovery code."""
    if not _staff(request):
        return HttpResponseForbidden("Agent access required.")
    if request.method != "POST":
        return HttpResponse(status=405)
    if _throttled(request):
        return _too_many_attempts()

    data = _data(request)
    errors = None
    # One transaction, so a code is not used up when the removal fails.
    database = router.db_for_write(TwoFactor)
    with transaction.atomic(using=database):
        # Locked: an unfinished setup may be confirmed at this moment. Written
        # first: SQLite has no row locks, and there the write makes others wait.
        own = TwoFactor.objects.filter(user=request.user)
        own.update(user_id=F("user_id"))
        two_factor = own.select_for_update().first()
        if two_factor:
            removal = TwoFactor.objects.filter(pk=two_factor.pk)
            if two_factor.is_confirmed():
                errors = _use_code(request, two_factor, data.get("code"), data.get("recovery_code"), "disable")
            else:
                # Not every database locks rows, so a setup confirmed since is left alone.
                removal = removal.filter(confirmed_at__isnull=True)
            if not errors and not removal.delete()[0]:
                transaction.set_rollback(True, using=database)
                errors = {"code": "Two-factor authentication has just changed. Reload the page and try again."}
    if errors:
        if _wants_json(request):
            return _invalid_code(errors)
        return _back(request, errors=errors)

    if _wants_json(request):
        return JsonResponse({"enabled": False})
    return _back(request, flash={"success": "Two-factor authentication disabled."})


# ---- Codes ---------------------------------------------------------------------


def _throttled(request):
    """Attempts per user, shared by the challenge, confirming a setup and turning two-factor off."""
    bucket = int(timezone.now().timestamp()) // VERIFY_WINDOW
    key = f"escalated:two_factor_verify:{request.user.pk}:{bucket}"
    if cache.add(key, 1, VERIFY_WINDOW + 5):
        return False
    try:
        hits = cache.incr(key)
    except ValueError:
        cache.set(key, 1, VERIFY_WINDOW + 5)
        hits = 1
    return hits > VERIFY_LIMIT


def _too_many_attempts():
    response = HttpResponse("Too many attempts. Please try again later.", status=429)
    response["Retry-After"] = str(VERIFY_WINDOW)
    return response


def _use_code(request, enrolment, code, recovery, action):
    """Use up a submitted code or recovery code. The field errors when it is missing or not valid, else None."""
    service = TwoFactorService()
    code, recovery = code or "", recovery or ""
    if not isinstance(recovery, str) or recovery.strip():
        field, message = "recovery_code", "That recovery code is not valid."
        passed = isinstance(recovery, str) and len(recovery) <= 64 and service.use_recovery_code(enrolment, recovery)
    else:
        field, message = "code", "That code is not valid."
        passed = isinstance(code, str) and len(code) <= 16 and service.verify_and_consume(enrolment, code)
    if passed:
        return None
    logger.info("Escalated: two-factor %s failed for user %s", action, request.user.pk)
    return {field: message}


def _invalid_code(errors):
    return JsonResponse({"message": next(iter(errors.values())), "errors": errors}, status=422)


# ---- Challenge -----------------------------------------------------------------


def _home(request):
    if is_agent(request.user):
        return reverse("escalated:agent_dashboard")
    return reverse("escalated:admin_reports")


def _leave(request, intended=None):
    response = redirect(intended or take_intended_url(request) or _home(request))
    if request.method != "GET":
        response.status_code = 303
    return response


@feature_required("two_factor")
@login_required
def challenge(request):
    if not _staff(request):
        return HttpResponseForbidden("Agent access required.")
    enrolment = TwoFactorService.confirmed_for(request.user)

    if request.method != "POST":
        if enrolment is None or two_factor_passed(request, request.user):
            return _leave(request)
        props = {
            "action": request.build_absolute_uri(reverse("escalated:two_factor_challenge")),
            "error": "",
            "errors": request.session.pop(ERRORS_SESSION_KEY, {}),
        }
        return render_page(request, "Escalated/Auth/TwoFactorChallenge", props=props)

    if _throttled(request):
        return _too_many_attempts()
    if enrolment is None:
        return _leave(request)

    data = _data(request)
    code, recovery = str(data.get("code") or ""), str(data.get("recovery_code") or "")
    errors = _use_code(request, enrolment, code, recovery, "challenge")
    if errors:
        if _wants_json(request):
            return _invalid_code(errors)
        request.session[ERRORS_SESSION_KEY] = errors
        response = redirect(reverse("escalated:two_factor_challenge"))
        response.status_code = 303
        return response

    intended = take_intended_url(request)
    request.session.cycle_key()
    mark_two_factor_passed(request, request.user)
    return _leave(request, intended)
