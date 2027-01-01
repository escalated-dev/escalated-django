import pytest

from escalated.models import EscalatedSetting
from escalated.services.newsletter.bounce_suppression_store import BounceSuppressionStore


@pytest.mark.django_db
class TestBounceSuppressionStore:
    def test_case_insensitive(self):
        store = BounceSuppressionStore()
        store.mark_bounced("USER@Example.com")
        assert store.is_bounced("user@example.com")
        assert store.filter_sendable(["user@example.com", "ok@example.com"]) == ["ok@example.com"]

    def test_reads_where_it_writes(self, settings):
        class Router:
            def db_for_read(self, model, **hints):
                return "replica" if model is EscalatedSetting else None  # Does not exist here.

        settings.DATABASE_ROUTERS = [Router()]
        store = BounceSuppressionStore()
        store.mark_bounced("one@example.com")
        store.mark_complained("two@example.com")
        assert store.is_bounced("one@example.com")
        assert store.filter_sendable(["one@example.com", "two@example.com", "ok@example.com"]) == ["ok@example.com"]
