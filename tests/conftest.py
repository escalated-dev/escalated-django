import pytest
from django.core.cache import cache

from tests.factories import (
    ApiTokenFactory,
    ArticleCategoryFactory,
    ArticleFactory,
    AuditLogFactory,
    BusinessScheduleFactory,
    CannedResponseFactory,
    CustomFieldFactory,
    DepartmentFactory,
    EscalationRuleFactory,
    HolidayFactory,
    MacroFactory,
    PermissionFactory,
    RoleFactory,
    SideConversationFactory,
    SlaPolicyFactory,
    TagFactory,
    TicketFactory,
    TicketLinkFactory,
    TicketStatusFactory,
    UserFactory,
)


@pytest.fixture(scope="session", autouse=True)
def _load_urls():
    """Build the URLs from the suite's settings, not from those of the first test that needs them."""
    import tests.urls  # noqa: F401


@pytest.fixture(autouse=True)
def _isolate_cache():
    """Rate-limit counters live in the cache; never let them leak between tests."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def user(db):
    return UserFactory()


@pytest.fixture
def agent_user(db):
    department = DepartmentFactory()
    agent = UserFactory(username="agent")
    department.agents.add(agent)
    return agent


@pytest.fixture
def admin_user(db):
    return UserFactory(username="admin", is_staff=True, is_superuser=True)


@pytest.fixture
def department(db):
    return DepartmentFactory()


@pytest.fixture
def sla_policy(db):
    return SlaPolicyFactory()


@pytest.fixture
def default_sla_policy(db):
    return SlaPolicyFactory(is_default=True)


@pytest.fixture
def tag(db):
    return TagFactory()


@pytest.fixture
def ticket(db, user):
    return TicketFactory(requester=user)


@pytest.fixture
def canned_response(db, agent_user):
    return CannedResponseFactory(created_by=agent_user)


@pytest.fixture
def escalation_rule(db):
    return EscalationRuleFactory()


@pytest.fixture
def macro(db, agent_user):
    return MacroFactory(created_by=agent_user)


@pytest.fixture
def api_token(db, agent_user):
    """Create an API token for an agent. The `plain_text` attr holds the raw string."""
    return ApiTokenFactory(user=agent_user)


@pytest.fixture
def admin_api_token(db, admin_user):
    """Create an API token for an admin. The `plain_text` attr holds the raw string."""
    return ApiTokenFactory(user=admin_user)


@pytest.fixture
def ticket_status(db):
    return TicketStatusFactory()


@pytest.fixture
def business_schedule(db):
    return BusinessScheduleFactory()


@pytest.fixture
def holiday(db, business_schedule):
    return HolidayFactory(schedule=business_schedule)


@pytest.fixture
def permission(db):
    return PermissionFactory()


@pytest.fixture
def role(db):
    return RoleFactory()


@pytest.fixture
def audit_log(db, admin_user, ticket):
    from django.contrib.contenttypes.models import ContentType

    return AuditLogFactory(
        user=admin_user,
        auditable_content_type=ContentType.objects.get_for_model(ticket),
        auditable_object_id=ticket.pk,
    )


@pytest.fixture
def custom_field(db):
    return CustomFieldFactory()


@pytest.fixture
def article_category(db):
    return ArticleCategoryFactory()


@pytest.fixture
def article(db, article_category, admin_user):
    return ArticleFactory(category=article_category, author=admin_user)


@pytest.fixture
def side_conversation(db, ticket, admin_user):
    return SideConversationFactory(ticket=ticket, created_by=admin_user)


@pytest.fixture
def ticket_link(db):
    return TicketLinkFactory()


@pytest.fixture
def widget_on(db):
    """The widget and its live chat (off by default) and a public knowledge base, switched on."""
    from escalated.models import EscalatedSetting

    for key in ("widget_enabled", "chat_enabled", "knowledge_base_public"):
        EscalatedSetting.set(key, "1")


@pytest.fixture
def urls_with():
    """
    Rebuild the URL conf under the suite's ESCALATED settings plus the given
    changes; afterwards rebuild it from the suite's own settings, not from
    whatever an earlier test left in django.conf.settings.
    """
    from django.test import override_settings

    from tests import settings as test_settings
    from tests.embed_host import reload_urls

    overrides = []

    def build(**changes):
        override = override_settings(ESCALATED={**test_settings.ESCALATED, **changes})
        override.enable()
        overrides.append(override)
        reload_urls()

    yield build
    while overrides:
        overrides.pop().disable()
    with override_settings(ESCALATED=test_settings.ESCALATED):
        reload_urls()
