"""Vues back-office de gestion des comptes passagers (ADM-006)."""
from datetime import datetime, timezone
from bson import ObjectId
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render

from backoffice.views.common import (
    fmt_date,
    get_admin_info,
    get_bo_db,
    logger,
    pagination_ctx,
    parse_page,
    require_post,
    require_right,
)
from domain.enums import UserAccountStatus, UserRole
from persistence.repositories.admin_repo import log_audit_event


@require_right("view_sensitive", "suspend_accounts")
def passengers_view(request):
    db = get_bo_db()
    page = parse_page(request)
    page_size = 25
    passenger_q = {"role": UserRole.PASSENGER.value}
    total_passengers = db.users.count_documents(passenger_q)
    offset = (page - 1) * page_size
    passengers_cursor = list(
        db.users.find(passenger_q)
        .sort("created_at", -1)
        .skip(offset)
        .limit(page_size)
    )
    page_uids = [p["_id"] for p in passengers_cursor if p.get("_id") is not None]
    rides_counts: dict = {}
    reports_counts: dict = {}
    if page_uids:
        for row in db.rides.aggregate([
            {"$match": {"passenger_id": {"$in": page_uids}}},
            {"$group": {"_id": "$passenger_id", "cnt": {"$sum": 1}}},
        ]):
            rides_counts[str(row["_id"])] = int(row.get("cnt") or 0)
        for row in db.reports.aggregate([
            {"$match": {"reporter_id": {"$in": page_uids}}},
            {"$group": {"_id": "$reporter_id", "cnt": {"$sum": 1}}},
        ]):
            reports_counts[str(row["_id"])] = int(row.get("cnt") or 0)

    passengers_list = []
    for p in passengers_cursor:
        uid_s = str(p.get("_id"))
        passengers_list.append({
            "id": uid_s,
            "phone": p.get("phone", "—"),
            "email": p.get("email", ""),
            "provider": p.get("auth_provider", "phone"),
            "name": p.get("first_name", "Passager"),
            "status": str(p.get("status", UserAccountStatus.ACTIVE.value)).upper(),
            "rides_count": rides_counts.get(uid_s, 0),
            "reports_count": reports_counts.get(uid_s, 0),
            "created_at": fmt_date(p.get("created_at")),
        })

    context = {
        "page_title": "Passagers",
        "passengers": passengers_list,
        "total_passengers": total_passengers,
        **pagination_ctx(page, page_size, total_passengers),
    }
    return render(request, "backoffice/passengers.html", context)


@require_right("view_sensitive", "suspend_accounts")
def passenger_detail_view(request, passenger_id):
    db = get_bo_db()
    p = None
    if ObjectId.is_valid(str(passenger_id)):
        try:
            p = db.users.find_one({"_id": ObjectId(str(passenger_id)), "role": UserRole.PASSENGER.value})
        except Exception as exc:
            logger.warning("Lecture passager %s en échec : %s", passenger_id, exc)
    if not p:
        raise Http404("Passager introuvable.")
    uid = p["_id"]
    return render(request, "backoffice/passenger_detail.html", {
        "page_title": f"Passager — {p.get('first_name', 'Passager')}",
        "p": {
            "id": str(uid),
            "name": p.get("first_name", "Passager"),
            "last_name": p.get("last_name", ""),
            "email": p.get("email", ""),
            "phone": p.get("phone", "—"),
            "provider": p.get("auth_provider", "phone"),
            "picture_url": p.get("picture_url"),
            "status": p.get("status", UserAccountStatus.ACTIVE.value),
            "created_at": fmt_date(p.get("created_at")),
            "rides_count": db.rides.count_documents({"passenger_id": uid}),
            "reports_count": db.reports.count_documents({"reporter_id": uid}),
        },
    })


@require_post
@require_right("suspend_accounts")
def passenger_action_view(request, passenger_id):
    action = request.POST.get("action")
    if action not in ("suspend", "reactivate"):
        return HttpResponse("Action passager invalide.", status=400)
    if not ObjectId.is_valid(str(passenger_id)):
        raise Http404("Passager introuvable.")
    reason = request.POST.get("reason", "").strip()
    if action == "suspend" and not reason:
        return HttpResponse("Un motif est obligatoire pour suspendre un passager.", status=400)

    reviewer = get_admin_info(request)["name"]
    uid = ObjectId(str(passenger_id))
    db = get_bo_db()
    new_status = UserAccountStatus.SUSPENDED.value if action == "suspend" else UserAccountStatus.ACTIVE.value
    now = datetime.now(timezone.utc)
    res = db.users.update_one(
        {"_id": uid, "role": UserRole.PASSENGER.value},
        {"$set": {"status": new_status, "updated_at": now}},
    )
    if res.matched_count == 0:
        raise Http404("Passager introuvable.")
    if action == "suspend":
        db.sessions.update_many(
            {"user_id": uid, "revoked_at": None},
            {"$set": {"revoked_at": now}},
        )
    log_audit_event(f"Statut passager ({new_status})", str(passenger_id), reason, reviewer)

    return redirect("backoffice:passengers")
