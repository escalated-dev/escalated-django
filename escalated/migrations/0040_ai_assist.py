# AI assist (docs/ai-assist.md): provider connections and the usage log.

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

import escalated.models
from escalated.conf import get_table_name


class Migration(migrations.Migration):
    dependencies = [
        ("escalated", "0039_agent_panel_data"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="AiConnection",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=100)),
                ("driver", models.CharField(max_length=32)),
                ("base_url", models.CharField(max_length=500)),
                ("api_key", escalated.models.EncryptedTextField(blank=True, null=True)),
                ("model", models.CharField(max_length=200)),
                ("is_active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": get_table_name("ai_connections"),
                "ordering": ["id"],
            },
        ),
        migrations.CreateModel(
            name="AiRequest",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("ticket_id", models.BigIntegerField(blank=True, null=True)),
                ("ai_connection_id", models.BigIntegerField(blank=True, null=True)),
                ("feature", models.CharField(max_length=32)),
                ("model", models.CharField(blank=True, max_length=200, null=True)),
                ("input_tokens", models.PositiveIntegerField(blank=True, null=True)),
                ("output_tokens", models.PositiveIntegerField(blank=True, null=True)),
                ("duration_ms", models.PositiveIntegerField(blank=True, null=True)),
                ("status", models.CharField(max_length=16)),
                ("error", models.CharField(blank=True, max_length=500, null=True)),
                ("prompt", escalated.models.EncryptedTextField(blank=True, null=True)),
                ("response", escalated.models.EncryptedTextField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "user",
                    models.ForeignKey(
                        blank=True,
                        db_constraint=False,
                        null=True,
                        on_delete=django.db.models.deletion.DO_NOTHING,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "db_table": get_table_name("ai_requests"),
                "ordering": ["-id"],
            },
        ),
    ]
