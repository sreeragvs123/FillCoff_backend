"""Ed25519 signing of manifests/screens.

The server signs; the shell holds only the PUBLIC key (baked in at build time)
and rejects anything that fails verification. We sign the exact payload string
(not a re-serialised object), so no cross-language JSON canonicalisation issues:
the shell verifies `sig` over the UTF-8 bytes of `payload`, then json-decodes it.
"""
import base64
import hashlib
import json
import os
from typing import Any, Dict, Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_ENV = "SDUI_SIGNING_KEY"  # base64 of the raw 32-byte private key
_cache: Dict[str, Optional[Ed25519PrivateKey]] = {}


def canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _key() -> Optional[Ed25519PrivateKey]:
    raw = os.environ.get(_ENV, "").strip()
    if raw not in _cache:
        _cache[raw] = Ed25519PrivateKey.from_private_bytes(base64.b64decode(raw)) if raw else None
    return _cache[raw]


def check_config() -> None:
    """Called at startup. Unsigned mode is allowed for dev unless signing is required."""
    if _key() is None:
        if os.environ.get("SDUI_REQUIRE_SIGNING") == "1":
            raise RuntimeError(f"{_ENV} is not set but SDUI_REQUIRE_SIGNING=1")
        print(f"[sdui] WARNING: {_ENV} not set — responses are UNSIGNED (dev only).")


def envelope(obj: Any) -> Dict[str, Any]:
    payload = canon(obj)
    key = _key()
    sig = base64.b64encode(key.sign(payload.encode("utf-8"))).decode() if key else None
    return {"payload": payload, "sig": sig, "alg": "ed25519" if key else "none"}


def public_key_b64() -> Optional[str]:
    """Base64 raw 32-byte PUBLIC key for the configured SDUI_SIGNING_KEY (None if unset).
    This is the value the app gets via --dart-define=SDUI_PUBLIC_KEY=<value>."""
    key = _key()
    if key is None:
        return None
    pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(pub).decode()


def generate_keypair() -> Dict[str, str]:
    k = Ed25519PrivateKey.generate()
    priv = k.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                           serialization.NoEncryption())
    pub = k.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return {"private_b64": base64.b64encode(priv).decode(), "public_b64": base64.b64encode(pub).decode()}