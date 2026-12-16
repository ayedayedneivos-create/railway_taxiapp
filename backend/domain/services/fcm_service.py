"""
Service d'envoi de notifications push Android via Firebase Cloud Messaging (HTTP v1).

Utilise `google-auth` (`google.oauth2.service_account`) + `requests` avec le compte de service
configuré via `settings.FIREBASE_CREDENTIALS_PATH`. Aucune clé privée ni aucun token FCM brut
ne sont journalisés ou codés en dur.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone

import requests
from django.conf import settings
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account

from persistence.mongodb import get_db
from persistence.repositories.accounts_repo import clear_fcm_token, get_active_fcm_tokens

logger = logging.getLogger(__name__)

FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
FCM_ENDPOINT_TMPL = "https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
FCM_CONNECT_READ_TIMEOUT_S = 5.0

_cred_lock = threading.Lock()
_cached_path: str | None = None
_cached_mtime: float | None = None
_cached_creds = None
_cached_project_id: str | None = None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _clear_credential_cache() -> None:
    global _cached_path, _cached_mtime, _cached_creds, _cached_project_id
    with _cred_lock:
        _cached_path = None
        _cached_mtime = None
        _cached_creds = None
        _cached_project_id = None


def _load_fcm_credentials() -> tuple[object, str] | tuple[None, None]:
    """Charge et met en cache les identifiants OAuth2 Firebase HTTP v1 depuis FIREBASE_CREDENTIALS_PATH."""
    global _cached_path, _cached_mtime, _cached_creds, _cached_project_id
    cred_path = str(getattr(settings, "FIREBASE_CREDENTIALS_PATH", "") or "").strip()
    if not cred_path or not os.path.isfile(cred_path):
        return None, None

    mtime = os.path.getmtime(cred_path)
    with _cred_lock:
        if _cached_creds is None or _cached_path != cred_path or _cached_mtime != mtime:
            with open(cred_path, "r", encoding="utf-8") as fh:
                info = json.load(fh)
            project_id = str(info.get("project_id") or "").strip()
            if not project_id:
                raise ValueError("Champ 'project_id' absent du fichier compte de service Firebase.")
            creds = service_account.Credentials.from_service_account_info(info, scopes=[FCM_SCOPE])
            _cached_path = cred_path
            _cached_mtime = mtime
            _cached_creds = creds
            _cached_project_id = project_id
        else:
            creds = _cached_creds
            project_id = _cached_project_id

    if not creds.valid or not creds.token:
        creds.refresh(GoogleAuthRequest())
    return creds, project_id


def _stringify_data(data: dict | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(data, dict):
        return out
    for k, v in data.items():
        if v is not None:
            out[str(k)] = str(v)
    return out


def _extract_fcm_error(resp_json: dict | None) -> tuple[bool, str]:
    """Retourne (token_invalide, code_erreur) depuis une réponse d'erreur FCM HTTP v1."""
    if not isinstance(resp_json, dict):
        return False, "unknown"
    err = resp_json.get("error") or {}
    status_str = str(err.get("status") or "").upper()
    msg_lower = str(err.get("message") or "").lower()
    details = err.get("details") if isinstance(err.get("details"), list) else []

    detail_codes: list[str] = []
    token_field_violation = False
    for d in details:
        if not isinstance(d, dict):
            continue
        code = str(d.get("errorCode") or "").upper()
        if code:
            detail_codes.append(code)
        for fv in d.get("fieldViolations") or []:
            if isinstance(fv, dict) and "token" in str(fv.get("field") or "").lower():
                token_field_violation = True

    if "UNREGISTERED" in detail_codes or status_str == "UNREGISTERED":
        return True, "UNREGISTERED"
    if status_str == "NOT_FOUND" and ("registration" in msg_lower or "token" in msg_lower or not detail_codes):
        return True, detail_codes[0] if detail_codes else "NOT_FOUND"
    if status_str == "INVALID_ARGUMENT" and (
        "registration token" in msg_lower or token_field_violation or "INVALID_ARGUMENT" in detail_codes
    ):
        return True, detail_codes[0] if detail_codes else "INVALID_ARGUMENT"
    return False, (detail_codes[0] if detail_codes else status_str or "error")


def _send_single_message(
    *,
    project_id: str,
    access_token: str,
    device_token: str,
    title: str,
    body: str,
    data: dict[str, str],
    ttl_seconds: int,
    channel_id: str,
    click_action: str,
) -> requests.Response:
    url = FCM_ENDPOINT_TMPL.format(project_id=project_id)
    payload = {
        "message": {
            "token": device_token,
            "notification": {"title": title, "body": body},
            "data": data,
            "android": {
                "priority": "HIGH",
                "ttl": f"{max(1, int(ttl_seconds))}s",
                "notification": {
                    "channel_id": channel_id,
                    "click_action": click_action,
                },
            },
        }
    }
    return requests.post(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=utf-8",
        },
        json=payload,
        timeout=FCM_CONNECT_READ_TIMEOUT_S,
    )


def send_fcm_to_user(
    user_id: str,
    *,
    title: str,
    body: str,
    data: dict | None = None,
    correlation_id: str = "",
    ttl_seconds: int = 15,
    channel_id: str = "koursa_ride_offers",
    click_action: str = "OPEN_RIDE_OFFER",
    db=None,
) -> dict:
    """
    Tente d'envoyer une notification push FCM HTTP v1 aux sessions actives de `user_id`.
    Ne lève jamais d'exception ; retourne un bilan structuré exploitable par les journaux et `outbox`.
    """
    tokens = get_active_fcm_tokens(user_id, db=db)
    logger.info("[FCM] token_lookup ride_id=%s user_id=%s token_count=%d", correlation_id, user_id, len(tokens))

    cred_path = str(getattr(settings, "FIREBASE_CREDENTIALS_PATH", "") or "").strip()
    if not cred_path or not os.path.isfile(cred_path):
        logger.info(
            "[FCM] skipped ride_id=%s user_id=%s reason=missing_firebase_credentials token_count=%d",
            correlation_id, user_id, len(tokens),
        )
        return {
            "sent": 0,
            "failed": 0,
            "invalidated": 0,
            "skipped": True,
            "reason": "missing_firebase_credentials",
            "token_count": len(tokens),
            "results": [],
        }

    if not tokens:
        logger.info("[FCM] skipped ride_id=%s user_id=%s reason=no_driver_fcm_token", correlation_id, user_id)
        return {
            "sent": 0,
            "failed": 0,
            "invalidated": 0,
            "skipped": True,
            "reason": "no_device_fcm_token",
            "token_count": 0,
            "results": [],
        }

    try:
        creds, project_id = _load_fcm_credentials()
    except Exception as exc:
        logger.warning(
            "[FCM] credentials_error ride_id=%s user_id=%s type=%s",
            correlation_id, user_id, type(exc).__name__,
        )
        return {
            "sent": 0,
            "failed": len(tokens),
            "invalidated": 0,
            "skipped": False,
            "reason": "firebase_credentials_error",
            "token_count": len(tokens),
            "results": [],
        }

    if not creds or not project_id or not getattr(creds, "token", None):
        return {
            "sent": 0,
            "failed": len(tokens),
            "invalidated": 0,
            "skipped": False,
            "reason": "firebase_credentials_error",
            "token_count": len(tokens),
            "results": [],
        }

    str_data = _stringify_data(data)
    sent = 0
    failed = 0
    invalidated = 0
    results: list[dict] = []

    for token in tokens:
        logger.info("[FCM] send_attempt ride_id=%s user_id=%s token_len=%d", correlation_id, user_id, len(token))
        try:
            resp = _send_single_message(
                project_id=project_id,
                access_token=creds.token,
                device_token=token,
                title=title,
                body=body,
                data=str_data,
                ttl_seconds=ttl_seconds,
                channel_id=channel_id,
                click_action=click_action,
            )
            resp_json = None
            try:
                resp_json = resp.json()
            except Exception:
                resp_json = None

            if resp.status_code == 200:
                sent += 1
                msg_name = resp_json.get("name") if isinstance(resp_json, dict) else None
                results.append({"status": "sent", "http_status": 200, "message_name": msg_name})
                logger.info(
                    "[FCM] send_response ride_id=%s user_id=%s http_status=200 outcome=sent",
                    correlation_id, user_id,
                )
            else:
                failed += 1
                is_invalid, err_code = _extract_fcm_error(resp_json)
                if resp.status_code in (400, 404) and is_invalid:
                    clear_fcm_token(token, db=db)
                    invalidated += 1
                    logger.warning(
                        "[FCM] invalid_token_cleared ride_id=%s user_id=%s http_status=%d error_code=%s",
                        correlation_id, user_id, resp.status_code, err_code,
                    )
                else:
                    logger.warning(
                        "[FCM] send_response ride_id=%s user_id=%s http_status=%d outcome=%s",
                        correlation_id, user_id, resp.status_code, err_code,
                    )
                results.append({"status": "error", "http_status": resp.status_code, "error_code": err_code})
        except requests.RequestException as exc:
            failed += 1
            results.append({"status": "network_error", "error": type(exc).__name__})
            logger.warning(
                "[FCM] send_response ride_id=%s user_id=%s http_status=none outcome=%s",
                correlation_id, user_id, type(exc).__name__,
            )

    reason = "sent" if sent > 0 else (results[0].get("error_code") or results[0].get("error") or "failed")
    return {
        "sent": sent,
        "failed": failed,
        "invalidated": invalidated,
        "skipped": False,
        "reason": reason,
        "token_count": len(tokens),
        "results": results,
    }


def build_offer_push_params(driver_id: str, offer: dict, ride: dict) -> dict:
    ride_id = str(ride.get("_id") or offer.get("ride_id") or "")
    origin_label = ((ride.get("origin") or {}).get("label")) or "Point de départ"
    dest_label = ((ride.get("destination") or {}).get("label")) or "Destination"
    return {
        "user_id": str(driver_id),
        "title": "Nouvelle course Koursa",
        "body": f"{origin_label} → {dest_label}",
        "data": {
            "type": "ride_offer",
            "offer_id": str(offer.get("_id") or ""),
            "ride_id": ride_id,
            "origin_label": origin_label,
            "destination_label": dest_label,
            "amount_millimes": ride.get("amount_millimes"),
            "expires_at": offer["expires_at"].isoformat() if hasattr(offer.get("expires_at"), "isoformat") else offer.get("expires_at"),
        },
        "correlation_id": ride_id,
        "ttl_seconds": 15,
        "channel_id": "koursa_ride_offers",
        "click_action": "OPEN_RIDE_OFFER",
    }


def build_ride_accepted_push_params(passenger_id: str, ride: dict) -> dict:
    ride_id = str(ride.get("_id") or "")
    return {
        "user_id": str(passenger_id),
        "title": "Chauffeur trouvé",
        "body": "Votre chauffeur est en route vers votre point de prise en charge.",
        "data": {"type": "ride_accepted", "ride_id": ride_id, "status": "ATTRIBUEE"},
        "correlation_id": ride_id,
        "ttl_seconds": 60,
        "channel_id": "koursa_ride_updates",
        "click_action": "OPEN_RIDE_TRACKING",
    }


def notify_driver_new_offer(driver_id: str, offer: dict, ride: dict, db=None) -> dict:
    """Envoie le push d'offre de course sans exposer ni téléphone ni identité complète sur l'écran verrouillé."""
    params = build_offer_push_params(driver_id, offer, ride)
    return send_fcm_to_user(db=db, **params)


def notify_passenger_ride_accepted(passenger_id: str, ride: dict, db=None) -> dict:
    """Informe le passager qu'un chauffeur a accepté sa course."""
    params = build_ride_accepted_push_params(passenger_id, ride)
    return send_fcm_to_user(db=db, **params)


def enqueue_outbox_push(
    db,
    *,
    event_type: str,
    ride_id,
    target_user_id,
    payload: dict,
    offer_id=None,
    max_attempts: int = 3,
    now: datetime | None = None,
) -> dict | None:
    """Empile une notification push dans `outbox` pour envoi asynchrone avec reprise (PERF-13)."""
    database = db if db is not None else get_db()
    ts = now or _utc_now()
    doc = {
        "event_type": event_type,
        "ride_id": ride_id,
        "offer_id": offer_id,
        "target_user_id": target_user_id,
        "status": "pending",
        "delivery_status": "queued",
        "attempts": 0,
        "max_attempts": max(1, int(max_attempts)),
        "next_retry_at": ts,
        "sent_count": 0,
        "failed_count": 0,
        "token_count": 0,
        "skipped": False,
        "payload": payload,
        "sent_at": None,
        "created_at": ts,
        "updated_at": ts,
    }
    try:
        res = database.outbox.insert_one(doc)
        doc["_id"] = res.inserted_id
        return doc
    except Exception:
        logger.exception("[OUTBOX] enqueue_failed event_type=%s ride_id=%s", event_type, ride_id)
        return None


def enqueue_driver_new_offer_push(db, driver_id: str, offer: dict, ride: dict) -> dict | None:
    return enqueue_outbox_push(
        db,
        event_type="offer.created",
        ride_id=ride.get("_id") or offer.get("ride_id"),
        offer_id=offer.get("_id"),
        target_user_id=offer.get("driver_id") or driver_id,
        payload=build_offer_push_params(driver_id, offer, ride),
    )


def enqueue_passenger_ride_accepted_push(db, passenger_id: str, ride: dict, *, offer_id=None) -> dict | None:
    return enqueue_outbox_push(
        db,
        event_type="ride.accepted",
        ride_id=ride.get("_id"),
        offer_id=offer_id,
        target_user_id=ride.get("passenger_id") or passenger_id,
        payload=build_ride_accepted_push_params(passenger_id, ride),
    )


def record_outbox_event(
    db,
    *,
    event_type: str,
    ride_id,
    target_user_id,
    delivery: dict,
    offer_id=None,
    retry_payload: dict | None = None,
) -> dict | None:
    """Enregistre la tentative d'envoi dans `outbox` ; en cas d'échec transitoire, planifie une reprise."""
    database = db if db is not None else get_db()
    now = _utc_now()
    sent_count = int(delivery.get("sent") or 0)
    failed_count = int(delivery.get("failed") or 0)
    skipped = bool(delivery.get("skipped"))
    status = "sent" if sent_count > 0 else ("skipped" if skipped else "failed")
    doc = {
        "event_type": event_type,
        "ride_id": ride_id,
        "offer_id": offer_id,
        "target_user_id": target_user_id,
        "status": status,
        "delivery_status": delivery.get("reason") or ("sent" if sent_count > 0 else "failed"),
        "sent_count": sent_count,
        "failed_count": failed_count,
        "token_count": int(delivery.get("token_count") or 0),
        "skipped": skipped,
        "sent_at": now if sent_count > 0 else None,
        "created_at": now,
        "updated_at": now,
    }
    if sent_count == 0 and failed_count > 0 and not skipped and retry_payload:
        doc["status"] = "pending"
        doc["attempts"] = 1
        doc["max_attempts"] = 3
        doc["next_retry_at"] = now + timedelta(seconds=10)
        doc["payload"] = retry_payload
    try:
        res = database.outbox.insert_one(doc)
        doc["_id"] = res.inserted_id
        return doc
    except Exception:
        logger.exception("[OUTBOX] insert_failed event_type=%s ride_id=%s", event_type, ride_id)
        return None


def process_pending_outbox(limit: int = 50, now: datetime | None = None, *, db=None) -> dict:
    """Traite les messages `outbox` en attente avec backoff exponentiel sur erreur (PERF-13)."""
    database = db if db is not None else get_db()
    ts = now or _utc_now()
    processed = sent_total = skipped_total = retried_total = failed_total = 0
    cursor = list(
        database.outbox.find({
            "status": "pending",
            "next_retry_at": {"$lte": ts},
            "payload": {"$exists": True, "$ne": None},
        })
        .sort("next_retry_at", 1)
        .limit(max(1, int(limit)))
    )
    for item in cursor:
        claim = database.outbox.update_one(
            {"_id": item["_id"], "status": "pending"},
            {"$set": {"status": "processing", "locked_at": ts, "updated_at": ts}},
        )
        if claim.matched_count == 0:
            continue
        payload = item.get("payload") or {}
        target_uid = str(payload.get("user_id") or item.get("target_user_id") or "")
        processed += 1
        delivery = send_fcm_to_user(
            target_uid,
            title=payload.get("title") or "Koursa",
            body=payload.get("body") or "",
            data=payload.get("data"),
            correlation_id=str(payload.get("correlation_id") or ""),
            ttl_seconds=int(payload.get("ttl_seconds") or 15),
            channel_id=str(payload.get("channel_id") or "koursa_ride_offers"),
            click_action=str(payload.get("click_action") or "OPEN_RIDE_OFFER"),
            db=database,
        )
        attempts = int(item.get("attempts") or 0) + 1
        max_attempts = int(item.get("max_attempts") or 3)
        sent_cnt = int(delivery.get("sent") or 0)
        failed_cnt = int(delivery.get("failed") or 0)
        if sent_cnt > 0:
            sent_total += 1
            database.outbox.update_one(
                {"_id": item["_id"]},
                {"$set": {
                    "status": "sent",
                    "delivery_status": delivery.get("reason") or "sent",
                    "sent_count": int(item.get("sent_count") or 0) + sent_cnt,
                    "token_count": int(delivery.get("token_count") or 0),
                    "attempts": attempts,
                    "sent_at": ts,
                    "updated_at": ts,
                }},
            )
        elif delivery.get("skipped"):
            skipped_total += 1
            database.outbox.update_one(
                {"_id": item["_id"]},
                {"$set": {
                    "status": "skipped",
                    "delivery_status": delivery.get("reason") or "skipped",
                    "skipped": True,
                    "token_count": int(delivery.get("token_count") or 0),
                    "attempts": attempts,
                    "updated_at": ts,
                }},
            )
        elif attempts < max_attempts:
            retried_total += 1
            delay_s = 10 * (2 ** (attempts - 1))
            database.outbox.update_one(
                {"_id": item["_id"]},
                {"$set": {
                    "status": "pending",
                    "delivery_status": delivery.get("reason") or "retry",
                    "failed_count": int(item.get("failed_count") or 0) + failed_cnt,
                    "token_count": int(delivery.get("token_count") or 0),
                    "attempts": attempts,
                    "next_retry_at": ts + timedelta(seconds=delay_s),
                    "updated_at": ts,
                }},
            )
        else:
            failed_total += 1
            database.outbox.update_one(
                {"_id": item["_id"]},
                {"$set": {
                    "status": "failed",
                    "delivery_status": delivery.get("reason") or "failed",
                    "failed_count": int(item.get("failed_count") or 0) + failed_cnt,
                    "token_count": int(delivery.get("token_count") or 0),
                    "attempts": attempts,
                    "updated_at": ts,
                }},
            )
    return {
        "processed": processed,
        "sent": sent_total,
        "skipped": skipped_total,
        "retried": retried_total,
        "failed": failed_total,
    }
