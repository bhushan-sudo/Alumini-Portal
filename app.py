import asyncio
from fastapi import FastAPI, Request, Form, Cookie, UploadFile, File, HTTPException, Body
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse, Response, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Optional
import logging
import os
import secrets
import shutil
import tempfile
import database as db
import services
import otp_service
from auth import hash_password, verify_password, create_session_token, decode_session_token, needs_rehash
from cache import cache

# ─── App Init ───────────────────────────────────────────────────────────────
app = FastAPI(title="Alumni Tracking & Networking Portal")
app.add_middleware(GZipMiddleware, minimum_size=500)
logger = logging.getLogger(__name__)


# ─── Cache invalidation & static asset headers ──────────────────────────────
@app.middleware("http")
async def cache_invalidation_middleware(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        cache.bump()
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "public, max-age=3600")
    return response


@app.get("/health")
async def health():
    """Health probe used by uptime monitors / load balancers."""
    return {"status": "ok", "cache": cache.backend, "time": datetime.now(timezone.utc).isoformat()}

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IS_WRITABLE = os.access(BASE_DIR, os.W_OK) and not os.environ.get("VERCEL")
UPLOADS_DIR = os.path.join(BASE_DIR, "uploads") if IS_WRITABLE else os.path.join(tempfile.gettempdir(), "uploads")

# Ensure writable upload directory exists BEFORE mounting as static
os.makedirs(os.path.join(UPLOADS_DIR, "avatars"), exist_ok=True)

if os.path.isdir(os.path.join(BASE_DIR, "static")):
    app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
app.mount("/uploads", StaticFiles(directory=UPLOADS_DIR), name="uploads")

templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))

# Initialize DB safely (prevents opaque 500 FUNCTION_INVOCATION_FAILED on serverless)
DB_INIT_ERROR = None
try:
    db.init_db()
except Exception as exc:
    DB_INIT_ERROR = str(exc)

# ─── Auth Helpers ────────────────────────────────────────────────────────────

ROLE_TITLES = {
    "admin":   "Admin [HOD]",
    "alumni":  "Placed Student [Alumni]",
    "student": "Fresher Student",
}


def enrich_connections_with_messages(connections: list, summaries: dict) -> list:
    """Attaches latest message snippet and message count to each accepted connection."""
    enriched = []
    for conn in connections:
        s = summaries.get(conn["peer_id"], {})
        enriched.append({
            **conn,
            "message_count": s.get("message_count", 0),
            "last_message": s.get("last_message", ""),
            "last_message_at": s.get("last_message_at", ""),
            "last_sender_id": s.get("last_sender_id"),
        })
    return enriched


def attach_event_qrs(events: list, viewer_role: str) -> list:
    """Attaches generated QR data URIs for offline events and personal check-in passes."""
    out = []
    for ev in events:
        item = dict(ev)
        if item.get("event_mode") == "Offline":
            if viewer_role == "admin":
                item["alumni_qr_uri"] = services.generate_qr_data_uri(item["alumni_event_code"])
                item["student_qr_uri"] = services.generate_qr_data_uri(item["student_event_code"])
            else:
                role_code = item["alumni_event_code"] if viewer_role == "alumni" else item["student_event_code"]
                item["role_qr_uri"] = services.generate_qr_data_uri(role_code)
            if item.get("my_checkin_code"):
                item["my_qr_uri"] = services.generate_qr_data_uri(item["my_checkin_code"])
        out.append(item)
    return out


def apply_alumni_privacy(viewer_role: str, connected_peer_ids: set, alumni_list: list) -> list:
    """Masks alumni contact details according to their privacy_level for non-admin viewers."""
    if viewer_role == "admin":
        return alumni_list
    out = []
    for a in alumni_list:
        priv = a.get("privacy_level") or "public"
        can_view_contact = (
            priv == "public"
            or (priv == "alumni_admin" and viewer_role == "alumni")
            or (priv == "mentors" and a["user_id"] in connected_peer_ids)
        )
        if can_view_contact:
            out.append(a)
        else:
            out.append({
                **a,
                "email": "Hidden by privacy settings",
                "phone": None,
                "linkedin_url": None,
            })
    return out


def build_career_path_stats(alumni_list: list, department: Optional[str] = None) -> dict:
    """Aggregates career paths for graduates matching optional department."""
    filtered = [a for a in alumni_list if not department or (a.get("department") or "").lower() == department.lower()]
    if not filtered:
        filtered = alumni_list
    companies = Counter(a["company"] for a in filtered if a.get("company")).most_common(5)
    roles = Counter(a["designation"] for a in filtered if a.get("designation")).most_common(5)
    cities = Counter(a["city"] for a in filtered if a.get("city")).most_common(5)
    industries = Counter(a["industry"] for a in filtered if a.get("industry")).most_common(5)
    exps = [a["experience_years"] for a in filtered if isinstance(a.get("experience_years"), int)]
    avg_exp = round(sum(exps) / len(exps), 1) if exps else 0
    return {
        "total_graduates": len(filtered),
        "avg_experience": avg_exp,
        "top_companies": companies,
        "top_roles": roles,
        "top_cities": cities,
        "top_industries": industries,
    }


def get_session(session_token: Optional[str] = None):
    """Decodes the session token cookie and returns the cached user dict or None."""
    if not session_token:
        return None
    payload = decode_session_token(session_token)
    if not payload:
        return None
    uid = payload["uid"]
    user = cache.get_or_set(f"user:{uid}", lambda: db.get_user_by_id(uid))
    if not user or user["role"] != payload["role"]:
        return None
    return user

_PROFILE_UNSET = object()

def build_tpl_context(request: Request, user, extra: dict = None, current_user_profile=_PROFILE_UNSET):
    """Builds a base template context dict for all pages."""
    if not user:
        profile = None
    elif current_user_profile is _PROFILE_UNSET:
        profile = db.get_profile_by_user_id(user["id"])
    else:
        profile = current_user_profile
    ctx = {
        "request": request,
        "current_user": user,
        "current_user_profile": profile,
        "success_msg": request.query_params.get("success"),
        "error_msg":   request.query_params.get("error"),
        "info_msg":    request.query_params.get("info"),
    }
    if extra:
        ctx.update(extra)

    # ── Sidebar nav state (badge counts / section counts) ────────────────────
    # The notification badge only lights up for broadcasts the user has NOT
    # opened yet; the "seen" watermark lives in the browser (localStorage).
    if user:
        role = user["role"]
        if "nav_notification_ids" not in ctx:
            try:
                notifs = cache.get_or_set(
                    f"nav:notifs:{role}", lambda: db.get_notifications_for_role(role)
                )
            except Exception:
                notifs = []
            # Never badge a user for their own broadcast (admin is the sender).
            own_ids = [n["id"] for n in notifs if n.get("sender_id") != user["id"]]
            ctx["nav_notification_ids"] = own_ids
            ctx["nav_notifications_count"] = len(own_ids)
        if "nav_pending_count" not in ctx:
            try:
                ctx["nav_pending_count"] = cache.get_or_set(
                    f"nav:pending:{user['id']}",
                    lambda: len(db.get_pending_requests(user["id"])),
                )
            except Exception:
                ctx["nav_pending_count"] = 0
        if role == "admin" and "nav_admin_counts" not in ctx:
            try:
                alumni = cache.get_or_set("admin:alumni", lambda: db.get_all_profiles("alumni"))
                students = cache.get_or_set("admin:students", lambda: db.get_all_profiles("student"))
                jobs = cache.get_or_set("admin:jobs", db.get_all_jobs)
                pending_reg = sum(
                    1 for u in (alumni + students) if u.get("approval_status") == "pending"
                )
                ctx["nav_admin_counts"] = {
                    "alumni": len(alumni),
                    "students": len(students),
                    "jobs": len(jobs),
                    "approvals": pending_reg,
                }
            except Exception:
                ctx["nav_admin_counts"] = {}
    return ctx

def redirect_with_msg(url: str, msg: str, kind: str = "success"):
    """Returns a redirect response with a flash-style query param."""
    return RedirectResponse(f"{url}?{kind}={msg}", status_code=303)


def admin_accounts_redirect(msg: str, kind: str = "success"):
    return RedirectResponse(f"/dashboard/admin?{kind}={msg}#tab-admins", status_code=303)


def network_redirect(role: str, msg: str, kind: str = "success"):
    tab = "tab-requests" if role == "admin" else "tab-network"
    return RedirectResponse(f"/dashboard/{role}?{kind}={msg}#{tab}", status_code=303)


def require_auth(request: Request, role: str = None):
    """
    Returns the authenticated user dict or raises a redirect.
    If role is provided, additionally verifies role match.
    """
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user:
        raise HTTPException(status_code=302, detail="Login required",
                            headers={"Location": "/login/" + (role or "alumni")})
    if role and user["role"] != role:
        raise HTTPException(status_code=302, detail="Access denied",
                            headers={"Location": f"/?error=Access+denied.+Wrong+portal+for+your+role."})
    return user


# ─── Home Page ───────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    global DB_INIT_ERROR
    if DB_INIT_ERROR:
        try:
            await run_in_threadpool(db.init_db)
            DB_INIT_ERROR = None
        except Exception as exc:
            DB_INIT_ERROR = str(exc)

    token = request.cookies.get("session_token")
    user = await run_in_threadpool(get_session, token)
    if user:
        # Redirect already logged-in users to their dashboard
        return RedirectResponse(f"/dashboard/{user['role']}", status_code=303)

    if DB_INIT_ERROR:
        return templates.TemplateResponse("index.html", {
            "request": request,
            "current_user": None,
            "current_user_profile": None,
            "stats": {"alumni_count": 0, "student_count": 0, "jobs_count": 0, "events_count": 0},
            "recent_jobs": [],
            "recent_events": [],
            "success_msg": None,
            "error_msg": f"Database connection error: {DB_INIT_ERROR}",
        })

    all_jobs, all_events, alumni_profiles, student_profiles = await asyncio.gather(
        run_in_threadpool(db.get_all_jobs),
        run_in_threadpool(db.get_all_events),
        run_in_threadpool(db.get_all_profiles, "alumni"),
        run_in_threadpool(db.get_all_profiles, "student"),
    )
    stats = {
        "alumni_count": len(alumni_profiles),
        "student_count": len(student_profiles),
        "jobs_count": len(all_jobs),
        "events_count": len(all_events),
    }

    return templates.TemplateResponse("index.html", {
        "request": request,
        "current_user": None,
        "current_user_profile": None,
        "stats": stats,
        "recent_jobs": all_jobs[:3],
        "recent_events": all_events[:3],
        "success_msg": request.query_params.get("success"),
        "error_msg": request.query_params.get("error"),
    })


# ─── Registration ─────────────────────────────────────────────────────────────

# ─── Shared auth & verification helpers (form routes + JSON APIs) ────────────

def _is_email_verified(user: dict) -> bool:
    """Checks email_verified when the column exists; defaults to True on un-migrated Supabase tables."""
    if "email_verified" not in user:
        return True
    return bool(user.get("email_verified"))


def authenticate_user(email: str, password: str):
    """Backend login check shared by POST /login and POST /api/auth/login.
    Returns (user, None) on success or (None, error_message)."""
    user = db.get_user_by_email((email or "").strip())
    if not user:
        return None, "No account found with that email address."

    if not verify_password(user["password_hash"], password):
        return None, "Incorrect password. Please try again."

    # Transparently upgrade legacy PBKDF2 hashes to bcrypt on successful login
    if needs_rehash(user["password_hash"]):
        try:
            db.update_user_password(user["id"], hash_password(password))
        except Exception:
            logger.warning("Could not upgrade password hash for user %s", user["id"])

    # Only role-valid institutional/Gmail addresses may sign in (admins exempt)
    if user["role"] != "admin":
        email_err = services.validate_role_email(user["role"], user["email"])
        if email_err:
            return None, (
                "This account's email does not meet the current verification policy "
                "(students: mca2026.*@asmedu.org, alumni: valid @gmail.com). "
                "Please register again with a valid address.")

    # Email-ownership gate: admin accounts stay inactive until their OTP is verified
    if not user.get("is_active", True):
        if user["role"] == "admin":
            return None, ("Your admin account email is not verified. Enter the OTP sent to your "
                          "inbox at /verify-email to activate this account.")
        return None, "This account has been deactivated. Please contact the administrator."

    # Email verification gate: only verified-email accounts may sign in (non-admin)
    if user["role"] != "admin" and not _is_email_verified(user):
        return None, "Your email address has not been verified yet. Please verify your email before signing in."

    approval = user.get("approval_status", "approved")
    if approval == "pending":
        if user["role"] == "admin":
            return None, ("Your admin account email is not verified. Enter the OTP sent to your "
                          "inbox at /verify-email to activate this account.")
        return None, "Your registration is pending Admin [HOD] approval. Please wait for verification."
    if approval == "rejected":
        return None, "Your registration was declined by the Administration."

    return user, None


def send_otp_email(email: str, purpose: str, code: str, name: str = "", role: str = "") -> bool:
    """Delivers an OTP through the shared Brevo/SMTP email service. True = delivered."""
    minutes = max(1, otp_service.OTP_TTL_SECONDS // 60)
    if purpose == "reset":
        subject = "ASM Alumni Portal - Password Reset Code"
        body = (f"Hello {name or 'there'},\n\nYour 6-digit password reset code is: {code}\n"
                f"Valid for {minutes} minutes.\n\n"
                f"If you did not request this, ignore this email.")
    elif purpose == "admin_create":
        subject = "ASM Alumni Portal - Admin Account Verification Code"
        body = (f"Hello {name or 'Administrator'},\n\nYour admin account email verification code is: {code}\n"
                f"Valid for {minutes} minutes. Enter it at /verify-email to activate the account.\n\n"
                f"If you did not expect an admin account, ignore this email.")
    else:
        subject = f"ASM Alumni Portal - {ROLE_TITLES.get(role, 'Account')} Registration Code"
        body = (f"Hello {name or 'there'},\n\nYour registration verification code is: {code}\n\n"
                f"This code expires in {minutes} minutes. If you did not request this, ignore this email.")
    return services.send_email_notification(email, subject, body)


def begin_registration(role: str, full_name: str, email: str, password: str, confirm_password: str):
    """Validation + duplicate check + OTP issue + email. Shared by
    POST /register/{role} (web) and POST /api/student|alumni/register (JSON).
    Returns (error, info); info = {email, delivered, demo_code}."""
    validation_err = services.validate_registration_input(role, full_name, email, password, confirm_password)
    if validation_err:
        return validation_err, None
    if db.get_user_by_email(email):
        return "An account with this email already exists. Please login instead.", None

    clean_email = email.strip().lower()
    code, err = otp_service.issue(clean_email, "register", context={
        "role": role,
        "full_name": full_name.strip(),
        "email": clean_email,
        "password_hash": hash_password(password),
    })
    if err:
        return err, None

    delivered = send_otp_email(clean_email, "register", code, name=full_name.strip(), role=role)
    logger.info("Registration OTP for %s (email_sent=%s)", clean_email, delivered)
    return None, {"email": clean_email, "delivered": delivered,
                  "demo_code": None if delivered else code}


def complete_registration(context: dict):
    """Creates the account after successful OTP verification. Shared by
    POST /register/{role}/verify (web) and POST /api/email/verify-otp (JSON).
    Returns (error, user_id)."""
    try:
        user_id = db.create_user(context["email"], context["password_hash"], context["role"],
                                 context["full_name"], approval_status="pending")
        db.upsert_profile(user_id, {})
        db.set_email_verified(user_id, True)
        db.log_audit(user_id, "REGISTER_OTP_VERIFIED",
                     f"{context['role']} registration verified via email OTP")
    except Exception as e:
        logger.exception("Could not create account after OTP verification")
        return f"Registration failed. ({str(e)[:60]})", None
    return None, user_id


def render_otp_step(request: Request, role: str, full_name: str, otp_email: str,
                    delivered: bool, demo_code: Optional[str], error: Optional[str] = None):
    """Renders the OTP entry step of the registration page."""
    return templates.TemplateResponse("register.html", {
        "request": request, "role": role,
        "role_title": ROLE_TITLES[role],
        "current_user": None, "current_user_profile": None,
        "prefill_name": full_name, "prefill_email": otp_email,
        "error": error,
        "otp_step": True, "otp_email": otp_email, "otp_sent": delivered,
        "demo_otp": demo_code,
    })


@app.get("/register/{role}", response_class=HTMLResponse)
def register_page(request: Request, role: str):
    if role not in ROLE_TITLES:
        return RedirectResponse("/?error=Invalid+role", status_code=303)
    token = request.cookies.get("session_token")
    user = get_session(token)
    if role == "admin":
        if not user or user["role"] != "admin":
            return RedirectResponse("/login?error=Admin+accounts+can+only+be+created+from+the+admin+dashboard.", status_code=303)
        return RedirectResponse("/dashboard/admin#tab-admins", status_code=303)
    return templates.TemplateResponse("register.html", {
        "request": request,
        "role": role,
        "role_title": ROLE_TITLES[role],
        "current_user": user,
        "current_user_profile": None,
        "prefill_name": "",
        "prefill_email": "",
        "error": None
    })

@app.post("/register/{role}", response_class=HTMLResponse)
def register_submit(
    request: Request, role: str,
    full_name: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
):
    if role not in ROLE_TITLES:
        return RedirectResponse("/?error=Invalid+role", status_code=303)
    if role == "admin":
        return RedirectResponse("/login?error=Admin+accounts+can+only+be+created+from+the+admin+dashboard.", status_code=303)

    def render_error(msg: str):
        return templates.TemplateResponse("register.html", {
            "request": request, "role": role,
            "role_title": ROLE_TITLES[role],
            "current_user": None, "current_user_profile": None,
            "prefill_name": full_name.strip(),
            "prefill_email": email.strip(),
            "error": msg
        })

    error, info = begin_registration(role, full_name, email, password, confirm_password)
    if error:
        return render_error(error)

    return render_otp_step(request, role, full_name.strip(), info["email"],
                           info["delivered"], info["demo_code"])


@app.post("/register/{role}/verify", response_class=HTMLResponse)
def register_verify(
    request: Request, role: str,
    otp_code: str = Form(...),
    email: str = Form(...),
):
    if role not in ROLE_TITLES or role == "admin":
        return RedirectResponse("/?error=Invalid+role", status_code=303)
    clean_email = (email or "").strip().lower()

    ok, reason, data = otp_service.verify(clean_email, "register", otp_code)
    ctx = data.get("context") or {}

    def render_otp_error(msg: str):
        return render_otp_step(request, role, ctx.get("full_name", ""), clean_email,
                               True, None, error=msg)

    if not ok:
        return render_otp_error(otp_service.reason_message(reason, data))

    # OTP verified → create the account (email ownership proven)
    err, _user_id = complete_registration(ctx)
    if err:
        return render_otp_error(err)

    return redirect_with_msg("/login", "Registration+verified!+Await+Admin+approval+to+sign+in.")


@app.post("/register/{role}/resend", response_class=HTMLResponse)
def register_resend(
    request: Request, role: str,
    email: str = Form(...),
):
    """Issues a fresh registration OTP (cooldown/rate-limited by otp_service)."""
    if role not in ROLE_TITLES or role == "admin":
        return RedirectResponse("/?error=Invalid+role", status_code=303)
    clean_email = (email or "").strip().lower()

    code, err = otp_service.issue(clean_email, "register", context=None)  # keeps prior context
    if err:
        if err.startswith(("Please wait", "Too many")):
            # Still inside the cooldown → stay on the OTP step
            ctx = otp_service.peek_context(clean_email, "register")
            return render_otp_step(request, role, ctx.get("full_name", ""), clean_email,
                                   True, None, error=err)
        # Original code expired → back to the registration form
        return templates.TemplateResponse("register.html", {
            "request": request, "role": role, "role_title": ROLE_TITLES[role],
            "current_user": None, "current_user_profile": None,
            "prefill_name": "", "prefill_email": clean_email,
            "error": err,
        })

    ctx = otp_service.peek_context(clean_email, "register")
    delivered = send_otp_email(clean_email, "register", code,
                               name=ctx.get("full_name", ""), role=ctx.get("role", role))
    return render_otp_step(request, role, ctx.get("full_name", ""), clean_email,
                           delivered, None if delivered else code)


def provision_admin(full_name: str, email: str, password: str, confirm_password: str,
                    actor_id: Optional[int] = None):
    """Protected admin provisioning: creates an INACTIVE admin account and emails
    an ownership OTP to it. The account only becomes usable after the code is
    entered at /verify-email (or POST /api/email/verify-otp). Shared by the
    admin-dashboard form and POST /api/admin/create.
    Returns (error, info); info = {email, delivered, demo_code, user_id}."""
    validation_err = services.validate_registration_input("admin", full_name, email, password, confirm_password)
    if validation_err:
        return validation_err, None
    if db.get_user_by_email(email):
        return "An account with that email already exists.", None

    clean_email = email.strip().lower()
    try:
        admin_id = db.create_user(clean_email, hash_password(password), "admin", full_name,
                                  approval_status="pending", is_active=False)
        db.upsert_profile(admin_id, {})
    except Exception:
        logger.exception("Could not create admin account.")
        return "Could not create admin account. Please check the details and try again.", None

    code, err = otp_service.issue(clean_email, "admin_create",
                                  context={"user_id": admin_id}, user_id=admin_id)
    if err:
        # Roll back — an unverifiable admin account must not linger
        try:
            db.delete_user(admin_id)
        except Exception:
            logger.exception("Rollback of unverified admin %s failed", admin_id)
        return err, None

    delivered = send_otp_email(clean_email, "admin_create", code, name=full_name.strip())
    db.log_audit(actor_id or admin_id, "ADMIN_CREATED",
                 f"Created admin account {clean_email} (email_sent={delivered})")
    logger.info("Admin provisioning OTP for %s (email_sent=%s)", clean_email, delivered)
    return None, {"email": clean_email, "delivered": delivered,
                  "demo_code": None if delivered else code, "user_id": admin_id}


@app.post("/admin/users/create")
def admin_create_user(
    request: Request,
    full_name: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
):
    user = get_session(request.cookies.get("session_token"))
    if not user or user["role"] != "admin":
        return RedirectResponse("/login?error=Access+denied.", status_code=303)

    error, info = provision_admin(full_name, email, password, confirm_password, actor_id=user["id"])
    if error:
        return admin_accounts_redirect(error.replace(" ", "+"), "error")

    msg = "Admin+account+created.+Verification+code+sent+to+the+new+admin's+email+at+/verify-email."
    if not info["delivered"]:
        msg = (f"Admin+account+created.+Email+not+configured+-+share+this+code+with+the+new+admin+"
               f"at+/verify-email:+{info['demo_code']}")
    return admin_accounts_redirect(msg)


# ─── Unified Login ────────────────────────────────────────────────────────────

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if user:
        return RedirectResponse(f"/dashboard/{user['role']}", status_code=303)
    return templates.TemplateResponse("login.html", {
        "request": request,
        "current_user": None, "current_user_profile": None,
        "prefill_email": request.query_params.get("email", ""),
        "error": request.query_params.get("error"),
        "success_msg": request.query_params.get("success"),
    })

@app.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
):
    def render_error(msg: str, prefill: str = ""):
        return templates.TemplateResponse("login.html", {
            "request": request,
            "current_user": None, "current_user_profile": None,
            "prefill_email": prefill,
            "error": msg,
            "success_msg": None,
        })

    user, error = authenticate_user(email, password)
    if error:
        return render_error(error, email)

    # Auto-detect role and route to the correct dashboard
    role = user["role"]
    token = create_session_token(user["id"], role, user["email"])
    db.log_audit(user["id"], "LOGIN", f"Signed in as {role}")
    response = RedirectResponse(f"/dashboard/{role}", status_code=303)
    response.set_cookie(
        key="session_token",
        value=token,
        httponly=True,
        max_age=7 * 24 * 3600,  # 7 days
        samesite="lax"
    )
    return response


# ─── Forgot & Reset Password ──────────────────────────────────────────────────

@app.get("/forgot-password", response_class=HTMLResponse)
def forgot_password_page(request: Request):
    return templates.TemplateResponse("forgot_password.html", {
        "request": request,
        "current_user": None,
        "current_user_profile": None,
        "step": "request",
        "email": "",
        "demo_code": None,
        "error": request.query_params.get("error"),
        "success_msg": request.query_params.get("success"),
    })


@app.post("/forgot-password", response_class=HTMLResponse)
def forgot_password_submit(request: Request, email: str = Form(...)):
    clean_email = email.strip().lower()
    user = db.get_user_by_email(clean_email)
    if not user:
        return templates.TemplateResponse("forgot_password.html", {
            "request": request, "current_user": None, "current_user_profile": None,
            "step": "request", "email": clean_email, "demo_code": None,
            "error": "No registered account found with that email address.", "success_msg": None,
        })

    if not _is_email_verified(user):
        return templates.TemplateResponse("forgot_password.html", {
            "request": request, "current_user": None, "current_user_profile": None,
            "step": "request", "email": clean_email, "demo_code": None,
            "error": "Your email address has not been verified yet. Please verify your email before requesting a password reset.", "success_msg": None,
        })

    # Reset OTPs live in the centralised otp_service (5 min, hashed, rate-limited)
    code, err = otp_service.issue(clean_email, "reset",
                                  context={"user_id": user["id"]}, user_id=user["id"])
    if err:
        # Cooldown/rate-limit while a code is still active → stay on the code-entry step
        step = "reset" if err.startswith(("Please wait", "Too many")) else "request"
        return templates.TemplateResponse("forgot_password.html", {
            "request": request, "current_user": None, "current_user_profile": None,
            "step": step, "email": clean_email, "demo_code": None,
            "error": err, "success_msg": None,
        })

    sent = send_otp_email(clean_email, "reset", code, name=user["full_name"])
    db.log_audit(user["id"], "PASSWORD_RESET_REQUEST", f"Requested reset code (email_sent={sent})")
    minutes = max(1, otp_service.OTP_TTL_SECONDS // 60)
    return templates.TemplateResponse("forgot_password.html", {
        "request": request, "current_user": None, "current_user_profile": None,
        "step": "reset", "email": clean_email,
        "demo_code": None if sent else code,
        "error": None,
        "success_msg": "Reset code sent to your registered email!" if sent else f"Verification code generated below (valid {minutes} minutes).",
    })


@app.post("/reset-password", response_class=HTMLResponse)
def reset_password_submit(
    request: Request,
    email: str = Form(...),
    reset_code: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
):
    # Validate password strength cleanly using shared helper
    check_user = db.get_user_by_email(email)
    if not check_user:
        return templates.TemplateResponse("forgot_password.html", {
            "request": request, "current_user": None, "current_user_profile": None,
            "step": "reset", "email": email.strip().lower(), "demo_code": None,
            "error": "No registered account found with that email address.", "success_msg": None,
        })

    if not _is_email_verified(check_user):
        return templates.TemplateResponse("forgot_password.html", {
            "request": request, "current_user": None, "current_user_profile": None,
            "step": "reset", "email": email.strip().lower(), "demo_code": None,
            "error": "Your email address has not been verified yet. Please verify your email before resetting your password.", "success_msg": None,
        })

    val_err = services.validate_registration_input(
        check_user["role"] if check_user else "alumni",
        check_user["full_name"] if check_user else "Portal User",
        email,
        new_password,
        confirm_password,
    )
    if val_err and ("Password" in val_err or "Passwords" in val_err):
        return templates.TemplateResponse("forgot_password.html", {
            "request": request, "current_user": None, "current_user_profile": None,
            "step": "reset", "email": email.strip().lower(), "demo_code": None,
            "error": val_err, "success_msg": None,
        })

    # Consume the reset code via the centralised otp_service (single-use)
    clean_email = email.strip().lower()

    def reset_error(msg: str):
        return templates.TemplateResponse("forgot_password.html", {
            "request": request, "current_user": None, "current_user_profile": None,
            "step": "reset", "email": clean_email, "demo_code": None,
            "error": msg, "success_msg": None,
        })

    ok, reason, data = otp_service.verify(clean_email, "reset", reset_code)
    if not ok:
        return reset_error(otp_service.reason_message(reason, data, kind="reset"))

    ctx = data.get("context") or {}
    uid = ctx.get("user_id")
    if not check_user or check_user["id"] != uid:
        return reset_error("Reset code does not match this email address.")

    db.update_user_password(uid, hash_password(new_password))
    db.log_audit(uid, "PASSWORD_RESET_SUCCESS", "Password updated via reset code")
    return redirect_with_msg("/login", "Password+updated+successfully!+Please+sign+in.")


# ─── Email Ownership Verification (protected admin provisioning) ──────────────

def _render_verify_email(request: Request, email: str = "", error: Optional[str] = None,
                         success_msg: Optional[str] = None):
    return templates.TemplateResponse("verify_email.html", {
        "request": request, "current_user": None, "current_user_profile": None,
        "email": email, "error": error, "success_msg": success_msg,
    })


@app.get("/verify-email", response_class=HTMLResponse)
def verify_email_page(request: Request):
    return _render_verify_email(
        request,
        email=request.query_params.get("email", ""),
        error=request.query_params.get("error"),
        success_msg=request.query_params.get("success"),
    )


@app.post("/verify-email", response_class=HTMLResponse)
def verify_email_submit(request: Request, email: str = Form(...), otp_code: str = Form(...)):
    clean_email = (email or "").strip().lower()
    ok, reason, data = otp_service.verify(clean_email, "admin_create", otp_code)
    if not ok:
        return _render_verify_email(request, email=clean_email,
                                    error=otp_service.reason_message(reason, data, kind="admin"))

    uid = (data.get("context") or {}).get("user_id")
    if not uid:
        return _render_verify_email(request, email=clean_email,
                                    error="Verification record invalid. Ask the administrator for a new code.")
    if not db.activate_user(uid):
        return _render_verify_email(request, email=clean_email,
                                    error="Could not activate the account. Please contact the administrator.")

    db.log_audit(uid, "EMAIL_VERIFIED", "Admin account email verified via OTP")
    return redirect_with_msg("/login", "Email+verified!+You+can+now+sign+in.")


# ─── Email Verification APIs (shared by Student, Alumni & Admin modules) ──────
# POST /api/email/validate | /api/email/send-otp | /api/email/verify-otp
# POST /api/student/register | /api/alumni/register | /api/admin/create | /api/auth/login

def _json(ok: bool, status: int = 200, **extra):
    payload = {"ok": ok}
    payload.update(extra)
    return JSONResponse(status_code=status, content=payload)


def _session_admin(request: Request):
    user = get_session(request.cookies.get("session_token"))
    return user if user and user["role"] == "admin" else None


def _verify_failed(reason: str, data: dict, kind: str):
    status = {"expired": 410, "locked": 429}.get(reason, 400)
    return _json(False, status,
                 error=otp_service.reason_message(reason, data, kind=kind),
                 reason=reason,
                 attempts_left=int(data.get("attempts_left", 0)))


@app.post("/api/email/validate")
def api_email_validate(payload: dict = Body(...)):
    """Role-based email format/domain validation (shared emailValidation service)."""
    email = (payload.get("email") or "").strip().lower()
    role = (payload.get("role") or "").strip().lower()
    if role not in ROLE_TITLES:
        return _json(False, 400, error="Role must be student, alumni or admin.")
    err = services.validate_role_email(role, email)
    if err:
        return _json(False, 400, error=err, email=email, role=role)
    return _json(True, email=email, role=role)


@app.post("/api/email/send-otp")
def api_email_send_otp(request: Request, payload: dict = Body(...)):
    """Issues + emails an OTP. purpose=register (resend) | reset | admin_create."""
    email = (payload.get("email") or "").strip().lower()
    purpose = (payload.get("purpose") or "").strip().lower()
    role = (payload.get("role") or "").strip().lower()

    if purpose not in otp_service.PURPOSES:
        return _json(False, 400, error="purpose must be register, reset or admin_create.")
    if not email:
        return _json(False, 400, error="email is required.")

    ctx, uid, name, mail_role = None, None, "", role

    if purpose == "register":
        if role not in ("student", "alumni"):
            return _json(False, 400,
                         error="Public registration is only allowed for students and alumni.")
        err = services.validate_role_email(role, email)
        if err:
            return _json(False, 400, error=err)
        if db.get_user_by_email(email):
            return _json(False, 409, error="An account with this email already exists.")
        # context=None → carries the original registration context on resends
        peeked = otp_service.peek_context(email, "register")
        name, mail_role = peeked.get("full_name", ""), peeked.get("role", role)

    elif purpose == "reset":
        user = db.get_user_by_email(email)
        if not user:
            return _json(False, 404, error="No account found with that email address.")
        ctx, uid, name, mail_role = {"user_id": user["id"]}, user["id"], user["full_name"], user["role"]

    else:  # admin_create — protected: administrator session required
        if not _session_admin(request):
            return _json(False, 403,
                         error="Administrator session required. Public admin registration is disabled.")
        user = db.get_user_by_email(email)
        if not user:
            return _json(False, 404, error="No account found with that email address.")
        ctx, uid, name, mail_role = {"user_id": user["id"]}, user["id"], user["full_name"], user["role"]

    code, err = otp_service.issue(email, purpose, context=ctx, user_id=uid)
    if err:
        status = 429 if err.startswith(("Please wait", "Too many")) else 400
        return _json(False, status, error=err)

    delivered = send_otp_email(email, purpose, code, name=name, role=mail_role)
    resp = {"ok": True, "purpose": purpose, "email": email, "delivered": delivered,
            "expires_in": otp_service.OTP_TTL_SECONDS,
            "resend_cooldown": otp_service.OTP_RESEND_COOLDOWN_SECONDS,
            "max_attempts": otp_service.OTP_MAX_ATTEMPTS}
    if not delivered:
        # Dev fallback until BREVO_API_KEY is configured in .env
        resp["demo_code"] = code
        resp["warning"] = ("Email delivery not configured (set BREVO_API_KEY in .env); "
                           "returning the code for development only.")
    return JSONResponse(content=resp)


@app.post("/api/email/verify-otp")
def api_email_verify_otp(payload: dict = Body(...)):
    """Verifies an OTP and completes the pending action (register / reset / admin activation)."""
    email = (payload.get("email") or "").strip().lower()
    purpose = (payload.get("purpose") or "").strip().lower()
    otp = payload.get("otp") or ""

    if purpose not in otp_service.PURPOSES:
        return _json(False, 400, error="purpose must be register, reset or admin_create.")
    if not email or not otp:
        return _json(False, 400, error="email and otp are required.")

    if purpose == "admin_create":
        ok, reason, data = otp_service.verify(email, purpose, otp)
        if not ok:
            return _verify_failed(reason, data, kind="admin")
        uid = (data.get("context") or {}).get("user_id")
        if not uid:
            return _json(False, 400, error="Verification record invalid. Request a new code.")
        if not db.activate_user(uid):
            return _json(False, 500, error="Could not activate the account.")
        db.log_audit(uid, "EMAIL_VERIFIED", "Admin account email verified via OTP (API)")
        return _json(True, activated=True, email=email, next="POST /api/auth/login")

    if purpose == "reset":
        new_password = payload.get("new_password") or ""
        confirm = payload.get("confirm_password") or ""
        check_user = db.get_user_by_email(email)
        val_err = services.validate_registration_input(
            check_user["role"] if check_user else "alumni",
            check_user["full_name"] if check_user else "Portal User",
            email, new_password, confirm)
        if val_err and ("Password" in val_err or "Passwords" in val_err):
            # Never consume the OTP on an invalid password
            return _json(False, 400, error=val_err)

        ok, reason, data = otp_service.verify(email, purpose, otp)
        if not ok:
            return _verify_failed(reason, data, kind="reset")
        uid = (data.get("context") or {}).get("user_id")
        if not check_user or check_user["id"] != uid:
            return _json(False, 400, error="Reset code does not match this email address.")
        db.update_user_password(uid, hash_password(new_password))
        db.log_audit(uid, "PASSWORD_RESET_SUCCESS", "Password updated via reset code (API)")
        return _json(True, password_updated=True, email=email, next="POST /api/auth/login")

    # purpose == register → create the account only now (email ownership proven)
    ok, reason, data = otp_service.verify(email, purpose, otp)
    if not ok:
        return _verify_failed(reason, data, kind="verification")
    err, user_id = complete_registration(data.get("context") or {})
    if err:
        return _json(False, 500, error=err)
    return _json(True, account_created=True, user_id=user_id, email=email,
                 role=(data.get("context") or {}).get("role"),
                 approval="pending",
                 next="Wait for Admin approval, then POST /api/auth/login")


def _api_register(role: str, payload: dict):
    error, info = begin_registration(
        role,
        payload.get("full_name", ""),
        payload.get("email", ""),
        payload.get("password", ""),
        payload.get("confirm_password", ""),
    )
    if error:
        status = 409 if "already exists" in error else 400
        return _json(False, status, error=error)
    resp = {"ok": True, "role": role, "email": info["email"], "otp_required": True,
            "delivered": info["delivered"],
            "expires_in": otp_service.OTP_TTL_SECONDS,
            "next": "POST /api/email/verify-otp with {email, purpose: 'register', otp}"}
    if info["demo_code"]:
        resp["demo_code"] = info["demo_code"]
        resp["warning"] = ("Email delivery not configured (set BREVO_API_KEY in .env); "
                           "returning the code for development only.")
    return JSONResponse(content=resp)


@app.post("/api/student/register")
def api_student_register(payload: dict = Body(...)):
    """Student self-registration: validates institutional email, emails an OTP;
    the account is created only after POST /api/email/verify-otp succeeds."""
    return _api_register("student", payload)


@app.post("/api/alumni/register")
def api_alumni_register(payload: dict = Body(...)):
    """Alumni self-registration: validates Gmail address, emails an OTP;
    the account is created only after POST /api/email/verify-otp succeeds."""
    return _api_register("alumni", payload)


@app.post("/api/admin/create")
def api_admin_create(request: Request, payload: dict = Body(...)):
    """Protected admin provisioning — requires an authenticated administrator.
    Creates an inactive admin and emails an ownership OTP (verify via
    POST /api/email/verify-otp with purpose=admin_create)."""
    admin = _session_admin(request)
    if not admin:
        return _json(False, 403,
                     error="Administrator session required. Public admin registration is disabled.")

    error, info = provision_admin(
        payload.get("full_name", ""),
        payload.get("email", ""),
        payload.get("password", ""),
        payload.get("confirm_password", ""),
        actor_id=admin["id"],
    )
    if error:
        status = 409 if "already exists" in error else 400
        return _json(False, status, error=error)

    resp = {"ok": True, "role": "admin", "email": info["email"], "user_id": info["user_id"],
            "active": False, "otp_required": True, "delivered": info["delivered"],
            "expires_in": otp_service.OTP_TTL_SECONDS,
            "next": "POST /api/email/verify-otp with {email, purpose: 'admin_create', otp}"}
    if info["demo_code"]:
        resp["demo_code"] = info["demo_code"]
        resp["warning"] = ("Email delivery not configured (set BREVO_API_KEY in .env); "
                           "returning the code for development only.")
    return JSONResponse(content=resp)


@app.post("/api/auth/login")
def api_auth_login(payload: dict = Body(...)):
    """JSON login — backend role/approval/email-policy checks, bcrypt verify,
    sets the signed session cookie on success."""
    user, error = authenticate_user(payload.get("email", ""), payload.get("password", ""))
    if error:
        return _json(False, 401, error=error)

    token = create_session_token(user["id"], user["role"], user["email"])
    db.log_audit(user["id"], "LOGIN", f"Signed in as {user['role']} (API)")
    resp = JSONResponse(content={"ok": True, "user_id": user["id"], "role": user["role"],
                                 "redirect": f"/dashboard/{user['role']}"})
    resp.set_cookie(
        key="session_token",
        value=token,
        httponly=True,
        max_age=7 * 24 * 3600,
        samesite="lax",
    )
    return resp

# ─── Legacy role-specific login URLs → redirect to unified login ──────────────
@app.get("/login/{role}", response_class=HTMLResponse)
def login_role_redirect(request: Request, role: str):
    return RedirectResponse("/login", status_code=301)


# ─── Logout ───────────────────────────────────────────────────────────────────

@app.get("/logout")
def logout():
    response = RedirectResponse("/?success=You+have+been+logged+out+successfully.", status_code=303)
    response.delete_cookie("session_token")
    return response


# ─── Profile (View & Edit) ────────────────────────────────────────────────────

@app.get("/profile", response_class=HTMLResponse)
def profile_page(request: Request):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user:
        return RedirectResponse("/?error=Please+login+to+access+your+profile.", status_code=303)
    profile = db.get_profile_by_user_id(user["id"])
    timeline = db.get_timeline(user["id"])
    return templates.TemplateResponse(
        "profile.html",
        build_tpl_context(request, user, {"profile": profile, "timeline": timeline}, current_user_profile=profile),
    )

@app.post("/profile/save")
def profile_save(
    request: Request,
    full_name: str = Form(default=""),
    phone: str = Form(default=""),
    department: str = Form(default=""),
    batch_year: str = Form(default=""),
    company: str = Form(default=""),
    designation: str = Form(default=""),
    experience_years: str = Form(default=""),
    linkedin_url: str = Form(default=""),
    roll_number: str = Form(default=""),
    current_semester: str = Form(default=""),
    cgpa: str = Form(default=""),
    resume_url: str = Form(default=""),
    career_interest: str = Form(default=""),
    skills: str = Form(default=""),
    bio: str = Form(default=""),
    city: str = Form(default=""),
    country: str = Form(default="India"),
    industry: str = Form(default=""),
    privacy_level: str = Form(default="public"),
    target_role: str = Form(default=""),
    avatar_file: UploadFile = File(default=None),
):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user:
        return RedirectResponse("/?error=Session+expired.+Please+login.", status_code=303)

    profile_data = {
        "full_name":        full_name.strip(),
        "phone":            phone.strip(),
        "department":       department.strip(),
        "batch_year":       int(batch_year) if batch_year.strip().isdigit() else None,
        "company":          company.strip(),
        "designation":      designation.strip(),
        "experience_years": int(experience_years) if experience_years.strip().isdigit() else None,
        "linkedin_url":     linkedin_url.strip(),
        "roll_number":      roll_number.strip(),
        "current_semester": int(current_semester) if current_semester.strip().isdigit() else None,
        "cgpa":             cgpa.strip(),
        "resume_url":       resume_url.strip(),
        "career_interest":  career_interest.strip(),
        "skills":           skills.strip(),
        "bio":              bio.strip(),
        "city":             city.strip(),
        "country":          country.strip() or "India",
        "industry":         industry.strip(),
        "privacy_level":    privacy_level if privacy_level in ("public", "alumni_admin", "mentors", "private") else "public",
        "target_role":      target_role.strip(),
    }
    val_err = services.validate_profile_input(user["role"], profile_data)
    if val_err:
        return redirect_with_msg("/profile", val_err.replace(" ", "+"), "error")

    avatar_url = None
    if avatar_file and avatar_file.filename:
        allowed_exts = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
        _, ext = os.path.splitext(avatar_file.filename.lower())
        if ext in allowed_exts:
            safe_name = f"user_{user['id']}{ext}"
            save_path = os.path.join(UPLOADS_DIR, "avatars", safe_name)
            with open(save_path, "wb") as out_f:
                shutil.copyfileobj(avatar_file.file, out_f)
            avatar_url = f"/uploads/avatars/{safe_name}"
    if avatar_url:
        profile_data["avatar_url"] = avatar_url

    db.upsert_profile(user["id"], profile_data)
    return redirect_with_msg("/profile", "Profile+updated+successfully!")


@app.post("/profile/resume-parse")
async def profile_resume_parse(request: Request, resume_file: UploadFile = File(...)):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user:
        return RedirectResponse("/?error=Session+expired.+Please+login.", status_code=303)
    content = await resume_file.read()
    extracted = services.extract_profile_from_resume(resume_file.filename or "resume.txt", content)
    existing = db.get_profile_by_user_id(user["id"]) or {}
    merged = {
        "phone": existing.get("phone") or extracted.get("phone"),
        "linkedin_url": existing.get("linkedin_url") or extracted.get("linkedin_url"),
        "skills": extracted.get("skills") or existing.get("skills"),
        "batch_year": existing.get("batch_year") or extracted.get("batch_year"),
        "experience_years": existing.get("experience_years") or extracted.get("experience_years"),
        "bio": existing.get("bio") or extracted.get("bio"),
    }
    db.upsert_profile(user["id"], merged)
    return redirect_with_msg("/profile", "Resume+parsed!+Skills+and+profile+fields+auto-filled.")


@app.post("/timeline/add")
def timeline_add(
    request: Request,
    title: str = Form(...),
    organization: str = Form(...),
    kind: str = Form(default="Work"),
    start_year: str = Form(default=""),
    end_year: str = Form(default="Present"),
    description: str = Form(default=""),
    redirect_to: str = Form(default="/profile"),
):
    user = get_session(request.cookies.get("session_token"))
    if not user:
        return RedirectResponse("/?error=Please+login+first.", status_code=303)
    if not title.strip() or not organization.strip():
        return redirect_with_msg(redirect_to, "Title+and+organization+are+required.", "error")
    db.add_timeline_item(user["id"], title, organization, kind, start_year, end_year, description)
    return redirect_with_msg(redirect_to, "Career+timeline+milestone+added!")


@app.post("/timeline/delete/{item_id}")
def timeline_delete(request: Request, item_id: int, redirect_to: str = Form(default="/profile")):
    user = get_session(request.cookies.get("session_token"))
    if not user:
        return RedirectResponse("/?error=Please+login+first.", status_code=303)
    db.delete_timeline_item(item_id, user["id"])
    return redirect_with_msg(redirect_to, "Timeline+item+removed.")


# ─── Admin Dashboard ──────────────────────────────────────────────────────────

@app.get("/dashboard/admin", response_class=HTMLResponse)
async def admin_dashboard(request: Request):
    token = request.cookies.get("session_token")
    user = await run_in_threadpool(get_session, token)
    if not user:
        return RedirectResponse("/login?error=Please+login+to+access+admin+panel.", status_code=303)
    if user["role"] != "admin":
        return RedirectResponse(f"/?error=Access+denied.+This+is+the+Admin+portal.", status_code=303)

    # Heavy reads are served from Redis (30s TTL); any POST bumps the cache version.
    (
        alumni_list, student_list, events, jobs, notifications,
        pending_requests, active_connections, sent_requests, profile, msg_summaries,
        moderation_reports, surveys, audit_logs, gamification_stats,
    ) = await asyncio.gather(
        run_in_threadpool(cache.get_or_set, "admin:alumni", lambda: db.get_all_profiles("alumni")),
        run_in_threadpool(cache.get_or_set, "admin:students", lambda: db.get_all_profiles("student")),
        run_in_threadpool(cache.get_or_set, "admin:events", lambda: db.get_all_events(user["id"])),
        run_in_threadpool(cache.get_or_set, "admin:jobs", db.get_all_jobs),
        run_in_threadpool(db.get_notifications_for_role, "admin"),
        run_in_threadpool(db.get_pending_requests, user["id"]),
        run_in_threadpool(db.get_accepted_connections, user["id"]),
        run_in_threadpool(db.get_sent_requests, user["id"]),
        run_in_threadpool(db.get_profile_by_user_id, user["id"]),
        run_in_threadpool(db.get_connection_message_summaries, user["id"]),
        run_in_threadpool(cache.get_or_set, "admin:reports", db.get_moderation_reports),
        run_in_threadpool(db.get_surveys, "admin", user["id"]),
        run_in_threadpool(cache.get_or_set, "admin:audit", lambda: db.get_audit_logs(40)),
        run_in_threadpool(cache.get_or_set, "admin:gamification", db.get_gamification_stats),
    )

    events = attach_event_qrs(events, "admin")
    event_attendees_map = await run_in_threadpool(
        cache.get_or_set, f"admin:attendees:{user['id']}",
        lambda: {ev["id"]: db.get_event_attendees(ev["id"]) for ev in events},
    )

    active_connections        = enrich_connections_with_messages(active_connections, msg_summaries)
    connected_peer_ids        = {c["peer_id"] for c in active_connections}
    pending_sent_peer_ids     = {r["receiver_id"] for r in sent_requests if r["status"] == "pending"}
    pending_received_peer_ids = {r["sender_id"]: r["id"] for r in pending_requests}
    pending_registrations     = [u for u in (alumni_list + student_list) if u.get("approval_status") == "pending"]

    placed_count = sum(1 for a in alumni_list if a.get("company"))
    verified_count = sum(1 for a in alumni_list if a.get("is_verified"))
    conn_counts, _ = gamification_stats
    analytics = {
        "placement_rate": round((placed_count / len(alumni_list)) * 100) if alumni_list else 0,
        "verified_count": verified_count,
        "top_employers": Counter(a["company"] for a in alumni_list if a.get("company")).most_common(5),
        "by_location": Counter(a.get("city") or "Unspecified" for a in alumni_list).most_common(6),
        "by_industry": Counter(a.get("industry") or "Technology" for a in alumni_list).most_common(6),
        "active_connectors": sum(1 for v in conn_counts.values() if v > 0),
        "total_event_rsvps": sum(ev.get("total_attendees", 0) for ev in events),
    }

    ctx = build_tpl_context(request, user, {
        "alumni_list":               alumni_list,
        "student_list":              student_list,
        "pending_registrations":     pending_registrations,
        "events":                    events,
        "event_attendees_map":       event_attendees_map,
        "jobs":                      jobs,
        "notifications":             notifications,
        "moderation_reports":        moderation_reports,
        "surveys":                   surveys,
        "audit_logs":                audit_logs,
        "analytics":                 analytics,
        "pending_requests":          pending_requests,
        "sent_requests":             sent_requests,
        "active_connections":        active_connections,
        "connected_peer_ids":        connected_peer_ids,
        "pending_sent_peer_ids":     pending_sent_peer_ids,
        "pending_received_peer_ids": pending_received_peer_ids,
    }, current_user_profile=profile)
    return templates.TemplateResponse("dashboard_admin.html", ctx)


# ─── Alumni Dashboard ─────────────────────────────────────────────────────────

@app.get("/dashboard/alumni", response_class=HTMLResponse)
async def alumni_dashboard(request: Request):
    token = request.cookies.get("session_token")
    user = await run_in_threadpool(get_session, token)
    if not user:
        return RedirectResponse("/login?error=Please+login+to+access+the+alumni+panel.", status_code=303)
    if user["role"] != "alumni":
        return RedirectResponse(f"/?error=Access+denied.+This+is+the+Alumni+portal.", status_code=303)

    (
        profile, student_list, events, notifications, pending_requests,
        active_connections, sent_requests, all_jobs, admin_users, msg_summaries,
        timeline, all_slots, resume_reviews, community_posts,
    ) = await asyncio.gather(
        run_in_threadpool(db.get_profile_by_user_id, user["id"]),
        run_in_threadpool(cache.get_or_set, "dash:students", lambda: db.get_all_profiles("student")),
        run_in_threadpool(cache.get_or_set, f"dash:events:{user['id']}", lambda: db.get_all_events(user["id"])),
        run_in_threadpool(cache.get_or_set, "nav:notifs:alumni", lambda: db.get_notifications_for_role("alumni")),
        run_in_threadpool(cache.get_or_set, f"pending:{user['id']}", lambda: db.get_pending_requests(user["id"])),
        run_in_threadpool(cache.get_or_set, f"conns:{user['id']}", lambda: db.get_accepted_connections(user["id"])),
        run_in_threadpool(db.get_sent_requests, user["id"]),
        run_in_threadpool(cache.get_or_set, "dash:jobs", db.get_all_jobs),
        run_in_threadpool(cache.get_or_set, "dash:admins", lambda: db.get_all_profiles("admin")),
        run_in_threadpool(db.get_connection_message_summaries, user["id"]),
        run_in_threadpool(db.get_timeline, user["id"]),
        run_in_threadpool(cache.get_or_set, "dash:slots", db.get_mentorship_slots),
        run_in_threadpool(db.get_resume_reviews, None, user["id"]),
        run_in_threadpool(cache.get_or_set, "dash:posts", db.get_community_posts),
    )

    events = attach_event_qrs(events, "alumni")
    my_posted_jobs = [j for j in all_jobs if j["posted_by"] == user["id"]]
    my_slots = [s for s in all_slots if s["alumni_id"] == user["id"]]

    admin_user = (
        await run_in_threadpool(db.get_user_by_id, admin_users[0]["user_id"])
        if admin_users else None
    )

    active_connections        = enrich_connections_with_messages(active_connections, msg_summaries)
    connected_peer_ids        = {c["peer_id"] for c in active_connections}
    pending_sent_peer_ids     = {r["receiver_id"] for r in sent_requests if r["status"] == "pending"}
    pending_received_peer_ids = {r["sender_id"]: r["id"] for r in pending_requests}

    ctx = build_tpl_context(request, user, {
        "profile":                   profile,
        "timeline":                  timeline,
        "student_list":              student_list,
        "events":                    events,
        "notifications":             notifications,
        "my_posted_jobs":            my_posted_jobs,
        "my_slots":                  my_slots,
        "resume_reviews":            resume_reviews,
        "community_posts":           community_posts,
        "pending_requests":          pending_requests,
        "sent_requests":             sent_requests,
        "active_connections":        active_connections,
        "connected_peer_ids":        connected_peer_ids,
        "pending_sent_peer_ids":     pending_sent_peer_ids,
        "pending_received_peer_ids": pending_received_peer_ids,
        "admin_users":               admin_users,
        "admin_user":                admin_user,
    }, current_user_profile=profile)
    return templates.TemplateResponse("dashboard_alumni.html", ctx)


# ─── Student Dashboard ────────────────────────────────────────────────────────

@app.get("/dashboard/student", response_class=HTMLResponse)
async def student_dashboard(
    request: Request,
    q: str = "",
    company: str = "",
    batch: str = "",
    department: str = "",
    skill: str = "",
    city: str = "",
    target_role: str = "",
):
    token = request.cookies.get("session_token")
    user = await run_in_threadpool(get_session, token)
    if not user:
        return RedirectResponse("/login?error=Please+login+to+access+the+student+panel.", status_code=303)
    if user["role"] != "student":
        return RedirectResponse(f"/?error=Access+denied.+This+is+the+Student+portal.", status_code=303)

    (
        profile, raw_alumni_list, events, notifications, jobs, pending_requests,
        active_connections, sent_requests, admin_users, msg_summaries,
        my_applications, all_slots, resume_reviews, community_posts,
    ) = await asyncio.gather(
        run_in_threadpool(db.get_profile_by_user_id, user["id"]),
        run_in_threadpool(cache.get_or_set, "dash:alumni", lambda: db.get_all_profiles("alumni")),
        run_in_threadpool(cache.get_or_set, f"dash:events:{user['id']}", lambda: db.get_all_events(user["id"])),
        run_in_threadpool(cache.get_or_set, "nav:notifs:student", lambda: db.get_notifications_for_role("student")),
        run_in_threadpool(cache.get_or_set, f"dash:jobs:stu:{user['id']}", lambda: db.get_all_jobs(student_id=user["id"])),
        run_in_threadpool(cache.get_or_set, f"pending:{user['id']}", lambda: db.get_pending_requests(user["id"])),
        run_in_threadpool(cache.get_or_set, f"conns:{user['id']}", lambda: db.get_accepted_connections(user["id"])),
        run_in_threadpool(db.get_sent_requests, user["id"]),
        run_in_threadpool(cache.get_or_set, "dash:admins", lambda: db.get_all_profiles("admin")),
        run_in_threadpool(db.get_connection_message_summaries, user["id"]),
        run_in_threadpool(db.get_student_applications, user["id"]),
        run_in_threadpool(cache.get_or_set, "dash:slots", db.get_mentorship_slots),
        run_in_threadpool(db.get_resume_reviews, user["id"], None),
        run_in_threadpool(cache.get_or_set, "dash:posts", db.get_community_posts),
    )

    events = attach_event_qrs(events, "student")
    admin_user = (
        await run_in_threadpool(db.get_user_by_id, admin_users[0]["user_id"])
        if admin_users else None
    )

    active_connections        = enrich_connections_with_messages(active_connections, msg_summaries)
    connected_peer_ids        = {c["peer_id"] for c in active_connections}
    pending_sent_peer_ids     = {r["receiver_id"] for r in sent_requests if r["status"] == "pending"}
    pending_received_peer_ids = {r["sender_id"]: r["id"] for r in pending_requests}

    privacy_alumni_list = apply_alumni_privacy("student", connected_peer_ids, raw_alumni_list)

    def matches_filter(a: dict) -> bool:
        if q and q.strip().lower() not in " ".join([
            a.get("full_name") or "", a.get("company") or "", a.get("skills") or "",
            a.get("city") or "", a.get("designation") or "", a.get("department") or ""
        ]).lower():
            return False
        if company and company.strip().lower() not in (a.get("company") or "").lower():
            return False
        if batch and str(a.get("batch_year") or "") != batch.strip():
            return False
        if department and department.strip().lower() not in (a.get("department") or "").lower():
            return False
        if skill and skill.strip().lower() not in (a.get("skills") or "").lower():
            return False
        if city and city.strip().lower() not in (a.get("city") or "").lower():
            return False
        return True

    filtered_alumni = [a for a in privacy_alumni_list if matches_filter(a)]
    recommended_mentors = services.compute_mentor_matches(profile, privacy_alumni_list)[:6]
    recommended_jobs = services.compute_job_recommendations(profile, jobs)
    career_path = build_career_path_stats(raw_alumni_list, (profile or {}).get("department"))
    skill_gap = services.analyze_skill_gap(profile, target_role, raw_alumni_list)
    open_slots = [s for s in all_slots if s.get("status") == "open" or s.get("booked_by") == user["id"]]
    resources_talks = [p for p in community_posts if p.get("post_type") in ("resource", "talk", "webinar")]

    applied_job_count = sum(1 for j in jobs if j.get("has_applied"))

    ctx = build_tpl_context(request, user, {
        "profile":                   profile,
        "alumni_list":               filtered_alumni,
        "all_alumni_count":          len(privacy_alumni_list),
        "recommended_mentors":       recommended_mentors,
        "career_path":               career_path,
        "skill_gap":                 skill_gap,
        "events":                    events,
        "notifications":             notifications,
        "jobs":                      recommended_jobs,
        "my_applications":           my_applications,
        "applied_job_count":         applied_job_count,
        "mentorship_slots":          open_slots,
        "resume_reviews":            resume_reviews,
        "resources_talks":           resources_talks,
        "filters":                   {"q": q, "company": company, "batch": batch, "department": department, "skill": skill, "city": city},
        "pending_requests":          pending_requests,
        "sent_requests":             sent_requests,
        "active_connections":        active_connections,
        "connected_peer_ids":        connected_peer_ids,
        "pending_sent_peer_ids":     pending_sent_peer_ids,
        "pending_received_peer_ids": pending_received_peer_ids,
        "admin_users":               admin_users,
        "admin_user":                admin_user,
    }, current_user_profile=profile)
    return templates.TemplateResponse("dashboard_student.html", ctx)


# ─── Live Activity API ────────────────────────────────────────────────────────

@app.get("/api/activity")
async def activity_status(request: Request):
    token = request.cookies.get("session_token")
    user = await run_in_threadpool(get_session, token)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return await run_in_threadpool(db.get_user_activity_summary, user["id"], user["role"])


# ─── Message Requests ─────────────────────────────────────────────────────────

@app.post("/requests/send")
def send_request(
    request: Request,
    receiver_id: int = Form(...),
    initial_message: str = Form(default=""),
):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user:
        return RedirectResponse("/?error=Please+login+first.", status_code=303)

    receiver = db.get_user_by_id(receiver_id)
    if not receiver:
        return network_redirect(user["role"], "User+not+found.", "error")

    if receiver_id == user["id"]:
        return network_redirect(user["role"], "You+cannot+send+a+request+to+yourself.", "error")

    existing = db.get_connection_status(user["id"], receiver_id)
    if existing:
        if existing["status"] == "accepted":
            return RedirectResponse(f"/chat/{receiver_id}", status_code=303)
        if existing["status"] == "pending":
            if existing["sender_id"] == receiver_id:
                if db.update_message_request_status(existing["id"], user["id"], "accepted"):
                    return RedirectResponse(f"/chat/{receiver_id}?success=Request+accepted!+Chat+is+now+open.", status_code=303)
            return network_redirect(
                user["role"],
                "A+pending+message+request+already+exists+with+this+user.",
                "info"
            )

    success = db.send_message_request(user["id"], receiver_id, initial_message)
    if success:
        return network_redirect(user["role"],
                                f"Message+request+sent+to+{receiver['full_name'].replace(' ', '+')}!")
    return network_redirect(user["role"], "Failed+to+send+request.", "error")


@app.post("/requests/respond")
def respond_request(
    request: Request,
    request_id: int = Form(...),
    status: str = Form(...),
):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user:
        return RedirectResponse("/?error=Please+login+first.", status_code=303)

    if status not in ("accepted", "rejected"):
        return network_redirect(user["role"], "Invalid+response.", "error")

    success = db.update_message_request_status(request_id, user["id"], status)
    if success:
        verb = "accepted" if status == "accepted" else "declined"
        return network_redirect(user["role"], f"Message+request+{verb}+successfully!")
    return network_redirect(user["role"], "Could+not+update+request.", "error")


# ─── Chat (Direct Messaging) ──────────────────────────────────────────────────

@app.get("/chat/{peer_id}", response_class=HTMLResponse)
def chat_page(request: Request, peer_id: int):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user:
        return RedirectResponse("/?error=Please+login+to+access+messages.", status_code=303)

    if not db.can_communicate(user["id"], peer_id):
        return network_redirect(user["role"],
                                "You+need+an+accepted+message+request+to+start+a+chat.", "error")

    peer = db.get_user_by_id(peer_id)
    if not peer:
        return network_redirect(user["role"], "User+not+found.", "error")

    peer_profile = db.get_profile_by_user_id(peer_id) or {}
    messages     = db.get_conversation_history(user["id"], peer_id)

    ctx = build_tpl_context(request, user, {
        "peer":         peer,
        "peer_profile": peer_profile,
        "messages":     messages,
    })
    return templates.TemplateResponse("chat.html", ctx)


@app.get("/chat/{peer_id}/messages")
def chat_messages_json(request: Request, peer_id: int):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if not db.can_communicate(user["id"], peer_id):
        raise HTTPException(status_code=403, detail="No accepted connection")
    return {"messages": db.get_conversation_history(user["id"], peer_id)}


@app.post("/messages/send")
def send_message(
    request: Request,
    receiver_id: int = Form(...),
    content: str = Form(...),
):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user:
        return RedirectResponse("/?error=Please+login+first.", status_code=303)

    if not content.strip():
        return RedirectResponse(f"/chat/{receiver_id}?error=Message+cannot+be+empty.", status_code=303)

    msg_id = db.insert_message(user["id"], receiver_id, content)
    if msg_id is None:
        return network_redirect(user["role"],
                                "Cannot+send+message.+No+accepted+connection+exists.", "error")
    return RedirectResponse(f"/chat/{receiver_id}", status_code=303)


# ─── Events & Attendance / QR Check-in ────────────────────────────────────────

@app.post("/events/create")
def create_event(
    request: Request,
    title: str = Form(...),
    description: str = Form(...),
    event_date: str = Form(...),
    event_time: str = Form(...),
    venue: str = Form(...),
    category: str = Form(default="Alumni Meet"),
    event_mode: str = Form(default="Offline"),
    batch_target: str = Form(default="all"),
):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user or user["role"] != "admin":
        return RedirectResponse("/?error=Only+HOD+Admin+can+create+events.", status_code=303)

    mode = event_mode if event_mode in ("Online", "Offline") else "Offline"
    eid = db.create_event(user["id"], title, description, event_date, event_time, venue, category, mode, batch_target)
    db.log_audit(user["id"], "EVENT_CREATED", f"Created {mode} event #{eid}: {title}")
    return RedirectResponse("/dashboard/admin?success=Event+created+with+separate+Alumni+%26+Student+IDs/QRs!#tab-events", status_code=303)


@app.post("/events/join")
def join_event(
    request: Request,
    event_id: int = Form(...),
):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user:
        return RedirectResponse("/?error=Please+login+first.", status_code=303)

    success = db.join_event(event_id, user["id"], user["role"])
    if success:
        return RedirectResponse(f"/dashboard/{user['role']}?success=Successfully+joined+the+event!+Check+your+Event+ID/QR+Pass.#tab-events", status_code=303)
    return RedirectResponse(f"/dashboard/{user['role']}?info=You+have+already+joined+this+event.#tab-events", status_code=303)


@app.post("/events/attendance/mark")
def mark_event_attendance(
    request: Request,
    event_id: int = Form(...),
    user_id: int = Form(...),
    status: str = Form(...),
):
    user = get_session(request.cookies.get("session_token"))
    if not user or user["role"] != "admin":
        return RedirectResponse("/?error=Only+Admin+can+mark+attendance.", status_code=303)
    ok = db.mark_event_attendance(event_id, user_id, status)
    msg = f"Attendance+marked+as+{status}." if ok else "Could+not+update+attendance."
    kind = "success" if ok else "error"
    return RedirectResponse(f"/dashboard/admin?{kind}={msg}#tab-events", status_code=303)


@app.post("/events/qr-checkin")
def qr_checkin_submit(
    request: Request,
    scanned_code: str = Form(...),
    target_event_id: str = Form(default=""),
    participant_email: str = Form(default=""),
):
    user = get_session(request.cookies.get("session_token"))
    if not user or user["role"] != "admin":
        return RedirectResponse("/?error=Only+Admin+can+scan+event+QRs.", status_code=303)
    ev_id = int(target_event_id) if target_event_id.strip().isdigit() else None
    result = db.checkin_event_by_qr(scanned_code, ev_id, participant_email)
    if result["ok"]:
        db.log_audit(user["id"], "QR_CHECKIN", result["message"])
        return RedirectResponse(f"/dashboard/admin?success={result['message'].replace(' ', '+')}#tab-events", status_code=303)
    return RedirectResponse(f"/dashboard/admin?error={result['message'].replace(' ', '+')}#tab-events", status_code=303)


# ─── Jobs, Referrals & Application Tracking ───────────────────────────────────

@app.post("/jobs/create")
def create_job(
    request: Request,
    title: str = Form(...),
    company: str = Form(...),
    location: str = Form(...),
    job_type: str = Form(default="Full-Time"),
    salary_range: str = Form(default=""),
    description: str = Form(...),
    requirements: str = Form(default=""),
    apply_link: str = Form(default=""),
    is_referral: str = Form(default=""),
    referred_student_id: str = Form(default=""),
):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user or user["role"] not in ("admin", "alumni"):
        return RedirectResponse("/?error=Only+Admin+or+Alumni+can+post+jobs.", status_code=303)

    ref_sid = int(referred_student_id) if referred_student_id.strip().isdigit() else None
    ref_flag = bool(is_referral) or (ref_sid is not None)
    db.create_job(user["id"], title, company, location, job_type, salary_range, description, requirements, apply_link, ref_flag, ref_sid)
    db.log_audit(user["id"], "JOB_POSTED", f"Posted {title} at {company}")
    return RedirectResponse(f"/dashboard/{user['role']}?success=Job+opportunity+posted+successfully!#tab-jobs", status_code=303)


@app.post("/jobs/apply")
def apply_job(
    request: Request,
    job_id: int = Form(...),
    note: str = Form(default=""),
):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user or user["role"] != "student":
        return RedirectResponse("/?error=Only+Fresher+Students+can+apply+for+jobs.", status_code=303)

    success = db.apply_for_job(job_id, user["id"], note)
    if success:
        return RedirectResponse("/dashboard/student?success=Application+submitted+successfully!#tab-jobs", status_code=303)
    return RedirectResponse("/dashboard/student?info=You+have+already+applied+for+this+job.#tab-jobs", status_code=303)


@app.post("/jobs/applications/{application_id}/status")
def update_application_status(
    request: Request,
    application_id: int,
    job_id: int = Form(...),
    status: str = Form(...),
):
    user = get_session(request.cookies.get("session_token"))
    if not user or user["role"] not in ("admin", "alumni"):
        return RedirectResponse("/?error=Access+denied.", status_code=303)
    db.update_job_application_status(application_id, status)
    return RedirectResponse(f"/jobs/{job_id}/applicants?success=Application+status+updated+to+{status}.", status_code=303)


@app.get("/jobs/{job_id}/applicants", response_class=HTMLResponse)
def job_applicants(request: Request, job_id: int):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user or user["role"] not in ("admin", "alumni"):
        return RedirectResponse("/?error=Access+denied.", status_code=303)

    applicants = db.get_job_applications(job_id)
    all_jobs   = db.get_all_jobs()
    job        = next((j for j in all_jobs if j["id"] == job_id), None)
    if not job:
        return redirect_with_msg(f"/dashboard/{user['role']}", "Job+not+found.", "error")

    # Alumni can only view applicants for their own jobs
    if user["role"] == "alumni" and job["posted_by"] != user["id"]:
        return redirect_with_msg("/dashboard/alumni", "You+can+only+view+applicants+for+your+own+jobs.", "error")

    ctx = build_tpl_context(request, user, {"job": job, "applicants": applicants})
    return templates.TemplateResponse("applicants.html", ctx)


# ─── Notifications ────────────────────────────────────────────────────────────

@app.post("/notifications/create")
def create_notification(
    request: Request,
    target_role: str = Form(...),
    batch_target: str = Form(default="all"),
    title: str = Form(...),
    content: str = Form(...),
):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user or user["role"] != "admin":
        return RedirectResponse("/?error=Only+HOD+Admin+can+send+notifications.", status_code=303)

    if target_role not in ("all", "alumni", "student"):
        return RedirectResponse("/dashboard/admin?error=Invalid+target+audience.#tab-notices", status_code=303)

    if not title.strip() or not content.strip():
        return RedirectResponse("/dashboard/admin?error=Notification+title+and+message+are+required.#tab-notices", status_code=303)

    db.create_notification(user["id"], target_role, title, content, batch_target)
    db.log_audit(user["id"], "NOTIFICATION_SENT", f"Broadcast to {target_role} (batch={batch_target}): {title}")
    return RedirectResponse("/dashboard/admin?success=Notification+broadcasted+successfully!#tab-notices", status_code=303)


# ─── Mentorship Slots & Resume Reviews ────────────────────────────────────────

@app.post("/mentorship/slots/create")
def create_mentorship_slot(
    request: Request,
    slot_date: str = Form(...),
    slot_time: str = Form(...),
    topic: str = Form(...),
    mode: str = Form(default="Online"),
    meeting_link: str = Form(default=""),
):
    user = get_session(request.cookies.get("session_token"))
    if not user or user["role"] != "alumni":
        return RedirectResponse("/?error=Only+Alumni+can+offer+mentorship+slots.", status_code=303)
    db.create_mentorship_slot(user["id"], slot_date, slot_time, topic, mode, meeting_link)
    return RedirectResponse("/dashboard/alumni?success=Mentorship+slot+published!#tab-mentorship", status_code=303)


@app.post("/mentorship/slots/{slot_id}/book")
def book_mentorship_slot(request: Request, slot_id: int, booking_note: str = Form(default="")):
    user = get_session(request.cookies.get("session_token"))
    if not user or user["role"] != "student":
        return RedirectResponse("/?error=Only+Students+can+book+mentorship+slots.", status_code=303)
    ok = db.book_mentorship_slot(slot_id, user["id"], booking_note)
    msg = "Mentorship+session+booked!" if ok else "This+slot+is+no+longer+available."
    return RedirectResponse(f"/dashboard/student?{'success' if ok else 'error'}={msg}#tab-mentorship", status_code=303)


@app.post("/resume-reviews/request")
def request_resume_review(
    request: Request,
    reviewer_id: int = Form(...),
    resume_url: str = Form(...),
    target_role: str = Form(default=""),
    notes: str = Form(default=""),
):
    user = get_session(request.cookies.get("session_token"))
    if not user or user["role"] != "student":
        return RedirectResponse("/?error=Only+Students+can+request+resume+reviews.", status_code=303)
    if not resume_url.strip().startswith(("http://", "https://")):
        return RedirectResponse("/dashboard/student?error=Resume+URL+must+start+with+http://+or+https://.#tab-mentorship", status_code=303)
    db.create_resume_review(user["id"], reviewer_id, resume_url, target_role, notes)
    return RedirectResponse("/dashboard/student?success=Resume+review+request+sent!#tab-mentorship", status_code=303)


@app.post("/resume-reviews/{review_id}/feedback")
def submit_resume_feedback(request: Request, review_id: int, feedback: str = Form(...)):
    user = get_session(request.cookies.get("session_token"))
    if not user or user["role"] != "alumni":
        return RedirectResponse("/?error=Only+Alumni+can+submit+resume+feedback.", status_code=303)
    db.submit_resume_feedback(review_id, user["id"], feedback)
    return RedirectResponse("/dashboard/alumni?success=Resume+feedback+submitted!#tab-mentorship", status_code=303)


# ─── Community Hub (Map, Leaderboard, Groups, Stories, Webinars, Surveys) ───

@app.get("/community", response_class=HTMLResponse)
async def community_hub(request: Request, group_id: Optional[int] = None):
    user = await run_in_threadpool(get_session, request.cookies.get("session_token"))
    if not user:
        return RedirectResponse("/login?error=Please+sign+in+to+access+Community+Hub.", status_code=303)

    (
        alumni_list, student_list, jobs, posts, groups, surveys, g_stats, profile,
    ) = await asyncio.gather(
        run_in_threadpool(db.get_all_profiles, "alumni"),
        run_in_threadpool(db.get_all_profiles, "student"),
        run_in_threadpool(db.get_all_jobs),
        run_in_threadpool(db.get_community_posts),
        run_in_threadpool(db.get_discussion_groups),
        run_in_threadpool(db.get_surveys, user["role"], user["id"]),
        run_in_threadpool(db.get_gamification_stats),
        run_in_threadpool(db.get_profile_by_user_id, user["id"]),
    )
    active_group_id = group_id or (groups[0]["id"] if groups else None)
    group_messages = await run_in_threadpool(db.get_group_messages, active_group_id) if active_group_id else []
    map_points = services.build_alumni_map_points(alumni_list)
    conn_counts, att_counts = g_stats
    leaderboard = services.compute_leaderboard(alumni_list + student_list, jobs, posts, conn_counts, att_counts)

    ctx = build_tpl_context(request, user, {
        "map_points": map_points,
        "leaderboard": leaderboard[:15],
        "posts": posts,
        "groups": groups,
        "active_group_id": active_group_id,
        "group_messages": group_messages,
        "surveys": surveys,
    }, current_user_profile=profile)
    return templates.TemplateResponse("community.html", ctx)


@app.post("/community/posts/create")
def create_community_post(
    request: Request,
    post_type: str = Form(default="story"),
    title: str = Form(...),
    company: str = Form(default=""),
    content: str = Form(...),
    resource_url: str = Form(default=""),
    event_date: str = Form(default=""),
    tags: str = Form(default=""),
    redirect_to: str = Form(default="/community"),
):
    user = get_session(request.cookies.get("session_token"))
    if not user:
        return RedirectResponse("/login", status_code=303)
    if post_type not in ("story", "interview", "webinar", "resource", "talk"):
        post_type = "story"
    db.create_community_post(user["id"], post_type, title, company, content, resource_url, event_date, tags)
    return redirect_with_msg(redirect_to, "Published+to+community+hub!")


@app.post("/community/report")
def report_content(
    request: Request,
    target_type: str = Form(...),
    target_id: int = Form(...),
    reason: str = Form(...),
):
    user = get_session(request.cookies.get("session_token"))
    if not user:
        return RedirectResponse("/login", status_code=303)
    db.create_moderation_report(user["id"], target_type, target_id, reason)
    return redirect_with_msg("/community", "Report+submitted+to+Admin+moderation+queue.")


@app.post("/groups/create")
def create_discussion_group(
    request: Request,
    name: str = Form(...),
    category: str = Form(default="Interest"),
    batch_year: str = Form(default=""),
    description: str = Form(default=""),
):
    user = get_session(request.cookies.get("session_token"))
    if not user:
        return RedirectResponse("/login", status_code=303)
    gid = db.create_discussion_group(name, category, batch_year, description, user["id"])
    return RedirectResponse(f"/community?group_id={gid}&success=Discussion+group+created!", status_code=303)


@app.post("/groups/{group_id}/post")
def post_to_group(request: Request, group_id: int, content: str = Form(...)):
    user = get_session(request.cookies.get("session_token"))
    if not user:
        return RedirectResponse("/login", status_code=303)
    if content.strip():
        db.post_group_message(group_id, user["id"], content)
    return RedirectResponse(f"/community?group_id={group_id}#groups", status_code=303)


@app.post("/surveys/{survey_id}/respond")
def respond_survey(request: Request, survey_id: int, rating: int = Form(...), comment: str = Form(default="")):
    user = get_session(request.cookies.get("session_token"))
    if not user:
        return RedirectResponse("/login", status_code=303)
    ok = db.submit_survey_response(survey_id, user["id"], rating, comment)
    msg = "Thank+you+for+your+survey+feedback!" if ok else "You+already+submitted+this+survey."
    return RedirectResponse(f"/community?{'success' if ok else 'info'}={msg}#surveys", status_code=303)


# ─── Admin Management: Approvals, Verification, Bulk Import, Moderation, Reports ─

@app.post("/admin/registrations/{user_id}/decide")
def admin_decide_registration(request: Request, user_id: int, decision: str = Form(...)):
    user = get_session(request.cookies.get("session_token"))
    if not user or user["role"] != "admin":
        return RedirectResponse("/?error=Access+denied.", status_code=303)
    status = "approved" if decision == "approve" else "rejected"
    db.set_user_approval_status(user_id, status)
    db.log_audit(user["id"], f"REGISTRATION_{status.upper()}", f"User #{user_id} marked {status}")
    return RedirectResponse(f"/dashboard/admin?success=User+registration+{status}!#tab-approvals", status_code=303)


@app.post("/admin/users/verify/{user_id}")
def admin_verify_profile(request: Request, user_id: int, verified: str = Form(default="1")):
    user = get_session(request.cookies.get("session_token"))
    if not user or user["role"] != "admin":
        return RedirectResponse("/?error=Access+denied.", status_code=303)
    flag = verified == "1"
    db.set_profile_verified(user_id, flag)
    db.log_audit(user["id"], "PROFILE_VERIFIED" if flag else "PROFILE_UNVERIFIED", f"User #{user_id}")
    return RedirectResponse("/dashboard/admin?success=Alumni+verification+status+updated!#tab-alumni", status_code=303)


@app.post("/admin/moderation/{report_id}/resolve")
def admin_resolve_report(request: Request, report_id: int, action: str = Form(...), target_type: str = Form(default=""), target_id: int = Form(default=0)):
    user = get_session(request.cookies.get("session_token"))
    if not user or user["role"] != "admin":
        return RedirectResponse("/?error=Access+denied.", status_code=303)
    if action == "remove_post" and target_type == "post" and target_id:
        db.delete_community_post(target_id)
        db.resolve_moderation_report(report_id, user["id"], "resolved")
    elif action == "dismiss":
        db.resolve_moderation_report(report_id, user["id"], "dismissed")
    else:
        db.resolve_moderation_report(report_id, user["id"], "resolved")
    db.log_audit(user["id"], "MODERATION_ACTION", f"Report #{report_id}: {action}")
    return RedirectResponse("/dashboard/admin?success=Moderation+report+updated!#tab-governance", status_code=303)


@app.post("/admin/surveys/create")
def admin_create_survey(request: Request, title: str = Form(...), question: str = Form(...), target_role: str = Form(default="all")):
    user = get_session(request.cookies.get("session_token"))
    if not user or user["role"] != "admin":
        return RedirectResponse("/?error=Access+denied.", status_code=303)
    db.create_survey(user["id"], title, question, target_role)
    return RedirectResponse("/dashboard/admin?success=Feedback+survey+published!#tab-notices", status_code=303)


@app.post("/admin/reminders/profile-update")
def admin_send_profile_reminders(request: Request):
    user = get_session(request.cookies.get("session_token"))
    if not user or user["role"] != "admin":
        return RedirectResponse("/?error=Access+denied.", status_code=303)
    db.create_notification(
        user["id"],
        "all",
        "Profile Tracking Reminder: Keep Your Career & Academic Details Fresh",
        "Please review and update your current company, city, skills, or academic CGPA under My Profile so AI mentor matching and accreditation analytics stay accurate.",
        "all",
    )
    db.log_audit(user["id"], "PROFILE_REMINDER_SENT", "Automated profile update reminder broadcasted")
    return RedirectResponse("/dashboard/admin?success=Profile+update+reminder+sent+to+all+users!#tab-notices", status_code=303)


# ─── Admin: Delete User ───────────────────────────────────────────────────────

@app.post("/admin/users/delete/{user_id}")
def admin_delete_user(request: Request, user_id: int):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user or user["role"] != "admin":
        return RedirectResponse("/?error=Access+denied.", status_code=303)

    if user_id == user["id"]:
        return redirect_with_msg("/dashboard/admin", "You+cannot+delete+your+own+admin+account.", "error")

    success = db.delete_user(user_id)
    if success:
        db.log_audit(user["id"], "USER_DELETED", f"Removed user #{user_id}")
        return redirect_with_msg("/dashboard/admin", "User+profile+removed+successfully.")
    return redirect_with_msg("/dashboard/admin", "Could+not+delete+user.", "error")


# ─── Run Server ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=True)
