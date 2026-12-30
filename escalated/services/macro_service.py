import logging

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError

from escalated import access
from escalated.models import Department, Macro, Ticket
from escalated.ticket_access import ensure_assignable
from escalated.user_keys import user_pk

logger = logging.getLogger("escalated")

User = get_user_model()


class MacroService:
    """
    Applies a macro (sequence of actions) to a ticket.
    """

    def __init__(self):
        from escalated.services.ticket_service import TicketService

        self.ticket_service = TicketService()

    def apply(self, macro: Macro, ticket: Ticket, user) -> Ticket:
        """
        Apply all actions in a macro sequentially to a ticket.

        Args:
            macro: The Macro instance to apply.
            ticket: The Ticket to apply actions to.
            user: The user performing the action (causer).

        Returns:
            The updated Ticket instance.

        Every action is checked first, so a macro with one the user may not
        take (PermissionDenied), or an assignee who is not
        found or cannot take the ticket (ValidationError), changes nothing.
        """
        self._authorize(macro, ticket, user)

        for action in macro.actions:
            action_type = action.get("type")
            value = action.get("value")

            try:
                if action_type == "set_status" or action_type == "status":
                    self.ticket_service.change_status(ticket, user, value)
                elif action_type == "set_priority" or action_type == "priority":
                    self.ticket_service.change_priority(ticket, user, value)
                elif action_type == "assign":
                    try:
                        agent = User.objects.get(pk=user_pk(value))
                        ensure_assignable(agent, ticket)
                        self.ticket_service.assign(ticket, user, agent)
                    except (User.DoesNotExist, ValidationError):
                        logger.warning(f"Macro action 'assign' skipped: user {value} not found or not assignable")
                elif action_type == "add_note" or action_type == "note":
                    if value:
                        self.ticket_service.add_note(ticket, user, str(value))
                elif action_type == "add_tags" or action_type == "tags":
                    tag_ids = value if isinstance(value, list) else [value]
                    self.ticket_service.add_tags(ticket, user, [int(t) for t in tag_ids])
                elif action_type == "send_reply" or action_type == "reply":
                    if value:
                        self.ticket_service.reply(ticket, user, {"body": str(value)})
                elif action_type == "department":
                    dept = self._department(value)
                    if dept:
                        self.ticket_service.change_department(ticket, user, dept)
                    else:
                        logger.warning(f"Macro action 'department' skipped: department {value} not found")
                else:
                    logger.warning(f"Unknown macro action type: {action_type}")
            except Exception as e:
                logger.error(f"Macro action '{action_type}' failed on ticket {ticket.reference}: {e}")

            # Refresh ticket from DB after each action
            ticket.refresh_from_db()

        return ticket

    # The names the frontend stores and the older ones mean the same action.
    ALIASES = {
        "set_status": "status",
        "set_priority": "priority",
        "add_tags": "tags",
        "send_reply": "reply",
        "add_note": "note",
    }

    @staticmethod
    def _department(value):
        try:
            return Department.objects.filter(pk=int(value)).first()
        except (TypeError, ValueError):
            return None

    @classmethod
    def _authorize(cls, macro, ticket, user):
        granted = set(access.user_permissions(user)) if access.feature_enabled("roles_permissions") else None
        department_id = None
        for action in macro.actions:
            action_type = cls.ALIASES.get(action.get("type"), action.get("type"))
            value = action.get("value")
            if granted is not None:
                for slug in access.macro_action_permissions(action_type, value):
                    if slug not in granted:
                        raise PermissionDenied(f"You do not have the required permission: {slug}")
            if action_type == "department":
                # The actions after a move find the ticket in the new department.
                department = cls._department(value)
                department_id = department.pk if department else department_id
            if action_type == "assign":
                try:
                    agent = User.objects.filter(pk=user_pk(value)).first()
                except ValidationError:
                    agent = None
                if agent is None:
                    raise ValidationError("The user this macro assigns the ticket to was not found.")
                ensure_assignable(agent, ticket, department_id)
