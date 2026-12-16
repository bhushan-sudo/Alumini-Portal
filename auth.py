import hashlib
import hmac
import secrets
import json
import base64
import time
import os
from typing import Optional, Dict, Any
from dotenv import load_dotenv

try:
    import bcrypt as _bcrypt
except ImportError:  # pragma: no cover - bcrypt preferred, PBKDF2 kept as fallback
    _bcrypt = None

load_dotenv()

SECRET_KEY = os.environ.get("SECRET_KEY", "alumini-networking-portal-super-secret-key-change-in-prod")

def hash_password(password: str) -> str:
    """Hashes a password using bcrypt (preferred) or PBKDF2-SHA256 as fallback."""
    if _bcrypt is not None:
        return _bcrypt.hashpw(password.encode("utf-8"), _bcrypt.gensalt(12)).decode("utf-8")
    salt = secrets.token_hex(16)
    key = hashlib.pbkdf2_hmac(
        'sha256',
        password.encode('utf-8'),
        salt.encode('utf-8'),
        100000
    )
    return f"{salt}${key.hex()}"

def verify_password(stored_password_hash: str, provided_password: str) -> bool:
    """Verifies a stored password hash (bcrypt or legacy PBKDF2) against a password."""
    if not stored_password_hash:
        return False
    if stored_password_hash.startswith("$2"):
        if _bcrypt is None:
            return False
        try:
            return _bcrypt.checkpw(provided_password.encode("utf-8"), stored_password_hash.encode("utf-8"))
        except Exception:
            return False
    try:
        if '$' not in stored_password_hash:
            return False
        salt, expected_hash = stored_password_hash.split('$', 1)
        test_hash = hashlib.pbkdf2_hmac(
            'sha256',
            provided_password.encode('utf-8'),
            salt.encode('utf-8'),
            100000
        ).hex()
        return hmac.compare_digest(expected_hash, test_hash)
    except Exception:
        return False

def needs_rehash(stored_password_hash: str) -> bool:
    """True when a legacy (pre-bcrypt) hash should be upgraded on next successful login."""
    return bool(_bcrypt) and bool(stored_password_hash) and not stored_password_hash.startswith("$2")

def create_session_token(user_id: int, role: str, email: str) -> str:
    """Creates a signed session token storing user identity and role."""
    payload = {
        "uid": user_id,
        "role": role,
        "email": email,
        "exp": int(time.time()) + (24 * 3600 * 7) # 7 days
    }
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode('utf-8')).decode('utf-8').rstrip('=')
    signature = hmac.new(
        SECRET_KEY.encode('utf-8'),
        payload_b64.encode('utf-8'),
        hashlib.sha256
    ).hexdigest()
    return f"{payload_b64}.{signature}"

def decode_session_token(token: str) -> Optional[Dict[str, Any]]:
    """Decodes and validates the session token signature and expiration."""
    if not token or '.' not in token:
        return None
    try:
        payload_b64, signature = token.split('.', 1)
        expected_sig = hmac.new(
            SECRET_KEY.encode('utf-8'),
            payload_b64.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()
        
        if not hmac.compare_digest(signature, expected_sig):
            return None
        
        # Add padding back if necessary
        padded = payload_b64 + '=' * (-len(payload_b64) % 4)
        payload_json = base64.urlsafe_b64decode(padded.encode('utf-8')).decode('utf-8')
        payload = json.loads(payload_json)
        
        if payload.get("exp", 0) < int(time.time()):
            return None
            
        return payload
    except Exception:
        return None
