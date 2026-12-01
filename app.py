import asyncio
from fastapi import FastAPI, Request, Form, Cookie, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from typing import Optional
import logging
import os
import re
import shutil
import tempfile
import database as db
from auth import hash_password, verify_password, create_session_token, decode_session_token

# ─── App Init ───────────────────────────────────────────────────────────────
app = FastAPI(title="Alumni Tracking & Networking Portal")
logger = logging.getLogger(__name__)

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

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
NAME_RE  = re.compile(r"^[A-Za-z][A-Za-z\s.'-]{1,79}$")


def validate_registration_input(full_name: str, email: str, password: str, confirm_password: str) -> Optional[str]:
    """Validates registration inputs consistently across Student, Alumni, and Admin panels."""
    clean_name = full_name.strip()
    clean_email = email.strip()

    if len(clean_name) < 2 or len(clean_name) > 80:
        return "Full name must be between 2 and 80 characters."
    if not NAME_RE.match(clean_name):
        return "Full name must start with a letter and contain only letters, spaces, dots, hyphens, or apostrophes."
    if not clean_email or len(clean_email) > 150 or not EMAIL_RE.match(clean_email):
        return "Please enter a valid email address (e.g. name@college.edu)."
    if any(ch.isspace() for ch in password):
        return "Password must not contain spaces."
    if len(password) < 8 or len(password) > 64:
        return "Password must be between 8 and 64 characters long."
    if not re.search(r"[A-Z]", password) or not re.search(r"[a-z]", password) or not re.search(r"\d", password):
        return "Password must include at least one uppercase letter, one lowercase letter, and one number."
    if password != confirm_password:
        return "Passwords do not match. Please try again."
    return None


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


def get_session(session_token: Optional[str] = None):
    """Decodes the session token cookie and returns the user dict or None."""
    if not session_token:
        return None
    payload = decode_session_token(session_token)
    if not payload:
        return None
    user = db.get_user_by_id(payload["uid"])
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

    validation_err = validate_registration_input(full_name, email, password, confirm_password)
    if validation_err:
        return render_error(validation_err)

    existing = db.get_user_by_email(email)
    if existing:
        return render_error("An account with this email already exists. Please login instead.")

    hashed = hash_password(password)
    try:
        user_id = db.create_user(email, hashed, role, full_name)
        # Create a skeleton profile row automatically
        db.upsert_profile(user_id, {})
    except Exception as e:
        return render_error(f"Registration failed. Please try a different email. ({str(e)[:60]})")

    return redirect_with_msg("/login", "Registration+successful!+Please+log+in.")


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

    validation_err = validate_registration_input(full_name, email, password, confirm_password)
    if validation_err:
        return admin_accounts_redirect(validation_err.replace(" ", "+"), "error")
    if db.get_user_by_email(email):
        return admin_accounts_redirect("An+account+with+that+email+already+exists.", "error")

    try:
        admin_id = db.create_user(email, hash_password(password), "admin", full_name)
        db.upsert_profile(admin_id, {})
    except Exception:
        logger.exception("Could not create admin account.")
        return admin_accounts_redirect("Could+not+create+admin+account.+Please+check+the+details+and+try+again.", "error")

    return admin_accounts_redirect("Admin+account+created+successfully.")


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

    user = db.get_user_by_email(email)
    if not user:
        return render_error("No account found with that email address.", email)

    if not verify_password(user["password_hash"], password):
        return render_error("Incorrect password. Please try again.", email)

    # Auto-detect role and route to the correct dashboard
    role = user["role"]
    token = create_session_token(user["id"], role, user["email"])
    response = RedirectResponse(f"/dashboard/{role}", status_code=303)
    response.set_cookie(
        key="session_token",
        value=token,
        httponly=True,
        max_age=7 * 24 * 3600,  # 7 days
        samesite="lax"
    )
    return response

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
    return templates.TemplateResponse(
        "profile.html",
        build_tpl_context(request, user, {"profile": profile}, current_user_profile=profile),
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
    avatar_file: UploadFile = File(default=None),
):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user:
        return RedirectResponse("/?error=Session+expired.+Please+login.", status_code=303)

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
    }
    if avatar_url:
        profile_data["avatar_url"] = avatar_url

    db.upsert_profile(user["id"], profile_data)
    return redirect_with_msg("/profile", "Profile+updated+successfully!")


# ─── Admin Dashboard ──────────────────────────────────────────────────────────

@app.get("/dashboard/admin", response_class=HTMLResponse)
async def admin_dashboard(request: Request):
    token = request.cookies.get("session_token")
    user = await run_in_threadpool(get_session, token)
    if not user:
        return RedirectResponse("/login/admin?error=Please+login+to+access+admin+panel.", status_code=303)
    if user["role"] != "admin":
        return RedirectResponse(f"/?error=Access+denied.+This+is+the+Admin+portal.", status_code=303)

    (
        alumni_list, student_list, events, jobs, notifications,
        pending_requests, active_connections, sent_requests, profile, msg_summaries,
    ) = await asyncio.gather(
        run_in_threadpool(db.get_all_profiles, "alumni"),
        run_in_threadpool(db.get_all_profiles, "student"),
        run_in_threadpool(db.get_all_events, user["id"]),
        run_in_threadpool(db.get_all_jobs),
        run_in_threadpool(db.get_notifications_for_role, "admin"),
        run_in_threadpool(db.get_pending_requests, user["id"]),
        run_in_threadpool(db.get_accepted_connections, user["id"]),
        run_in_threadpool(db.get_sent_requests, user["id"]),
        run_in_threadpool(db.get_profile_by_user_id, user["id"]),
        run_in_threadpool(db.get_connection_message_summaries, user["id"]),
    )

    active_connections        = enrich_connections_with_messages(active_connections, msg_summaries)
    connected_peer_ids        = {c["peer_id"] for c in active_connections}
    pending_sent_peer_ids     = {r["receiver_id"] for r in sent_requests if r["status"] == "pending"}
    pending_received_peer_ids = {r["sender_id"]: r["id"] for r in pending_requests}

    ctx = build_tpl_context(request, user, {
        "alumni_list":               alumni_list,
        "student_list":              student_list,
        "events":                    events,
        "jobs":                      jobs,
        "notifications":             notifications,
        "pending_requests":          pending_requests,
        "sent_requests":             sent_requests,
        "active_connections":        active_connections,
        "connected_peer_ids":        connected_peer_ids,
        "pending_sent_peer_ids":     pending_sent_peer_ids,
        "pending_received_peer_ids": pending_received_peer_ids,
        "nav_pending_count":         len(pending_requests),
        "nav_notifications_count":   len(notifications),
    }, current_user_profile=profile)
    return templates.TemplateResponse("dashboard_admin.html", ctx)


# ─── Alumni Dashboard ─────────────────────────────────────────────────────────

@app.get("/dashboard/alumni", response_class=HTMLResponse)
async def alumni_dashboard(request: Request):
    token = request.cookies.get("session_token")
    user = await run_in_threadpool(get_session, token)
    if not user:
        return RedirectResponse("/login/alumni?error=Please+login+to+access+the+alumni+panel.", status_code=303)
    if user["role"] != "alumni":
        return RedirectResponse(f"/?error=Access+denied.+This+is+the+Alumni+portal.", status_code=303)

    (
        profile, student_list, events, notifications, pending_requests,
        active_connections, sent_requests, all_jobs, admin_users, msg_summaries,
    ) = await asyncio.gather(
        run_in_threadpool(db.get_profile_by_user_id, user["id"]),
        run_in_threadpool(db.get_all_profiles, "student"),
        run_in_threadpool(db.get_all_events, user["id"]),
        run_in_threadpool(db.get_notifications_for_role, "alumni"),
        run_in_threadpool(db.get_pending_requests, user["id"]),
        run_in_threadpool(db.get_accepted_connections, user["id"]),
        run_in_threadpool(db.get_sent_requests, user["id"]),
        run_in_threadpool(db.get_all_jobs),
        run_in_threadpool(db.get_all_profiles, "admin"),
        run_in_threadpool(db.get_connection_message_summaries, user["id"]),
    )

    my_posted_jobs = [j for j in all_jobs if j["posted_by"] == user["id"]]

    # Admin users for quick connect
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
        "student_list":              student_list,
        "events":                    events,
        "notifications":             notifications,
        "my_posted_jobs":            my_posted_jobs,
        "pending_requests":          pending_requests,
        "sent_requests":             sent_requests,
        "active_connections":        active_connections,
        "connected_peer_ids":        connected_peer_ids,
        "pending_sent_peer_ids":     pending_sent_peer_ids,
        "pending_received_peer_ids": pending_received_peer_ids,
        "admin_users":               admin_users,
        "admin_user":                admin_user,
        "nav_pending_count":         len(pending_requests),
        "nav_notifications_count":   len(notifications),
    }, current_user_profile=profile)
    return templates.TemplateResponse("dashboard_alumni.html", ctx)


# ─── Student Dashboard ────────────────────────────────────────────────────────

@app.get("/dashboard/student", response_class=HTMLResponse)
async def student_dashboard(request: Request):
    token = request.cookies.get("session_token")
    user = await run_in_threadpool(get_session, token)
    if not user:
        return RedirectResponse("/login/student?error=Please+login+to+access+the+student+panel.", status_code=303)
    if user["role"] != "student":
        return RedirectResponse(f"/?error=Access+denied.+This+is+the+Student+portal.", status_code=303)

    (
        profile, alumni_list, events, notifications, jobs, pending_requests,
        active_connections, sent_requests, admin_users, msg_summaries,
    ) = await asyncio.gather(
        run_in_threadpool(db.get_profile_by_user_id, user["id"]),
        run_in_threadpool(db.get_all_profiles, "alumni"),
        run_in_threadpool(db.get_all_events, user["id"]),
        run_in_threadpool(db.get_notifications_for_role, "student"),
        run_in_threadpool(db.get_all_jobs, student_id=user["id"]),
        run_in_threadpool(db.get_pending_requests, user["id"]),
        run_in_threadpool(db.get_accepted_connections, user["id"]),
        run_in_threadpool(db.get_sent_requests, user["id"]),
        run_in_threadpool(db.get_all_profiles, "admin"),
        run_in_threadpool(db.get_connection_message_summaries, user["id"]),
    )
    admin_user = (
        await run_in_threadpool(db.get_user_by_id, admin_users[0]["user_id"])
        if admin_users else None
    )

    active_connections        = enrich_connections_with_messages(active_connections, msg_summaries)
    connected_peer_ids        = {c["peer_id"] for c in active_connections}
    pending_sent_peer_ids     = {r["receiver_id"] for r in sent_requests if r["status"] == "pending"}
    pending_received_peer_ids = {r["sender_id"]: r["id"] for r in pending_requests}

    # Count jobs applied by this student
    applied_job_count = sum(1 for j in jobs if j.get("has_applied"))

    ctx = build_tpl_context(request, user, {
        "profile":                   profile,
        "alumni_list":               alumni_list,
        "events":                    events,
        "notifications":             notifications,
        "jobs":                      jobs,
        "applied_job_count":         applied_job_count,
        "pending_requests":          pending_requests,
        "sent_requests":             sent_requests,
        "active_connections":        active_connections,
        "connected_peer_ids":        connected_peer_ids,
        "pending_sent_peer_ids":     pending_sent_peer_ids,
        "pending_received_peer_ids": pending_received_peer_ids,
        "admin_users":               admin_users,
        "admin_user":                admin_user,
        "nav_pending_count":         len(pending_requests),
        "nav_notifications_count":   len(notifications),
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


# ─── Events ───────────────────────────────────────────────────────────────────

@app.post("/events/create")
def create_event(
    request: Request,
    title: str = Form(...),
    description: str = Form(...),
    event_date: str = Form(...),
    event_time: str = Form(...),
    venue: str = Form(...),
    category: str = Form(default="Alumni Meet"),
):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user or user["role"] != "admin":
        return RedirectResponse("/?error=Only+HOD+Admin+can+create+events.", status_code=303)

    db.create_event(user["id"], title, description, event_date, event_time, venue, category)
    return redirect_with_msg("/dashboard/admin", "Event+created+and+posted+successfully!")


@app.post("/events/join")
def join_event(
    request: Request,
    event_id: int = Form(...),
):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user:
        return RedirectResponse("/?error=Please+login+first.", status_code=303)

    success = db.join_event(event_id, user["id"])
    if success:
        return redirect_with_msg(f"/dashboard/{user['role']}", "Successfully+joined+the+event!")
    return redirect_with_msg(f"/dashboard/{user['role']}", "You+have+already+joined+this+event.", "info")


# ─── Jobs ─────────────────────────────────────────────────────────────────────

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
):
    token = request.cookies.get("session_token")
    user = get_session(token)
    if not user or user["role"] not in ("admin", "alumni"):
        return RedirectResponse("/?error=Only+Admin+or+Alumni+can+post+jobs.", status_code=303)

    db.create_job(user["id"], title, company, location, job_type, salary_range, description, requirements, apply_link)
    return redirect_with_msg(f"/dashboard/{user['role']}", "Job+opportunity+posted+successfully!")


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
        return redirect_with_msg("/dashboard/student", "Application+submitted+successfully!")
    return redirect_with_msg("/dashboard/student", "You+have+already+applied+for+this+job.", "info")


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

    db.create_notification(user["id"], target_role, title, content)
    return RedirectResponse("/dashboard/admin?success=Notification+broadcasted+successfully!#tab-notices", status_code=303)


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
        return redirect_with_msg("/dashboard/admin", "User+profile+removed+successfully.")
    return redirect_with_msg("/dashboard/admin", "Could+not+delete+user.", "error")


# ─── Run Server ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=True)
