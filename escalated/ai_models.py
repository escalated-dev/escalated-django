"""AI assist storage (docs/ai-assist.md): provider connections and the usage log."""

from django.conf import settings
from django.db import models

from escalated.conf import get_table_name
from escalated.models import EncryptedTextField


class AiConnection(models.Model):
    """
    An AI assist provider connection.

    ``api_key`` is sealed at rest with the same Fernet key as the other
    encrypted fields (derived from SECRET_KEY) and never sent to the browser:
    the admin page learns only whether one is set (:meth:`to_admin_dict`).
    """

    DRIVER_OPENAI_COMPATIBLE = "openai_compatible"
    DRIVER_ANTHROPIC = "anthropic"
    DRIVERS = [DRIVER_OPENAI_COMPATIBLE, DRIVER_ANTHROPIC]

    name = models.CharField(max_length=100)
    driver = models.CharField(max_length=32)
    base_url = models.CharField(max_length=500)
    # Sealed ciphertext, so longer than any provider key.
    api_key = EncryptedTextField(null=True, blank=True)
    model = models.CharField(max_length=200)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("ai_connections")
        ordering = ["id"]

    def __str__(self):
        return f"{self.name} ({self.driver})"

    def has_api_key(self):
        return bool(self.api_key)

    def to_admin_dict(self):
        """The shape the admin page receives. Never includes the key."""
        return {
            "id": self.pk,
            "name": self.name,
            "driver": self.driver,
            "base_url": self.base_url,
            "model": self.model,
            "is_active": bool(self.is_active),
            "api_key_set": self.has_api_key(),
        }


class AiRequest(models.Model):
    """
    One AI assist request, for the admin usage table. ``prompt`` and
    ``response`` are filled only while ``ai_log_content`` is on, and are sealed
    at rest. No database constraints: a row outlives the ticket, the connection
    and the user it names.
    """

    STATUS_SUCCESS = "success"
    STATUS_ERROR = "error"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Django cannot constrain across databases; see ESCALATED["DATABASE"].
        db_constraint=False,
        on_delete=models.DO_NOTHING,
        null=True,
        blank=True,
        related_name="+",
    )
    ticket_id = models.BigIntegerField(null=True, blank=True)
    ai_connection_id = models.BigIntegerField(null=True, blank=True)
    feature = models.CharField(max_length=32)
    model = models.CharField(max_length=200, null=True, blank=True)
    input_tokens = models.PositiveIntegerField(null=True, blank=True)
    output_tokens = models.PositiveIntegerField(null=True, blank=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    status = models.CharField(max_length=16)
    error = models.CharField(max_length=500, null=True, blank=True)
    prompt = EncryptedTextField(null=True, blank=True)
    response = EncryptedTextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = get_table_name("ai_requests")
        ordering = ["-id"]

    def __str__(self):
        return f"{self.feature} {self.status}"
