"""Vues back-office des courses immédiates, réservations programmées et export CSV (ADM-007)."""
import csv
from datetime import datetime, timedelta, timezone
from bson import ObjectId
from django.http import Http404, HttpResponse, StreamingHttpResponse
from django.shortcuts import redirect, render

from backoffice.views.common import (
    fmt_amount,
    fmt_date,
    get_admin_info,
    get_bo_db,
    logger,
    pagination_ctx,
    parse_page,
    require_post,
    require_right,
)
from persistence.repositories.admin_repo import log_audit_event


def _load_people_map(db, raw_ids: list) -> dict:
    oids = []
    for val in raw_ids:
        if not val:
            continue
        if isinstance(val, ObjectId):
            oids.append(val)
        elif ObjectId.is_valid(str(val)):
            oids.append(ObjectId(str(val)))
    if not oids:
        return {}
    try:
        return {str(u["_id"]): u for u in db.users.find({"_id": {"$in": list(set(oids))}})}
    except Exception as exc:
        logger.warning("Chargement groupé des utilisateurs en échec : %s", exc)
        return {}


def _person_summary(people: dict, value) -> tuple[str, str]:
    u = people.get(str(value)) if value else None
    if not u:
        return "—", ""
    name = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x) or u.get("display_name") or "—"
    return name, u.get("phone") or u.get("email") or ""


def _build_immediate_rides(db, rides_cursor: list) -> list[dict]:
    wanted = [r.get(k) for r in rides_cursor for k in ("passenger_id", "driver_id") if r.get(k)]
    people = _load_people_map(db, wanted)
    items = []
    for r in rides_cursor:
        p_name, p_contact = _person_summary(people, r.get("passenger_id"))
        d_name, d_contact = _person_summary(people, r.get("driver_id"))
        items.append({
            "passenger_name": p_name,
            "passenger_phone": p_contact,
            "driver_name": d_name,
            "driver_phone": d_contact,
            "id": str(r.get("_id")),
            "status": r.get("status"),
            "origin_label": (r.get("origin") or {}).get("label", "Point de départ"),
            "destination_label": (r.get("destination") or {}).get("label", "Destination"),
            "amount_tnd": fmt_amount(r.get("amount_millimes")),
            "rating": r.get("rating") or "—",
            "created_at": fmt_date(r.get("created_at")),
        })
    return items


def _build_scheduled_section(db) -> tuple[list[dict], list[dict]]:
    try:
        from domain.services.dispatch_service import run_cycle_if_due
        run_cycle_if_due()
    except Exception as exc:
        logger.warning("Exécution opportuniste du cycle programmé en échec : %s", exc)

    sched_docs = list(db.scheduled_rides.find({}).sort("scheduled_at", 1).limit(50))
    approved_query = {
        "enabled": True,
        "$or": [{"application_status": "APPROVED"}, {"application_status": {"$exists": False}}],
    }
    approved_profiles = list(db.driver_profiles.find(approved_query))

    wanted = [sr.get(k) for sr in sched_docs for k in ("passenger_id", "driver_id") if sr.get(k)]
    wanted.extend(prof.get("user_id") for prof in approved_profiles if prof.get("user_id"))
    people = _load_people_map(db, wanted)

    scheduled_list = []
    for sr in sched_docs:
        sp_name, sp_contact = _person_summary(people, sr.get("passenger_id"))
        sd_name, sd_contact = _person_summary(people, sr.get("driver_id"))
        scheduled_list.append({
            "id": str(sr.get("_id")),
            "scheduled_at": fmt_date(sr.get("scheduled_at")),
            "status": sr.get("status"),
            "needs_admin": bool(sr.get("needs_admin_intervention")),
            "passenger_name": sp_name,
            "passenger_phone": sp_contact,
            "driver_name": sd_name,
            "driver_phone": sd_contact,
            "origin_label": (sr.get("origin") or {}).get("label") or "Départ",
            "destination_label": (sr.get("destination") or {}).get("label") or "Destination",
            "passengers_count": sr.get("passengers_count", 1),
            "has_luggage": bool(sr.get("has_luggage")),
            "amount_tnd": fmt_amount(sr.get("estimated_amount_millimes")),
        })

    assignable_drivers = []
    for prof in approved_profiles:
        uid = prof.get("user_id")
        if not uid:
            continue
        dname = prof.get("display_name") or _person_summary(people, uid)[0]
        assignable_drivers.append({
            "id": str(uid),
            "label": f"{dname} ({prof.get('availability', 'HORS_LIGNE')})",
        })
    return scheduled_list, assignable_drivers


@require_right("supervise_incidents", "handle_complaints", "view_sensitive")
def rides_view(request):
    db = get_bo_db()
    status_filter = request.GET.get("status")
    query = {"status": status_filter} if (status_filter and status_filter != "Tous") else {}

    page = parse_page(request)
    page_size = 50
    total_rides = db.rides.count_documents(query)
    offset = (page - 1) * page_size
    rides_cursor = list(db.rides.find(query).sort("created_at", -1).skip(offset).limit(page_size))

    scheduled_list, assignable_drivers = _build_scheduled_section(db)
    context = {
        "page_title": "Courses",
        "rides": _build_immediate_rides(db, rides_cursor),
        "total_rides": total_rides,
        "selected_status": status_filter or "Tous",
        "scheduled_rides": scheduled_list,
        "assignable_drivers": assignable_drivers,
        **pagination_ctx(page, page_size, total_rides),
    }
    return render(request, "backoffice/rides.html", context)


@require_post
@require_right("supervise_incidents")
def scheduled_ride_assign_view(request, ride_id):
    driver_id = (request.POST.get("driver_id") or "").strip()
    if driver_id:
        from domain.services.scheduled_ride_service import admin_assign_scheduled_ride
        try:
            admin_assign_scheduled_ride(ride_id, driver_id)
            reviewer = get_admin_info(request)["name"]
            log_audit_event("Affectation réservation programmée", ride_id, f"driver={driver_id}", reviewer)
        except Exception as exc:
            logger.warning("Affectation manuelle de la réservation %s au chauffeur %s en échec : %s", ride_id, driver_id, exc)
    return redirect("backoffice:rides")


@require_right("supervise_incidents", "handle_complaints", "view_sensitive")
def ride_detail_view(request, ride_id):
    db = get_bo_db()
    if not ObjectId.is_valid(str(ride_id)):
        raise Http404("Course introuvable.")
    doc = db.rides.find_one({"_id": ObjectId(str(ride_id))})
    if not doc:
        raise Http404("Course introuvable.")

    def _name_for(uid):
        if not uid:
            return "—"
        u = db.users.find_one({"_id": uid})
        if not u:
            return "—"
        return (
            " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x)
            or u.get("display_name")
            or u.get("phone")
            or "—"
        )

    ride = {
        "id": str(doc["_id"]),
        "from": (doc.get("origin") or {}).get("label") or "Point de départ",
        "to": (doc.get("destination") or {}).get("label") or "Destination",
        "status": doc.get("status") or "RECHERCHE",
        "amount": fmt_amount(doc.get("amount_millimes")),
        "driver": _name_for(doc.get("driver_id")),
        "passenger": _name_for(doc.get("passenger_id")),
        "date": fmt_date(doc.get("created_at")),
        "assigned_at": fmt_date(doc.get("assigned_at")),
        "finished_at": fmt_date(doc.get("finished_at")),
        "rating": doc.get("rating"),
        "rating_comment": doc.get("rating_comment") or "",
        "cancellation_reason": doc.get("cancellation_reason") or "",
        "cancelled_by": doc.get("cancelled_by") or "",
    }
    return render(request, "backoffice/ride_detail.html", {
        "page_title": "Détail de la course",
        "ride": ride,
    })


def _csv_safe(val) -> str:
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


class _CsvEcho:
    """Tampon minimal pour écrire du CSV ligne par ligne en streaming."""

    def write(self, value):
        return value


def _parse_csv_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    return datetime.strptime(raw.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)


def _resolve_csv_window(raw_from: str, raw_to: str, now: datetime) -> tuple[datetime | None, datetime | None, str | None]:
    try:
        dt_from = _parse_csv_date(raw_from)
        dt_to_day = _parse_csv_date(raw_to)
    except ValueError:
        return None, None, "Plage de dates invalide (format attendu : AAAA-MM-JJ)."

    if dt_from is None and dt_to_day is None:
        end_dt = now + timedelta(days=1)
        start_dt = now - timedelta(days=30)
    elif dt_from is not None and dt_to_day is None:
        start_dt = dt_from
        end_dt = min(now + timedelta(days=1), start_dt + timedelta(days=90))
        if end_dt <= start_dt:
            end_dt = start_dt + timedelta(days=1)
    elif dt_from is None and dt_to_day is not None:
        end_dt = dt_to_day + timedelta(days=1)
        start_dt = end_dt - timedelta(days=30)
    else:
        start_dt = dt_from
        end_dt = dt_to_day + timedelta(days=1)

    if start_dt >= end_dt:
        return None, None, "date_from doit précéder date_to."
    if (end_dt - start_dt).days > 91:
        return None, None, "La période d'export CSV ne peut pas dépasser 90 jours."
    return start_dt, end_dt, None


@require_right("view_sensitive")
def export_rides_csv_view(request):
    db = get_bo_db()
    now = datetime.now(timezone.utc)
    start_dt, end_dt, err = _resolve_csv_window(
        (request.GET.get("date_from") or "").strip(),
        (request.GET.get("date_to") or "").strip(),
        now,
    )
    if err:
        return HttpResponse(err, status=400)

    reviewer = get_admin_info(request)["name"]
    window_label = f"{start_dt.strftime('%Y-%m-%d')}..{(end_dt - timedelta(days=1)).strftime('%Y-%m-%d')}"
    log_audit_event("Export CSV courses", "rides.csv", f"fenêtre={window_label}", reviewer)

    projection = {
        "_id": 1,
        "created_at": 1,
        "status": 1,
        "origin.label": 1,
        "destination.label": 1,
        "amount_millimes": 1,
        "rating": 1,
    }
    query = {"created_at": {"$gte": start_dt, "$lt": end_dt}}

    def _row_stream():
        writer = csv.writer(_CsvEcho())
        yield writer.writerow(["ID_Course", "Date_Creation", "Statut", "Origine", "Destination", "Montant_TND", "Note"])
        for r in db.rides.find(query, projection).sort("created_at", -1):
            millimes = r.get("amount_millimes")
            tnd_str = f"{int(millimes) / 1000.0:.3f}" if millimes is not None else ""
            created = r.get("created_at")
            date_str = created.strftime("%Y-%m-%d %H:%M:%S") if isinstance(created, datetime) else str(created or "")
            yield writer.writerow([
                _csv_safe(str(r.get("_id"))),
                _csv_safe(date_str),
                _csv_safe(r.get("status", "")),
                _csv_safe((r.get("origin") or {}).get("label", "")),
                _csv_safe((r.get("destination") or {}).get("label", "")),
                _csv_safe(tnd_str),
                _csv_safe(r.get("rating", "")),
            ])

    response = StreamingHttpResponse(_row_stream(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="courses_monastir_export.csv"'
    return response
