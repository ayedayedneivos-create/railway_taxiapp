"""Vues back-office des chauffeurs, vérification documentaire KYC et file d'attente (ADM-003 à ADM-005)."""
from urllib.parse import quote
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden, HttpResponseNotModified
from django.shortcuts import redirect, render

from backoffice.views.common import (
    forbidden_for,
    get_admin_info,
    pagination_ctx,
    parse_page,
    require_post,
    require_right,
)
from domain.services.admin_service import decide_driver_action
from persistence.repositories.admin_repo import get_audit_events, log_audit_event
from persistence.repositories.compliance_repo import (
    check_driver_compliance,
    get_all_drivers_compliance,
    get_driver_documents,
    query_drivers_compliance,
    review_driver_document,
    submit_driver_document,
)
from persistence.repositories.driver_application_repo import (
    admin_dossier,
    application_statuses,
    document_file_meta,
)


@require_right("examine_docs")
def drivers_view(request):
    statuses = application_statuses()
    status_filter = request.GET.get("status")
    query_raw = request.GET.get("q", "").strip()
    page = parse_page(request)
    page_size = 25
    pending_ids = [did for did, st in statuses.items() if st == "PENDING_REVIEW"]
    drivers, total_drivers = query_drivers_compliance(
        status_filter=status_filter,
        query=query_raw,
        pending_driver_ids=pending_ids,
        page=page,
        page_size=page_size,
    )
    for d in drivers:
        d["application_status"] = statuses.get(d.get("driver_id"))

    context = {
        "page_title": "Chauffeurs",
        "drivers": drivers,
        "total_drivers": total_drivers,
        "selected_status": status_filter or "Tous",
        "query": query_raw.lower(),
        **pagination_ctx(page, page_size, total_drivers),
    }
    return render(request, "backoffice/drivers.html", context)


@require_right("examine_docs")
def driver_detail_view(request, driver_id):
    dossier = admin_dossier(driver_id)
    if not dossier:
        raise Http404("Chauffeur introuvable.")
    tone = request.GET.get("tone", "success")
    if tone not in ("success", "danger", "warning", "info"):
        tone = "success"
    return render(request, "backoffice/driver_detail.html", {
        "page_title": f"Chauffeur — {dossier.get('name')}",
        "d": dossier,
        "flash": request.GET.get("flash", ""),
        "flash_tone": tone,
        "can_decide": not forbidden_for(request, "examine_docs"),
    })


@require_right("examine_docs")
def driver_document_file_view(request, driver_id, doc_id):
    """Diffuse une pièce justificative KYC avec contrôle RBAC, audit et cache ETag."""
    found = document_file_meta(driver_id, doc_id)
    if not found:
        raise Http404("Pièce introuvable.")
    path, mime, etag_hash = found
    etag = f'"{etag_hash}"'
    reviewer = get_admin_info(request)["name"]
    log_audit_event("Consultation pièce chauffeur", f"{driver_id} / pièce {doc_id}", "", reviewer)
    if_none_match = (request.headers.get("If-None-Match") or "").strip()
    if if_none_match and etag in {tag.strip() for tag in if_none_match.split(",")}:
        resp_304 = HttpResponseNotModified()
        resp_304["ETag"] = etag
        resp_304["Cache-Control"] = "private, no-cache"
        return resp_304
    resp = FileResponse(open(path, "rb"), content_type=mime)
    if request.GET.get("download"):
        resp["Content-Disposition"] = f'attachment; filename="piece_{doc_id}.{path.suffix.lstrip(".")}"'
    resp["ETag"] = etag
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Cache-Control"] = "private, no-cache"
    return resp


@require_post
def driver_action_view(request, driver_id):
    required = "suspend_accounts" if request.POST.get("action") in ("suspend", "reactivate") else "examine_docs"
    if forbidden_for(request, required):
        return HttpResponseForbidden("Droit insuffisant.")
    action = request.POST.get("action")
    reason = request.POST.get("reason", "").strip()
    reviewer = get_admin_info(request)["name"]

    ok, msg = decide_driver_action(driver_id, action, reason=reason, reviewer=reviewer)
    if action in ("approve", "reject", "more_info"):
        tone = "success" if ok else "danger"
        return redirect(f"/backoffice/drivers/{quote(driver_id)}/?flash={quote(msg if isinstance(msg, str) else str(msg))}&tone={tone}")
    return redirect("backoffice:drivers")


@require_right("examine_docs")
def documents_view(request):
    all_drivers = get_all_drivers_compliance()
    requested_driver = (request.GET.get("driver_id") or "").strip()
    driver_id = requested_driver or (all_drivers[0].get("driver_id") if all_drivers else "")
    try:
        doc_id = int(request.GET.get("doc_id", 0))
    except (TypeError, ValueError):
        doc_id = 0

    dossier = get_driver_documents(driver_id) if driver_id else None
    comp = check_driver_compliance(driver_id) if dossier else {
        "exists": False, "eligible": False, "approved_count": 0, "total_count": 0, "docs": [],
    }

    docs = dossier.get("docs", []) if dossier else []
    current_doc = next((d for d in docs if d["id"] == doc_id), docs[0] if docs else None)

    context = {
        "page_title": "Vérification des documents",
        "drivers": all_drivers,
        "current_driver": dossier,
        "compliance": comp,
        "current_doc": current_doc,
        "doc_id": doc_id,
        "driver_id": driver_id,
    }
    return render(request, "backoffice/documents.html", context)


@require_post
@require_right("examine_docs")
def document_review_view(request, driver_id, doc_id):
    decision = request.POST.get("decision", "").upper()
    if decision not in ("APPROUVE", "REFUSE", "RENEW"):
        return HttpResponse("Décision invalide.", status=400)
    reason = request.POST.get("reason", "").strip()
    reviewer = get_admin_info(request)["name"]

    if decision == "RENEW":
        submit_driver_document(driver_id, doc_id, file_name="renouvellement.jpg")
    else:
        review_driver_document(driver_id, doc_id, decision, reason=reason, reviewer=reviewer)

    return redirect(f"/backoffice/documents/?driver_id={quote(str(driver_id))}&doc_id={int(doc_id)}")


@require_right("examine_docs")
def queue_view(request):
    statuses = application_statuses()
    page = parse_page(request)
    page_size = 25
    pr_ids = [did for did, st in statuses.items() if st == "PENDING_REVIEW"]
    pending, total_pending = query_drivers_compliance(
        exclude_approved=True,
        prioritize_driver_ids=pr_ids,
        page=page,
        page_size=page_size,
    )
    order = {"PENDING_REVIEW": 0, "MORE_INFORMATION_REQUIRED": 1, "REJECTED": 2, None: 3, "DRAFT": 4}
    for d in pending:
        d["application_status"] = statuses.get(d.get("driver_id"))
    pending.sort(key=lambda d: order.get(d.get("application_status"), 3))
    audit_recent = [
        a for a in get_audit_events(limit=20)
        if any(w in a.get("action", "").lower() for w in ["dossier", "pièce", "inscription"])
    ]

    context = {
        "page_title": "Dossiers à valider",
        "pending_dossiers": pending,
        "total_pending": total_pending,
        "recent_audit": audit_recent,
        **pagination_ctx(page, page_size, total_pending),
    }
    return render(request, "backoffice/queue.html", context)
