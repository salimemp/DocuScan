"""JWT key selection with explicit rotation and immediate key revocation."""
import json
import os
import secrets

_development_key = secrets.token_urlsafe(48)


def load_keyring():
    configured = os.environ.get("JWT_KEYS_JSON", "")
    keys = json.loads(configured) if configured else {"primary": os.environ.get("JWT_SECRET", "")}
    if not configured and not keys["primary"] and os.environ.get("APP_ENV") == "development":
        keys["primary"] = _development_key
    active = os.environ.get("JWT_ACTIVE_KID", "primary")
    revoked = {value.strip() for value in os.environ.get("JWT_REVOKED_KIDS", "").split(",") if value.strip()}
    if not isinstance(keys, dict) or active not in keys or active in revoked:
        raise RuntimeError("Invalid active JWT signing key configuration")
    if any(not isinstance(k, str) or not k or not isinstance(v, str) or len(v) < 32 for k, v in keys.items()):
        raise RuntimeError("Every JWT key must contain at least 32 characters")
    return keys, active, revoked


def signing_key():
    keys, active, _ = load_keyring()
    return active, keys[active]


def verification_key(kid):
    keys, _, revoked = load_keyring()
    # Old tokens without a kid deliberately require a fresh sign-in after
    # this security release. Never try every historical/compromised key.
    if not isinstance(kid, str) or kid in revoked or kid not in keys:
        raise ValueError("Unknown or revoked JWT key")
    return keys[kid]
