"""Firebase Cloud Messaging v1 — server-to-cart data messages.

Uses a Google Cloud service account (loaded from FCM_SERVICE_ACCOUNT_JSON env var,
raw JSON string) to mint short-lived OAuth access tokens, then POSTs data-only
messages to the FCM HTTP v1 endpoint.

Data-only (silent) messages so the cart app can call runSyncNow() in-process
without showing a user-visible notification.

Access tokens are cached in-process for ~50 minutes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import requests


FCM_TOKEN_URL = "https://oauth2.googleapis.com/token"
FCM_SEND_URL_TEMPLATE = "https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"


class FcmError(Exception):
    pass


_ACCESS_TOKEN_CACHE: Dict[str, Any] = {"token": None, "expires_at": 0.0, "project_id": None}


def _load_service_account() -> Dict[str, Any]:
    raw = os.getenv("FCM_SERVICE_ACCOUNT_JSON")
    if not raw:
        raise FcmError("FCM_SERVICE_ACCOUNT_JSON env var not set")
    try:
        return json.loads(raw)
    except Exception as e:
        raise FcmError(f"FCM_SERVICE_ACCOUNT_JSON is not valid JSON: {e}")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign_rs256(private_key_pem: str, message: bytes) -> bytes:
    # Lazy import so environments without cryptography (e.g. local unit tests) still import fcm.py
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    key = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
    return key.sign(message, padding.PKCS1v15(), hashes.SHA256())


def _mint_access_token() -> Tuple[str, str]:
    """Exchange a JWT assertion for an OAuth access token. Cached ~50 min."""
    now = time.time()
    if (_ACCESS_TOKEN_CACHE["token"]
            and _ACCESS_TOKEN_CACHE["expires_at"] > now + 60
            and _ACCESS_TOKEN_CACHE["project_id"]):
        return _ACCESS_TOKEN_CACHE["token"], _ACCESS_TOKEN_CACHE["project_id"]

    sa = _load_service_account()
    client_email = sa["client_email"]
    private_key = sa["private_key"]
    project_id = sa.get("project_id") or os.getenv("FCM_PROJECT_ID")
    if not project_id:
        raise FcmError("service account missing project_id and FCM_PROJECT_ID not set")

    iat = int(now)
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload = _b64url(json.dumps({
        "iss": client_email,
        "scope": FCM_SCOPE,
        "aud": FCM_TOKEN_URL,
        "iat": iat,
        "exp": iat + 3600,
    }, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{payload}".encode("ascii")
    signature = _sign_rs256(private_key, signing_input)
    assertion = f"{header}.{payload}.{_b64url(signature)}"

    resp = requests.post(
        FCM_TOKEN_URL,
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": assertion,
        },
        timeout=30,
    )
    if not resp.ok:
        raise FcmError(f"FCM token exchange failed: {resp.status_code} {resp.text[:200]}")
    body = resp.json()
    access_token = body.get("access_token")
    if not access_token:
        raise FcmError("FCM token exchange: no access_token in response")
    _ACCESS_TOKEN_CACHE["token"] = access_token
    _ACCESS_TOKEN_CACHE["expires_at"] = now + float(body.get("expires_in", 3600))
    _ACCESS_TOKEN_CACHE["project_id"] = project_id
    return access_token, project_id


def send_data_message(token: str, data: Dict[str, str]) -> Tuple[bool, Optional[str]]:
    """Send a data-only (silent) FCM message to one device.
    Returns (ok, error_string). Stringifies all data values — FCM v1 requires strings."""
    access, project = _mint_access_token()
    url = FCM_SEND_URL_TEMPLATE.format(project_id=project)
    str_data = {k: str(v) for k, v in data.items()}
    body = {
        "message": {
            "token": token,
            "data": str_data,
            "android": {
                "priority": "HIGH",
                "ttl": "60s",
            },
        }
    }
    resp = requests.post(
        url,
        headers={"Authorization": f"Bearer {access}", "Content-Type": "application/json"},
        json=body,
        timeout=15,
    )
    if resp.ok:
        return True, None
    return False, f"HTTP {resp.status_code}: {resp.text[:200]}"


def broadcast_sync(get_conn, triggered_by: str, user_id: Optional[int] = None) -> Dict[str, Any]:
    """Send a silent 'action=sync' data message to every registered token (or one user's).
    Deletes tokens that FCM reports as UNREGISTERED / INVALID_ARGUMENT / NOT_FOUND.
    Records the run in sync_pull_events_test.
    """
    data = {"action": "sync", "ts": str(int(time.time()))}
    return _fanout(get_conn, triggered_by, user_id, data)


def broadcast_menu_changed(get_conn, triggered_by: str, version: int) -> Dict[str, Any]:
    """Nudge every registered cart to refetch the cloud menu (GET /v1/menu).
    The push carries only the version number — never the menu payload itself,
    since FCM data messages are capped ~4KB and not guaranteed delivered.
    Carts that miss this still self-heal on their next scheduled sync tick."""
    data = {"action": "menu-changed", "version": str(version)}
    return _fanout(get_conn, triggered_by, None, data)


def broadcast_discounts_changed(get_conn, triggered_by: str) -> Dict[str, Any]:
    """Nudge every registered cart to refetch its offers (GET /v1/discounts).
    Payload-free (like menu-changed) — the cart re-pulls the full offer list
    scoped to its own location over HTTPS. Missed pushes self-heal on the next
    login / sync-time refetch. Broadcast to all carts; each only pulls what
    applies to it, so an offer for one location is a no-op elsewhere."""
    data = {"action": "discounts-changed", "ts": str(int(time.time()))}
    return _fanout(get_conn, triggered_by, None, data)




def _fanout(get_conn, triggered_by: str, user_id: Optional[int], data: Dict[str, str]) -> Dict[str, Any]:
    with get_conn() as conn:
        cur = conn.cursor()
        if user_id:
            cur.execute(
                "SELECT token, user_id FROM cart_fcm_tokens_test WHERE user_id = %s",
                (user_id,),
            )
            scope = f"user:{user_id}"
        else:
            cur.execute("SELECT token, user_id FROM cart_fcm_tokens_test")
            scope = "all"
        rows = cur.fetchall()

    total = len(rows)
    sent = 0
    failed = 0
    dead_tokens: List[str] = []
    last_err: Optional[str] = None

    for tok, uid in rows:
        try:
            ok, err = send_data_message(tok, data)
        except FcmError as e:
            _record_pull_event(get_conn, triggered_by, scope, total, sent, total - sent, str(e)[:500])
            raise
        if ok:
            sent += 1
        else:
            failed += 1
            last_err = err
            if err and any(x in err for x in ("UNREGISTERED", "INVALID_ARGUMENT", "NOT_FOUND", "registration-token-not-registered")):
                dead_tokens.append(tok)

    if dead_tokens:
        with get_conn() as conn:
            cur = conn.cursor()
            cur.executemany(
                "DELETE FROM cart_fcm_tokens_test WHERE token = %s",
                [(t,) for t in dead_tokens],
            )
            conn.commit()

    _record_pull_event(get_conn, triggered_by, scope, total, sent, failed, last_err if failed else None)
    sys.stderr.write(f"[fcm] fanout action={data.get('action')} scope={scope} total={total} sent={sent} failed={failed}\n")
    sys.stderr.flush()
    return {
        "ok": failed == 0,
        "scope": scope,
        "tokens_total": total,
        "tokens_sent": sent,
        "tokens_failed": failed,
        "pruned_dead": len(dead_tokens),
    }


def _record_pull_event(get_conn, triggered_by: str, scope: str,
                       total: int, sent: int, failed: int, error: Optional[str]) -> None:
    try:
        with get_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO sync_pull_events_test
                    (triggered_by, target_scope, tokens_total, tokens_sent, tokens_failed, error)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (triggered_by, scope, total, sent, failed, error),
            )
            conn.commit()
    except Exception as e:
        sys.stderr.write(f"[fcm] failed to record pull event: {e}\n")
        sys.stderr.flush()


def broadcast_sync_to_carts(get_conn, triggered_by: str, cart_user_ids: List[int],
                            scope_tag: str = "scoped") -> Dict[str, Any]:
    """Silent 'action=sync' nudge to a SPECIFIC set of carts (dashboard scoped
    sync-pull). See _fanout_to_carts for the per-cart return contract."""
    return _fanout_to_carts(get_conn, triggered_by, cart_user_ids,
                            {"action": "sync", "ts": str(int(time.time()))}, scope_tag)


def broadcast_menu_changed_to_carts(get_conn, triggered_by: str, cart_user_ids: List[int],
                                    version: int, scope_tag: str = "menu:scoped") -> Dict[str, Any]:
    """'action=menu-changed' nudge to a SPECIFIC set of carts (menu published to
    a chosen scope). Carts refetch GET /v1/menu; version rides for cache-compare."""
    return _fanout_to_carts(get_conn, triggered_by, cart_user_ids,
                            {"action": "menu-changed", "version": str(version)}, scope_tag)


def _fanout_to_carts(get_conn, triggered_by: str, cart_user_ids: List[int],
                     data: Dict[str, str], scope_tag: str, *,
                     terminal_id: Optional[str] = None, environment: Optional[str] = None) -> Dict[str, Any]:
    """Send `data` to every token of a SPECIFIC cart-user set. Returns a per-cart
    breakdown (delivered = >=1 live token got it — not proof of a completed pull).
    Prunes dead tokens; records one summary row in sync_pull_events_test."""
    if not cart_user_ids:
        _record_pull_event(get_conn, triggered_by, scope_tag, 0, 0, 0, None)
        return {"ok": True, "scope": scope_tag, "tokens_total": 0, "tokens_sent": 0,
                "tokens_failed": 0, "pruned_dead": 0, "carts": []}

    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT t.token, t.user_id, u.username, l.name AS location_name
            FROM cart_fcm_tokens_test t
            JOIN cart_users_test u ON u.id = t.user_id
            LEFT JOIN locations_test l ON l.id = u.location_id
            WHERE t.user_id = ANY(%s)
              AND (%s IS NULL OR (t.device_id=%s AND u.active AND u.role='cart' AND l.id IS NOT NULL
                   AND CASE WHEN l.is_demo THEN 'demo' WHEN l.is_dev THEN 'development'
                            ELSE 'production' END = %s))
            """,
            (list(cart_user_ids), terminal_id, terminal_id, environment),
        )
        rows = cur.fetchall()

    # Seed a per-cart record for EVERY requested cart, so carts with no live
    # token still surface as delivered=false rather than silently vanishing.
    per_cart: Dict[int, Dict[str, Any]] = {
        uid: {"cart_id": uid, "cart_name": None, "location_name": None,
              "tokens_sent": 0, "tokens_failed": 0}
        for uid in cart_user_ids
    }
    dead_tokens: List[str] = []
    last_err: Optional[str] = None

    for tok, uid, username, loc_name in rows:
        rec = per_cart.setdefault(uid, {"cart_id": uid, "cart_name": None,
                                        "location_name": None, "tokens_sent": 0, "tokens_failed": 0})
        rec["cart_name"] = username
        rec["location_name"] = loc_name
        try:
            ok, err = send_data_message(tok, data)
        except FcmError as e:
            last_err = str(e)[:500]
            rec["tokens_failed"] += 1
            continue
        if ok:
            rec["tokens_sent"] += 1
        else:
            rec["tokens_failed"] += 1
            last_err = err
            if err and any(x in err for x in ("UNREGISTERED", "INVALID_ARGUMENT", "NOT_FOUND", "registration-token-not-registered")):
                dead_tokens.append(tok)

    if dead_tokens:
        with get_conn() as conn:
            cur = conn.cursor()
            cur.executemany("DELETE FROM cart_fcm_tokens_test WHERE token = %s",
                            [(t,) for t in dead_tokens])
            conn.commit()

    carts = list(per_cart.values())
    for c in carts:
        c["delivered"] = c["tokens_sent"] > 0
    total = sum(c["tokens_sent"] + c["tokens_failed"] for c in carts)
    sent = sum(c["tokens_sent"] for c in carts)
    failed = sum(c["tokens_failed"] for c in carts)

    _record_pull_event(get_conn, triggered_by, scope_tag, total, sent, failed, last_err if failed else None)
    sys.stderr.write(f"[fcm] scoped sync scope={scope_tag} carts={len(carts)} total={total} sent={sent} failed={failed}\n")
    sys.stderr.flush()
    return {
        "ok": failed == 0,
        "scope": scope_tag,
        "tokens_total": total,
        "tokens_sent": sent,
        "tokens_failed": failed,
        "pruned_dead": len(dead_tokens),
        "carts": carts,
    }
