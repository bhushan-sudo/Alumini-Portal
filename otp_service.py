"""
Centralised OTP verification service — shared by the Student, Alumni and Admin
registration/login modules (Python analogue of otpService.js).

Security properties:
  * Codes generated with a CSPRNG (secrets.randbelow) — 6 digits.
  * Only an HMAC-SHA256 hash of the code is ever stored (keyed with SECRET_KEY).
  * Expiry: 5 minutes (OTP_TTL_SECONDS).
  * Max 5 verification attempts per code (OTP_MAX_ATTEMPTS) — then destroyed.
  * Resend cooldown: 60 s per (email, purpose) (OTP_RESEND_COOLDOWN_SECONDS).
  * Rate limit: 3 codes per email+purpose per hour (OTP_RATE_LIMIT / _WINDOW).
  * Single active code per (email, purpose); codes are deleted on successful
    verification so they can never be reused.

Storage backend:
  * Supabase `email_otps` table when the migration has been applied
    (see sql/supabase_schema.sql), otherwise the Redis/in-memory cache.
  * Cooldown / rate-limit counters always live in the cache.
"""

import hashlib
import hmac
import logging
import os
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import database as db
from auth import SECRET_KEY
from cache import cache

logger = logging.getLogger(__name__)

# ─── Configuration (env-overridable; read at call time so tests can tweak) ───
OTP_TTL_SECONDS = int(os.environ.get("OTP_TTL_SECONDS", "300"))             # 5 minutes
OTP_MAX_ATTEMPTS = int(os.environ.get("OTP_MAX_ATTEMPTS", "5"))
OTP_RESEND_COOLDOWN_SECONDS = int(os.environ.get("OTP_RESEND_COOLDOWN_SECONDS", "60"))
OTP_RATE_LIMIT = int(os.environ.get("OTP_RATE_LIMIT", "3"))
OTP_RATE_WINDOW_SECONDS = int(os.environ.get("OTP_RATE_WINDOW_SECONDS", "3600"))

PURPOSES = ("register", "reset", "admin_create")


# ─── Code generation & hashing ──────────────────────────────────────────────

def generate_code() -> str:
    """Cryptographically secure 6-digit OTP."""
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_code(code: str) -> str:
    """HMAC-SHA256 of the code, keyed with the app secret (never store raw codes)."""
    return hmac.new(SECRET_KEY.encode("utf-8"), (code or "").strip().encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _key(email: str, purpose: str) -> str:
    return f"otp:{purpose}:{email}"


def _rate_key(email: str, purpose: str) -> str:
    return f"otprl:{purpose}:{email}"


# ─── Storage: Supabase email_otps table, else cache ─────────────────────────

def _store(email: str, purpose: str, rec: Dict[str, Any], ttl: int) -> None:
    key = _key(email, purpose)
    if db.otp_table_available():
        try:
            db.otp_replace(email, purpose, rec)
            return
        except Exception:
            logger.exception("email_otps write failed — falling back to cache storage")
    cache.set_ephemeral(key, rec, ttl=ttl)


def _load(email: str, purpose: str) -> Optional[Dict[str, Any]]:
    key = _key(email, purpose)
    if db.otp_table_available():
        try:
            row = db.otp_latest(email, purpose)
            if row is not None:
                return row
        except Exception:
            logger.exception("email_otps read failed — falling back to cache storage")
    return cache.get_ephemeral(key)


def _save_attempts(email: str, purpose: str, rec: Dict[str, Any], ttl: int) -> None:
    key = _key(email, purpose)
    if db.otp_table_available():
        try:
            db.otp_bump_attempts(email, purpose, rec.get("attempts", 0))
            return
        except Exception:
            logger.exception("email_otps attempt update failed — falling back to cache")
    cache.set_ephemeral(key, rec, ttl=ttl)


def _delete(email: str, purpose: str) -> None:
    cache.delete_ephemeral(_key(email, purpose))
    if db.otp_table_available():
        try:
            db.otp_delete(email, purpose)
        except Exception:
            logger.exception("email_otps delete failed")


# ─── Public API ─────────────────────────────────────────────────────────────

def issue(email: str, purpose: str, context: Optional[Dict[str, Any]] = None,
          user_id: Optional[int] = None) -> Tuple[Optional[str], Optional[str]]:
    """Creates and stores a fresh OTP for (email, purpose).

    Returns (code, None) on success — the caller emails the code.
    Returns (None, error_message) on cooldown / rate-limit / bad purpose.
    Passing context=None on a resend keeps the previous record's context
    (so a "resend" refreshes the code without losing registration data).
    """
    email = (email or "").strip().lower()
    if purpose not in PURPOSES:
        return None, "Invalid OTP purpose."

    now = int(time.time())

    # ── Resend cooldown + hourly rate limit (cache-backed) ──
    rl = cache.get_ephemeral(_rate_key(email, purpose)) or {}
    last_sent = int(rl.get("last_sent", 0))
    window_start = int(rl.get("window_start", now))
    sends = int(rl.get("sends", 0))

    if now - last_sent < OTP_RESEND_COOLDOWN_SECONDS:
        wait = OTP_RESEND_COOLDOWN_SECONDS - (now - last_sent)
        return None, f"Please wait {wait} seconds before requesting a new code."
    if now - window_start > OTP_RATE_WINDOW_SECONDS:
        window_start, sends = now, 0
    if sends >= OTP_RATE_LIMIT:
        return None, "Too many codes requested for this address. Please try again later."

    # ── Existing record: carry context over on resends, else require fresh context ──
    existing = _load(email, purpose)
    live = existing and int(existing.get("expires", 0)) > now and not existing.get("used")
    if context is None:
        if live and existing.get("context") is not None:
            context = existing.get("context")
            if user_id is None:
                user_id = existing.get("user_id")
        else:
            return None, "The previous code has expired. Please start over."

    code = generate_code()
    rec = {
        "code_hash": hash_code(code),
        "attempts": 0,
        "created": now,
        "expires": now + OTP_TTL_SECONDS,
        "context": context or {},
        "user_id": user_id,
    }
    # Replacing the previous row/record = only one active code per (email, purpose)
    _store(email, purpose, rec, ttl=OTP_TTL_SECONDS)

    cache.set_ephemeral(_rate_key(email, purpose), {
        "sends": sends + 1, "window_start": window_start, "last_sent": now,
    }, ttl=OTP_RATE_WINDOW_SECONDS)

    logger.info("OTP issued purpose=%s email=%s ttl=%ss", purpose, email, OTP_TTL_SECONDS)
    return code, None


def verify(email: str, purpose: str, code: str) -> Tuple[bool, str, Dict[str, Any]]:
    """Verifies an OTP. Returns (ok, reason, data).

    reason: "ok" | "expired" | "locked" | "incorrect"
    data always carries the stored registration/reset context; on failure it
    also carries attempts_left. Successful verification consumes the code
    (single-use — prevents reuse).
    """
    email = (email or "").strip().lower()
    now = int(time.time())

    rec = _load(email, purpose)
    if not rec or rec.get("used"):
        return False, "expired", {"context": {}}
    if int(rec.get("expires", 0)) <= now:
        _delete(email, purpose)
        return False, "expired", {"context": {}}
    if int(rec.get("attempts", 0)) >= OTP_MAX_ATTEMPTS:
        _delete(email, purpose)
        return False, "locked", {"context": rec.get("context") or {}}

    if not hmac.compare_digest(hash_code(code or ""), rec.get("code_hash", "")):
        rec["attempts"] = int(rec.get("attempts", 0)) + 1
        remaining = OTP_MAX_ATTEMPTS - rec["attempts"]
        ttl = max(1, int(rec.get("expires", now)) - now)
        if remaining <= 0:
            _delete(email, purpose)
            return False, "locked", {"context": rec.get("context") or {}, "attempts_left": 0}
        _save_attempts(email, purpose, rec, ttl)
        return False, "incorrect", {"context": rec.get("context") or {},
                                   "attempts_left": remaining}

    # Success → consume the code so it can never be reused
    _delete(email, purpose)
    return True, "ok", {"context": rec.get("context") or {}}


def peek_context(email: str, purpose: str) -> Dict[str, Any]:
    """Returns the live record's context (e.g. name/role for prefills after a resend)."""
    rec = _load((email or "").strip().lower(), purpose)
    return (rec or {}).get("context") or {}


def reason_message(reason: str, data: Dict[str, Any], kind: str = "verification") -> str:
    """Human-friendly error text for a failed verify()."""
    left = int((data or {}).get("attempts_left", 0))
    if reason == "expired":
        if kind == "reset":
            return "Invalid or expired reset code. Please request a new one."
        if kind == "admin":
            return "Verification code expired. Ask the administrator to send a new one."
        return "Verification code expired. Please register again."
    if reason == "locked":
        return "Too many invalid attempts. Please request a new code."
    if kind == "reset":
        return f"Incorrect reset code. Please try again. ({left} attempt(s) left)"
    if kind == "admin":
        return f"Incorrect verification code. ({left} attempt(s) left)"
    return f"Incorrect verification code. Please try again. ({left} attempt(s) left)"
