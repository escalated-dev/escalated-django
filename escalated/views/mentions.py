from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.http import require_POST

from escalated.permissions import is_agent
from escalated.request_data import load_json, row_id
from escalated.services.mention_service import MentionService


@login_required
def mention_list(request):
    """List unread mentions for current user."""
    if not is_agent(request.user):
        return JsonResponse({"error": "Forbidden"}, status=403)
    svc = MentionService()
    mentions = svc.unread_mentions(request.user.pk)
    return JsonResponse(
        [
            {
                "id": m.id,
                "reply_id": m.reply_id,
                "ticket_id": m.reply.ticket_id,
                "ticket_reference": m.reply.ticket.reference,
                "ticket_subject": m.reply.ticket.subject,
                "created_at": m.created_at.isoformat(),
                "read_at": m.read_at.isoformat() if m.read_at else None,
            }
            for m in mentions
        ],
        safe=False,
    )


@login_required
@require_POST
def mention_mark_read(request):
    """Mark mentions as read."""
    if not is_agent(request.user):
        return JsonResponse({"error": "Forbidden"}, status=403)
    try:
        data = load_json(request.body)
    except ValueError:
        data = None
    mention_ids = data.get("mention_ids", []) if isinstance(data, dict) else None
    if not isinstance(mention_ids, list) or any(row_id(pk) is None for pk in mention_ids):
        message = "The mention_ids field must be a list of numbers."
        return JsonResponse({"message": message, "errors": {"mention_ids": [message]}}, status=422)
    svc = MentionService()
    svc.mark_as_read(mention_ids, request.user.pk)
    return JsonResponse({"marked_read": len(mention_ids)})


@login_required
def search_agents(request):
    """Search agents for @mention autocomplete."""
    if not is_agent(request.user):
        return JsonResponse({"error": "Forbidden"}, status=403)
    query = request.GET.get("q", "")
    try:
        limit = int(request.GET.get("limit", 10))
    except ValueError:
        limit = 10
    svc = MentionService()
    results = svc.search_agents(query, limit=limit)
    return JsonResponse(results, safe=False)
