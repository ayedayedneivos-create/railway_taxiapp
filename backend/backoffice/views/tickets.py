"""Vues back-office des réclamations et de la messagerie support (ADM-008 & ADM-009)."""
from urllib.parse import quote
from django.http import Http404
from django.shortcuts import redirect, render

from backoffice.views.common import get_admin_info, require_post, require_right
from persistence.repositories.support_repo import (
    add_ticket_message,
    get_all_tickets,
    get_ticket_by_id,
    update_ticket_status,
)


@require_right("handle_complaints")
def tickets_view(request):
    status_filter = request.GET.get("status")
    query = request.GET.get("q")
    tickets = get_all_tickets(filter_status=status_filter, query=query)

    return render(request, "backoffice/tickets.html", {
        "page_title": "Réclamations",
        "tickets": tickets,
        "selected_status": status_filter or "Tous",
        "query": query or "",
    })


@require_right("handle_complaints")
def ticket_detail_view(request, ticket_id):
    ticket = get_ticket_by_id(ticket_id)
    if not ticket:
        raise Http404("Ticket introuvable.")

    return render(request, "backoffice/ticket_detail.html", {
        "page_title": f"Réclamation {ticket_id}",
        "ticket": ticket,
    })


@require_post
@require_right("handle_complaints")
def ticket_reply_view(request, ticket_id):
    text = request.POST.get("text", "").strip()
    internal = request.POST.get("internal") == "1"
    author = get_admin_info(request)["name"]

    if text:
        add_ticket_message(ticket_id, author, text, internal=internal)

    return redirect(f"/backoffice/tickets/{quote(str(ticket_id))}/")


@require_post
@require_right("handle_complaints")
def ticket_update_view(request, ticket_id):
    status = request.POST.get("status")
    priority = request.POST.get("priority")
    owner = request.POST.get("owner")
    reviewer = get_admin_info(request)["name"]

    update_ticket_status(ticket_id, status=status, priority=priority, owner=owner, reviewer=reviewer)
    return redirect(f"/backoffice/tickets/{quote(str(ticket_id))}/")
