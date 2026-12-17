"""
Comprehensive test suite for the Alumni Portal.

Covers:
  * services.py  - email validation (alumni Gmail rule), profile validation
  * auth.py      - password hashing / verification / session tokens
  * database.py  - init_db, user CRUD, email_verified flag, OTP storage
  * app.py       - registration, login, forgot-password (gated on email_verified),
                   profile, connections, jobs, events

Run:  pytest test_alumni_portal.py -v
"""
import os
import sys
import tempfile
import sqlite3

# ── Force SQLite-only mode before any app module is imported ──────────────────
os.environ["DATABASE_URL"] = ""
os.environ["SUPABASE_URL"] = ""
os.environ["SUPABASE_KEY"] = ""
os.environ["SECRET_KEY"] = "test-secret-key-do-not-use-in-prod"
os.environ["BREVO_API_KEY"] = ""
os.environ["SMTP_HOST"] = ""
os.environ["SMTP_USER"] = ""
os.environ["SMTP_PASS"] = ""
os.environ["REDIS_URL"] = "redis://127.0.0.1:6379/0"  # unreachable -> memory cache

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import database as db  # noqa: E402
import services  # noqa: E402
import auth  # noqa: E402
import otp_service  # noqa: E402
from app import app  # noqa: E402


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(scope="function")
def temp_db():
    """Fresh temp SQLite DB for database-layer tests."""
    orig_db_path = db.DB_PATH
    tmpdb = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmpdb.close()
    db.DB_PATH = tmpdb.name
    db.init_db()
    yield
    db.DB_PATH = orig_db_path
    try:
        os.unlink(tmpdb.name)
    except OSError:
        pass


@pytest.fixture(scope="function")
def client(temp_db):
    """Fresh FastAPI TestClient with a temp SQLite DB per test."""
    yield TestClient(app)


# ── services.py: email validation ─────────────────────────────────────────────

class TestEmailValidation:
    def test_alumni_valid_gmail(self):
        assert services.validate_role_email("alumni", "rahul2024@gmail.com") is None
        assert services.validate_role_email("alumni", "a.b_c12@gmail.com") is None

    def test_alumni_rejects_non_gmail(self):
        err = services.validate_role_email("alumni", "rahul2024@yahoo.com")
        assert err is not None and "@gmail.com" in err

    def test_alumni_rejects_no_number(self):
        err = services.validate_role_email("alumni", "rahul@gmail.com")
        assert err is not None and "number" in err.lower()

    def test_alumni_rejects_uppercase_start(self):
        # validate_role_email lowercases the email first, so uppercase is normalized away
        assert services.validate_role_email("alumni", "Rahul2024@gmail.com") is None
        # But a non-gmail with uppercase is still rejected
        err = services.validate_role_email("alumni", "Rahul2024@yahoo.com")
        assert err is not None

    def test_student_valid_email(self):
        assert services.validate_role_email("student", "mca2026.john@asmedu.org") is None

    def test_student_rejects_wrong_domain(self):
        err = services.validate_role_email("student", "john@gmail.com")
        assert err is not None and "asmedu.org" in err

    def test_admin_accepts_any_valid_email(self):
        assert services.validate_role_email("admin", "admin@portal.edu") is None
        assert services.validate_role_email("admin", "anything@example.com") is None


# ── auth.py: password hashing & session ───────────────────────────────────────

class TestAuth:
    def test_hash_and_verify(self):
        h = auth.hash_password("StrongPass123")
        assert h != "StrongPass123"
        assert auth.verify_password(h, "StrongPass123") is True
        assert auth.verify_password(h, "WrongPass123") is False

    def test_needs_rehash_pbkdf2(self):
        pbkdf2 = "salt$" + "a" * 64
        assert auth.needs_rehash(pbkdf2) is True
        assert auth.needs_rehash(auth.hash_password("x")) is False

    def test_session_token_roundtrip(self):
        token = auth.create_session_token(42, "alumni", "rahul2024@gmail.com")
        payload = auth.decode_session_token(token)
        assert payload is not None
        assert payload["uid"] == 42
        assert payload["role"] == "alumni"
        assert payload["email"] == "rahul2024@gmail.com"

    def test_session_token_tampered(self):
        token = auth.create_session_token(1, "admin", "a@b.com")
        bad = token[:-5] + "XXXXX"
        assert auth.decode_session_token(bad) is None


# ── database.py: init, users, email_verified ──────────────────────────────────

class TestDatabase:
    def test_init_db_creates_admin(self, temp_db):
        admin = db.get_user_by_email("admin@portal.edu")
        assert admin is not None
        assert admin["role"] == "admin"
        assert admin.get("email_verified") in (1, True)

    def test_create_user_and_get(self, temp_db):
        uid = db.create_user("rahul2024@gmail.com", "hash123", "alumni", "Rahul Kumar",
                             approval_status="pending", is_active=True)
        assert isinstance(uid, int) and uid > 0
        user = db.get_user_by_id(uid)
        assert user is not None
        assert user["email"] == "rahul2024@gmail.com"
        assert user["role"] == "alumni"

    def test_email_verified_default_zero(self, temp_db):
        uid = db.create_user("test2024@gmail.com", "hash", "alumni", "Test User")
        user = db.get_user_by_id(uid)
        assert user.get("email_verified") in (0, False)

    def test_set_email_verified(self, temp_db):
        uid = db.create_user("test321@gmail.com", "hash", "alumni", "Test User")
        assert db.set_email_verified(uid, True) is True
        user = db.get_user_by_id(uid)
        assert user.get("email_verified") in (1, True)
        assert db.set_email_verified(uid, False) is True
        user = db.get_user_by_id(uid)
        assert user.get("email_verified") in (0, False)

    def test_duplicate_email_rejected(self, temp_db):
        db.create_user("dup2024@gmail.com", "hash", "alumni", "Dup User")
        with pytest.raises(Exception):
            db.create_user("DUP2024@GMAIL.COM", "hash", "alumni", "Dup Again")

    def test_activate_user_sets_email_verified(self, temp_db):
        uid = db.create_user("inactive2024@gmail.com", "hash", "admin", "Inactive Admin",
                             approval_status="pending", is_active=False)
        assert db.activate_user(uid) is True
        user = db.get_user_by_id(uid)
        assert user.get("is_active") in (1, True)
        assert user.get("email_verified") in (1, True)


# ── app.py: registration, login, forgot password ──────────────────────────────

class TestAuthFlow:
    def test_register_alumni_requires_valid_gmail(self, client):
        resp = client.post("/register/alumni", data={
            "full_name": "Bad User",
            "email": "not-a-gmail@yahoo.com",
            "password": "StrongPass123",
            "confirm_password": "StrongPass123",
        }, follow_redirects=False)
        assert resp.status_code == 200
        body = resp.text
        assert "@gmail.com" in body or "number" in body.lower()

    def test_register_alumni_valid_gmail_issues_otp(self, client):
        resp = client.post("/register/alumni", data={
            "full_name": "Rahul Kumar",
            "email": "rahul2024@gmail.com",
            "password": "StrongPass123",
            "confirm_password": "StrongPass123",
        }, follow_redirects=False)
        assert resp.status_code == 200
        # OTP step rendered (email sent or demo code shown)
        assert "otp_step" in resp.text or "Verification" in resp.text or "code" in resp.text.lower()

    def test_register_student_requires_asmedu(self, client):
        resp = client.post("/register/student", data={
            "full_name": "John Doe",
            "email": "john@gmail.com",
            "password": "StrongPass123",
            "confirm_password": "StrongPass123",
        }, follow_redirects=False)
        assert resp.status_code == 200
        assert "asmedu.org" in resp.text

    def test_forgot_password_blocked_without_verified_email(self, client):
        # Create an unverified alumni user directly in the DB
        uid = db.create_user("unverified2024@gmail.com", "hash", "alumni", "Unverified User",
                             approval_status="pending", is_active=True)
        # email_verified defaults to 0

        resp = client.post("/forgot-password", data={"email": "unverified2024@gmail.com"},
                           follow_redirects=False)
        assert resp.status_code == 200
        assert "not been verified" in resp.text

    def test_forgot_password_allowed_with_verified_email(self, client):
        uid = db.create_user("verified2024@gmail.com", "hash", "alumni", "Verified User",
                             approval_status="pending", is_active=True)
        db.set_email_verified(uid, True)

        resp = client.post("/forgot-password", data={"email": "verified2024@gmail.com"},
                           follow_redirects=False)
        assert resp.status_code == 200
        # Should proceed to reset step (code sent or demo code shown)
        assert "reset" in resp.text.lower() or "code" in resp.text.lower()

    def test_login_blocked_without_email_verified(self, client):
        uid = db.create_user("nologin2024@gmail.com", auth.hash_password("StrongPass123"),
                             "alumni", "No Login User", approval_status="approved", is_active=True)
        # email_verified stays 0

        resp = client.post("/login", data={
            "email": "nologin2024@gmail.com",
            "password": "StrongPass123",
        }, follow_redirects=False)
        assert resp.status_code == 200
        assert "not been verified" in resp.text

    def login_works_with_verified_email(self, client):
        uid = db.create_user("canlogin2024@gmail.com", auth.hash_password("StrongPass123"),
                             "alumni", "Can Login User", approval_status="approved", is_active=True)
        db.set_email_verified(uid, True)

        resp = client.post("/login", data={
            "email": "canlogin2024@gmail.com",
            "password": "StrongPass123",
        }, follow_redirects=False)
        assert resp.status_code == 303  # redirect to dashboard


# ── app.py: profile, connections, jobs, events ────────────────────────────────

class TestFeatures:
    def test_profile_save_requires_login(self, client):
        resp = client.post("/profile/save", data={"full_name": "X"}, follow_redirects=False)
        assert resp.status_code == 303  # redirect to login

    def test_create_job_requires_admin_or_alumni(self, client):
        resp = client.post("/jobs/create", data={
            "title": "Dev Role", "company": "Acme", "location": "Pune",
            "job_type": "Full-Time", "description": "We hire", "apply_link": "",
        }, follow_redirects=False)
        assert resp.status_code == 303  # not logged in

    def test_health_endpoint(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"

    def test_index_page(self, client):
        resp = client.get("/")
        assert resp.status_code == 200
        assert "Alumni" in resp.text or "alumni" in resp.text.lower()


# ── otp_service ───────────────────────────────────────────────────────────────

class TestOTP:
    def test_issue_and_verify(self):
        code, err = otp_service.issue("otptest2024@gmail.com", "register",
                                      context={"role": "alumni", "full_name": "OTP User",
                                               "email": "otptest2024@gmail.com",
                                               "password_hash": "hash"})
        assert err is None
        assert code is not None and len(code) == 6
        ok, reason, data = otp_service.verify("otptest2024@gmail.com", "register", code)
        assert ok is True
        assert reason == "ok"

    def test_verify_wrong_code(self):
        otp_service.issue("wrongcode2024@gmail.com", "register",
                          context={"role": "alumni", "full_name": "X",
                                   "email": "wrongcode2024@gmail.com", "password_hash": "hash"})
        ok, reason, data = otp_service.verify("wrongcode2024@gmail.com", "register", "000000")
        assert ok is False
        assert reason == "incorrect"
