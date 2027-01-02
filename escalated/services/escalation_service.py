import logging
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

from escalated.models import Department, EscalationRule, Ticket, TicketActivity
from escalated.signals import department_changed, ticket_assigned, ticket_escalated, ticket_priority_changed
from escalated.support.import_context import ImportContext
from escalated.ticket_access import assignable_user

logger = logging.getLogger("escalated")


class EscalationService:
    """
    Evaluates escalation rules against tickets and performs configured actions.
    """

    @staticmethod
    def evaluate_all():
        """
        Evaluate all active escalation rules against all open tickets.
        Called by the evaluate_escalations management command.
        """
        if ImportContext.is_importing():
            return 0

        rules = EscalationRule.objects.filter(is_active=True).order_by("order")
        open_tickets = Ticket.objects.open().select_related("assigned_to", "department", "sla_policy")

        actions_taken = 0
        for rule in rules:
            for ticket in open_tickets:
                if EscalationService._matches_conditions(ticket, rule):
                    if EscalationService._execute_actions(ticket, rule):
                        actions_taken += 1

        return actions_taken

    @staticmethod
    def evaluate_ticket(ticket):
        """Evaluate escalation rules for a single ticket."""
        if ImportContext.is_importing():
            return 0

        rules = EscalationRule.objects.filter(is_active=True).order_by("order")
        actions_taken = 0

        for rule in rules:
            if EscalationService._matches_conditions(ticket, rule):
                if EscalationService._execute_actions(ticket, rule):
                    actions_taken += 1

        return actions_taken

    @staticmethod
    def _matches_conditions(ticket, rule):
        """
        Check whether a ticket matches the conditions defined in an
        escalation rule.
        """
        conditions = rule.conditions or {}

        # Check trigger type first
        if rule.trigger_type == EscalationRule.TriggerType.SLA_BREACH:
            if not (ticket.sla_first_response_breached or ticket.sla_resolution_breached):
                return False

        elif rule.trigger_type == EscalationRule.TriggerType.NO_RESPONSE:
            hours = conditions.get("no_response_hours", 24)
            threshold = timezone.now() - timedelta(hours=hours)
            if ticket.created_at > threshold:
                return False
            if ticket.first_response_at:
                return False

        elif rule.trigger_type == EscalationRule.TriggerType.TIME_BASED:
            hours = conditions.get("hours_since_creation", 48)
            threshold = timezone.now() - timedelta(hours=hours)
            if ticket.created_at > threshold:
                return False

        elif rule.trigger_type == EscalationRule.TriggerType.PRIORITY_CHANGE:
            required_priority = conditions.get("priority")
            if required_priority and ticket.priority != required_priority:
                return False

        # Check additional conditions
        from django.core.exceptions import ValidationError

        from escalated.ticket_access import normalize_account

        if "account" in conditions:
            try:
                account = normalize_account(conditions["account"])
            except ValidationError:
                return False
            if ticket.account_type != account["type"] or ticket.account_id != account["id"]:
                return False
        for field in ("ticket_type", "account_type", "account_id"):
            if field in conditions and str(getattr(ticket, field)) != str(conditions[field]):
                return False

        if "status" in conditions:
            allowed_statuses = conditions["status"]
            if isinstance(allowed_statuses, str):
                allowed_statuses = [allowed_statuses]
            if ticket.status not in allowed_statuses:
                return False

        if "priority" in conditions:
            allowed_priorities = conditions["priority"]
            if isinstance(allowed_priorities, str):
                allowed_priorities = [allowed_priorities]
            if ticket.priority not in allowed_priorities:
                return False

        if "department_id" in conditions:
            if ticket.department_id != conditions["department_id"]:
                return False

        if "unassigned_only" in conditions and conditions["unassigned_only"]:
            if ticket.assigned_to is not None:
                return False

        return True

    @staticmethod
    def _execute_actions(ticket, rule):
        """
        Execute the actions defined in an escalation rule on a ticket.
        Returns True if any action was taken.
        """
        actions = rule.actions or {}
        # Signals for each change, sent once the ticket is saved. The driver saves
        # before it signals too, so receivers read the ticket as it is stored.
        pending_signals = []
        applied = []

        # Change priority
        if "set_priority" in actions:
            new_priority = actions["set_priority"]
            if ticket.priority != new_priority:
                old_priority = ticket.priority
                ticket.priority = new_priority
                applied.append("set_priority")
                pending_signals.append(
                    (ticket_priority_changed, {"old_priority": old_priority, "new_priority": new_priority})
                )
                logger.info(
                    f"Escalation rule '{rule.name}' changed priority on "
                    f"{ticket.reference}: {old_priority} -> {new_priority}"
                )

        # Escalate status
        if actions.get("escalate", False):
            if ticket.status != Ticket.Status.ESCALATED:
                ticket.status = Ticket.Status.ESCALATED
                applied.append("escalate")
                pending_signals.append((ticket_escalated, {"reason": f"Escalation rule: {rule.name}"}))

        department = None
        if "department_id" in actions:
            department = Department.objects.filter(pk=actions["department_id"]).first()
            if department is None:
                logger.warning(
                    f"Escalation rule '{rule.name}' references non-existent department {actions['department_id']}"
                )

        # Assign to specific agent
        if "assign_to_id" in actions:
            try:
                # The rule may move the ticket as well: the assignee has to see it there.
                agent = assignable_user(actions["assign_to_id"], ticket, department.pk if department else None)
                if ticket.assigned_to != agent:
                    ticket.assigned_to = agent
                    applied.append("assign_to_id")
                    pending_signals.append((ticket_assigned, {"agent": agent}))
                    logger.info(f"Escalation rule '{rule.name}' assigned {ticket.reference} to {agent}")
            except ValidationError as error:
                logger.warning(
                    f"Escalation rule '{rule.name}' cannot assign {ticket.reference} to user "
                    f"{actions['assign_to_id']}: {' '.join(error.messages)}"
                )

        # Change department
        if department is not None and ticket.department != department:
            old_department = ticket.department
            ticket.department = department
            applied.append("department_id")
            pending_signals.append(
                (department_changed, {"old_department": old_department, "new_department": department})
            )

        acted = bool(pending_signals)
        if acted:
            ticket.save()
            TicketActivity.objects.create(
                ticket=ticket,
                type=TicketActivity.ActivityType.ESCALATED,
                properties={
                    "rule_id": rule.pk,
                    "rule_name": rule.name,
                    "actions": {name: actions[name] for name in applied},
                },
            )

            for signal, kwargs in pending_signals:
                signal.send(sender=Ticket, ticket=ticket, user=None, **kwargs)

        return acted
