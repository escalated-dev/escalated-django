import hashlib
import secrets
import uuid

from django import VERSION as DJANGO_VERSION
from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, router
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from escalated.conf import get_table_name
from escalated.identity_fields import AccountIdentityField
from escalated.ticket_access import TicketChildManager, TicketLinkManager, scope_ticket_children, scope_tickets

# ---------------------------------------------------------------------------
# Managers / QuerySets
# ---------------------------------------------------------------------------


class TicketQuerySet(models.QuerySet):
    def open(self):
        return self.filter(
            status__in=[
                Ticket.Status.OPEN,
                Ticket.Status.IN_PROGRESS,
                Ticket.Status.WAITING_ON_CUSTOMER,
                Ticket.Status.WAITING_ON_AGENT,
                Ticket.Status.ESCALATED,
                Ticket.Status.REOPENED,
            ]
        )

    def closed(self):
        return self.filter(status__in=[Ticket.Status.RESOLVED, Ticket.Status.CLOSED])

    def unassigned(self):
        return self.filter(assigned_to__isnull=True)

    def assigned_to(self, user_id):
        return self.filter(assigned_to_id=user_id)

    def breached_sla(self):
        return self.filter(Q(sla_first_response_breached=True) | Q(sla_resolution_breached=True))

    def search(self, term):
        return self.filter(Q(subject__icontains=term) | Q(description__icontains=term) | Q(reference__icontains=term))

    def by_department(self, department_id):
        return self.filter(department_id=department_id)

    def by_priority(self, priority):
        return self.filter(priority=priority)

    def by_status(self, status):
        return self.filter(status=status)

    def by_ticket_type(self, ticket_type):
        return self.filter(ticket_type=ticket_type)

    def followed_by(self, user_id):
        """Filter tickets that are followed by a specific user."""
        return self.filter(ticket_followers__user_id=user_id)

    def snoozed(self):
        """Return tickets that are currently snoozed."""
        return self.filter(snoozed_until__isnull=False, snoozed_until__gt=timezone.now())

    def not_snoozed(self):
        """Exclude currently snoozed tickets."""
        return self.exclude(snoozed_until__isnull=False, snoozed_until__gt=timezone.now())

    def snooze_expired(self):
        """Return tickets whose snooze period has expired."""
        return self.filter(snoozed_until__isnull=False, snoozed_until__lte=timezone.now())

    def live_chats(self):
        """Return tickets that are live chat conversations."""
        return self.filter(channel="chat", chat_ended_at__isnull=True).exclude(
            status__in=[Ticket.Status.RESOLVED, Ticket.Status.CLOSED]
        )


class TicketManager(models.Manager):
    def get_queryset(self):
        return scope_tickets(TicketQuerySet(self.model, using=self._db))

    def open(self):
        return self.get_queryset().open()

    def closed(self):
        return self.get_queryset().closed()

    def unassigned(self):
        return self.get_queryset().unassigned()

    def assigned_to(self, user_id):
        return self.get_queryset().assigned_to(user_id)

    def breached_sla(self):
        return self.get_queryset().breached_sla()

    def search(self, term):
        return self.get_queryset().search(term)

    def live_chats(self):
        return self.get_queryset().live_chats()

    def snoozed(self):
        return self.get_queryset().snoozed()

    def not_snoozed(self):
        return self.get_queryset().not_snoozed()

    def snooze_expired(self):
        return self.get_queryset().snooze_expired()


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class Department(models.Model):
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    description = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True)
    agents = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        related_name="escalated_departments",
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("departments")
        ordering = ["name"]

    def __str__(self):
        return self.name


class SlaPolicy(models.Model):
    department = models.ForeignKey(Department, on_delete=models.PROTECT, null=True, blank=True)
    ticket_type = models.CharField(max_length=20, null=True, blank=True, db_index=True)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    is_default = models.BooleanField(default=False)
    first_response_hours = models.JSONField(
        default=dict,
        help_text=_('Map of priority to hours, e.g. {"low": 24, "medium": 8, "high": 4, "urgent": 1, "critical": 0.5}'),
    )
    resolution_hours = models.JSONField(
        default=dict,
        help_text=_('Map of priority to hours, e.g. {"low": 72, "medium": 24, "high": 8, "urgent": 4, "critical": 2}'),
    )
    business_hours_only = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("sla_policies")
        verbose_name = _("SLA Policy")
        verbose_name_plural = _("SLA Policies")

    def __str__(self):
        return self.name

    def get_first_response_hours(self, priority):
        return self.first_response_hours.get(priority)

    def get_resolution_hours(self, priority):
        return self.resolution_hours.get(priority)


class Tag(models.Model):
    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=100, unique=True)
    color = models.CharField(max_length=7, default="#6b7280")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("tags")
        ordering = ["name"]

    def __str__(self):
        return self.name


class Contact(models.Model):
    """First-class identity for guest requesters.

    Deduped by email (unique, case-insensitively normalized on save).
    Links to a host-app user via ``user_id`` once the guest accepts a
    signup invite. Coexists with the inline ``guest_*`` columns on
    Ticket for one release — the backfill migration populates
    ``contact_id`` for existing rows. New code should write via
    ``Contact.objects.find_or_create_by_email``.
    """

    # Migration 0020 created this table with a 32-bit id, and the app's
    # BigAutoField default would claim bigint. Declared so the model matches
    # the table (see migration 0029).
    id = models.AutoField(primary_key=True)
    email = models.EmailField(unique=True, max_length=320)
    name = models.CharField(max_length=255, null=True, blank=True)
    user_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text=_("Linked host-app user id once the contact creates an account"),
    )
    metadata = models.JSONField(default=dict, blank=True)
    marketing_opt_out_at = models.DateTimeField(blank=True, null=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("contacts")
        indexes = [models.Index(fields=["user_id"], name="escalated_c_user_id_idx")]

    def __str__(self) -> str:
        return self.email

    def save(self, *args, **kwargs):
        if self.email:
            self.email = self.email.strip().lower()
        super().save(*args, **kwargs)

    @classmethod
    def find_or_create_by_email(cls, email: str, name: str | None = None) -> "Contact":
        normalized = (email or "").strip().lower()
        # From the write database: a ticket created there refers to the contact.
        existing = cls.objects.using(router.db_for_write(cls)).filter(email=normalized).first()
        if existing:
            if not existing.name and name:
                existing.name = name
                existing.save(update_fields=["name", "updated_at"])
            return existing
        return cls.objects.create(email=normalized, name=name)

    def link_to_user(self, user_id: str | int) -> "Contact":
        self.user_id = user_id
        self.save(update_fields=["user_id", "updated_at"])
        return self

    def promote_to_user(self, user_id: str | int, user_type_model: str = "auth.User") -> "Contact":
        """Link + back-stamp requester on all prior tickets owned by this Contact."""
        self.link_to_user(user_id)
        app_label, model_name = user_type_model.split(".", 1)
        ct = ContentType.objects.get(app_label=app_label, model=model_name.lower())
        Ticket.objects.filter(contact_id=self.id).update(
            requester_content_type=ct,
            requester_object_id=user_id,
        )
        return self


class Ticket(models.Model):
    account_type = AccountIdentityField(max_length=255, null=True, blank=True)
    account_id = AccountIdentityField(max_length=255, null=True, blank=True)

    class Status(models.TextChoices):
        OPEN = "open", _("Open")
        IN_PROGRESS = "in_progress", _("In Progress")
        WAITING_ON_CUSTOMER = "waiting_on_customer", _("Waiting on Customer")
        WAITING_ON_AGENT = "waiting_on_agent", _("Waiting on Agent")
        ESCALATED = "escalated", _("Escalated")
        RESOLVED = "resolved", _("Resolved")
        CLOSED = "closed", _("Closed")
        REOPENED = "reopened", _("Reopened")

    class Priority(models.TextChoices):
        LOW = "low", _("Low")
        MEDIUM = "medium", _("Medium")
        HIGH = "high", _("High")
        URGENT = "urgent", _("Urgent")
        CRITICAL = "critical", _("Critical")

    class TicketType(models.TextChoices):
        QUESTION = "question", _("Question")
        PROBLEM = "problem", _("Problem")
        INCIDENT = "incident", _("Incident")
        TASK = "task", _("Task")

    # Requester via GenericForeignKey so any user model works
    requester_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="escalated_requester_tickets",
    )
    requester_object_id = models.CharField(max_length=255, null=True, blank=True)
    requester = GenericForeignKey("requester_content_type", "requester_object_id")

    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="escalated_assigned_tickets",
    )
    department = models.ForeignKey(
        Department,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tickets",
    )
    sla_policy = models.ForeignKey(
        SlaPolicy,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tickets",
    )

    # Guest ticket fields (for unauthenticated users)
    # Preserved for backwards compatibility; new code should write via
    # the Contact FK. See `Contact.find_or_create_by_email`.
    guest_name = models.CharField(max_length=255, null=True, blank=True)
    guest_email = models.EmailField(null=True, blank=True)
    guest_token = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        unique=True,
        help_text=_("Legacy permanent guest link token; new tickets use expiring grants"),
    )
    # Verified guest access (escalated/guest_access.py). The grant's nonce is
    # stored only as a SHA-256 hash, and the proven email only as a keyed digest.
    guest_access_hash = models.CharField(max_length=64, null=True, blank=True)
    guest_access_expires_at = models.DateTimeField(null=True, blank=True)
    guest_verified_email = models.CharField(max_length=64, null=True, blank=True)
    guest_email_verified_at = models.DateTimeField(null=True, blank=True)

    # First-class Contact FK (Pattern B convergence).
    contact = models.ForeignKey(
        "Contact",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tickets",
    )

    subject = models.CharField(max_length=500)
    description = models.TextField()
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.OPEN)
    priority = models.CharField(max_length=20, choices=Priority.choices, default=Priority.MEDIUM)
    channel = models.CharField(max_length=50, default="web")
    reference = models.CharField(max_length=20, unique=True, editable=False)
    ticket_type = models.CharField(max_length=50, choices=TicketType.choices, default=TicketType.QUESTION)
    merged_into = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="merged_tickets",
    )

    # Live chat fields
    chat_ended_at = models.DateTimeField(null=True, blank=True)
    chat_metadata = models.JSONField(null=True, blank=True)

    # Snooze fields
    snoozed_until = models.DateTimeField(null=True, blank=True)
    snoozed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="escalated_snoozed_tickets",
    )
    status_before_snooze = models.CharField(max_length=30, null=True, blank=True)

    # SLA tracking fields
    first_response_at = models.DateTimeField(null=True, blank=True)
    first_response_due_at = models.DateTimeField(null=True, blank=True)
    resolution_due_at = models.DateTimeField(null=True, blank=True)
    sla_first_response_breached = models.BooleanField(default=False)
    sla_resolution_breached = models.BooleanField(default=False)

    # Lifecycle timestamps
    resolved_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    # Extensibility
    metadata = models.JSONField(null=True, blank=True)
    tags = models.ManyToManyField(Tag, related_name="tickets", blank=True)
    followers = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        through="TicketFollower",
        related_name="escalated_following_tickets",
        blank=True,
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # The last customer-side activity: creation, or a public reply or chat
    # message from the customer side (ADR 2026-11-05-agent-panel-data). Agents'
    # own work never moves it, so it drives per-agent unread markers.
    last_customer_activity_at = models.DateTimeField(null=True, blank=True)

    # Generic relation for attachments
    attachments = GenericRelation(
        "escalated.Attachment",
        content_type_field="content_type",
        object_id_field="object_id",
    )

    objects = TicketManager()
    unrestricted = models.Manager()  # noqa: DJ012 - explicit trusted-code bypass

    class Meta:
        db_table = get_table_name("tickets")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["account_type", "account_id"], name="escalated_t_account_idx"),
            models.Index(fields=["status"], name="escalated_t_status_idx"),
            models.Index(fields=["priority"], name="escalated_t_priority_idx"),
            models.Index(fields=["reference"], name="escalated_t_reference_idx"),
            models.Index(fields=["assigned_to"], name="escalated_t_assigned_idx"),
            models.Index(fields=["ticket_type"], name="escalated_t_type_idx"),
            models.Index(fields=["created_at"], name="escalated_t_created_idx"),
            models.Index(fields=["last_customer_activity_at"], name="escalated_t_cust_activity_idx"),
        ]

    def __str__(self):
        return f"[{self.reference}] {self.subject}"

    def save(self, *args, **kwargs):
        from django.core.exceptions import ValidationError

        from escalated.ticket_access import account_identity, account_options, resolve_account

        if (
            self._state.adding
            and self.account_type is None
            and self.account_id is None
            and account_options()["ENABLED"]
        ):
            account = account_identity(resolve_account(self.requester))
            if account:
                self.account_type, self.account_id = account["type"], account["id"]
        if (self.account_type is None) != (self.account_id is None):
            raise ValidationError("Ticket accounts require both account_type and account_id.")
        if not self.reference:
            self.reference = self.generate_reference()
        if self._state.adding and self.last_customer_activity_at is None:
            from escalated.support.import_context import ImportContext

            # A new ticket is customer activity (unread until an agent opens
            # it), except while importing.
            if not ImportContext.is_importing():
                self.last_customer_activity_at = timezone.now()
        super().save(*args, **kwargs)

    @property
    def account(self):
        from django.apps import apps

        if self.account_type is None or self.account_id is None:
            return None
        try:
            model = apps.get_model(self.account_type)
        except (LookupError, ValueError):
            return None
        return model._default_manager.filter(pk=self.account_id).first()

    @classmethod
    def generate_reference(cls):
        """Generate a unique ticket reference like ESC-A1B2C3."""
        prefix = EscalatedSetting.get("ticket_reference_prefix", "ESC")
        while True:
            ref = f"{prefix}-{uuid.uuid4().hex[:6].upper()}"
            if not cls.unrestricted.filter(reference=ref).exists():
                return ref

    @property
    def is_open(self):
        return self.status in [
            self.Status.OPEN,
            self.Status.IN_PROGRESS,
            self.Status.WAITING_ON_CUSTOMER,
            self.Status.WAITING_ON_AGENT,
            self.Status.ESCALATED,
            self.Status.REOPENED,
        ]

    @property
    def is_resolved(self):
        return self.status == self.Status.RESOLVED

    @property
    def is_closed(self):
        return self.status == self.Status.CLOSED

    @property
    def is_live_chat(self):
        """Check if this ticket is a live chat conversation."""
        return self.channel == "chat"

    @property
    def is_guest(self):
        """Check if this is a guest ticket (no authenticated requester)."""
        return self.requester_content_type is None and (self.guest_token is not None or bool(self.guest_email))

    @property
    def requester_name(self):
        """Get the requester's name (works for both authenticated and guest)."""
        if self.is_guest:
            return self.guest_name or "Guest"
        try:
            user = self.requester
            if user:
                name = getattr(user, "get_full_name", lambda: str(user))()
                return name or str(user)
        except Exception:
            pass
        return "Unknown"

    @property
    def requester_email(self):
        """Get the requester's email (works for both authenticated and guest)."""
        if self.is_guest:
            return self.guest_email or ""
        try:
            user = self.requester
            if user:
                return getattr(user, "email", "")
        except Exception:
            pass
        return ""

    def is_followed_by(self, user_id):
        """Check if a user is following this ticket."""
        return self.ticket_followers.filter(user_id=user_id).exists()

    def follow(self, user_id):
        """Add a follower to this ticket (idempotent)."""
        TicketFollower.objects.get_or_create(ticket=self, user_id=user_id)

    def unfollow(self, user_id):
        """Remove a follower from this ticket."""
        self.ticket_followers.filter(user_id=user_id).delete()

    @property
    def followers_count(self):
        """Return the number of followers on this ticket."""
        return self.ticket_followers.count()

    def attach_subject(self, subject, role=None, position=None):
        """
        Attach a host model as a subject of this ticket (idempotent on ticket+type+id).

        When ``ESCALATED['TICKET_SUBJECT_TYPES']`` is non-empty, rejects types outside
        that allowlist.
        """
        from escalated.ticket_subjects import assert_subject_type_allowed

        assert_subject_type_allowed(subject)

        content_type = ContentType.objects.get_for_model(subject)
        object_id = str(subject.pk)
        if position is None:
            max_position = self.subjects.aggregate(models.Max("position"))["position__max"]
            position = (max_position if max_position is not None else -1) + 1

        link, _created = TicketSubject.objects.update_or_create(
            ticket=self,
            content_type=content_type,
            object_id=object_id,
            defaults={"role": role, "position": position},
        )
        from escalated.ticket_access import account_identity, resolve_account

        account = account_identity(resolve_account(subject))
        if account:
            # Conditional update prevents stale instances from overwriting an account.
            Ticket.unrestricted.filter(pk=self.pk, account_type__isnull=True, account_id__isnull=True).update(
                account_type=account["type"], account_id=account["id"]
            )
            identity = Ticket.unrestricted.filter(pk=self.pk).values("account_type", "account_id").get()
            self.account_type, self.account_id = identity["account_type"], identity["account_id"]
        return link

    def detach_subject(self, subject) -> int:
        """Detach a host model from this ticket's subjects (0 or 1 rows removed)."""
        content_type = ContentType.objects.get_for_model(subject)
        deleted, _ = TicketSubject.objects.filter(
            ticket=self,
            content_type=content_type,
            object_id=str(subject.pk),
        ).delete()
        return deleted

    def sync_subjects(self, subjects):
        """
        Replace this ticket's subjects, preserving order.

        Each entry is a model instance or ``(model, role)`` tuple.
        """
        self.subjects.all().delete()
        for position, entry in enumerate(subjects):
            if isinstance(entry, (list, tuple)):
                subject, role = entry[0], entry[1] if len(entry) > 1 else None
            else:
                subject, role = entry, None
            self.attach_subject(subject, role=role, position=position)

    @property
    def sla_first_response_remaining(self):
        if not self.first_response_due_at or self.first_response_at:
            return None
        return self.first_response_due_at - timezone.now()

    @property
    def sla_resolution_remaining(self):
        if not self.resolution_due_at or self.resolved_at:
            return None
        return self.resolution_due_at - timezone.now()

    # ----- Snooze helpers -----

    @property
    def latest_public_reply(self):
        """The latest reply the customer can see. Internal notes are never previewed."""
        return self.replies.filter(is_deleted=False, is_internal_note=False).order_by("-created_at", "-id").first()

    @property
    def last_reply_at(self):
        """Return the timestamp of the latest public reply, or None."""
        last = self.latest_public_reply
        return last.created_at if last else None

    @property
    def last_reply_author(self):
        """Return the name of the latest public reply's author, or None."""
        last = self.latest_public_reply
        if last is None:
            return None
        author = last.author
        if author is None:
            return None
        name = getattr(author, "get_full_name", lambda: str(author))()
        return name or str(author)

    @property
    def is_snoozed(self):
        """Check if the ticket is currently snoozed."""
        return self.snoozed_until is not None and self.snoozed_until > timezone.now()

    def snooze(self, until, user=None):
        """
        Snooze this ticket until the given datetime.

        Saves the current status so it can be restored on unsnooze.
        """
        self.status_before_snooze = self.status
        self.snoozed_until = until
        self.snoozed_by = user
        self.status = self.Status.CLOSED
        self.save(update_fields=["status", "snoozed_until", "snoozed_by", "status_before_snooze", "updated_at"])

    def unsnooze(self):
        """
        Unsnooze this ticket, restoring its previous status.
        """
        restored_status = self.status_before_snooze or self.Status.OPEN
        self.status = restored_status
        self.snoozed_until = None
        self.snoozed_by = None
        self.status_before_snooze = None
        self.save(update_fields=["status", "snoozed_until", "snoozed_by", "status_before_snooze", "updated_at"])


class TicketSubject(models.Model):
    """
    Join row linking a ticket to one host-app entity it is *about*.

    Distinct from the ticket subject *line* (``Ticket.subject``) and the
    requester. ``object_id`` is a string so integer, UUID, and string PKs work.
    """

    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="subjects")
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.CharField(max_length=255)
    subject = GenericForeignKey("content_type", "object_id")
    role = models.CharField(max_length=255, null=True, blank=True)
    position = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TicketChildManager()

    class Meta:
        db_table = get_table_name("ticket_subjects")
        ordering = ["position", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["ticket", "content_type", "object_id"],
                name="escalated_ticket_subject_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["content_type", "object_id"], name="escalated_ts_ct_obj_idx"),
        ]

    def __str__(self):
        return f"TicketSubject #{self.pk} on {self.ticket_id}"


class Reply(models.Model):
    class Type(models.TextChoices):
        REPLY = "reply", _("Reply")
        NOTE = "note", _("Internal Note")
        SYSTEM = "system", _("System")

    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="replies")
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="escalated_replies",
    )
    body = models.TextField()
    is_internal_note = models.BooleanField(default=False)
    is_pinned = models.BooleanField(default=False)
    type = models.CharField(max_length=20, choices=Type.choices, default=Type.REPLY)
    metadata = models.JSONField(null=True, blank=True)
    is_deleted = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Generic relation for attachments
    attachments = GenericRelation(
        "escalated.Attachment",
        content_type_field="content_type",
        object_id_field="object_id",
    )

    objects = TicketChildManager()

    class Meta:
        db_table = get_table_name("replies")
        ordering = ["created_at"]

    def __str__(self):
        return f"Reply on {self.ticket.reference} by {self.author}"

    def soft_delete(self):
        self.is_deleted = True
        self.save(update_fields=["is_deleted", "updated_at"])


class Attachment(models.Model):
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        related_name="escalated_attachments",
    )
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")

    file = models.FileField(upload_to="escalated/attachments/%Y/%m/")
    original_filename = models.CharField(max_length=500)
    mime_type = models.CharField(max_length=255, blank=True, default="")
    size = models.PositiveIntegerField(default=0, help_text=_("File size in bytes"))
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("attachments")
        ordering = ["-created_at"]

    def __str__(self):
        return self.original_filename

    @property
    def size_kb(self):
        return self.size / 1024


class EscalationRule(models.Model):
    class TriggerType(models.TextChoices):
        SLA_BREACH = "sla_breach", _("SLA Breach")
        PRIORITY_CHANGE = "priority_change", _("Priority Change")
        NO_RESPONSE = "no_response", _("No Response")
        CUSTOMER_REPLY = "customer_reply", _("Customer Reply")
        TIME_BASED = "time_based", _("Time Based")

    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    trigger_type = models.CharField(max_length=30, choices=TriggerType.choices)
    conditions = models.JSONField(
        default=dict,
        help_text=_("JSON conditions that must be met for the rule to fire"),
    )
    actions = models.JSONField(
        default=dict,
        help_text=_("JSON actions to take when the rule fires (e.g., assign, notify, change priority)"),
    )
    order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("escalation_rules")
        ordering = ["order", "name"]

    def __str__(self):
        return self.name


class CannedResponse(models.Model):
    title = models.CharField(max_length=255)
    body = models.TextField()
    category = models.CharField(max_length=100, blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="escalated_canned_responses",
    )
    is_shared = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("canned_responses")
        ordering = ["category", "title"]

    def __str__(self):
        return self.title


class TicketActivity(models.Model):
    class ActivityType(models.TextChoices):
        CREATED = "created", _("Created")
        STATUS_CHANGED = "status_changed", _("Status Changed")
        PRIORITY_CHANGED = "priority_changed", _("Priority Changed")
        ASSIGNED = "assigned", _("Assigned")
        UNASSIGNED = "unassigned", _("Unassigned")
        REPLY_ADDED = "reply_added", _("Reply Added")
        NOTE_ADDED = "note_added", _("Note Added")
        TAG_ADDED = "tag_added", _("Tag Added")
        TAG_REMOVED = "tag_removed", _("Tag Removed")
        DEPARTMENT_CHANGED = "department_changed", _("Department Changed")
        ESCALATED = "escalated", _("Escalated")
        SLA_BREACHED = "sla_breached", _("SLA Breached")
        ATTACHMENT_ADDED = "attachment_added", _("Attachment Added")
        MERGED = "merged", _("Merged")

    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="activities")

    # Causer via GenericForeignKey
    causer_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="escalated_activities",
    )
    causer_object_id = models.CharField(max_length=255, null=True, blank=True)
    causer = GenericForeignKey("causer_content_type", "causer_object_id")

    type = models.CharField(max_length=30, choices=ActivityType.choices)
    # DjangoJSONEncoder: host user keys may be UUIDs (agent_id, previous_agent_id).
    properties = models.JSONField(default=dict, encoder=DjangoJSONEncoder)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = TicketChildManager()

    class Meta:
        db_table = get_table_name("activities")
        ordering = ["-created_at"]
        verbose_name_plural = _("Ticket activities")

    def __str__(self):
        return f"{self.type} on {self.ticket.reference}"


class EscalatedSetting(models.Model):
    """Key-value settings store for Escalated configuration."""

    key = models.CharField(max_length=255, unique=True)
    value = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("settings")

    def __str__(self):
        return f"{self.key} = {self.value}"

    @classmethod
    def get(cls, key, default=None):
        """Get a setting value by key."""
        try:
            return cls.objects.get(key=key).value
        except cls.DoesNotExist:
            return default

    @classmethod
    def set(cls, key, value):
        """Set a setting value by key."""
        obj, _ = cls.objects.update_or_create(key=key, defaults={"value": str(value) if value is not None else None})
        return obj

    @classmethod
    def get_bool(cls, key, default=False):
        """Get a boolean setting."""
        val = cls.get(key)
        if val is None:
            return default
        return val in ("1", "true", "True", "yes")

    @classmethod
    def get_int(cls, key, default=0):
        """Get an integer setting."""
        val = cls.get(key)
        if val is None:
            return default
        try:
            return int(val)
        except (ValueError, TypeError):
            return default

    @classmethod
    def guest_tickets_enabled(cls):
        """Check if guest tickets are enabled."""
        return cls.get_bool("guest_tickets_enabled", default=True)


class Macro(models.Model):
    """Reusable sets of actions that can be applied to tickets."""

    name = models.CharField(max_length=255)
    description = models.CharField(max_length=500, blank=True, default="")
    actions = models.JSONField(
        default=list,
        help_text=_('JSON array of actions, e.g. [{"type": "set_status", "value": "open"}]'),
    )
    is_shared = models.BooleanField(default=True)
    order = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="escalated_macros",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("macros")
        ordering = ["order", "name"]

    def __str__(self):
        return self.name


class TicketFollower(models.Model):
    """Join table tracking which users follow which tickets."""

    ticket = models.ForeignKey(
        "Ticket",
        on_delete=models.CASCADE,
        related_name="ticket_followers",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.CASCADE,
        related_name="escalated_followed_tickets",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("ticket_followers")
        constraints = [
            models.UniqueConstraint(
                fields=["ticket", "user"],
                name="escalated_tf_ticket_user_uniq",
            ),
        ]

    def __str__(self):
        return f"User {self.user_id} follows Ticket {self.ticket_id}"


class SatisfactionRating(models.Model):
    """Customer satisfaction rating for a ticket (one per ticket)."""

    ticket = models.OneToOneField(
        "Ticket",
        on_delete=models.CASCADE,
        related_name="satisfaction_rating",
    )
    rating = models.PositiveSmallIntegerField(
        help_text=_("Rating from 1 to 5"),
    )
    comment = models.TextField(blank=True, null=True)

    # GenericFK for the rater (authenticated user or null for guests)
    rated_by_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="escalated_satisfaction_ratings",
    )
    rated_by_object_id = models.CharField(max_length=255, null=True, blank=True)
    rated_by = GenericForeignKey("rated_by_content_type", "rated_by_object_id")

    created_at = models.DateTimeField(auto_now_add=True)

    objects = TicketChildManager()

    class Meta:
        db_table = get_table_name("satisfaction_ratings")
        ordering = ["-created_at"]

    def __str__(self):
        return f"Rating {self.rating}/5 for {self.ticket}"


class InboundEmail(models.Model):
    """Tracks inbound emails received via webhook or IMAP polling."""

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        PROCESSED = "processed", _("Processed")
        FAILED = "failed", _("Failed")
        SPAM = "spam", _("Spam")
        # Refused on purpose, such as an agent's emailed reply that failed a
        # check; the reason code is in error_message.
        REJECTED = "rejected", _("Rejected")
        # Dropped without action, such as an out-of-office reply.
        IGNORED = "ignored", _("Ignored")

    message_id = models.CharField(max_length=500, unique=True, null=True, blank=True)
    from_email = models.CharField(max_length=500)
    from_name = models.CharField(max_length=500, null=True, blank=True)
    to_email = models.CharField(max_length=500)
    subject = models.CharField(max_length=1000)
    body_text = models.TextField(null=True, blank=True)
    body_html = models.TextField(null=True, blank=True)
    raw_headers = models.TextField(null=True, blank=True)

    ticket = models.ForeignKey(
        Ticket,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="inbound_emails",
    )
    reply = models.ForeignKey(
        Reply,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="inbound_emails",
    )

    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    adapter = models.CharField(max_length=50)
    error_message = models.TextField(null=True, blank=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("inbound_emails")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status"], name="escalated_ie_status_idx"),
            models.Index(fields=["from_email"], name="escalated_ie_from_idx"),
            models.Index(fields=["message_id"], name="escalated_ie_msgid_idx"),
        ]

    def __str__(self):
        return f"InboundEmail({self.from_email} -> {self.to_email}: {self.subject[:50]})"

    def mark_processed(self, ticket, reply=None):
        """Mark this inbound email as successfully processed."""
        self.status = self.Status.PROCESSED
        self.ticket = ticket
        self.reply = reply
        self.processed_at = timezone.now()
        self.save(
            update_fields=[
                "status",
                "ticket",
                "reply",
                "processed_at",
                "updated_at",
            ]
        )

    def mark_failed(self, error_message):
        """Mark this inbound email as failed."""
        self.status = self.Status.FAILED
        self.error_message = error_message
        self.save(update_fields=["status", "error_message", "updated_at"])

    def mark_spam(self):
        """Mark this inbound email as spam."""
        self.status = self.Status.SPAM
        self.save(update_fields=["status", "updated_at"])

    def mark_rejected(self, reason, ticket=None):
        """
        Record a message that was refused on purpose, such as an agent's
        emailed reply that failed a check. The reason code is kept in
        error_message.
        """
        self.status = self.Status.REJECTED
        self.error_message = reason
        if ticket is not None:
            self.ticket = ticket
        self.processed_at = timezone.now()
        self.save(update_fields=["status", "error_message", "ticket", "processed_at", "updated_at"])

    def mark_ignored(self, reason):
        """Record a message dropped without action, such as an automatic reply."""
        self.status = self.Status.IGNORED
        self.error_message = reason
        self.processed_at = timezone.now()
        self.save(update_fields=["status", "error_message", "processed_at", "updated_at"])


# ---------------------------------------------------------------------------
# API Token
# ---------------------------------------------------------------------------


class ApiTokenQuerySet(models.QuerySet):
    def active(self):
        """Return tokens that are not expired."""
        return self.filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))

    def expired(self):
        """Return tokens that have expired."""
        return self.filter(
            expires_at__isnull=False,
            expires_at__lte=timezone.now(),
        )


class ApiTokenManager(models.Manager):
    def get_queryset(self):
        return ApiTokenQuerySet(self.model, using=self._db)

    def active(self):
        return self.get_queryset().active()

    def expired(self):
        return self.get_queryset().expired()


class ExtensionCode(models.Model):
    """Single-use consent grant. Only the SHA-256 digest is persisted."""

    digest = models.CharField(max_length=64, unique=True)
    user_id = models.CharField(max_length=255)
    challenge = models.CharField(max_length=43)
    redirect_uri = models.CharField(max_length=255)
    client_name = models.CharField(max_length=64, blank=True)
    extension_id = models.CharField(max_length=32)
    expires_at = models.DateTimeField(db_index=True)
    used = models.BooleanField(default=False)
    issued_token = models.ForeignKey("ApiToken", null=True, on_delete=models.SET_NULL)

    class Meta:
        db_table = get_table_name("extension_codes")

    def __str__(self):
        return f"ExtensionCode({self.extension_id})"


class ApiToken(models.Model):
    """API token for authenticating REST API requests."""

    # Tokenable via GenericForeignKey (like Laravel morphTo)
    tokenable_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="escalated_api_tokens",
    )
    tokenable_object_id = models.CharField(max_length=255, null=True, blank=True)
    tokenable = GenericForeignKey("tokenable_content_type", "tokenable_object_id")

    name = models.CharField(max_length=255)
    token = models.CharField(max_length=64, unique=True, db_index=True)
    abilities = models.JSONField(default=list)
    # What made the token: null for staff API tokens, "mcp" for the tokens an
    # agent makes on the "Connect an AI assistant" page, which work only on
    # the MCP endpoint (docs/mcp.md).
    kind = models.CharField(max_length=32, null=True, blank=True, db_index=True)
    extension_id = models.CharField(max_length=32, null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    last_used_ip = models.CharField(max_length=45, null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ApiTokenManager()

    class Meta:
        db_table = get_table_name("api_tokens")
        ordering = ["-created_at"]

    def __str__(self):
        return f"ApiToken({self.name})"

    def has_ability(self, ability):
        """Check if this token has the given ability."""
        abilities = self.abilities or []
        return "*" in abilities or ability in abilities

    @property
    def is_expired(self):
        """Check if this token has expired."""
        if self.expires_at is None:
            return False
        return self.expires_at <= timezone.now()

    @classmethod
    def create_token(cls, user, name, abilities=None, expires_at=None, kind=None):
        """
        Create a new API token for a user.

        Returns a dict with 'token' (the model instance) and
        'plain_text_token' (the unhashed token string to give to the user).
        """
        if abilities is None:
            abilities = ["*"]

        plain_text = secrets.token_hex(32)
        hashed = hashlib.sha256(plain_text.encode()).hexdigest()

        ct = ContentType.objects.get_for_model(user)
        token = cls.objects.create(
            tokenable_content_type=ct,
            tokenable_object_id=user.pk,
            name=name,
            token=hashed,
            abilities=abilities,
            expires_at=expires_at,
            kind=kind,
        )

        return {"token": token, "plain_text_token": plain_text}

    @classmethod
    def find_by_plain_text(cls, plain_text):
        """Look up a token by its plain-text value (hashes it first)."""
        hashed = hashlib.sha256(plain_text.encode()).hexdigest()
        try:
            return cls.objects.get(token=hashed)
        except cls.DoesNotExist:
            return None


# ---------------------------------------------------------------------------
# Audit Log
# ---------------------------------------------------------------------------


class AuditLog(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="escalated_audit_logs",
    )
    action = models.CharField(max_length=50)
    auditable_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        related_name="escalated_audit_logs",
    )
    auditable_object_id = models.PositiveIntegerField()
    auditable = GenericForeignKey("auditable_content_type", "auditable_object_id")
    old_values = models.JSONField(null=True, blank=True)
    new_values = models.JSONField(null=True, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=500, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = get_table_name("audit_logs")
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["auditable_content_type", "auditable_object_id"],
                name="escalated_al_auditable_idx",
            ),
            models.Index(fields=["user"], name="escalated_al_user_idx"),
            models.Index(fields=["action"], name="escalated_al_action_idx"),
            models.Index(fields=["created_at"], name="escalated_al_created_idx"),
        ]

    def __str__(self):
        return f"{self.action} on {self.auditable_content_type} #{self.auditable_object_id}"


# ---------------------------------------------------------------------------
# Ticket Status
# ---------------------------------------------------------------------------


class TicketStatus(models.Model):
    CATEGORY_CHOICES = [
        ("new", _("New")),
        ("open", _("Open")),
        ("pending", _("Pending")),
        ("on_hold", _("On Hold")),
        ("solved", _("Solved")),
    ]

    label = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES)
    color = models.CharField(max_length=20, default="#6b7280")
    description = models.TextField(blank=True, default="")
    position = models.IntegerField(default=0)
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("ticket_statuses")
        ordering = ["category", "position"]

    def __str__(self):
        return self.label

    def save(self, *args, **kwargs):
        if not self.slug:
            from django.utils.text import slugify

            self.slug = slugify(self.label).replace("-", "_")
        super().save(*args, **kwargs)


# ---------------------------------------------------------------------------
# Business Schedule & Holiday
# ---------------------------------------------------------------------------


class BusinessSchedule(models.Model):
    name = models.CharField(max_length=255)
    timezone = models.CharField(max_length=100, default="UTC")
    is_default = models.BooleanField(default=False)
    schedule = models.JSONField(
        default=dict,
        help_text=_('Day schedules, e.g. {"monday": {"start": "09:00", "end": "17:00"}}'),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("business_schedules")

    def __str__(self):
        return self.name


class Holiday(models.Model):
    schedule = models.ForeignKey(
        BusinessSchedule,
        on_delete=models.CASCADE,
        related_name="holidays",
    )
    name = models.CharField(max_length=255)
    date = models.DateField()
    recurring = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("holidays")

    def __str__(self):
        return f"{self.name} ({self.date})"


# ---------------------------------------------------------------------------
# Role & Permission
# ---------------------------------------------------------------------------


class Permission(models.Model):
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    group = models.CharField(max_length=100)
    description = models.TextField(blank=True, default="")

    class Meta:
        db_table = get_table_name("permissions")
        ordering = ["group", "name"]

    def __str__(self):
        return self.name


class Role(models.Model):
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    description = models.TextField(blank=True, default="")
    is_system = models.BooleanField(default=False)
    permissions = models.ManyToManyField(
        "Permission",
        related_name="roles",
        blank=True,
        db_table=get_table_name("role_permission"),
    )
    users = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        related_name="escalated_roles",
        blank=True,
        db_table=get_table_name("role_user"),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("roles")

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            from django.utils.text import slugify

            self.slug = slugify(self.name).replace("-", "_")
        super().save(*args, **kwargs)

    def has_permission(self, slug):
        return self.permissions.filter(slug=slug).exists()


# ---------------------------------------------------------------------------
# Custom Fields
# ---------------------------------------------------------------------------


class CustomField(models.Model):
    class FieldType(models.TextChoices):
        TEXT = "text", _("Text")
        TEXTAREA = "textarea", _("Textarea")
        SELECT = "select", _("Select")
        MULTI_SELECT = "multi_select", _("Multi Select")
        CHECKBOX = "checkbox", _("Checkbox")
        DATE = "date", _("Date")
        NUMBER = "number", _("Number")

    class Context(models.TextChoices):
        TICKET = "ticket", _("Ticket")
        USER = "user", _("User")
        ORGANIZATION = "organization", _("Organization")

    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    type = models.CharField(max_length=50, choices=FieldType.choices)
    context = models.CharField(max_length=50, choices=Context.choices, default=Context.TICKET)
    options = models.JSONField(null=True, blank=True)
    required = models.BooleanField(default=False)
    placeholder = models.CharField(max_length=255, null=True, blank=True)
    description = models.TextField(blank=True, default="")
    validation_rules = models.JSONField(null=True, blank=True)
    conditions = models.JSONField(null=True, blank=True)
    position = models.IntegerField(default=0)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("custom_fields")
        ordering = ["position"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            from django.utils.text import slugify

            self.slug = slugify(self.name).replace("-", "_")
        super().save(*args, **kwargs)


class CustomFieldValue(models.Model):
    custom_field = models.ForeignKey(
        CustomField,
        on_delete=models.CASCADE,
        related_name="values",
    )
    entity_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
    )
    entity_object_id = models.PositiveIntegerField()
    entity = GenericForeignKey("entity_content_type", "entity_object_id")
    value = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("custom_field_values")

    def __str__(self):
        return f"{self.custom_field.name}: {self.value}"


# ---------------------------------------------------------------------------
# Saved Views
# ---------------------------------------------------------------------------


class SavedView(models.Model):
    """Custom saved filter / queue for tickets."""

    name = models.CharField(max_length=255)
    filters = models.JSONField(default=dict)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="escalated_saved_views",
    )
    is_shared = models.BooleanField(default=False)
    is_default = models.BooleanField(default=False)
    position = models.IntegerField(default=0)
    icon = models.CharField(max_length=100, blank=True, default="")
    color = models.CharField(max_length=20, blank=True, default="#6b7280")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("saved_views")
        ordering = ["position", "name"]

    def __str__(self):
        return self.name


# ---------------------------------------------------------------------------
# Ticket Links
# ---------------------------------------------------------------------------


class TicketLink(models.Model):
    class LinkType(models.TextChoices):
        PROBLEM_INCIDENT = "problem_incident", _("Problem / Incident")
        PARENT_CHILD = "parent_child", _("Parent / Child")
        RELATED = "related", _("Related")

    parent_ticket = models.ForeignKey(
        Ticket,
        on_delete=models.CASCADE,
        related_name="links_as_parent",
    )
    child_ticket = models.ForeignKey(
        Ticket,
        on_delete=models.CASCADE,
        related_name="links_as_child",
    )
    link_type = models.CharField(max_length=50, choices=LinkType.choices)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TicketLinkManager()

    class Meta:
        db_table = get_table_name("ticket_links")
        unique_together = [("parent_ticket", "child_ticket", "link_type")]

    def __str__(self):
        return f"{self.parent_ticket} -> {self.child_ticket} ({self.link_type})"


# ---------------------------------------------------------------------------
# Side Conversations
# ---------------------------------------------------------------------------


class SideConversationQuerySet(models.QuerySet):
    def open(self):
        return self.filter(status="open")


class SideConversationManager(models.Manager):
    def get_queryset(self):
        return scope_ticket_children(SideConversationQuerySet(self.model, using=self._db))

    def open(self):
        return self.get_queryset().open()


class SideConversation(models.Model):
    class Channel(models.TextChoices):
        INTERNAL = "internal", _("Internal")
        EMAIL = "email", _("Email")

    class Status(models.TextChoices):
        OPEN = "open", _("Open")
        CLOSED = "closed", _("Closed")

    ticket = models.ForeignKey(
        Ticket,
        on_delete=models.CASCADE,
        related_name="side_conversations",
    )
    subject = models.CharField(max_length=255)
    channel = models.CharField(max_length=50, choices=Channel.choices, default=Channel.INTERNAL)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="escalated_side_conversations",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = SideConversationManager()

    class Meta:
        db_table = get_table_name("side_conversations")

    def __str__(self):
        return f"Side conversation: {self.subject}"


class SideConversationReply(models.Model):
    side_conversation = models.ForeignKey(
        SideConversation,
        on_delete=models.CASCADE,
        related_name="replies",
    )
    body = models.TextField()
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="escalated_side_conversation_replies",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("side_conversation_replies")

    def __str__(self):
        return f"Reply on {self.side_conversation.subject}"


# ---------------------------------------------------------------------------
# Knowledge Base
# ---------------------------------------------------------------------------


class ArticleCategoryQuerySet(models.QuerySet):
    def roots(self):
        return self.filter(parent__isnull=True)

    def ordered(self):
        return self.order_by("position", "name")


class ArticleCategoryManager(models.Manager):
    def get_queryset(self):
        return ArticleCategoryQuerySet(self.model, using=self._db)

    def roots(self):
        return self.get_queryset().roots()

    def ordered(self):
        return self.get_queryset().ordered()


class ArticleCategory(models.Model):
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    parent = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="children",
    )
    position = models.IntegerField(default=0)
    description = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ArticleCategoryManager()

    class Meta:
        db_table = get_table_name("article_categories")
        verbose_name_plural = _("Article categories")

    def __str__(self):
        return self.name


class ArticleQuerySet(models.QuerySet):
    def published(self):
        return self.filter(status="published")

    def draft(self):
        return self.filter(status="draft")

    def search(self, term):
        return self.filter(Q(title__icontains=term) | Q(body__icontains=term))


class ArticleManager(models.Manager):
    def get_queryset(self):
        return ArticleQuerySet(self.model, using=self._db)

    def published(self):
        return self.get_queryset().published()

    def draft(self):
        return self.get_queryset().draft()

    def search(self, term):
        return self.get_queryset().search(term)


class Article(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        PUBLISHED = "published", _("Published")

    category = models.ForeignKey(
        ArticleCategory,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="articles",
    )
    title = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    body = models.TextField(blank=True, default="")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="escalated_articles",
    )
    view_count = models.PositiveIntegerField(default=0)
    helpful_count = models.PositiveIntegerField(default=0)
    not_helpful_count = models.PositiveIntegerField(default=0)
    published_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ArticleManager()

    class Meta:
        db_table = get_table_name("articles")
        ordering = ["-created_at"]

    def __str__(self):
        return self.title

    def increment_views(self):
        """Increment the view count by one."""
        self.view_count += 1
        self.save(update_fields=["view_count", "updated_at"])

    def record_vote(self, helpful, voter):
        """
        Count a reader's helpful / not helpful vote. A voter counts once per
        article for as long as the cache remembers them, up to a year; later
        votes are ignored. A cache that keeps nothing counts every vote.
        """
        db = router.db_for_write(type(self), instance=self)
        digest = hashlib.sha256(f"{db}|{self._meta.db_table}|{self.pk}|{voter}".encode()).hexdigest()
        key = f"escalated.article-vote.{digest}"
        if not cache.add(key, True, 365 * 24 * 60 * 60):
            return
        try:
            self.mark_helpful() if helpful else self.mark_not_helpful()
        except Exception:
            cache.delete(key)  # Not counted, so the reader may try again.
            raise

    def mark_helpful(self):
        """Increment the helpful count by one."""
        self._count_vote("helpful_count")

    def mark_not_helpful(self):
        """Increment the not-helpful count by one."""
        self._count_vote("not_helpful_count")

    def _count_vote(self, field):
        # Added up in the database, so simultaneous votes all count.
        db = router.db_for_write(type(self), instance=self)
        type(self).objects.using(db).filter(pk=self.pk).update(
            **{field: models.F(field) + 1, "updated_at": timezone.now()}
        )
        self.refresh_from_db(using=db, fields=[field, "updated_at"])


# ---------------------------------------------------------------------------
# Phase 3: Agent & Routing
# ---------------------------------------------------------------------------


class AgentProfile(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.CASCADE,
        related_name="escalated_agent_profile",
    )

    class ChatStatus(models.TextChoices):
        ONLINE = "online", _("Online")
        AWAY = "away", _("Away")
        OFFLINE = "offline", _("Offline")

    agent_type = models.CharField(max_length=20, default="full")
    max_tickets = models.PositiveIntegerField(null=True, blank=True)
    chat_status = models.CharField(max_length=20, choices=ChatStatus.choices, default=ChatStatus.OFFLINE)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("agent_profiles")

    def __str__(self):
        return f"Agent profile for {self.user}"

    def is_chat_online(self) -> bool:
        return self.chat_status == self.ChatStatus.ONLINE

    def is_light_agent(self) -> bool:
        return self.agent_type == "light"

    def is_full_agent(self) -> bool:
        return self.agent_type == "full"

    @classmethod
    def for_user(cls, user_id):
        """Get or create an agent profile for the given user ID."""
        obj, _ = cls.objects.get_or_create(
            user_id=user_id,
            defaults={"agent_type": "full"},
        )
        return obj


# Migration 0022 added this check. Django 5.1 renamed CheckConstraint's check=
# to condition= (and 6.0 dropped check=), so pick the keyword the same way the
# migration does.
_PROFICIENCY_1_5 = models.Q(proficiency__gte=1, proficiency__lte=5)
_PROFICIENCY_1_5_KWARGS = {"condition": _PROFICIENCY_1_5} if DJANGO_VERSION >= (5, 1) else {"check": _PROFICIENCY_1_5}


class AgentSkill(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.CASCADE,
    )
    skill = models.ForeignKey(
        "Skill",
        on_delete=models.CASCADE,
        related_name="agent_skills",
    )
    proficiency = models.PositiveIntegerField(
        default=3,
        validators=[MinValueValidator(1), MaxValueValidator(5)],
    )

    class Meta:
        db_table = get_table_name("agent_skill")
        unique_together = [("user", "skill")]
        constraints = [
            models.CheckConstraint(**_PROFICIENCY_1_5_KWARGS, name="escalated_agentskill_proficiency_1_5"),
        ]

    def __str__(self):
        return f"{self.user} - {self.skill} ({self.proficiency})"


class Skill(models.Model):
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    description = models.TextField(null=True, blank=True)
    routing_tags = models.ManyToManyField(
        "Tag",
        through="SkillRoutingTag",
        related_name="skill_routing_tags",
        blank=True,
    )
    routing_departments = models.ManyToManyField(
        "Department",
        through="SkillRoutingDepartment",
        related_name="skill_routing_departments",
        blank=True,
    )
    agents = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        through="AgentSkill",
        related_name="escalated_skills",
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("skills")

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            from django.utils.text import slugify

            self.slug = slugify(self.name)
        super().save(*args, **kwargs)


class SkillRoutingTag(models.Model):
    skill = models.ForeignKey(
        "Skill",
        on_delete=models.CASCADE,
        related_name="skill_routing_tag_links",
    )
    tag = models.ForeignKey(
        "Tag",
        on_delete=models.CASCADE,
        related_name="skill_routing_tag_links",
    )

    class Meta:
        db_table = get_table_name("skill_routing_tags")
        constraints = [
            models.UniqueConstraint(fields=["skill", "tag"], name="escalated_skill_routing_tag_skill_tag_uniq"),
        ]

    def __str__(self):
        return f"SkillRoutingTag({self.skill_id}, tag={self.tag_id})"


class SkillRoutingDepartment(models.Model):
    skill = models.ForeignKey(
        "Skill",
        on_delete=models.CASCADE,
        related_name="skill_routing_department_links",
    )
    department = models.ForeignKey(
        "Department",
        on_delete=models.CASCADE,
        related_name="skill_routing_department_links",
    )

    class Meta:
        db_table = get_table_name("skill_routing_departments")
        constraints = [
            models.UniqueConstraint(
                fields=["skill", "department"],
                name="escalated_skill_routing_dept_skill_dept_uniq",
            ),
        ]

    def __str__(self):
        return f"SkillRoutingDepartment({self.skill_id}, dept={self.department_id})"


class AgentCapacity(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.CASCADE,
        related_name="escalated_agent_capacities",
    )
    channel = models.CharField(max_length=50, default="default")
    max_concurrent = models.PositiveIntegerField(default=10)
    current_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("agent_capacity")
        unique_together = [("user", "channel")]

    def __str__(self):
        return f"{self.user} - {self.channel}"

    def load_percentage(self) -> float:
        if self.max_concurrent <= 0:
            return 100.0
        return round((self.current_count / self.max_concurrent) * 100, 1)

    def has_capacity(self) -> bool:
        return self.current_count < self.max_concurrent


# ---------------------------------------------------------------------------
# Phase 4: Automation & Integration
# ---------------------------------------------------------------------------


class WebhookQuerySet(models.QuerySet):
    def active(self):
        return self.filter(active=True)


class WebhookManager(models.Manager):
    def get_queryset(self):
        return WebhookQuerySet(self.model, using=self._db)

    def active(self):
        return self.get_queryset().active()


class Webhook(models.Model):
    url = models.URLField(max_length=500)
    events = models.JSONField(default=list)
    secret = models.CharField(max_length=255, null=True, blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = WebhookManager()

    class Meta:
        db_table = get_table_name("webhooks")

    def __str__(self):
        return self.url

    def subscribed_events(self) -> list:
        """The subscribed events, with legacy names read as their canonical names."""
        from escalated.event_names import canonical_events

        return canonical_events(self.events)

    def subscribed_to(self, event: str) -> bool:
        from escalated.event_names import canonical_event

        return canonical_event(event) in self.subscribed_events()


class WebhookDelivery(models.Model):
    webhook = models.ForeignKey(
        Webhook,
        on_delete=models.CASCADE,
        related_name="deliveries",
    )
    event = models.CharField(max_length=100)
    payload = models.JSONField(null=True, blank=True)
    response_code = models.PositiveSmallIntegerField(null=True, blank=True)
    response_body = models.TextField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    delivered_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("webhook_deliveries")

    def __str__(self):
        return f"Delivery {self.pk} for {self.webhook}"

    def is_success(self) -> bool:
        return self.response_code is not None and 200 <= self.response_code <= 299


class AutomationQuerySet(models.QuerySet):
    def active(self):
        return self.filter(active=True).order_by("position")


class AutomationManager(models.Manager):
    def get_queryset(self):
        return AutomationQuerySet(self.model, using=self._db)

    def active(self):
        return self.get_queryset().active()


class Automation(models.Model):
    name = models.CharField(max_length=255)
    conditions = models.JSONField(default=list)
    actions = models.JSONField(default=list)
    active = models.BooleanField(default=True)
    position = models.PositiveIntegerField(default=0)
    last_run_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = AutomationManager()

    class Meta:
        db_table = get_table_name("automations")
        indexes = [
            # Migration 0009 created this as escalated_automation_active_idx. A model
            # may not declare an index name longer than 30 characters (models.E034),
            # so migration 0029 renames it.
            models.Index(fields=["active"], name="escalated_auto_active_idx"),
        ]

    def __str__(self):
        return self.name


# ---------------------------------------------------------------------------
# Phase 5: Security & Enterprise
# ---------------------------------------------------------------------------


class EncryptedJSONField(models.TextField):
    """
    A TextField that transparently encrypts/decrypts a JSON-serialisable
    value using Fernet symmetric encryption derived from Django's SECRET_KEY.

    The encrypted blob is stored as a base64 URL-safe string prefixed with
    ``"enc::"`` so we can tell encrypted values from plain NULL/empty strings.
    """

    PREFIX = "enc::"

    def _get_fernet(self):
        import base64
        import hashlib

        from cryptography.fernet import Fernet
        from django.conf import settings as django_settings

        # Derive a 32-byte key from SECRET_KEY
        raw = hashlib.sha256(django_settings.SECRET_KEY.encode()).digest()
        key = base64.urlsafe_b64encode(raw)
        return Fernet(key)

    def from_db_value(self, value, expression, connection):
        if value is None:
            return None
        if isinstance(value, str) and value.startswith(self.PREFIX):
            import json

            fernet = self._get_fernet()
            decrypted = fernet.decrypt(value[len(self.PREFIX) :].encode()).decode()
            return json.loads(decrypted)
        # Legacy plain JSON (shouldn't happen in prod, but handles dev fixtures)
        import json

        try:
            return json.loads(value)
        except Exception:
            return value

    def to_python(self, value):
        if isinstance(value, (dict, list)) or value is None:
            return value
        return self.from_db_value(value, None, None)

    def get_prep_value(self, value):
        if value is None:
            return None
        import json

        fernet = self._get_fernet()
        plaintext = json.dumps(value).encode()
        token = fernet.encrypt(plaintext).decode()
        return self.PREFIX + token


class EncryptedTextField(models.TextField):
    """
    A TextField sealed at rest with the same Fernet key as EncryptedJSONField
    (derived from SECRET_KEY). A value stored before sealing is read as is and
    sealed when next saved.
    """

    PREFIX = "enc::"

    def _get_fernet(self):
        return EncryptedJSONField._get_fernet(self)

    def from_db_value(self, value, expression, connection):
        if isinstance(value, str) and value.startswith(self.PREFIX):
            return self._get_fernet().decrypt(value[len(self.PREFIX) :].encode()).decode()
        return value

    def to_python(self, value):
        return self.from_db_value(value, None, None)

    def get_prep_value(self, value):
        if value is None:
            return None
        value = str(value)
        if value.startswith(self.PREFIX):
            return value
        return self.PREFIX + self._get_fernet().encrypt(value.encode()).decode()


class TwoFactor(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.CASCADE,
        related_name="escalated_two_factor",
    )
    # Sealed at rest (ADR 2026-10-29-configurable-access-features).
    secret = EncryptedTextField()
    recovery_codes = EncryptedJSONField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    # The TOTP time step last accepted; that step and earlier ones are refused.
    last_used_step = models.BigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("two_factor")

    def __str__(self):
        return f"2FA for {self.user}"

    def is_confirmed(self) -> bool:
        return self.confirmed_at is not None


class CustomObject(models.Model):
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    fields_schema = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("custom_objects")

    def __str__(self):
        return self.name


class CustomObjectRecord(models.Model):
    object = models.ForeignKey(
        CustomObject,
        on_delete=models.CASCADE,
        related_name="records",
    )
    data = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("custom_object_records")

    def __str__(self):
        return f"Record {self.pk} for {self.object.name}"


# ---------------------------------------------------------------------------
# Import Framework
# ---------------------------------------------------------------------------


class ImportJob(models.Model):
    """
    Tracks a single platform import run from start to completion.

    State machine
    -------------
    pending → authenticating → mapping → importing → completed
                             ↘ failed ↙              ↘ paused ←→ importing
    failed → mapping  (to allow re-mapping after credential fix)

    Credentials are stored encrypted at rest.  They are purged once the
    import completes successfully.
    """

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        AUTHENTICATING = "authenticating", _("Authenticating")
        MAPPING = "mapping", _("Mapping")
        IMPORTING = "importing", _("Importing")
        PAUSED = "paused", _("Paused")
        COMPLETED = "completed", _("Completed")
        FAILED = "failed", _("Failed")

    VALID_TRANSITIONS: dict[str, list[str]] = {
        "pending": ["authenticating"],
        "authenticating": ["mapping", "failed"],
        "mapping": ["importing", "failed"],
        "importing": ["paused", "completed", "failed"],
        "paused": ["importing", "failed"],
        "completed": [],
        "failed": ["mapping"],
    }

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # The admin who started the import, as escalated-laravel records it.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="escalated_import_jobs",
    )
    platform = models.CharField(max_length=100)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
    )
    credentials = EncryptedJSONField(null=True, blank=True)
    field_mappings = models.JSONField(default=dict, blank=True)
    progress = models.JSONField(default=dict, blank=True)
    error_log = models.JSONField(default=list, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("import_jobs")
        ordering = ["-created_at"]

    def __str__(self):
        return f"ImportJob({self.platform}, {self.status}) [{self.id}]"

    # ------------------------------------------------------------------
    # State machine
    # ------------------------------------------------------------------

    def transition_to(self, new_status: str) -> None:
        """
        Transition to *new_status*, saving immediately.

        Raises ``ValueError`` if the transition is not permitted by the
        state machine.
        """
        current = self.status or "pending"
        allowed = self.VALID_TRANSITIONS.get(current, [])

        if new_status not in allowed:
            raise ValueError(f"Cannot transition ImportJob from '{current}' to '{new_status}'.")

        self.status = new_status
        self.save(update_fields=["status", "updated_at"])

    # ------------------------------------------------------------------
    # Progress helpers
    # ------------------------------------------------------------------

    def update_entity_progress(
        self,
        entity_type: str,
        *,
        processed: int = None,
        total: int = None,
        skipped: int = None,
        failed: int = None,
        cursor: str = None,
    ) -> None:
        """Merge partial progress for a single entity type and save."""
        progress = dict(self.progress or {})
        current = progress.get(
            entity_type,
            {
                "total": 0,
                "processed": 0,
                "skipped": 0,
                "failed": 0,
                "cursor": None,
            },
        )

        if processed is not None:
            current["processed"] = processed
        if total is not None:
            current["total"] = total
        if skipped is not None:
            current["skipped"] = skipped
        if failed is not None:
            current["failed"] = failed
        if cursor is not None:
            current["cursor"] = cursor

        progress[entity_type] = current
        self.progress = progress
        self.save(update_fields=["progress", "updated_at"])

    def get_entity_cursor(self, entity_type: str):
        """Return the saved pagination cursor for *entity_type*, or ``None``."""
        return (self.progress or {}).get(entity_type, {}).get("cursor")

    def append_error(self, entity_type: str, source_id: str, error: str) -> None:
        """Append an error entry to the log (capped at 10 000 entries)."""
        log = list(self.error_log or [])
        if len(log) < 10_000:
            log.append(
                {
                    "entity_type": entity_type,
                    "source_id": source_id,
                    "error": error,
                    "timestamp": timezone.now().isoformat(),
                }
            )
            self.error_log = log
            self.save(update_fields=["error_log", "updated_at"])

    def purge_credentials(self) -> None:
        """Remove stored credentials once the import is complete."""
        self.credentials = None
        self.save(update_fields=["credentials", "updated_at"])

    def is_resumable(self) -> bool:
        """Return True if this job can be resumed (paused or failed)."""
        return self.status in (self.Status.PAUSED, self.Status.FAILED)


class ImportSourceMap(models.Model):
    """
    Maps a source platform ID to an Escalated internal ID.

    Used for:
    - Skip-deduplication (resume after pause/failure).
    - Cross-referencing during import (e.g. linking a reply to its ticket).

    No ``updated_at`` column — records are write-once.
    """

    import_job = models.ForeignKey(
        ImportJob,
        on_delete=models.CASCADE,
        related_name="source_maps",
    )
    entity_type = models.CharField(max_length=100)
    source_id = models.CharField(max_length=255)
    escalated_id = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = get_table_name("import_source_maps")
        constraints = [
            models.UniqueConstraint(
                fields=["import_job", "entity_type", "source_id"],
                name="unique_import_source_map",
            )
        ]
        indexes = [
            models.Index(
                fields=["import_job", "entity_type", "source_id"],
                name="idx_import_source_map_lookup",
            )
        ]

    def __str__(self):
        return f"ImportSourceMap({self.entity_type} {self.source_id} → {self.escalated_id})"

    # ------------------------------------------------------------------
    # Class-level helpers
    # ------------------------------------------------------------------

    @classmethod
    def resolve(cls, job_id, entity_type: str, source_id: str):
        """
        Return the Escalated ID for a given source ID, or ``None`` if not yet
        imported.
        """
        return (
            cls.objects.filter(
                import_job_id=job_id,
                entity_type=entity_type,
                source_id=source_id,
            )
            .values_list("escalated_id", flat=True)
            .first()
        )

    @classmethod
    def has_been_imported(cls, job_id, entity_type: str, source_id: str) -> bool:
        """Return True if this source record has already been imported."""
        return cls.resolve(job_id, entity_type, source_id) is not None


# ---------------------------------------------------------------------------
# Live Chat Models
# ---------------------------------------------------------------------------


class ChatSessionQuerySet(models.QuerySet):
    def waiting(self):
        return self.filter(status=ChatSession.Status.WAITING)

    def active(self):
        return self.filter(status=ChatSession.Status.ACTIVE)

    def ended(self):
        return self.filter(status=ChatSession.Status.ENDED)

    def abandoned(self):
        return self.filter(status=ChatSession.Status.ABANDONED)

    def for_agent(self, user_id):
        return self.filter(agent_id=user_id)

    def for_customer(self, session_id):
        from escalated.chat_tokens import hash_token

        return self.filter(customer_session_id__in=[hash_token(session_id), session_id])


class ChatSessionManager(models.Manager):
    def get_queryset(self):
        return scope_ticket_children(ChatSessionQuerySet(self.model, using=self._db))

    def waiting(self):
        return self.get_queryset().waiting()

    def active(self):
        return self.get_queryset().active()

    def ended(self):
        return self.get_queryset().ended()

    def for_agent(self, user_id):
        return self.get_queryset().for_agent(user_id)

    def for_customer(self, session_id):
        return self.get_queryset().for_customer(session_id)


class ChatSession(models.Model):
    class Status(models.TextChoices):
        WAITING = "waiting", _("Waiting")
        ACTIVE = "active", _("Active")
        ENDED = "ended", _("Ended")
        ABANDONED = "abandoned", _("Abandoned")

    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="chat_sessions")
    # SHA-256 of the visitor's chat token (escalated.chat_tokens); chats started
    # before tokens were hashed hold the plain token until their next request.
    customer_session_id = models.CharField(max_length=255, db_index=True)
    # When the visitor's chat token stops working. Null only for chats started
    # before tokens expired; their next request gives them a full lifetime.
    customer_token_expires_at = models.DateTimeField(null=True, blank=True)
    agent = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="escalated_chat_sessions",
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.WAITING, db_index=True)
    customer_typing_at = models.DateTimeField(null=True, blank=True)
    agent_typing_at = models.DateTimeField(null=True, blank=True)
    metadata = models.JSONField(null=True, blank=True)
    rating = models.PositiveSmallIntegerField(null=True, blank=True)
    rating_comment = models.TextField(blank=True, default="")
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ChatSessionManager()

    class Meta:
        db_table = get_table_name("chat_sessions")
        ordering = ["-created_at"]

    def __str__(self):
        return f"ChatSession {self.pk} ({self.status})"

    @property
    def is_active(self):
        return self.status == self.Status.ACTIVE

    @property
    def is_waiting(self):
        return self.status == self.Status.WAITING


class ChatRoutingRuleQuerySet(models.QuerySet):
    def active(self):
        return self.filter(is_active=True)

    def for_department(self, department_id):
        return self.filter(Q(department_id=department_id) | Q(department__isnull=True))


class ChatRoutingRuleManager(models.Manager):
    def get_queryset(self):
        return ChatRoutingRuleQuerySet(self.model, using=self._db)

    def active(self):
        return self.get_queryset().active()

    def for_department(self, department_id):
        return self.get_queryset().for_department(department_id)


class ChatRoutingRule(models.Model):
    class RoutingStrategy(models.TextChoices):
        ROUND_ROBIN = "round_robin", _("Round Robin")
        LEAST_ACTIVE = "least_active", _("Least Active")
        RANDOM = "random", _("Random")

    class OfflineBehavior(models.TextChoices):
        QUEUE = "queue", _("Queue")
        TICKET = "ticket", _("Create Ticket")
        HIDE = "hide", _("Hide Chat")

    department = models.ForeignKey(
        Department,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="chat_routing_rules",
    )
    routing_strategy = models.CharField(
        max_length=30,
        choices=RoutingStrategy.choices,
        default=RoutingStrategy.ROUND_ROBIN,
    )
    offline_behavior = models.CharField(
        max_length=30,
        choices=OfflineBehavior.choices,
        default=OfflineBehavior.TICKET,
    )
    max_concurrent_chats = models.PositiveIntegerField(default=5)
    welcome_message = models.TextField(blank=True, default="")
    offline_message = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True)
    position = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ChatRoutingRuleManager()

    class Meta:
        db_table = get_table_name("chat_routing_rules")
        ordering = ["position"]

    def __str__(self):
        dept = self.department.name if self.department else "Global"
        return f"ChatRoutingRule: {dept} ({self.routing_strategy})"


# ---------------------------------------------------------------------------
# Newsletter system (opt-in via settings; tables always exist)
# ---------------------------------------------------------------------------


class NewsletterList(models.Model):
    KIND_STATIC = "static"
    KIND_DYNAMIC = "dynamic"
    KIND_CHOICES = ((KIND_STATIC, "Static"), (KIND_DYNAMIC, "Dynamic"))

    # Migration 0023 created this table with a 32-bit id, and the app's
    # BigAutoField default would claim bigint. Declared so the model matches
    # the table (see migration 0029).
    id = models.AutoField(primary_key=True)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, db_index=True)
    filter_json = models.JSONField(blank=True, null=True)
    created_by = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "escalated_newsletter_lists"

    def __str__(self) -> str:
        return self.name


class NewsletterListMember(models.Model):
    # Migration 0023 created this table with a 32-bit id, and the app's
    # BigAutoField default would claim bigint. Declared so the model matches
    # the table (see migration 0029).
    id = models.AutoField(primary_key=True)
    list_id = models.PositiveIntegerField()
    contact_id = models.PositiveIntegerField(db_index=True)
    added_at = models.DateTimeField(auto_now_add=True)
    added_by = models.CharField(max_length=255, blank=True, null=True)

    class Meta:
        db_table = "escalated_newsletter_list_members"
        unique_together = (("list_id", "contact_id"),)

    def __str__(self) -> str:
        return f"list={self.list_id} contact={self.contact_id}"


class NewsletterTemplate(models.Model):
    # Migration 0023 created this table with a 32-bit id, and the app's
    # BigAutoField default would claim bigint. Declared so the model matches
    # the table (see migration 0029).
    id = models.AutoField(primary_key=True)
    name = models.CharField(max_length=255)
    theme = models.CharField(max_length=64, default="default", db_index=True)
    subject_template = models.CharField(max_length=998, blank=True, null=True)
    body_markdown = models.TextField()
    merge_fields_schema = models.JSONField(blank=True, null=True)
    created_by = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "escalated_newsletter_templates"

    def __str__(self) -> str:
        return self.name


class Newsletter(models.Model):
    STATUS_CHOICES = (
        ("draft", "Draft"),
        ("scheduled", "Scheduled"),
        ("sending", "Sending"),
        ("sent", "Sent"),
        ("paused", "Paused"),
        ("failed", "Failed"),
    )

    # Migration 0023 created this table with a 32-bit id, and the app's
    # BigAutoField default would claim bigint. Declared so the model matches
    # the table (see migration 0029).
    id = models.AutoField(primary_key=True)
    subject = models.CharField(max_length=998)
    from_email = models.CharField(max_length=320)
    from_name = models.CharField(max_length=255, blank=True, null=True)
    reply_to = models.CharField(max_length=320, blank=True, null=True)
    target_list_id = models.PositiveIntegerField()
    template_id = models.PositiveIntegerField(blank=True, null=True)
    theme = models.CharField(max_length=64, blank=True, null=True)
    body_markdown = models.TextField(blank=True, null=True)
    status = models.CharField(max_length=16, default="draft", choices=STATUS_CHOICES, db_index=True)
    scheduled_at = models.DateTimeField(blank=True, null=True, db_index=True)
    sent_at = models.DateTimeField(blank=True, null=True)
    created_by = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    sent_by = models.CharField(max_length=255, blank=True, null=True)
    summary_total = models.PositiveIntegerField(default=0)
    summary_sent = models.PositiveIntegerField(default=0)
    summary_opened = models.PositiveIntegerField(default=0)
    summary_clicked = models.PositiveIntegerField(default=0)
    summary_bounced = models.PositiveIntegerField(default=0)
    summary_complained = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "escalated_newsletters"
        indexes = [models.Index(fields=["status", "scheduled_at"], name="esc_nl_status_sched_idx")]

    def __str__(self) -> str:
        return self.subject


class NewsletterDelivery(models.Model):
    STATUS_CHOICES = (
        ("pending", "Pending"),
        ("queued", "Queued"),
        ("sent", "Sent"),
        ("bounced", "Bounced"),
        ("complained", "Complained"),
        ("suppressed", "Suppressed"),
        ("failed", "Failed"),
    )

    id = models.BigAutoField(primary_key=True)
    newsletter_id = models.PositiveIntegerField()
    contact_id = models.PositiveIntegerField(db_index=True)
    email_at_send = models.CharField(max_length=320)
    status = models.CharField(max_length=16, default="pending", choices=STATUS_CHOICES)
    tracking_token = models.CharField(max_length=40, unique=True)
    sent_at = models.DateTimeField(blank=True, null=True)
    opened_at = models.DateTimeField(blank=True, null=True)
    last_clicked_at = models.DateTimeField(blank=True, null=True)
    clicks_count = models.PositiveIntegerField(default=0)
    bounce_reason = models.TextField(blank=True, null=True)
    failure_reason = models.TextField(blank=True, null=True)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    claimed_at = models.DateTimeField(blank=True, null=True)
    next_attempt_at = models.DateTimeField(blank=True, null=True)
    is_test = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "escalated_newsletter_deliveries"
        indexes = [
            models.Index(fields=["newsletter_id", "status"], name="esc_nl_d_nl_status_idx"),
            models.Index(fields=["status", "claimed_at"], name="esc_nl_d_status_cl_idx"),
        ]

    def __str__(self) -> str:
        return f"delivery={self.id} newsletter={self.newsletter_id} status={self.status}"


# ---------------------------------------------------------------------------
# Models kept in their own modules
# ---------------------------------------------------------------------------
# Django registers a model when its module is imported, and django.setup()
# imports only this module. Without these imports the models below existed only
# once something else imported them (the URL conf, plugin loading). A Celery
# worker, a shell or a management command could not see them: deleting a
# ticket there failed on the workflow_logs foreign key, and makemigrations
# treated them as deleted.
from escalated.ai_models import AiConnection, AiRequest  # noqa: E402, F401
from escalated.bridge.plugin_store_record import PluginStoreRecord  # noqa: E402, F401
from escalated.mention_models import Mention  # noqa: E402, F401
from escalated.plugin_models import EscalatedPlugin  # noqa: E402, F401
from escalated.workflow_models import DelayedAction, Workflow, WorkflowLog  # noqa: E402, F401


class GuestVerification(models.Model):
    """A one-time email code proving a guest can read a mailbox (escalated/guest_access.py)."""

    id = models.UUIDField(primary_key=True)
    email_digest = models.CharField(max_length=64)
    purpose = models.CharField(max_length=16)
    code_hash = models.CharField(max_length=64)
    attempts = models.PositiveSmallIntegerField(default=0)
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = get_table_name("guest_verifications")

    def __str__(self):
        return f"GuestVerification({self.purpose})"


class SsoMessageId(models.Model):
    """
    Single-use SSO message IDs (ADR 2026-10-29-configurable-access-features):
    the SAML requests Escalated issued (``saml_request``) and the SAML
    assertion IDs (``saml_assertion``) and JWT ``jti``s (``jwt``) it accepted.
    Kept until ``expires_at`` (Unix seconds); expired rows are pruned on write.
    """

    kind = models.CharField(max_length=32)
    message_id = models.CharField(max_length=191)
    expires_at = models.BigIntegerField(db_index=True)

    class Meta:
        db_table = get_table_name("sso_message_ids")
        constraints = [models.UniqueConstraint(fields=["kind", "message_id"], name="escalated_sso_message_id_unique")]

    def __str__(self):
        return f"{self.kind}:{self.message_id}"

    @classmethod
    def prune(cls):
        import time

        cls.objects.filter(expires_at__lte=int(time.time())).delete()

    @classmethod
    def remember(cls, kind, message_id, expires_at):
        """Store an ID that a later message must name (an issued request)."""
        cls.prune()
        cls.objects.create(kind=kind, message_id=message_id, expires_at=expires_at)

    @classmethod
    def consume(cls, kind, message_id):
        """Remove an unexpired remembered ID: True only the first time."""
        import time

        if not message_id or len(message_id) > 191:
            return False
        deleted, _ = cls.objects.filter(kind=kind, message_id=message_id, expires_at__gt=int(time.time())).delete()
        return deleted == 1

    @classmethod
    def claim(cls, kind, message_id, expires_at):
        """Record an ID as used: True the first time, False on a replay."""
        from django.db import IntegrityError, transaction

        if not message_id or len(message_id) > 191:
            return False
        cls.prune()
        try:
            with transaction.atomic():
                cls.objects.create(kind=kind, message_id=message_id, expires_at=expires_at)
        except IntegrityError:
            return False
        return True


# ---------------------------------------------------------------------------
# Agent panel data (ADR 2026-11-05-agent-panel-data)
# ---------------------------------------------------------------------------


class TicketRead(models.Model):
    """When an agent last read a ticket; ``last_read_at`` None means marked unread."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.CASCADE,
        related_name="escalated_ticket_reads",
    )
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="reads")
    last_read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("ticket_reads")
        constraints = [models.UniqueConstraint(fields=["user", "ticket"], name="escalated_ticket_read_unique")]

    def __str__(self):
        return f"Read marker of user {self.user_id} on ticket {self.ticket_id}"


class CustomerPresence(models.Model):
    """When a customer (a requester, or a guest's contact) was last seen. Staff pages only."""

    subject_type = models.CharField(max_length=191)
    # A string, so it holds integer, UUID and string keys alike.
    subject_id = models.CharField(max_length=64)
    last_seen_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("customer_presence")
        constraints = [
            models.UniqueConstraint(fields=["subject_type", "subject_id"], name="escalated_presence_unique"),
        ]

    def __str__(self):
        return f"{self.subject_type}:{self.subject_id} seen {self.last_seen_at}"


class AgentNotification(models.Model):
    """
    An in-app notification for an agent. ``data`` holds the ticket id and
    reference; the ticket is not a column, so a ticket the agent can no longer
    see redacts the item instead of hiding it.
    """

    id = models.CharField(primary_key=True, max_length=36, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.CASCADE,
        related_name="escalated_agent_notifications",
    )
    type = models.CharField(max_length=64)
    data = models.JSONField(default=dict, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = get_table_name("notifications")
        indexes = [models.Index(fields=["user", "read_at"], name="escalated_notif_user_idx")]

    def __str__(self):
        return f"{self.type} for user {self.user_id}"
