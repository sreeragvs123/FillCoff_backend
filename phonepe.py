"""PhonePe Payment Gateway client — dynamic UPI QR + status + webhook checks.

Two providers behind one interface, picked by env so the request handlers in
main.py never touch signing details:

  v1 (salt key)  — X-VERIFY = SHA256(payload + path + salt) + "###" + index.
                   PhonePe's older API (the public PGTESTPAYUAT sandbox key
                   is retired — returns KEY_NOT_CONFIGURED).
  v2 (OAuth)     — client_id / client_secret / client_version → O-Bearer
                   token. What new merchants (the client) are issued.

Interface (both providers):
  create_qr(merchant_txn_id, amount_paise, merchant_user_id) → {qr_data, raw}
  check_status(merchant_txn_id) → normalised result (see _result)
  parse_webhook(body: dict, headers: dict) → normalised result, or None when
      the request isn't authentic. main.py never acts on it directly — it
      re-asks check_status() first.

v2 points still to confirm against PhonePe's real responses are marked
"CONFIRM" — each is one small, local change if PhonePe differs.

Env (all server-side, never sent to the POS):
  PHONEPE_API_VERSION       v1 | v2                          (default v1)
  PHONEPE_ENV               sandbox | live                   (default sandbox)
  PHONEPE_BASE_URL          optional override of the payments base URL
  PHONEPE_CALLBACK_URL      public https URL of POST /v1/payments/webhook (v1 only;
                            v2 webhooks are registered in the PhonePe dashboard)
  v1: PHONEPE_MERCHANT_ID, PHONEPE_SALT_KEY, PHONEPE_SALT_INDEX (default 1)
  v2: PHONEPE_CLIENT_ID, PHONEPE_CLIENT_SECRET, PHONEPE_CLIENT_VERSION (default 1),
      PHONEPE_MERCHANT_ID (optional, sent as X-MERCHANT-ID),
      PHONEPE_AUTH_URL (optional override of the token URL),
      PHONEPE_V2_PAY_MODE  checkout | upi_qr  (default: checkout in sandbox,
                           upi_qr in live — see _V2OAuthProvider.create_qr),
      PHONEPE_ORDER_EXPIRE_SECONDS (default 900),
      PHONEPE_WEBHOOK_USERNAME / PHONEPE_WEBHOOK_PASSWORD (the pair set in the
                           PhonePe dashboard; when set, webhooks without the
                           matching Authorization header are rejected)
"""

import base64
import hashlib
import hmac
import json
import os
import threading
import time
from typing import Any, Dict, Optional

import requests

HTTP_TIMEOUT_S = 12

_V1_BASE = {
    "sandbox": "https://api-preprod.phonepe.com/apis/pg-sandbox",
    "live": "https://api.phonepe.com/apis/hermes",
}
_V2_BASE = {
    "sandbox": "https://api-preprod.phonepe.com/apis/pg-sandbox",
    "live": "https://api.phonepe.com/apis/pg",                      # CONFIRM (some docs say /apis/hermes)
}
_V2_AUTH = {
    "sandbox": "https://api-preprod.phonepe.com/apis/pg-sandbox/v1/oauth/token",
    "live": "https://api.phonepe.com/apis/identity-manager/v1/oauth/token",
}

# Normalised payment states (what main.py stores in payment_intents_test.status).
SUCCESS, PENDING, FAILED = "SUCCESS", "PENDING", "FAILED"


class PhonePeError(Exception):
    pass


class PhonePeNotConfigured(PhonePeError):
    pass


def _env(key: str, default: str = "") -> str:
    return (os.environ.get(key) or default).strip()


def _version() -> str:
    return _env("PHONEPE_API_VERSION", "v1").lower()


def _env_name() -> str:
    return _env("PHONEPE_ENV", "sandbox").lower()


def config_summary() -> Dict[str, Any]:
    """Safe-to-show config (no secrets) — for the admin Payments tab."""
    ver, env = _version(), _env_name()
    if ver == "v2":
        configured = bool(_env("PHONEPE_CLIENT_ID") and _env("PHONEPE_CLIENT_SECRET"))
        ident = _env("PHONEPE_CLIENT_ID") or None
    else:
        configured = bool(_env("PHONEPE_MERCHANT_ID") and _env("PHONEPE_SALT_KEY"))
        ident = _env("PHONEPE_MERCHANT_ID") or None
    return {
        "api_version": ver,
        "env": env,
        "configured": configured,
        "merchant_id": ident,
        "callback_url": _env("PHONEPE_CALLBACK_URL") or None,
        "pay_mode": _v2_pay_mode() if ver == "v2" else "upi_qr",
        "webhook_auth": bool(_env("PHONEPE_WEBHOOK_USERNAME")) if ver == "v2" else True,
    }


def _normalise_state(code: Optional[str], state: Optional[str]) -> str:
    """Map PhonePe's code/state pair onto SUCCESS / PENDING / FAILED.
    Anything unrecognised stays PENDING so we keep checking rather than
    wrongly closing a bill or wrongly failing one."""
    code = (code or "").upper()
    state = (state or "").upper()
    if code == "PAYMENT_SUCCESS" or state == "COMPLETED":
        return SUCCESS
    if code in ("PAYMENT_ERROR", "PAYMENT_DECLINED", "TIMED_OUT", "TRANSACTION_NOT_FOUND_FAILED") \
            or state in ("FAILED", "EXPIRED"):
        return FAILED
    return PENDING


def _result(status, merchant_txn_id=None, provider_txn_id=None, amount=None,
            instrument_type=None, code=None, merchant_id=None, raw=None) -> Dict[str, Any]:
    return {
        "status": status,
        "code": code,
        "merchant_id": merchant_id,
        "merchant_txn_id": merchant_txn_id,
        "provider_txn_id": provider_txn_id,
        "amount_paise": int(amount) if isinstance(amount, (int, float)) else None,
        "instrument_type": instrument_type or None,
        "raw": raw,
    }


def _json(resp) -> Dict[str, Any]:
    try:
        body = resp.json()
    except ValueError:
        raise PhonePeError(f"PhonePe returned non-JSON (HTTP {resp.status_code})")
    return body if isinstance(body, dict) else {"_body": body}


# ─── v1: salt-key checksum ──────────────────────────────────────────────────

def _parse_v1_txn(body: Dict[str, Any]) -> Dict[str, Any]:
    data = body.get("data") or {}
    inst = data.get("paymentInstrument") or {}
    return _result(_normalise_state(body.get("code"), data.get("state")),
                   merchant_txn_id=data.get("merchantTransactionId"),
                   provider_txn_id=data.get("transactionId"),
                   amount=data.get("amount"), instrument_type=inst.get("type"),
                   code=body.get("code"), merchant_id=data.get("merchantId"), raw=body)


class _V1SaltProvider:
    version = "v1"

    def __init__(self):
        self.env = _env_name()
        self.merchant_id = _env("PHONEPE_MERCHANT_ID")
        self.salt_key = _env("PHONEPE_SALT_KEY")
        self.salt_index = _env("PHONEPE_SALT_INDEX", "1")
        self.callback_url = _env("PHONEPE_CALLBACK_URL")
        self.base_url = (_env("PHONEPE_BASE_URL") or _V1_BASE.get(self.env, "")).rstrip("/")
        if not (self.merchant_id and self.salt_key and self.base_url):
            raise PhonePeNotConfigured("PhonePe v1 credentials are not set on the server")

    def _checksum(self, data: str) -> str:
        return hashlib.sha256((data + self.salt_key).encode()).hexdigest() + "###" + self.salt_index

    def create_qr(self, merchant_txn_id: str, amount_paise: int, merchant_user_id: str) -> Dict[str, Any]:
        payload = {
            "merchantId": self.merchant_id,
            "merchantTransactionId": merchant_txn_id,
            "merchantUserId": merchant_user_id,
            "amount": int(amount_paise),
            "callbackUrl": self.callback_url,
            # UPI_QR only: plain bank-account UPI, the 0% MDR instrument.
            "paymentInstrument": {"type": "UPI_QR"},
        }
        b64 = base64.b64encode(json.dumps(payload).encode()).decode()
        path = "/pg/v1/pay"
        try:
            r = requests.post(self.base_url + path, json={"request": b64}, timeout=HTTP_TIMEOUT_S,
                              headers={"Content-Type": "application/json", "X-VERIFY": self._checksum(b64 + path)})
        except requests.RequestException as e:
            raise PhonePeError(f"PhonePe pay call failed: {e}")
        body = _json(r)
        if not body.get("success"):
            raise PhonePeError(f"PhonePe rejected the QR request: {body.get('code')} {body.get('message') or ''}".strip())
        inst = (body.get("data") or {}).get("instrumentResponse") or {}
        qr_data = inst.get("qrData") or inst.get("intentUrl")
        if not qr_data:
            raise PhonePeError("PhonePe returned no QR data")
        return {"qr_data": qr_data, "raw": body}

    def check_status(self, merchant_txn_id: str) -> Dict[str, Any]:
        path = f"/pg/v1/status/{self.merchant_id}/{merchant_txn_id}"
        try:
            r = requests.get(self.base_url + path, timeout=HTTP_TIMEOUT_S, headers={
                "Content-Type": "application/json", "X-VERIFY": self._checksum(path),
                "X-MERCHANT-ID": self.merchant_id})
        except requests.RequestException as e:
            raise PhonePeError(f"PhonePe status call failed: {e}")
        return _parse_v1_txn(_json(r))

    def parse_webhook(self, body: Dict[str, Any], headers: Dict[str, str]) -> Optional[Dict[str, Any]]:
        """v1 callback: {"response": base64} signed in X-VERIFY. Constant-time
        compare so the check can't be probed byte by byte."""
        response_b64 = body.get("response") if isinstance(body, dict) else None
        x_verify = headers.get("x-verify") or ""
        if not response_b64 or not x_verify:
            return None
        if not hmac.compare_digest(self._checksum(response_b64).encode(), x_verify.strip().encode()):
            return None
        try:
            decoded = json.loads(base64.b64decode(response_b64).decode())
        except (ValueError, UnicodeDecodeError):
            return None
        res = _parse_v1_txn(decoded)
        if res.get("merchant_id") and res["merchant_id"] != self.merchant_id:
            return None
        return res


# ─── v2: OAuth ──────────────────────────────────────────────────────────────

def _v2_pay_mode() -> str:
    m = _env("PHONEPE_V2_PAY_MODE").lower()
    if m in ("checkout", "upi_qr"):
        return m
    return "checkout" if _env_name() == "sandbox" else "upi_qr"


_token_lock = threading.Lock()
_token_cache: Dict[str, Any] = {"token": None, "expires_at": 0.0, "key": None}


def _find_str(node: Any, keys) -> Optional[str]:
    """First non-empty string under any of `keys`, searched depth-first —
    tolerant of PhonePe nesting the QR / link one level deeper than expected."""
    if isinstance(node, dict):
        for k in keys:
            v = node.get(k)
            if isinstance(v, str) and v:
                return v
        for v in node.values():
            found = _find_str(v, keys)
            if found:
                return found
    elif isinstance(node, list):
        for v in node:
            found = _find_str(v, keys)
            if found:
                return found
    return None


def _parse_v2_order(body: Dict[str, Any], merchant_txn_id: Optional[str] = None) -> Dict[str, Any]:
    """Order status / webhook payload → normalised result. Status responses
    are the order itself; webhooks wrap it in `payload`."""
    order = body.get("payload") if isinstance(body.get("payload"), dict) else body
    details = order.get("paymentDetails") if isinstance(order.get("paymentDetails"), list) else []
    # The attempt that decided the order (last completed one, else the last).
    attempt = next((d for d in reversed(details) if (d.get("state") or "").upper() == "COMPLETED"),
                   details[-1] if details else {})
    mode = attempt.get("paymentMode")
    if isinstance(mode, dict):
        mode = mode.get("type")
    return _result(_normalise_state(None, order.get("state")),
                   merchant_txn_id=order.get("merchantOrderId") or merchant_txn_id,
                   provider_txn_id=attempt.get("transactionId") or order.get("orderId"),
                   amount=order.get("amount"), instrument_type=mode, raw=body)


class _V2OAuthProvider:
    version = "v2"

    def __init__(self):
        self.env = _env_name()
        self.client_id = _env("PHONEPE_CLIENT_ID")
        self.client_secret = _env("PHONEPE_CLIENT_SECRET")
        self.client_version = _env("PHONEPE_CLIENT_VERSION", "1")
        self.merchant_id = _env("PHONEPE_MERCHANT_ID")
        self.base_url = (_env("PHONEPE_BASE_URL") or _V2_BASE.get(self.env, "")).rstrip("/")
        self.auth_url = _env("PHONEPE_AUTH_URL") or _V2_AUTH.get(self.env, "")
        self.pay_mode = _v2_pay_mode()
        self.expire_after = int(_env("PHONEPE_ORDER_EXPIRE_SECONDS", "900") or 900)
        self.webhook_user = _env("PHONEPE_WEBHOOK_USERNAME")
        self.webhook_pass = _env("PHONEPE_WEBHOOK_PASSWORD")
        if not (self.client_id and self.client_secret and self.base_url and self.auth_url):
            raise PhonePeNotConfigured("PhonePe v2 (OAuth) credentials are not set on the server")

    # Token: fetched with client credentials, cached in memory until 60s
    # before it expires, shared across threads. A 401 forces one refresh.
    def _token(self, force: bool = False) -> str:
        key = (self.auth_url, self.client_id, self.client_version)
        with _token_lock:
            c = _token_cache
            if not force and c["token"] and c["key"] == key and time.time() < c["expires_at"] - 60:
                return c["token"]
            try:
                r = requests.post(self.auth_url, timeout=HTTP_TIMEOUT_S,
                                  headers={"Content-Type": "application/x-www-form-urlencoded"},
                                  data={"client_id": self.client_id, "client_secret": self.client_secret,
                                        "client_version": self.client_version,
                                        "grant_type": "client_credentials"})
            except requests.RequestException as e:
                raise PhonePeError(f"PhonePe token call failed: {e}")
            body = _json(r)
            tok = body.get("access_token")
            if not tok:
                raise PhonePeError(f"PhonePe token refused: {body.get('code') or body.get('message') or r.status_code}")
            exp = body.get("expires_at")
            c.update(token=tok, key=key,
                     expires_at=float(exp) if isinstance(exp, (int, float)) and exp > time.time() else time.time() + 600)
            return tok

    def _call(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None):
        for attempt in (0, 1):
            headers = {"Content-Type": "application/json",
                       "Authorization": f"O-Bearer {self._token(force=attempt == 1)}"}
            if self.merchant_id:
                headers["X-MERCHANT-ID"] = self.merchant_id
            try:
                r = requests.request(method, self.base_url + path, json=payload, headers=headers,
                                     timeout=HTTP_TIMEOUT_S)
            except requests.RequestException as e:
                raise PhonePeError(f"PhonePe call {path} failed: {e}")
            if r.status_code == 401 and attempt == 0:
                continue            # token revoked/rotated early → refresh once
            return r
        return r

    def create_qr(self, merchant_txn_id: str, amount_paise: int, merchant_user_id: str) -> Dict[str, Any]:
        """Two modes:
          checkout — Standard Checkout (/checkout/v2/pay). Returns a hosted
                     payment page link; we put that link in the QR. In the
                     sandbox, that page is PhonePe's simulator (Success /
                     Failure buttons) — what we test with.
          upi_qr   — server-to-server UPI QR (/payments/v2/pay, paymentMode
                     UPI_QR). Returns real UPI QR data any UPI app scans —
                     what the counter needs live. Must be enabled on the
                     merchant account.  CONFIRM request/response fields.
        upi_qr requests UPI only. The checkout page shows whatever methods
        are enabled in the PhonePe dashboard — switch non-UPI off there; any
        non-UPI payment that still lands is flagged by main.py."""
        if self.pay_mode == "checkout":
            path = "/checkout/v2/pay"
            payload = {
                "merchantOrderId": merchant_txn_id,
                "amount": int(amount_paise),
                "expireAfter": self.expire_after,
                "paymentFlow": {
                    "type": "PG_CHECKOUT",
                    "message": "Fillcoff bill",
                    "merchantUrls": {"redirectUrl": _env("PHONEPE_REDIRECT_URL", "https://fillcoff.app/paid")},
                },
                "metaInfo": {"udf1": merchant_user_id},
            }
            keys = ("redirectUrl",)
        else:
            path = "/payments/v2/pay"
            payload = {
                "merchantOrderId": merchant_txn_id,
                "amount": int(amount_paise),
                "expireAfter": self.expire_after,
                "paymentFlow": {"type": "PG", "paymentMode": {"type": "UPI_QR"}},
                "metaInfo": {"udf1": merchant_user_id},
            }
            keys = ("qrData", "intentUrl", "redirectUrl")
        r = self._call("POST", path, payload)
        body = _json(r)
        if r.status_code >= 400:
            raise PhonePeError(f"PhonePe rejected the QR request: {body.get('code') or r.status_code} "
                               f"{body.get('message') or ''}".strip())
        qr_data = _find_str(body, keys)
        if not qr_data:
            raise PhonePeError(f"PhonePe returned no QR data ({self.pay_mode} mode)")
        return {"qr_data": qr_data, "raw": body}

    def check_status(self, merchant_txn_id: str) -> Dict[str, Any]:
        prefix = "/checkout/v2" if self.pay_mode == "checkout" else "/payments/v2"   # CONFIRM for upi_qr
        r = self._call("GET", f"{prefix}/order/{merchant_txn_id}/status?details=false")
        body = _json(r)
        if r.status_code == 404:
            return _result(PENDING, merchant_txn_id=merchant_txn_id, code="ORDER_NOT_FOUND", raw=body)
        if r.status_code >= 400:
            raise PhonePeError(f"PhonePe status error: {body.get('code') or r.status_code}")
        return _parse_v2_order(body, merchant_txn_id)

    def parse_webhook(self, body: Dict[str, Any], headers: Dict[str, str]) -> Optional[Dict[str, Any]]:
        """v2 webhook: JSON {event|type, payload:{merchantOrderId, state, …}}.
        Authenticity: when a webhook username/password is configured (set in
        the PhonePe dashboard), PhonePe sends Authorization = SHA256(user:pass)
        — anything else is rejected.  CONFIRM header format.
        Either way main.py re-asks check_status() before acting."""
        if not isinstance(body, dict) or not isinstance(body.get("payload"), dict):
            return None
        if self.webhook_user:
            expected = hashlib.sha256(f"{self.webhook_user}:{self.webhook_pass}".encode()).hexdigest()
            got = (headers.get("authorization") or "").strip()
            if got.upper().startswith("SHA256 "):
                got = got[7:].strip()
            if not hmac.compare_digest(expected.encode(), got.lower().encode()):
                return None
        res = _parse_v2_order(body)
        res["code"] = body.get("event") or body.get("type")
        return res if res.get("merchant_txn_id") else None


def get_provider():
    """The configured provider. Raises PhonePeNotConfigured when keys are missing."""
    return _V2OAuthProvider() if _version() == "v2" else _V1SaltProvider()
