#!/usr/bin/env python
"""Script de création et de vérification des index MongoDB Koursa."""
import os
import sys
from pathlib import Path

# Ajouter backend/ au path Python
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[2] / ".env.example")
# Charger .env s'il existe (priorité sur .env.example)
env_path = Path(__file__).resolve().parents[2] / ".env"
if env_path.exists():
    load_dotenv(env_path)

from pymongo import MongoClient, GEOSPHERE, ASCENDING, DESCENDING
from pymongo.errors import OperationFailure
from domain.invariants import (
    LOCATION_TRACE_RETENTION_DAYS,
    OUTBOX_RETENTION_DAYS,
    SESSION_TTL_DAYS,
)

MONGO_URI = os.environ.get("MONGO_URI", "mongodb://localhost:27017/?replicaSet=rs0")
MONGO_DB  = os.environ.get("MONGO_DB", "taxim")


def check_mongo_version(db, strict: bool = False) -> tuple[int, ...] | None:
    """Vérifie la version du serveur MongoDB (MongoDB >= 6.0 requis pour `$in` dans partialFilterExpression)."""
    client = getattr(db, "client", None)
    if client is None or getattr(type(client), "__module__", "").startswith("mongomock"):
        return None
    try:
        info = client.admin.command("buildInfo")
    except Exception as exc:
        if strict:
            raise RuntimeError(f"Impossible de vérifier la version MongoDB : {exc}") from exc
        return None
    arr = info.get("versionArray")
    if isinstance(arr, list) and len(arr) >= 2:
        ver = tuple(int(x) for x in arr[:3])
    else:
        raw = str(info.get("version") or "").split(".")
        ver = tuple(int(p) for p in raw[:3] if p.isdigit())
    if ver and ver < (6, 0):
        msg = f"MongoDB {'.'.join(map(str, ver))} détecté : MongoDB >= 6.0 requis pour les index partiels avec $in."
        if strict:
            raise RuntimeError(msg)
    return ver or None


def create_indexes(db, dry_run: bool = False, strict: bool = False):
    results = []
    if not dry_run:
        ver = check_mongo_version(db, strict=strict)
        if ver:
            results.append(f"INFO mongodb: {'.'.join(map(str, ver))}")

    def idx(collection_name, keys, **kwargs):
        name = kwargs.get("name", "unnamed")
        if dry_run:
            results.append(f"[DRY-RUN] {collection_name}: {name}")
            return
        try:
            db[collection_name].create_index(keys, **kwargs)
            results.append(f"OK  {collection_name}: {name}")
        except OperationFailure as exc:
            if strict:
                raise
            results.append(f"ERR {collection_name}: {name} — {exc}")

    # ── users ──────────────────────────────────────────────────────────────────
    # Un seul compte par téléphone ET par rôle (ex. même numéro de démo staging ou téléphone ayant un profil Passager et Chauffeur distincts).
    if not dry_run:
        try:
            db["users"].drop_index("users_phone_unique")
        except OperationFailure:
            pass
    idx("users", [("phone", ASCENDING), ("role", ASCENDING)],
        unique=True, partialFilterExpression={"phone": {"$type": "string"}}, name="users_phone_role_unique")
    # Un seul compte par e-mail Google ET par rôle, et par identifiant Google ET par rôle (un même Gmail : un compte Passager + un compte Chauffeur).
    if not dry_run:
        for old in ("users_email_unique", "users_google_sub_unique"):
            try:
                db["users"].drop_index(old)
            except OperationFailure:
                pass
    idx("users", [("email_normalized", ASCENDING), ("role", ASCENDING)],
        unique=True, partialFilterExpression={"email_normalized": {"$type": "string"}}, name="users_email_role_unique")
    idx("users", [("google_sub", ASCENDING), ("role", ASCENDING)],
        unique=True, partialFilterExpression={"google_sub": {"$type": "string"}}, name="users_google_sub_role_unique")
    idx("users", [("role", ASCENDING), ("status", ASCENDING)],
        name="users_role_status")
    idx("users", [("role", ASCENDING), ("created_at", DESCENDING)],
        name="users_role_created_at")
    idx("users", [("deletion_requested_at", ASCENDING)],
        sparse=True, name="users_deletion_requested_sparse")

    # ── driver_profiles ────────────────────────────────────────────────────────
    idx("driver_profiles", [("user_id", ASCENDING)],
        unique=True, name="driver_profiles_user_unique")
    idx("driver_profiles", [("availability", ASCENDING), ("enabled", ASCENDING)],
        name="driver_profiles_availability_enabled")
    idx("driver_profiles", [("last_location", GEOSPHERE)],
        name="driver_profiles_location_2dsphere",
        sparse=True)
    if not dry_run:
        try:
            db["driver_profiles"].drop_index("driver_profiles_docs_expiry")
        except OperationFailure:
            pass

    # ── rides ──────────────────────────────────────────────────────────────────
    # Corriger les anciens index défectueux incluant « status » dans la clé unique (EX-01).
    if not dry_run:
        try:
            existing_rides_idx = db["rides"].index_information()
        except Exception:
            existing_rides_idx = {}
        for legacy_name in ("rides_one_active_per_passenger", "rides_one_active_per_driver"):
            info = existing_rides_idx.get(legacy_name)
            if info and any(field == "status" for field, _ in info.get("key", [])):
                try:
                    db["rides"].drop_index(legacy_name)
                except OperationFailure:
                    pass
    # 1 course active par passager (clé sans « status »)
    idx("rides",
        [("passenger_id", ASCENDING)],
        unique=True,
        partialFilterExpression={"status": {"$in": ["RECHERCHE", "ATTRIBUEE", "SUR_PLACE", "EN_COURS"]}},
        name="rides_one_active_per_passenger")
    # 1 course active par chauffeur (clé sans « status »)
    idx("rides",
        [("driver_id", ASCENDING)],
        unique=True,
        partialFilterExpression={"status": {"$in": ["ATTRIBUEE", "SUR_PLACE", "EN_COURS"]}},
        name="rides_one_active_per_driver")
    # scanner d'échéances et listes triées
    idx("rides",
        [("status", ASCENDING), ("search_expires_at", ASCENDING)],
        name="rides_status_search_expires")
    idx("rides", [("created_at", DESCENDING)],
        name="rides_created_at_desc")
    idx("rides", [("status", ASCENDING), ("created_at", DESCENDING)],
        name="rides_status_created_at")
    if not dry_run:
        for unused_idx in ("rides_origin_2dsphere", "rides_destination_2dsphere"):
            try:
                db["rides"].drop_index(unused_idx)
            except OperationFailure:
                pass
    idx("rides", [("passenger_id", ASCENDING), ("created_at", DESCENDING)],
        name="rides_passenger_history")
    idx("rides", [("driver_id", ASCENDING), ("created_at", DESCENDING)],
        name="rides_driver_history")

    # ── offers ─────────────────────────────────────────────────────────────────
    idx("offers", [("ride_id", ASCENDING), ("driver_id", ASCENDING)],
        unique=True, name="offers_ride_driver_unique")
    # 1 offre EN_ATTENTE par chauffeur
    idx("offers",
        [("driver_id", ASCENDING), ("status", ASCENDING)],
        unique=True,
        partialFilterExpression={"status": "EN_ATTENTE"},
        name="offers_one_pending_per_driver")
    # 1 offre EN_ATTENTE par course
    idx("offers",
        [("ride_id", ASCENDING), ("status", ASCENDING)],
        unique=True,
        partialFilterExpression={"status": "EN_ATTENTE"},
        name="offers_one_pending_per_ride")
    idx("offers",
        [("expires_at", ASCENDING), ("status", ASCENDING)],
        name="offers_expires_status")

    # ── sessions ───────────────────────────────────────────────────────────────
    idx("sessions", [("token_hash", ASCENDING)],
        unique=True, name="sessions_token_unique")
    idx("sessions", [("user_id", ASCENDING)],
        name="sessions_user")
    idx("sessions", [("expires_at", ASCENDING)],
        expireAfterSeconds=0,
        name="sessions_ttl_expires")

    # ── commands (idempotence F-058) ───────────────────────────────────────────
    idx("commands",
        [("command_id", ASCENDING), ("actor_id", ASCENDING)],
        unique=True, name="commands_id_actor_unique")
    idx("commands", [("created_at", ASCENDING)],
        expireAfterSeconds=86400 * SESSION_TTL_DAYS,
        name="commands_ttl_90d")

    # ── outbox (F-059 / PERF-13) ───────────────────────────────────────────────
    idx("outbox", [("sent_at", ASCENDING)],
        sparse=True, name="outbox_sent_sparse")
    idx("outbox", [("status", ASCENDING), ("next_retry_at", ASCENDING)],
        name="outbox_status_next_retry")
    idx("outbox", [("ride_id", ASCENDING), ("event_type", ASCENDING)],
        name="outbox_ride_event")
    idx("outbox", [("created_at", ASCENDING)],
        expireAfterSeconds=86400 * OUTBOX_RETENTION_DAYS,
        name="outbox_ttl_7d")

    # ── driver_locations (trace F-012) ─────────────────────────────────────────
    idx("driver_locations",
        [("driver_id", ASCENDING), ("captured_at", DESCENDING)],
        name="driver_locations_driver_captured")
    idx("driver_locations", [("created_at", ASCENDING)],
        expireAfterSeconds=86400 * LOCATION_TRACE_RETENTION_DAYS,
        name="driver_locations_ttl_30d")

    # ── reports ────────────────────────────────────────────────────────────────
    idx("reports", [("ride_id", ASCENDING)],
        name="reports_ride")
    idx("reports", [("reporter_id", ASCENDING)],
        name="reports_reporter")
    idx("reports", [("status", ASCENDING), ("created_at", DESCENDING)],
        name="reports_status_created")

    # ── Maps Engine (maps_places, maps_provider_usage, maps_zone_demand) ───────
    from apps.geo.engine import schema as maps_schema
    results.extend(maps_schema.create_all(db, dry_run=dry_run))

    # ── Réservations programmées (« Planifier un taxi ») ───────────────────────
    idx("scheduled_rides", [("passenger_id", ASCENDING), ("scheduled_at", DESCENDING)],
        name="scheduled_rides_passenger_time")
    idx("scheduled_rides", [("driver_id", ASCENDING), ("scheduled_at", ASCENDING)],
        name="scheduled_rides_driver_time")
    idx("scheduled_rides", [("status", ASCENDING), ("expires_at", ASCENDING)],
        name="scheduled_rides_status_expires")
    idx("scheduled_rides", [("status", ASCENDING), ("scheduled_at", ASCENDING)],
        name="scheduled_rides_status_scheduled_at")
    idx("scheduled_rides", [("origin.coordinates", GEOSPHERE)],
        name="scheduled_rides_origin_2dsphere", sparse=True)

    idx("scheduled_ride_offers", [("scheduled_ride_id", ASCENDING), ("driver_id", ASCENDING)],
        unique=True, name="scheduled_offers_ride_driver_unique")
    idx("scheduled_ride_offers", [("driver_id", ASCENDING), ("status", ASCENDING), ("created_at", DESCENDING)],
        name="scheduled_offers_driver_status")
    idx("scheduled_ride_offers", [("status", ASCENDING), ("expires_at", ASCENDING)],
        name="scheduled_offers_status_expires")

    idx("user_notifications", [("user_id", ASCENDING), ("dedup_key", ASCENDING)],
        unique=True, partialFilterExpression={"dedup_key": {"$type": "string"}},
        name="user_notifications_dedup_unique")
    idx("user_notifications", [("user_id", ASCENDING), ("created_at", DESCENDING)],
        name="user_notifications_user_created")

    # ── Administration, sessions, réclamations & journal d'audit ──────────────
    idx("complaints", [("id", ASCENDING)],
        unique=True, partialFilterExpression={"id": {"$type": "string"}},
        name="complaints_id_unique")
    idx("admin_users", [("email", ASCENDING)],
        unique=True, name="admin_users_email_unique")
    idx("admin_sessions", [("token_hash", ASCENDING)],
        unique=True, name="admin_sessions_token_unique")
    idx("admin_sessions", [("expires_at", ASCENDING)],
        expireAfterSeconds=0, name="admin_sessions_ttl_expires")
    idx("admin_preauth", [("token_hash", ASCENDING)],
        unique=True, name="admin_preauth_token_unique")
    idx("admin_preauth", [("expires_at", ASCENDING)],
        expireAfterSeconds=0, name="admin_preauth_ttl_expires")
    idx("audit_events", [("timestamp", DESCENDING)],
        name="audit_events_timestamp")

    # ── Villes (ARC-05), Verrous planificateur (ARC-06) & Conformité (ARC-09) ─
    idx("cities", [("code", ASCENDING)],
        unique=True, name="cities_code_unique")
    idx("scheduler_locks", [("expires_at", ASCENDING)],
        expireAfterSeconds=0, name="scheduler_locks_ttl")
    idx("driver_compliance", [("driver_id", ASCENDING)],
        unique=True, name="driver_compliance_driver_unique")

    return results


if __name__ == "__main__":
    dry = "--dry-run" in sys.argv
    strict = "--no-strict" not in sys.argv
    client = MongoClient(MONGO_URI)
    db = client[MONGO_DB]
    print(f"Connexion à {MONGO_URI} / base '{MONGO_DB}' (dry_run={dry}, strict={strict})")
    try:
        for line in create_indexes(db, dry_run=dry, strict=strict):
            print(line)
    finally:
        client.close()
    print("Terminé.")
