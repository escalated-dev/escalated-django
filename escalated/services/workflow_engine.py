import json
import logging
import re

from django.core.exceptions import ValidationError
from django.db import router
from django.utils import timezone
from django.utils.text import slugify

from escalated.event_names import aliases_of, canonical_event
from escalated.outbound_security import post_webhook
from escalated.request_data import row_id
from escalated.ticket_access import assign_stored, assignable_user, take_back_stored
from escalated.user_keys import user_pk

logger = logging.getLogger("escalated")

OPERATORS = [
    "equals",
    "not_equals",
    "contains",
    "not_contains",
    "starts_with",
    "ends_with",
    "greater_than",
    "less_than",
    "greater_or_equal",
    "less_or_equal",
    "is_empty",
    "is_not_empty",
]

ACTION_TYPES = [
    "change_status",
    "assign_agent",
    "change_priority",
    "add_tag",
    "remove_tag",
    "set_department",
    "add_note",
    "insert_canned_reply",
    "send_webhook",
    "set_type",
    "delay",
    "add_follower",
    "send_notification",
]


class WorkflowEngine:
    def process_event(self, event_name, ticket, context=None):
        from escalated.workflow_models import Workflow

        event_name = canonical_event(event_name)
        names = aliases_of(event_name)
        workflows = Workflow.objects.filter(trigger_event__in=names, is_active=True).order_by("position")
        for workflow in workflows:
            self._process_workflow(workflow, ticket, event_name, context or {})

    def dry_run(self, workflow, ticket):
        matched = self.evaluate_conditions(workflow.conditions, ticket)
        actions = workflow.actions or []
        actions_preview = []
        moved_to = None
        for done, action in enumerate(actions, 1):
            applicable = True
            if action.get("type") == "set_department":
                department_id = self._department_id(action.get("value"))
                applicable = department_id is not None
                moved_to = department_id or moved_to
            elif action.get("type") == "assign_agent" and action.get("value") is not None:
                try:
                    assignable_user(action["value"], ticket, self._next_department_id(actions[done:]) or moved_to)
                except ValidationError:
                    applicable = False
            actions_preview.append(
                {
                    "type": action.get("type"),
                    "value": self._interpolate(str(action.get("value", "")), ticket),
                    "would_execute": matched and applicable,
                }
            )
        return {"matched": matched, "actions": actions_preview}

    def process_delayed_actions(self):
        """Run every due delayed action once; returns how many ran."""
        from escalated.workflow_models import DelayedAction

        processed = 0
        for delayed in DelayedAction.pending().order_by("execute_at", "pk"):
            try:
                # What the same "delay" ran before this action, and still has to run after it.
                # Actions queued by earlier releases have slightly different times.
                second = timezone.timedelta(seconds=1)
                batch = (
                    DelayedAction.objects.filter(
                        workflow_id=delayed.workflow_id,
                        ticket_id=delayed.ticket_id,
                        execute_at__range=(delayed.execute_at - second, delayed.execute_at + second),
                    )
                    .order_by("pk")
                    .values_list("action_data", flat=True)
                )
                later = batch.filter(executed=False, pk__gt=delayed.pk)
                result = self._execute_single_action(delayed.action_data, delayed.ticket, delayed.workflow, later)
                if self._is_failed_move(delayed.action_data, result):
                    earlier = list(batch.filter(executed=True, pk__lt=delayed.pk))
                    self._take_back_assignment(delayed.ticket, earlier, later)
                delayed.executed = True
                delayed.save()
                processed += 1
            except Exception as e:
                logger.error(f"Escalated delayed action failed: {e}")
        return processed

    def evaluate_conditions(self, conditions, ticket):
        # Omitted conditions and an empty group match every ticket. any() of an
        # empty list is False, which made {"any": []} match nothing.
        if not conditions:
            return True
        if isinstance(conditions, dict):
            if "all" in conditions:
                return all(self._eval_single(c, ticket) for c in conditions["all"] or [])
            if "any" in conditions:
                group = conditions["any"] or []
                return not group or any(self._eval_single(c, ticket) for c in group)
            return self._eval_single(conditions, ticket)
        if isinstance(conditions, list):
            return all(self._eval_single(c, ticket) for c in conditions)
        return False

    def _process_workflow(self, workflow, ticket, event_name, context):
        matched = self.evaluate_conditions(workflow.conditions, ticket)
        if not matched:
            self._log(workflow, ticket, event_name, "skipped", [])
            return
        try:
            executed = self._execute_actions(workflow, ticket, context)
            self._log(workflow, ticket, event_name, "success", executed)
        except Exception as e:
            self._log(workflow, ticket, event_name, "failure", [], str(e))
            logger.error(f"Escalated workflow {workflow.id} failed: {e}")

    def _eval_single(self, condition, ticket):
        field = condition.get("field", "")
        operator = condition.get("operator", "equals")
        expected = condition.get("value")
        if field == "account":
            from django.core.exceptions import ValidationError

            from escalated.ticket_access import normalize_account

            actual = {"type": ticket.account_type, "id": ticket.account_id} if ticket.account_type else None
            if operator in ("is_empty", "is_not_empty"):
                return (actual is None) if operator == "is_empty" else (actual is not None)
            try:
                expected = normalize_account(expected)
            except ValidationError:
                return False
            return {"equals": actual == expected, "not_equals": actual != expected}.get(operator, False)
        actual = self._resolve_field(field, ticket)
        return self._apply_operator(operator, actual, expected)

    def _resolve_field(self, field, ticket):
        mapping = {
            "status": ticket.status,
            "priority": ticket.priority,
            "assigned_to": getattr(ticket, "assigned_to_id", None),
            "department_id": getattr(ticket, "department_id", None),
            "channel": getattr(ticket, "channel", None),
            "ticket_type": getattr(ticket, "ticket_type", None),
            "account_type": getattr(ticket, "account_type", None),
            "account_id": getattr(ticket, "account_id", None),
            "subject": ticket.subject,
            "description": ticket.description,
            "sla_breached": getattr(ticket, "sla_first_response_breached", False)
            or getattr(ticket, "sla_resolution_breached", False),
        }
        if field == "tags":
            return ",".join(ticket.tags.values_list("name", flat=True))
        if field == "hours_since_created":
            return round((timezone.now() - ticket.created_at).total_seconds() / 3600, 1)
        if field == "hours_since_updated":
            return round((timezone.now() - ticket.updated_at).total_seconds() / 3600, 1)
        return mapping.get(field)

    def _apply_operator(self, operator, actual, expected):
        actual_s = str(actual) if actual is not None else ""
        expected_s = str(expected) if expected is not None else ""

        ops = {
            "equals": actual_s == expected_s,
            "not_equals": actual_s != expected_s,
            "contains": expected_s in actual_s,
            "not_contains": expected_s not in actual_s,
            "starts_with": actual_s.startswith(expected_s),
            "ends_with": actual_s.endswith(expected_s),
            "greater_than": self._to_float(actual) > self._to_float(expected),
            "less_than": self._to_float(actual) < self._to_float(expected),
            "greater_or_equal": self._to_float(actual) >= self._to_float(expected),
            "less_or_equal": self._to_float(actual) <= self._to_float(expected),
            "is_empty": not actual_s.strip(),
            "is_not_empty": bool(actual_s.strip()),
        }
        return ops.get(operator, False)

    def _to_float(self, val):
        try:
            return float(val)
        except (TypeError, ValueError):
            return 0.0

    def _execute_actions(self, workflow, ticket, context):
        executed = []
        actions = workflow.actions or []
        for done, action in enumerate(actions, 1):
            result = self._execute_single_action(action, ticket, workflow, actions[done:])
            executed.append({"type": action.get("type"), "result": result})
            if self._is_failed_move(action, result):
                taken_back = self._take_back_assignment(ticket, actions[: done - 1], actions[done:])
                if taken_back is not None:
                    executed[taken_back]["result"] = "failed"
        return executed

    def _is_failed_move(self, action, result):
        return action.get("type") == "set_department" and result == "failed"

    def _take_back_assignment(self, ticket, earlier, later):
        """
        The last assignment may have been checked against the department of a
        move that then failed. Unassigns the ticket if that user may not have
        it where it is, or where the next move takes it, and returns the
        action's index.
        """
        assignments = [index for index, action in enumerate(earlier) if action.get("type") == "assign_agent"]
        value = earlier[assignments[-1]].get("value") if assignments else None
        if value is None or not take_back_stored(ticket, value, self._next_department_id(later)):
            return None
        logger.warning(
            f"Workflow action assign_agent failed: user {value} cannot have this ticket without the move after it"
        )
        return assignments[-1]

    def _next_department_id(self, actions):
        """
        Where the next of these actions that can move the ticket moves it to.
        An assignee has to see the ticket there, unless the next assignment or
        unassignment comes first.
        """
        for action in actions:
            if action.get("type") == "assign_agent":
                return None
            if action.get("type") == "set_department":
                department_id = self._department_id(action.get("value"))
                if department_id:
                    return department_id
        return None

    def _department_id(self, value):
        """The id of the department a ``set_department`` action names, or ``None`` when there is no such department."""
        from escalated.models import Department

        # A replica may not have the department yet.
        departments = Department.objects.using(router.db_for_write(Department))
        return departments.filter(pk=row_id(value)).values_list("pk", flat=True).first()

    def _execute_single_action(self, action, ticket, workflow, later=()):
        from escalated.models import Reply, Tag

        action_type = action.get("type", "")
        value = action.get("value")

        try:
            if action_type == "change_status":
                ticket.status = value
                ticket.save(update_fields=["status", "updated_at"])
            elif action_type == "assign_agent":
                assign_stored(ticket, value, self._next_department_id(later))
            elif action_type == "change_priority":
                ticket.priority = value
                ticket.save(update_fields=["priority", "updated_at"])
            elif action_type == "add_tag":
                tag = Tag.objects.filter(name=value).first()
                if tag is None:
                    # slug is unique, and creating by name alone left it blank,
                    # so only the first new tag a workflow added ever saved.
                    tag, _ = Tag.objects.get_or_create(slug=slugify(value), defaults={"name": value})
                ticket.tags.add(tag)
            elif action_type == "remove_tag":
                tag = Tag.objects.filter(name=value).first()
                if tag:
                    ticket.tags.remove(tag)
            elif action_type == "set_department":
                # Looked up first: an unknown id left on the ticket would fail the later actions too.
                department_id = self._department_id(value)
                if department_id is None:
                    raise ValueError(f"no department {value}")
                ticket.department_id = department_id
                ticket.save(update_fields=["department", "updated_at"])
            elif action_type == "add_note":
                Reply.objects.create(
                    ticket=ticket,
                    body=self._interpolate(str(value), ticket),
                    is_internal_note=True,
                )
            elif action_type == "insert_canned_reply":
                if value:
                    Reply.objects.create(
                        ticket=ticket,
                        body=self._interpolate(str(value), ticket),
                        is_internal_note=False,
                        type=Reply.Type.REPLY,
                        # Written by a workflow, not the customer (agent unread markers).
                        metadata={"workflow_id": getattr(workflow, "pk", None)},
                    )
            elif action_type == "send_webhook":
                self._send_webhook(action, ticket)
            elif action_type == "set_type":
                ticket.ticket_type = value
                ticket.save(update_fields=["ticket_type", "updated_at"])
            elif action_type == "delay":
                self._handle_delay(action, ticket, workflow)
                return "delayed"
            elif action_type == "add_follower":
                ticket.followers.add(user_pk(value))
            elif action_type == "send_notification":
                logger.info(f"Workflow notification: {self._interpolate(str(value), ticket)}")
            return "executed"
        except Exception as e:
            logger.warning(f"Workflow action {action_type} failed: {e}")
            return "failed"

    def _handle_delay(self, action, ticket, workflow):
        from escalated.workflow_models import DelayedAction

        # One moment for all of them: it tells which actions belong together.
        execute_at = timezone.now() + timezone.timedelta(minutes=int(action.get("value", 0)))
        for remaining in action.get("remaining_actions", []):
            DelayedAction.objects.create(
                workflow=workflow,
                ticket=ticket,
                action_data=remaining,
                execute_at=execute_at,
            )

    def _send_webhook(self, action, ticket):
        url = action.get("url") or action.get("value")
        body = json.dumps(
            {
                "event": "workflow_action",
                "ticket": {
                    "id": ticket.id,
                    "reference": ticket.reference,
                    "subject": ticket.subject,
                    "status": ticket.status,
                },
                "payload": self._interpolate(str(action.get("payload", "")), ticket),
            }
        ).encode()
        post_webhook(url, data=body, headers={"Content-Type": "application/json"}, timeout=10)

    def _interpolate(self, text, ticket):
        def replacer(match):
            var = match.group(1)
            mapping = {
                "ticket_id": str(ticket.id),
                "ticket_ref": ticket.reference,
                "reference": ticket.reference,
                "subject": ticket.subject,
                "status": ticket.status,
                "priority": ticket.priority,
                "requester": getattr(ticket, "requester_name", "Unknown"),
            }
            return mapping.get(var, match.group(0))

        return re.sub(r"\{\{(\w+)\}\}", replacer, text)

    def _log(self, workflow, ticket, event_name, status, actions, error=None):
        from escalated.workflow_models import WorkflowLog

        WorkflowLog.objects.create(
            workflow=workflow,
            ticket=ticket,
            trigger_event=event_name,
            status=status,
            actions_executed=actions,
            error_message=error,
        )
