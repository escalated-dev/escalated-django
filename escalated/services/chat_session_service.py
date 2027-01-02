import contextlib

from django.core.exceptions import ValidationError
from django.db import router, transaction
from django.utils import timezone

from escalated import chat_tokens
from escalated.models import ChatSession, Reply, Ticket
from escalated.signals import (
    chat_assigned,
    chat_ended,
    chat_message_sent,
    chat_rated,
    chat_started,
    chat_transferred,
    ticket_created,
)


class ChatNotWaiting(ValidationError):
    """Somebody else took the chat, or it ended, before this agent could."""


class ChatChanged(ValidationError):
    """The chat ended, or went back to the queue, before it could be transferred."""


class ChatSessionService:
    """Service for managing live chat sessions."""

    def start_chat(self, *, name, email, department=None, metadata=None, subject=None):
        """
        Start a new chat session. Creates a ticket with channel='chat' and
        a ChatSession in 'waiting' status.

        Returns:
            tuple: (ticket, session)
        """
        # The guest's only credential for this chat: an unguessable, expiring
        # token. Only its hash is stored; it is handed back once, as
        # ``session.visitor_token``.
        token, customer_session_id, expires_at = chat_tokens.issue()

        ticket = Ticket.objects.create(
            subject=subject or f"Chat from {name}",
            description="Live chat conversation",
            status=Ticket.Status.OPEN,
            priority=Ticket.Priority.MEDIUM,
            channel="chat",
            department=department,
            guest_name=name,
            guest_email=email,
            chat_metadata=metadata or {},
        )

        session = ChatSession.objects.create(
            ticket=ticket,
            customer_session_id=customer_session_id,
            customer_token_expires_at=expires_at,
            status=ChatSession.Status.WAITING,
            metadata=metadata or {},
        )

        session.visitor_token = token

        # SLA, the created activity, notifications, webhooks and workflows hang off this signal.
        ticket_created.send(sender=Ticket, ticket=ticket, user=None)
        chat_started.send(sender=ChatSession, session=session, ticket=ticket)

        return ticket, session

    def assign_agent(self, session, agent):
        """
        Assign an agent to a waiting chat session. Only one agent gets it:
        ``ChatNotWaiting`` is raised once it is no longer waiting.

        Returns:
            ChatSession: The updated session.
        """
        from escalated.ticket_access import ensure_assignable

        ensure_assignable(agent, session.ticket)

        ticket = session.ticket
        with transaction.atomic(using=router.db_for_write(Ticket)):
            # One statement, so of two agents accepting at once only one matches.
            # Unscoped: the agent was checked above, and somebody who transfers
            # a chat may not see its new department.
            taken = ChatSession._base_manager.filter(pk=session.pk, status=ChatSession.Status.WAITING).update(
                agent=agent, status=ChatSession.Status.ACTIVE, updated_at=timezone.now()
            )
            if not taken:
                raise ChatNotWaiting("Chat is not in waiting state")
            ticket.assigned_to_id = agent.pk  # By id: the agent may come from a replica.
            ticket.status = Ticket.Status.IN_PROGRESS
            ticket.save(update_fields=["assigned_to", "status", "updated_at"])
        session.agent_id = agent.pk
        session.status = ChatSession.Status.ACTIVE

        chat_assigned.send(sender=ChatSession, session=session, ticket=ticket, agent=agent)

        return session

    def end_chat(self, session, ended_by=None):
        """
        End a chat session.

        Args:
            session: The ChatSession to end.
            ended_by: The user who ended the chat (agent or None for customer).

        Returns:
            ChatSession: The updated session.
        """
        now = timezone.now()
        session.status = ChatSession.Status.ENDED
        session.ended_at = now
        session.save(update_fields=["status", "ended_at", "updated_at"])

        ticket = session.ticket
        ticket.chat_ended_at = now
        ticket.status = Ticket.Status.RESOLVED
        ticket.resolved_at = now
        ticket.save(update_fields=["chat_ended_at", "status", "resolved_at", "updated_at"])

        chat_ended.send(sender=ChatSession, session=session, ticket=ticket, ended_by=ended_by)

        return session

    def transfer_chat(self, session, from_agent, to_agent=None, to_department=None):
        """
        Transfer a chat session to another agent and/or department.

        As escalated-laravel's ``ChatSessionService::transferChat``: an agent
        takes the chat and its ticket; a department takes the ticket, and
        without an agent the chat goes back to the queue (unassigned, waiting)
        and routing runs again for the new department.

        Returns:
            ChatSession: The updated session.
        """
        from escalated.ticket_access import allows_ticket

        if to_agent is None and to_department is None:
            raise ValidationError("Provide an agent or a department.")
        if to_agent is not None and not allows_ticket(
            to_agent, session.ticket, to_department.pk if to_department is not None else None
        ):
            raise ValidationError("The agent cannot access this ticket.")

        ticket = session.ticket
        ticket_fields = ["updated_at"]
        if to_department is not None:
            ticket.department = to_department
            ticket_fields.append("department")
        ticket_fields.append("assigned_to")
        ticket.assigned_to = to_agent
        changes = {"agent": to_agent, "updated_at": timezone.now()}
        if to_agent is None:
            changes["status"] = ChatSession.Status.WAITING
        with transaction.atomic(using=router.db_for_write(Ticket)):
            # Only while the chat is still in the state it was read in.
            if not ChatSession._base_manager.filter(pk=session.pk, status=session.status).update(**changes):
                raise ChatChanged("Chat is not active")
            ticket.save(update_fields=ticket_fields)
        for name, value in changes.items():
            setattr(session, name, value)

        chat_transferred.send(
            sender=ChatSession,
            session=session,
            ticket=ticket,
            from_agent=from_agent,
            to_agent=to_agent,
            to_department=to_department,
        )

        if to_agent is None:
            from escalated.services.chat_routing_service import ChatRoutingService

            agent = ChatRoutingService().find_available_agent(department=to_department, ticket=ticket)
            if agent is not None:
                # An agent accepted it meanwhile, or this one may no longer have it: the chat waits.
                with contextlib.suppress(ValidationError):
                    self.assign_agent(session, agent)
                session.refresh_from_db(using=router.db_for_write(ChatSession))

        return session

    def send_message(self, session, *, body, sender=None, sender_type="customer"):
        """
        Send a message in a chat session. Creates a Reply on the ticket.

        Args:
            session: The ChatSession.
            body: The message text.
            sender: The user sending (agent) or None (customer).
            sender_type: 'customer' or 'agent'.

        Returns:
            Reply: The created reply.
        """
        reply = Reply.objects.create(
            ticket=session.ticket,
            author=sender,
            body=body,
            type=Reply.Type.REPLY,
            metadata={"chat_sender_type": sender_type, "chat_session_id": session.pk},
        )

        chat_message_sent.send(
            sender=ChatSession,
            session=session,
            ticket=session.ticket,
            message=reply,
            sender_type=sender_type,
        )

        return reply

    def update_typing(self, session, *, is_typing, sender_type="customer"):
        """
        Update the typing indicator for a chat session.
        """
        now = timezone.now() if is_typing else None
        if sender_type == "customer":
            session.customer_typing_at = now
            session.save(update_fields=["customer_typing_at", "updated_at"])
        else:
            session.agent_typing_at = now
            session.save(update_fields=["agent_typing_at", "updated_at"])

        return session

    def rate_chat(self, session, *, rating, comment=""):
        """
        Rate a completed chat session.

        Returns:
            ChatSession: The updated session.
        """
        session.rating = rating
        session.rating_comment = comment
        session.save(update_fields=["rating", "rating_comment", "updated_at"])

        chat_rated.send(sender=ChatSession, session=session, rating=rating, comment=comment)

        return session
