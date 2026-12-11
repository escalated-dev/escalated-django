# MCP server (docs/mcp.md): ApiToken.kind marks the tokens agents make on the
# "Connect an AI assistant" page. Nullable, so existing tokens are unchanged.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("escalated", "0040_ai_assist"),
    ]

    operations = [
        migrations.AddField(
            model_name="apitoken",
            name="kind",
            field=models.CharField(blank=True, db_index=True, max_length=32, null=True),
        ),
    ]
