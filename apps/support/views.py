from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.accounts.decorators import admin_required
from apps.applications.models import Application

from .models import SupportAttachment, SupportReply, SupportTicket
from .realtime import broadcast, broadcast_deleted


@admin_required
def ticket_list(request):
    tickets = (
        SupportTicket.objects.select_related("application")
        .annotate(image_count=Count("attachments"))
        .order_by("-created_at")
    )

    status = request.GET.get("status", "")
    issue = request.GET.get("issue", "")
    app = request.GET.get("app", "")
    q = request.GET.get("q", "").strip()
    if app.isdigit():
        tickets = tickets.filter(application_id=int(app))
    if status in SupportTicket.Status.values:
        tickets = tickets.filter(status=status)
    if issue in SupportTicket.Issue.values:
        tickets = tickets.filter(issue=issue)
    if q:
        search = (
            Q(email__icontains=q)
            | Q(message__icontains=q)
            | Q(name__icontains=q)
            | Q(phone_model__icontains=q)
            | Q(device_model__icontains=q)
        )
        if q.upper().startswith("SOP-") and q[4:].isdigit():
            search |= Q(pk=int(q[4:]))
        elif q.isdigit():
            search |= Q(pk=int(q))
        tickets = tickets.filter(search)

    page = Paginator(tickets, 20).get_page(request.GET.get("page"))
    filters = request.GET.copy()
    filters.pop("page", None)
    return render(
        request,
        "support/list.html",
        {
            "page": page,
            "status": status,
            "issue": issue,
            "app": app,
            "active_filters": sum(bool(v) for v in (app, status, issue)),
            "applications": Application.objects.order_by("name"),
            "q": q,
            "querystring": filters.urlencode(),
            "statuses": SupportTicket.Status.choices,
            "issues": SupportTicket.Issue.choices,
            "active_menu": "support",
        },
    )


@admin_required
def ticket_detail(request, pk):
    ticket = get_object_or_404(
        SupportTicket.objects.select_related("application").prefetch_related("attachments", "replies__author"), pk=pk
    )
    return render(
        request,
        "support/detail.html",
        {"ticket": ticket, "statuses": SupportTicket.Status.choices, "active_menu": "support"},
    )


@admin_required
@require_POST
def ticket_update(request, pk):
    ticket = get_object_or_404(SupportTicket, pk=pk)
    status = request.POST.get("status")
    if status in SupportTicket.Status.values:
        ticket.status = status
    ticket.admin_notes = request.POST.get("admin_notes", ticket.admin_notes)
    ticket.save(update_fields=["status", "admin_notes", "updated_at"])
    broadcast("ticket.updated", ticket.pk)
    return redirect("support:detail", pk=pk)


@admin_required
@require_POST
def ticket_reply(request, pk):
    """Guarda una respuesta para el usuario; la app la ve en Soporte (GET /api/support/tickets)."""
    ticket = get_object_or_404(SupportTicket, pk=pk)
    body = request.POST.get("body", "").strip()
    if not body:
        messages.error(request, "Escribe la respuesta antes de enviarla.")
        return redirect("support:detail", pk=pk)
    SupportReply.objects.create(ticket=ticket, body=body, author=request.user)
    if ticket.status == SupportTicket.Status.NEW:
        ticket.status = SupportTicket.Status.IN_REVIEW
    ticket.save(update_fields=["status", "updated_at"])
    broadcast("ticket.updated", ticket.pk)
    messages.success(request, "Respuesta guardada. El usuario la verá en la app al entrar a Soporte.")
    return redirect("support:detail", pk=pk)


@admin_required
@require_POST
def reply_delete(request, pk):
    reply = get_object_or_404(SupportReply, pk=pk)
    ticket_id = reply.ticket_id
    reply.delete()
    messages.success(request, "Respuesta eliminada; la app ya no la mostrará.")
    return redirect("support:detail", pk=ticket_id)


@admin_required
@require_POST
def ticket_delete(request, pk):
    ticket = get_object_or_404(SupportTicket, pk=pk)
    ticket_id, folio = ticket.pk, ticket.folio
    with transaction.atomic():
        # El borrado en cascada de las imágenes dispara la limpieza de archivos (signals.py).
        ticket.delete()
        transaction.on_commit(lambda: broadcast_deleted(ticket_id, folio))
    messages.success(request, f"Ticket {folio} eliminado junto con sus imágenes.")
    return redirect("support:list")


@admin_required
def attachment_file(request, pk):
    """Sirve las imágenes solo a admins: local por streaming, S3 con URL firmada."""
    attachment = get_object_or_404(SupportAttachment, pk=pk)
    storage = attachment.file.storage
    try:
        storage.path(attachment.file.name)
    except NotImplementedError:
        return redirect(attachment.file.url)
    try:
        return FileResponse(attachment.file.open("rb"), content_type=attachment.content_type)
    except FileNotFoundError:
        raise Http404
