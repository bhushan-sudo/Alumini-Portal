import sqlite3
import logging
import os
import secrets
import tempfile
import threading
from typing import Optional, List, Dict, Any, Tuple
from dotenv import load_dotenv
from auth import hash_password

load_dotenv()
logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip()
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()

HAS_SUPABASE_API = bool(SUPABASE_URL and SUPABASE_KEY)
USE_POSTGRES = DATABASE_URL.startswith(("postgresql://", "postgres://"))
USE_SUPABASE_API = (not USE_POSTGRES) and HAS_SUPABASE_API

if USE_POSTGRES:
    import psycopg2
    from psycopg2.extras import RealDictCursor
    INTEGRITY_ERRORS = (sqlite3.IntegrityError, psycopg2.IntegrityError)
else:
    INTEGRITY_ERRORS = (sqlite3.IntegrityError,)

if HAS_SUPABASE_API:
    from supabase import create_client
    _sb_local = threading.local()
else:
    _sb_local = None

if os.environ.get("VERCEL") or not os.access(BASE_DIR, os.W_OK):
    DB_PATH = os.path.join(tempfile.gettempdir(), "portal.db")
else:
    DB_PATH = os.path.join(BASE_DIR, "portal.db")


def _sb():
    """Returns a thread-local Supabase client to avoid concurrent httpx socket errors."""
    if not USE_SUPABASE_API:
        return None
    client = getattr(_sb_local, "client", None)
    if client is None:
        client = create_client(SUPABASE_URL, SUPABASE_KEY)
        _sb_local.client = client
    return client


def _sb_users_map(user_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    if not user_ids:
        return {}
    rows = _sb().table("users").select("id,email,role,full_name,created_at").in_("id", list(set(user_ids))).execute().data or []
    return {r["id"]: r for r in rows}


def _sb_profiles_map(user_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    if not user_ids:
        return {}
    rows = _sb().table("profiles").select("*").in_("user_id", list(set(user_ids))).execute().data or []
    return {r["user_id"]: r for r in rows}


def _sb_safe(fn, default=None):
    """Safely executes optional V2 Supabase queries if migration tables/columns are pending."""
    try:
        return fn()
    except Exception as exc:
        msg = str(exc)
        if any(code in msg for code in ("PGRST204", "PGRST205", "42P01", "42703", "Could not find")):
            logger.warning("Optional Supabase schema object missing (%s). Run sql/supabase_schema.sql.", msg[:120])
            return default
        raise


def _sb_strip_missing_col(table: str, op: str, payload: Dict[str, Any], match_col: Optional[str] = None, match_val: Any = None):
    """Executes insert/update/upsert and strips any unmigrated optional V2 column if PostgREST rejects it."""
    data = dict(payload)
    for _ in range(len(data) + 1):
        if not data and op in ("update", "upsert"):
            return None
        try:
            q = _sb().table(table)
            if op == "insert":
                return q.insert(data).execute()
            elif op == "upsert":
                return q.upsert(data, on_conflict=match_col or "user_id").execute()
            elif op == "update":
                return q.update(data).eq(match_col, match_val).execute()
        except Exception as exc:
            msg = str(exc)
            if "PGRST204" in msg or "Could not find" in msg:
                dropped = False
                for k in list(data.keys()):
                    if f"'{k}'" in msg:
                        data.pop(k, None)
                        dropped = True
                        break
                if dropped:
                    continue
            raise
    return None


class _PgConnWrapper:
    """Thin wrapper making psycopg2 connection behave like sqlite3.Connection."""
    def __init__(self, pg_conn):
        self._conn = pg_conn

    def execute(self, sql: str, params: tuple = ()):
        cur = self._conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(sql.replace("?", "%s"), params)
        return cur

    def cursor(self):
        return _PgCursorWrapper(self._conn.cursor(cursor_factory=RealDictCursor))

    def commit(self):
        self._conn.commit()

    def close(self):
        self._conn.close()


class _PgCursorWrapper:
    def __init__(self, cur):
        self._cur = cur

    def execute(self, sql: str, params: tuple = ()):
        self._cur.execute(sql.replace("?", "%s"), params)
        return self

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    @property
    def rowcount(self):
        return self._cur.rowcount


def _insert_id(cursor, sql: str, params: tuple = ()) -> int:
    """Executes an INSERT and returns the generated id for both SQLite and Postgres."""
    if USE_POSTGRES:
        cursor.execute(sql.rstrip().rstrip(";") + " RETURNING id", params)
        row = cursor.fetchone()
        return row["id"]
    cursor.execute(sql, params)
    return cursor.lastrowid


def get_db_connection():
    """Returns a database connection (Postgres if DATABASE_URL is set, else SQLite)."""
    if USE_POSTGRES:
        kwargs = {"connect_timeout": 5}
        if "sslmode=" not in DATABASE_URL:
            kwargs["sslmode"] = "require"
        return _PgConnWrapper(psycopg2.connect(DATABASE_URL, **kwargs))
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _init_sqlite_tables(cursor):
    """Creates SQLite tables when running without Supabase."""
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('admin', 'alumni', 'student')),
        full_name TEXT NOT NULL,
        is_active INTEGER DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS profiles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER UNIQUE NOT NULL,
        avatar_url TEXT,
        phone TEXT,
        department TEXT,
        batch_year INTEGER,
        company TEXT,
        designation TEXT,
        experience_years INTEGER,
        linkedin_url TEXT,
        roll_number TEXT,
        current_semester INTEGER,
        cgpa TEXT,
        resume_url TEXT,
        career_interest TEXT,
        skills TEXT,
        bio TEXT,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS message_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sender_id INTEGER NOT NULL,
        receiver_id INTEGER NOT NULL,
        initial_message TEXT,
        status TEXT DEFAULT 'pending' CHECK(status IN ('pending', 'accepted', 'rejected')),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (sender_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY (receiver_id) REFERENCES users(id) ON DELETE CASCADE,
        UNIQUE(sender_id, receiver_id)
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sender_id INTEGER NOT NULL,
        receiver_id INTEGER NOT NULL,
        content TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (sender_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY (receiver_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        posted_by INTEGER NOT NULL,
        title TEXT NOT NULL,
        company TEXT NOT NULL,
        location TEXT,
        job_type TEXT DEFAULT 'Full-Time',
        salary_range TEXT,
        description TEXT NOT NULL,
        requirements TEXT,
        apply_link TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (posted_by) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS job_applications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id INTEGER NOT NULL,
        student_id INTEGER NOT NULL,
        note TEXT,
        status TEXT DEFAULT 'applied',
        applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE,
        FOREIGN KEY (student_id) REFERENCES users(id) ON DELETE CASCADE,
        UNIQUE(job_id, student_id)
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_by INTEGER NOT NULL,
        title TEXT NOT NULL,
        description TEXT NOT NULL,
        event_date TEXT NOT NULL,
        event_time TEXT NOT NULL,
        venue TEXT NOT NULL,
        category TEXT DEFAULT 'Alumni Meet',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS event_participants (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        status TEXT DEFAULT 'joined',
        joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
        UNIQUE(event_id, user_id)
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sender_id INTEGER NOT NULL,
        target_role TEXT DEFAULT 'all' CHECK(target_role IN ('all', 'alumni', 'student')),
        batch_target TEXT DEFAULT 'all',
        title TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (sender_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS password_resets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        reset_code TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        used INTEGER DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS career_timeline (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        organization TEXT NOT NULL,
        kind TEXT DEFAULT 'Work',
        start_year TEXT,
        end_year TEXT,
        description TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS mentorship_slots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        alumni_id INTEGER NOT NULL,
        slot_date TEXT NOT NULL,
        slot_time TEXT NOT NULL,
        topic TEXT NOT NULL,
        mode TEXT DEFAULT 'Online',
        meeting_link TEXT,
        status TEXT DEFAULT 'open',
        booked_by INTEGER,
        booking_note TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (alumni_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS resume_reviews (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        student_id INTEGER NOT NULL,
        reviewer_id INTEGER NOT NULL,
        resume_url TEXT NOT NULL,
        target_role TEXT,
        notes TEXT,
        feedback TEXT,
        status TEXT DEFAULT 'pending',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (student_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY (reviewer_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS community_posts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        author_id INTEGER NOT NULL,
        post_type TEXT DEFAULT 'story',
        title TEXT NOT NULL,
        company TEXT,
        content TEXT NOT NULL,
        resource_url TEXT,
        event_date TEXT,
        tags TEXT,
        likes_count INTEGER DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (author_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS discussion_groups (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        category TEXT DEFAULT 'Interest',
        batch_year TEXT,
        description TEXT,
        created_by INTEGER,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS discussion_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        content TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (group_id) REFERENCES discussion_groups(id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS moderation_reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        reporter_id INTEGER NOT NULL,
        target_type TEXT NOT NULL,
        target_id INTEGER NOT NULL,
        reason TEXT NOT NULL,
        status TEXT DEFAULT 'open',
        resolved_by INTEGER,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS surveys (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_by INTEGER NOT NULL,
        title TEXT NOT NULL,
        question TEXT NOT NULL,
        target_role TEXT DEFAULT 'all',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS survey_responses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        survey_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        rating INTEGER DEFAULT 5,
        comment TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(survey_id, user_id)
    );
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS audit_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        actor_id INTEGER,
        action TEXT NOT NULL,
        details TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    ''')

    alter_statements = [
        "ALTER TABLE users ADD COLUMN approval_status TEXT DEFAULT 'approved'",
        "ALTER TABLE profiles ADD COLUMN city TEXT",
        "ALTER TABLE profiles ADD COLUMN country TEXT DEFAULT 'India'",
        "ALTER TABLE profiles ADD COLUMN industry TEXT",
        "ALTER TABLE profiles ADD COLUMN privacy_level TEXT DEFAULT 'public'",
        "ALTER TABLE profiles ADD COLUMN is_verified INTEGER DEFAULT 0",
        "ALTER TABLE profiles ADD COLUMN target_role TEXT",
        "ALTER TABLE events ADD COLUMN event_mode TEXT DEFAULT 'Offline'",
        "ALTER TABLE events ADD COLUMN batch_target TEXT DEFAULT 'all'",
        "ALTER TABLE events ADD COLUMN alumni_event_code TEXT",
        "ALTER TABLE events ADD COLUMN student_event_code TEXT",
        "ALTER TABLE event_participants ADD COLUMN checkin_code TEXT",
        "ALTER TABLE event_participants ADD COLUMN attendance_status TEXT DEFAULT 'registered'",
        "ALTER TABLE event_participants ADD COLUMN checked_in_at TEXT",
        "ALTER TABLE jobs ADD COLUMN is_referral INTEGER DEFAULT 0",
        "ALTER TABLE jobs ADD COLUMN referred_student_id INTEGER",
        "ALTER TABLE notifications ADD COLUMN batch_target TEXT DEFAULT 'all'",
        "ALTER TABLE users ADD COLUMN email_verified INTEGER DEFAULT 0",
    ]
    for stmt in alter_statements:
        try:
            cursor.execute(stmt)
        except sqlite3.OperationalError:
            pass


def init_db():
    """Initializes tables (SQLite) and seeds the default admin account if not present."""
    global USE_POSTGRES, USE_SUPABASE_API

    if USE_POSTGRES:
        try:
            conn = get_db_connection()
            conn.execute("SELECT 1")
            conn.close()
        except Exception as pg_exc:
            if HAS_SUPABASE_API:
                logger.warning("Direct Postgres connection failed (%s); falling back to Supabase REST API.", pg_exc)
                USE_POSTGRES = False
                USE_SUPABASE_API = True
            else:
                raise

    if USE_SUPABASE_API:
        res = _sb().table("users").select("id,password_hash").eq("role", "admin").limit(1).execute().data
        if not res:
            admin_pwd = hash_password("admin123")
            inserted = _sb().table("users").insert({
                "email": "admin@portal.edu",
                "password_hash": admin_pwd,
                "role": "admin",
                "full_name": "Dr. Ramesh Sharma (HOD - CSE)",
                "email_verified": True,
            }).execute().data
            admin_id = inserted[0]["id"]
            _sb().table("profiles").upsert({
                "user_id": admin_id,
                "department": "Computer Science & Engineering",
                "designation": "Head of Department (HOD)",
                "bio": "Overseeing student career guidance and alumni networking.",
            }, on_conflict="user_id").execute()
            _sb().table("notifications").insert({
                "sender_id": admin_id,
                "target_role": "all",
                "title": "Welcome to Alumni Tracking & Networking Portal",
                "content": "Welcome to the centralized portal for Alumni, Students, and Administration. Connect, mentor, and explore opportunities!",
            }).execute()
        elif res[0].get("password_hash", "").startswith("REPLACE_WITH_"):
            _sb().table("users").update({"password_hash": hash_password("admin123")}).eq("id", res[0]["id"]).execute()
        return

    conn = get_db_connection()
    cursor = conn.cursor()

    if not USE_POSTGRES:
        _init_sqlite_tables(cursor)

    cursor.execute("SELECT id FROM users WHERE role = 'admin' LIMIT 1")
    admin = cursor.fetchone()
    if not admin:
        admin_pwd = hash_password("admin123")
        admin_id = _insert_id(cursor, '''
            INSERT INTO users (email, password_hash, role, full_name, email_verified)
            VALUES (?, ?, 'admin', 'Dr. Ramesh Sharma (HOD - CSE)', 1)
        ''', ("admin@portal.edu", admin_pwd))
        cursor.execute('''
            INSERT INTO profiles (user_id, department, designation, bio)
            VALUES (?, 'Computer Science & Engineering', 'Head of Department (HOD)', 'Overseeing student career guidance and alumni networking.')
        ''', (admin_id,))
        cursor.execute('''
            INSERT INTO notifications (sender_id, target_role, title, content)
            VALUES (?, 'all', 'Welcome to Alumni Tracking & Networking Portal', 'Welcome to the centralized portal for Alumni, Students, and Administration. Connect, mentor, and explore opportunities!')
        ''', (admin_id,))

    # Ensure the admin account is always treated as email-verified
    cursor.execute("UPDATE users SET email_verified = 1 WHERE role = 'admin'")

    conn.commit()
    conn.close()


# ----------------- User Queries -----------------

def get_user_by_email(email: str) -> Optional[Dict[str, Any]]:
    if USE_SUPABASE_API:
        rows = _sb().table("users").select("*").ilike("email", email.strip()).limit(1).execute().data
        return rows[0] if rows else None
    conn = get_db_connection()
    user = conn.execute("SELECT * FROM users WHERE LOWER(email) = LOWER(?)", (email.strip(),)).fetchone()
    conn.close()
    return dict(user) if user else None


def get_user_by_id(user_id: int) -> Optional[Dict[str, Any]]:
    if USE_SUPABASE_API:
        rows = _sb().table("users").select("*").eq("id", user_id).limit(1).execute().data
        return rows[0] if rows else None
    conn = get_db_connection()
    user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    conn.close()
    return dict(user) if user else None


def create_user(email: str, password_hash: str, role: str, full_name: str, approval_status: str = "approved",
                is_active: bool = True) -> int:
    if USE_SUPABASE_API:
        res = _sb_strip_missing_col("users", "insert", {
            "email": email.strip().lower(),
            "password_hash": password_hash,
            "role": role,
            "full_name": full_name.strip(),
            "approval_status": approval_status,
            "is_active": is_active,
        })
        return res.data[0]["id"]
    conn = get_db_connection()
    cursor = conn.cursor()
    user_id = _insert_id(
        cursor,
        "INSERT INTO users (email, password_hash, role, full_name, approval_status, is_active) VALUES (?, ?, ?, ?, ?, ?)",
        (email.strip().lower(), password_hash, role, full_name.strip(), approval_status, 1 if is_active else 0)
    )
    conn.commit()
    conn.close()
    return user_id


def set_user_approval_status(user_id: int, status: str) -> bool:
    if status not in ("pending", "approved", "rejected"):
        return False
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("users").update({"approval_status": status}).eq("id", user_id).execute())
        return bool(res and res.data)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("UPDATE users SET approval_status = ? WHERE id = ?", (status, user_id))
    ok = cur.rowcount > 0
    conn.commit()
    conn.close()
    return ok


def activate_user(user_id: int) -> bool:
    """Activates an account after its owner proved email ownership via OTP
    (used by the protected admin provisioning flow). Sets is_active + approved;
    approval_status is stripped automatically if that column is not migrated yet."""
    if USE_SUPABASE_API:
        res = _sb_strip_missing_col(
            "users", "update",
            {"is_active": True, "approval_status": "approved", "email_verified": 1},
            "id", user_id,
        )
        return bool(res and res.data)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("UPDATE users SET is_active = 1, approval_status = 'approved', email_verified = 1 WHERE id = ?", (user_id,))
    ok = cur.rowcount > 0
    conn.commit()
    conn.close()
    return ok


def set_email_verified(user_id: int, is_verified: bool = True) -> bool:
    """Sets the email_verified flag on a user account (e.g. after OTP
    verification during self-registration)."""
    if USE_SUPABASE_API:
        res = _sb_strip_missing_col(
            "users", "update",
            {"email_verified": 1 if is_verified else 0},
            "id", user_id,
        )
        return True if res is None else bool(res.data)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("UPDATE users SET email_verified = ? WHERE id = ?", (1 if is_verified else 0, user_id))
    ok = cur.rowcount > 0
    conn.commit()
    conn.close()
    return ok


def update_user_password(user_id: int, new_password_hash: str) -> bool:
    if USE_SUPABASE_API:
        res = _sb().table("users").update({"password_hash": new_password_hash}).eq("id", user_id).execute()
        return bool(res.data)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_password_hash, user_id))
    ok = cur.rowcount > 0
    conn.commit()
    conn.close()
    return ok


# ----------------- Profile Queries -----------------

def get_profile_by_user_id(user_id: int) -> Optional[Dict[str, Any]]:
    if USE_SUPABASE_API:
        prows = _sb().table("profiles").select("*").eq("user_id", user_id).limit(1).execute().data
        if not prows:
            return None
        user = get_user_by_id(user_id)
        if not user:
            return None
        merged = dict(prows[0])
        merged.update({
            "email": user["email"],
            "role": user["role"],
            "full_name": user["full_name"],
            "joined_date": user["created_at"],
        })
        return merged
    conn = get_db_connection()
    profile = conn.execute('''
        SELECT p.*, u.email, u.role, u.full_name, u.created_at as joined_date
        FROM profiles p
        JOIN users u ON u.id = p.user_id
        WHERE p.user_id = ?
    ''', (user_id,)).fetchone()
    conn.close()
    return dict(profile) if profile else None


def upsert_profile(user_id: int, profile_data: dict):
    fields = [
        "avatar_url", "phone", "department", "batch_year", "company",
        "designation", "experience_years", "linkedin_url", "roll_number",
        "current_semester", "cgpa", "resume_url", "career_interest",
        "skills", "bio", "city", "country", "industry", "privacy_level",
        "target_role"
    ]
    if USE_SUPABASE_API:
        payload = {"user_id": user_id}
        for f in fields:
            if f in profile_data:
                payload[f] = profile_data[f]
        _sb_strip_missing_col("profiles", "upsert", payload, "user_id")
        if profile_data.get("full_name"):
            _sb().table("users").update({"full_name": profile_data["full_name"]}).eq("id", user_id).execute()
        return

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM profiles WHERE user_id = ?", (user_id,))
    exists = cursor.fetchone()
    values = [profile_data.get(f) for f in fields]

    if exists:
        set_clause = ", ".join([f"{f} = ?" for f in fields]) + ", updated_at = CURRENT_TIMESTAMP"
        cursor.execute(f"UPDATE profiles SET {set_clause} WHERE user_id = ?", (*values, user_id))
    else:
        placeholders = ", ".join(["?"] * len(fields))
        field_names = ", ".join(fields)
        cursor.execute(
            f"INSERT INTO profiles (user_id, {field_names}) VALUES (?, {placeholders})",
            (user_id, *values)
        )

    if "full_name" in profile_data and profile_data["full_name"]:
        cursor.execute("UPDATE users SET full_name = ? WHERE id = ?", (profile_data["full_name"], user_id))

    conn.commit()
    conn.close()


def set_profile_verified(user_id: int, is_verified: bool) -> bool:
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("profiles").update({"is_verified": is_verified}).eq("user_id", user_id).execute())
        return bool(res and res.data)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("UPDATE profiles SET is_verified = ? WHERE user_id = ?", (1 if is_verified else 0, user_id))
    ok = cur.rowcount > 0
    conn.commit()
    conn.close()
    return ok


def get_all_profiles(role: Optional[str] = None) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        q = _sb().table("users").select("*")
        if role:
            q = q.eq("role", role)
        users = q.order("created_at", desc=True).execute().data or []
        pmap = _sb_profiles_map([u["id"] for u in users])
        result = []
        for u in users:
            p = pmap.get(u["id"], {})
            result.append({
                "user_id": u["id"],
                "email": u["email"],
                "role": u["role"],
                "full_name": u["full_name"],
                "approval_status": u.get("approval_status", "approved"),
                "created_at": u["created_at"],
                "avatar_url": p.get("avatar_url"),
                "department": p.get("department"),
                "company": p.get("company"),
                "designation": p.get("designation"),
                "experience_years": p.get("experience_years"),
                "batch_year": p.get("batch_year"),
                "roll_number": p.get("roll_number"),
                "current_semester": p.get("current_semester"),
                "cgpa": p.get("cgpa"),
                "skills": p.get("skills"),
                "phone": p.get("phone"),
                "bio": p.get("bio"),
                "linkedin_url": p.get("linkedin_url"),
                "city": p.get("city"),
                "country": p.get("country") or "India",
                "industry": p.get("industry"),
                "privacy_level": p.get("privacy_level") or "public",
                "is_verified": bool(p.get("is_verified", False)),
                "target_role": p.get("target_role"),
                "career_interest": p.get("career_interest"),
                "resume_url": p.get("resume_url"),
            })
        return result

    conn = get_db_connection()
    query = '''
        SELECT u.id as user_id, u.email, u.role, u.full_name, u.approval_status, u.created_at,
               p.avatar_url, p.department, p.company, p.designation, p.experience_years, p.batch_year,
               p.roll_number, p.current_semester, p.cgpa, p.skills, p.phone, p.bio, p.linkedin_url,
               p.city, p.country, p.industry, p.privacy_level, p.is_verified, p.target_role,
               p.career_interest, p.resume_url
        FROM users u
        LEFT JOIN profiles p ON u.id = p.user_id
    '''
    params = []
    if role:
        query += " WHERE u.role = ?"
        params.append(role)
    query += " ORDER BY u.created_at DESC"

    rows = conn.execute(query, tuple(params)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ----------------- Message Request & Messaging Queries -----------------

def get_connection_status(user_a: int, user_b: int) -> Optional[Dict[str, Any]]:
    if USE_SUPABASE_API:
        rows = _sb().table("message_requests").select("*").or_(
            f"and(sender_id.eq.{user_a},receiver_id.eq.{user_b}),and(sender_id.eq.{user_b},receiver_id.eq.{user_a})"
        ).limit(1).execute().data
        return rows[0] if rows else None
    conn = get_db_connection()
    req = conn.execute('''
        SELECT * FROM message_requests
        WHERE (sender_id = ? AND receiver_id = ?)
           OR (sender_id = ? AND receiver_id = ?)
        LIMIT 1
    ''', (user_a, user_b, user_b, user_a)).fetchone()
    conn.close()
    return dict(req) if req else None


def send_message_request(sender_id: int, receiver_id: int, initial_message: str = "") -> bool:
    msg = initial_message.strip()
    existing = get_connection_status(sender_id, receiver_id)
    if existing:
        if existing["status"] == "rejected":
            if USE_SUPABASE_API:
                res = _sb().table("message_requests").update({
                    "sender_id": sender_id,
                    "receiver_id": receiver_id,
                    "initial_message": msg,
                    "status": "pending",
                }).eq("id", existing["id"]).execute()
                return bool(res.data)
            conn = get_db_connection()
            cursor = conn.cursor()
            cursor.execute('''
                UPDATE message_requests
                SET sender_id = ?, receiver_id = ?, initial_message = ?, status = 'pending', updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            ''', (sender_id, receiver_id, msg, existing["id"]))
            updated = cursor.rowcount > 0
            conn.commit()
            conn.close()
            return updated
        return False

    if USE_SUPABASE_API:
        try:
            _sb().table("message_requests").insert({
                "sender_id": sender_id,
                "receiver_id": receiver_id,
                "initial_message": msg,
                "status": "pending",
            }).execute()
            return True
        except Exception:
            return False
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute('''
            INSERT INTO message_requests (sender_id, receiver_id, initial_message, status)
            VALUES (?, ?, ?, 'pending')
        ''', (sender_id, receiver_id, msg))
        conn.commit()
        success = True
    except INTEGRITY_ERRORS:
        success = False
    finally:
        conn.close()
    return success


def update_message_request_status(request_id: int, receiver_id: int, new_status: str) -> bool:
    if new_status not in ('accepted', 'rejected'):
        return False
    if USE_SUPABASE_API:
        res = _sb().table("message_requests").update({"status": new_status}).eq("id", request_id).eq("receiver_id", receiver_id).execute()
        return bool(res.data)
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE message_requests
        SET status = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = ? AND receiver_id = ?
    ''', (new_status, request_id, receiver_id))
    rows_affected = cursor.rowcount
    conn.commit()
    conn.close()
    return rows_affected > 0


def get_pending_requests(user_id: int) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        reqs = _sb().table("message_requests").select("*").eq("receiver_id", user_id).eq("status", "pending").order("created_at", desc=True).execute().data or []
        sids = [r["sender_id"] for r in reqs]
        umap = _sb_users_map(sids)
        pmap = _sb_profiles_map(sids)
        out = []
        for r in reqs:
            u = umap.get(r["sender_id"], {})
            p = pmap.get(r["sender_id"], {})
            out.append({
                **r,
                "sender_name": u.get("full_name", ""),
                "sender_role": u.get("role", ""),
                "sender_email": u.get("email", ""),
                "sender_avatar": p.get("avatar_url"),
                "department": p.get("department"),
                "company": p.get("company"),
                "designation": p.get("designation"),
                "batch_year": p.get("batch_year"),
                "roll_number": p.get("roll_number"),
            })
        return out
    conn = get_db_connection()
    rows = conn.execute('''
        SELECT mr.*, u.full_name as sender_name, u.role as sender_role, u.email as sender_email,
               p.avatar_url as sender_avatar, p.department, p.company, p.designation, p.batch_year, p.roll_number
        FROM message_requests mr
        JOIN users u ON mr.sender_id = u.id
        LEFT JOIN profiles p ON u.id = p.user_id
        WHERE mr.receiver_id = ? AND mr.status = 'pending'
        ORDER BY mr.created_at DESC
    ''', (user_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_sent_requests(user_id: int) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        reqs = _sb().table("message_requests").select("*").eq("sender_id", user_id).order("created_at", desc=True).execute().data or []
        rids = [r["receiver_id"] for r in reqs]
        umap = _sb_users_map(rids)
        pmap = _sb_profiles_map(rids)
        out = []
        for r in reqs:
            u = umap.get(r["receiver_id"], {})
            p = pmap.get(r["receiver_id"], {})
            out.append({
                **r,
                "receiver_name": u.get("full_name", ""),
                "receiver_role": u.get("role", ""),
                "receiver_avatar": p.get("avatar_url"),
                "department": p.get("department"),
                "company": p.get("company"),
                "designation": p.get("designation"),
            })
        return out
    conn = get_db_connection()
    rows = conn.execute('''
        SELECT mr.*, u.full_name as receiver_name, u.role as receiver_role,
               p.avatar_url as receiver_avatar, p.department, p.company, p.designation
        FROM message_requests mr
        JOIN users u ON mr.receiver_id = u.id
        LEFT JOIN profiles p ON u.id = p.user_id
        WHERE mr.sender_id = ?
        ORDER BY mr.created_at DESC
    ''', (user_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_accepted_connections(user_id: int) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        reqs = _sb().table("message_requests").select("*").eq("status", "accepted").or_(
            f"sender_id.eq.{user_id},receiver_id.eq.{user_id}"
        ).order("updated_at", desc=True).execute().data or []
        peer_ids = [r["receiver_id"] if r["sender_id"] == user_id else r["sender_id"] for r in reqs]
        umap = _sb_users_map(peer_ids)
        pmap = _sb_profiles_map(peer_ids)
        out = []
        for r in reqs:
            pid = r["receiver_id"] if r["sender_id"] == user_id else r["sender_id"]
            u = umap.get(pid, {})
            p = pmap.get(pid, {})
            out.append({
                "request_id": r["id"],
                "peer_id": pid,
                "full_name": u.get("full_name", ""),
                "role": u.get("role", ""),
                "email": u.get("email", ""),
                "avatar_url": p.get("avatar_url"),
                "department": p.get("department"),
                "company": p.get("company"),
                "designation": p.get("designation"),
                "batch_year": p.get("batch_year"),
                "roll_number": p.get("roll_number"),
            })
        return out
    conn = get_db_connection()
    rows = conn.execute('''
        SELECT mr.id as request_id,
               CASE WHEN mr.sender_id = ? THEN mr.receiver_id ELSE mr.sender_id END as peer_id,
               u.full_name, u.role, u.email,
               p.avatar_url, p.department, p.company, p.designation, p.batch_year, p.roll_number
        FROM message_requests mr
        JOIN users u ON u.id = CASE WHEN mr.sender_id = ? THEN mr.receiver_id ELSE mr.sender_id END
        LEFT JOIN profiles p ON u.id = p.user_id
        WHERE (mr.sender_id = ? OR mr.receiver_id = ?) AND mr.status = 'accepted'
        ORDER BY mr.updated_at DESC
    ''', (user_id, user_id, user_id, user_id)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def can_communicate(user_a: int, user_b: int) -> bool:
    if USE_SUPABASE_API:
        rows = _sb().table("message_requests").select("id").eq("status", "accepted").or_(
            f"and(sender_id.eq.{user_a},receiver_id.eq.{user_b}),and(sender_id.eq.{user_b},receiver_id.eq.{user_a})"
        ).limit(1).execute().data
        return bool(rows)
    conn = get_db_connection()
    row = conn.execute('''
        SELECT id FROM message_requests
        WHERE status = 'accepted'
          AND ((sender_id = ? AND receiver_id = ?) OR (sender_id = ? AND receiver_id = ?))
    ''', (user_a, user_b, user_b, user_a)).fetchone()
    conn.close()
    return row is not None


def insert_message(sender_id: int, receiver_id: int, content: str) -> Optional[int]:
    if not can_communicate(sender_id, receiver_id):
        return None
    if USE_SUPABASE_API:
        rows = _sb().table("messages").insert({
            "sender_id": sender_id,
            "receiver_id": receiver_id,
            "content": content.strip(),
        }).execute().data
        return rows[0]["id"]
    conn = get_db_connection()
    cursor = conn.cursor()
    msg_id = _insert_id(cursor, '''
        INSERT INTO messages (sender_id, receiver_id, content)
        VALUES (?, ?, ?)
    ''', (sender_id, receiver_id, content.strip()))
    conn.commit()
    conn.close()
    return msg_id


def get_conversation_history(user_a: int, user_b: int) -> List[Dict[str, Any]]:
    if not can_communicate(user_a, user_b):
        return []
    if USE_SUPABASE_API:
        msgs = _sb().table("messages").select("*").or_(
            f"and(sender_id.eq.{user_a},receiver_id.eq.{user_b}),and(sender_id.eq.{user_b},receiver_id.eq.{user_a})"
        ).order("created_at", desc=False).execute().data or []
        umap = _sb_users_map([user_a, user_b])
        return [{
            **m,
            "sender_name": umap.get(m["sender_id"], {}).get("full_name", ""),
            "sender_role": umap.get(m["sender_id"], {}).get("role", ""),
        } for m in msgs]
    conn = get_db_connection()
    rows = conn.execute('''
        SELECT m.*, u.full_name as sender_name, u.role as sender_role
        FROM messages m
        JOIN users u ON m.sender_id = u.id
        WHERE (m.sender_id = ? AND m.receiver_id = ?)
           OR (m.sender_id = ? AND m.receiver_id = ?)
        ORDER BY m.created_at ASC
    ''', (user_a, user_b, user_b, user_a)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_connection_message_summaries(user_id: int) -> Dict[int, Dict[str, Any]]:
    """Returns per-peer message counts and latest message metadata for a user."""
    if USE_SUPABASE_API:
        msgs = _sb().table("messages").select("id,sender_id,receiver_id,content,created_at").or_(
            f"sender_id.eq.{user_id},receiver_id.eq.{user_id}"
        ).order("id", desc=True).execute().data or []
    else:
        conn = get_db_connection()
        rows = conn.execute('''
            SELECT id, sender_id, receiver_id, content, created_at
            FROM messages
            WHERE sender_id = ? OR receiver_id = ?
            ORDER BY id DESC
        ''', (user_id, user_id)).fetchall()
        conn.close()
        msgs = [dict(r) for r in rows]

    summaries: Dict[int, Dict[str, Any]] = {}
    for m in msgs:
        peer_id = m["receiver_id"] if m["sender_id"] == user_id else m["sender_id"]
        if peer_id not in summaries:
            summaries[peer_id] = {
                "message_count": 1,
                "last_message": m["content"],
                "last_message_at": m["created_at"],
                "last_sender_id": m["sender_id"],
            }
        else:
            summaries[peer_id]["message_count"] += 1
    return summaries


def get_user_activity_summary(user_id: int, role: str) -> Dict[str, Any]:
    """Returns lightweight counts and latest IDs for live activity polling."""
    pending_count = len(get_pending_requests(user_id))
    connections_count = len(get_accepted_connections(user_id))
    # Broadcasts addressed to this user — never count your own sends.
    notifs = [n for n in get_notifications_for_role(role) if n.get("sender_id") != user_id]
    if USE_SUPABASE_API:
        latest_msg = _sb().table("messages").select("id").or_(
            f"sender_id.eq.{user_id},receiver_id.eq.{user_id}"
        ).order("id", desc=True).limit(1).execute().data or []
        latest_msg_id = latest_msg[0]["id"] if latest_msg else 0
    else:
        conn = get_db_connection()
        row = conn.execute(
            "SELECT id FROM messages WHERE sender_id = ? OR receiver_id = ? ORDER BY id DESC LIMIT 1",
            (user_id, user_id),
        ).fetchone()
        conn.close()
        latest_msg_id = row["id"] if row else 0

    return {
        "pending_requests_count": pending_count,
        "active_connections_count": connections_count,
        "notifications_count": len(notifs),
        "latest_notification_id": notifs[0]["id"] if notifs else 0,
        "notification_ids": [n["id"] for n in notifs],
        "latest_message_id": latest_msg_id,
    }


# ----------------- Jobs & Applications -----------------

def create_job(posted_by: int, title: str, company: str, location: str, job_type: str, salary_range: str, description: str, requirements: str, apply_link: str, is_referral: bool = False, referred_student_id: Optional[int] = None) -> int:
    if USE_SUPABASE_API:
        res = _sb_strip_missing_col("jobs", "insert", {
            "posted_by": posted_by,
            "title": title.strip(),
            "company": company.strip(),
            "location": location.strip(),
            "job_type": job_type,
            "salary_range": salary_range.strip(),
            "description": description.strip(),
            "requirements": requirements.strip(),
            "apply_link": apply_link.strip(),
            "is_referral": is_referral,
            "referred_student_id": referred_student_id,
        })
        job_id = res.data[0]["id"]
    else:
        conn = get_db_connection()
        cursor = conn.cursor()
        job_id = _insert_id(cursor, '''
            INSERT INTO jobs (posted_by, title, company, location, job_type, salary_range, description, requirements, apply_link, is_referral, referred_student_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (posted_by, title.strip(), company.strip(), location.strip(), job_type, salary_range.strip(), description.strip(), requirements.strip(), apply_link.strip(), 1 if is_referral else 0, referred_student_id))
        conn.commit()
        conn.close()

    if referred_student_id:
        refer_student_to_job(job_id, referred_student_id, "Referred directly by Alumni")
    return job_id


def refer_student_to_job(job_id: int, student_id: int, note: str = "Referred by Alumni") -> bool:
    if USE_SUPABASE_API:
        existing = _sb().table("job_applications").select("id").eq("job_id", job_id).eq("student_id", student_id).execute().data
        if existing:
            _sb().table("job_applications").update({"status": "referred", "note": note}).eq("id", existing[0]["id"]).execute()
            return True
        _sb().table("job_applications").insert({"job_id": job_id, "student_id": student_id, "note": note, "status": "referred"}).execute()
        return True
    conn = get_db_connection()
    cur = conn.cursor()
    row = cur.execute("SELECT id FROM job_applications WHERE job_id = ? AND student_id = ?", (job_id, student_id)).fetchone()
    if row:
        cur.execute("UPDATE job_applications SET status = 'referred', note = ? WHERE id = ?", (note, row["id"]))
    else:
        cur.execute("INSERT INTO job_applications (job_id, student_id, note, status) VALUES (?, ?, ?, 'referred')", (job_id, student_id, note))
    conn.commit()
    conn.close()
    return True


def update_job_application_status(application_id: int, new_status: str) -> bool:
    if new_status not in ("applied", "shortlisted", "referred", "interview", "selected", "rejected"):
        return False
    if USE_SUPABASE_API:
        res = _sb().table("job_applications").update({"status": new_status}).eq("id", application_id).execute()
        return bool(res.data)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("UPDATE job_applications SET status = ? WHERE id = ?", (new_status, application_id))
    ok = cur.rowcount > 0
    conn.commit()
    conn.close()
    return ok


def get_student_applications(student_id: int) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        apps = _sb().table("job_applications").select("*").eq("student_id", student_id).order("applied_at", desc=True).execute().data or []
        if not apps:
            return []
        jobs = _sb().table("jobs").select("id,title,company,location,job_type").in_("id", [a["job_id"] for a in apps]).execute().data or []
        jmap = {j["id"]: j for j in jobs}
        return [{**a, **(jmap.get(a["job_id"], {}))} for a in apps]
    conn = get_db_connection()
    rows = conn.execute('''
        SELECT ja.*, j.title, j.company, j.location, j.job_type
        FROM job_applications ja
        JOIN jobs j ON ja.job_id = j.id
        WHERE ja.student_id = ?
        ORDER BY ja.applied_at DESC
    ''', (student_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_all_jobs(student_id: Optional[int] = None) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        jobs = _sb().table("jobs").select("*").order("created_at", desc=True).execute().data or []
        umap = _sb_users_map([j["posted_by"] for j in jobs])
        apps = _sb().table("job_applications").select("job_id,student_id").execute().data or []
        counts: Dict[int, int] = {}
        applied_jobs = set()
        for a in apps:
            counts[a["job_id"]] = counts.get(a["job_id"], 0) + 1
            if student_id and a["student_id"] == student_id:
                applied_jobs.add(a["job_id"])
        out = []
        for j in jobs:
            u = umap.get(j["posted_by"], {})
            item = {
                **j,
                "poster_name": u.get("full_name", ""),
                "poster_role": u.get("role", ""),
                "total_applicants": counts.get(j["id"], 0),
            }
            if student_id:
                item["has_applied"] = j["id"] in applied_jobs
            out.append(item)
        return out

    conn = get_db_connection()
    query = '''
        SELECT j.*, u.full_name as poster_name, u.role as poster_role,
               (SELECT COUNT(*) FROM job_applications ja WHERE ja.job_id = j.id) as total_applicants
        FROM jobs j
        JOIN users u ON j.posted_by = u.id
        ORDER BY j.created_at DESC
    '''
    rows = conn.execute(query).fetchall()
    jobs = [dict(r) for r in rows]

    if student_id:
        applied_jobs = {
            r["job_id"] for r in conn.execute(
                "SELECT job_id FROM job_applications WHERE student_id = ?", (student_id,)
            ).fetchall()
        }
        for j in jobs:
            j["has_applied"] = j["id"] in applied_jobs

    conn.close()
    return jobs


def apply_for_job(job_id: int, student_id: int, note: str = "") -> bool:
    if USE_SUPABASE_API:
        try:
            _sb().table("job_applications").insert({
                "job_id": job_id,
                "student_id": student_id,
                "note": note.strip(),
            }).execute()
            return True
        except Exception:
            return False
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute('''
            INSERT INTO job_applications (job_id, student_id, note)
            VALUES (?, ?, ?)
        ''', (job_id, student_id, note.strip()))
        conn.commit()
        success = True
    except INTEGRITY_ERRORS:
        success = False
    finally:
        conn.close()
    return success


def get_job_applications(job_id: int) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        apps = _sb().table("job_applications").select("*").eq("job_id", job_id).order("applied_at", desc=True).execute().data or []
        sids = [a["student_id"] for a in apps]
        umap = _sb_users_map(sids)
        pmap = _sb_profiles_map(sids)
        out = []
        for a in apps:
            u = umap.get(a["student_id"], {})
            p = pmap.get(a["student_id"], {})
            out.append({
                **a,
                "full_name": u.get("full_name", ""),
                "email": u.get("email", ""),
                "roll_number": p.get("roll_number"),
                "cgpa": p.get("cgpa"),
                "department": p.get("department"),
                "resume_url": p.get("resume_url"),
                "skills": p.get("skills"),
            })
        return out
    conn = get_db_connection()
    rows = conn.execute('''
        SELECT ja.*, u.full_name, u.email, p.roll_number, p.cgpa, p.department, p.resume_url, p.skills
        FROM job_applications ja
        JOIN users u ON ja.student_id = u.id
        LEFT JOIN profiles p ON u.id = p.user_id
        WHERE ja.job_id = ?
        ORDER BY ja.applied_at DESC
    ''', (job_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ----------------- Events & Participation -----------------

def create_event(created_by: int, title: str, description: str, event_date: str, event_time: str, venue: str, category: str, event_mode: str = "Offline", batch_target: str = "all") -> int:
    code_suffix = secrets.token_hex(2).upper()
    alumni_code = f"ASM-EVT-ALU-{code_suffix}"
    student_code = f"ASM-EVT-STU-{code_suffix}"
    if USE_SUPABASE_API:
        res = _sb_strip_missing_col("events", "insert", {
            "created_by": created_by,
            "title": title.strip(),
            "description": description.strip(),
            "event_date": event_date.strip(),
            "event_time": event_time.strip(),
            "venue": venue.strip(),
            "category": category.strip(),
            "event_mode": event_mode,
            "batch_target": batch_target.strip() or "all",
            "alumni_event_code": alumni_code,
            "student_event_code": student_code,
        })
        eid = res.data[0]["id"]
        _sb_strip_missing_col("events", "update", {
            "alumni_event_code": f"ASM-EVT{eid}-ALU-{code_suffix}",
            "student_event_code": f"ASM-EVT{eid}-STU-{code_suffix}",
        }, "id", eid)
        return eid
    conn = get_db_connection()
    cursor = conn.cursor()
    event_id = _insert_id(cursor, '''
        INSERT INTO events (created_by, title, description, event_date, event_time, venue, category, event_mode, batch_target, alumni_event_code, student_event_code)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (created_by, title.strip(), description.strip(), event_date.strip(), event_time.strip(), venue.strip(), category.strip(), event_mode, batch_target.strip() or "all", alumni_code, student_code))
    cursor.execute(
        "UPDATE events SET alumni_event_code = ?, student_event_code = ? WHERE id = ?",
        (f"ASM-EVT{event_id}-ALU-{code_suffix}", f"ASM-EVT{event_id}-STU-{code_suffix}", event_id)
    )
    conn.commit()
    conn.close()
    return event_id


def get_all_events(user_id: Optional[int] = None) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        events = _sb().table("events").select("*").order("event_date", desc=False).execute().data or []
        umap = _sb_users_map([e["created_by"] for e in events])
        parts = _sb().table("event_participants").select("*").execute().data or []
        counts: Dict[int, int] = {}
        present_counts: Dict[int, int] = {}
        user_part_map: Dict[int, Dict[str, Any]] = {}
        for p in parts:
            counts[p["event_id"]] = counts.get(p["event_id"], 0) + 1
            if p.get("attendance_status") == "present":
                present_counts[p["event_id"]] = present_counts.get(p["event_id"], 0) + 1
            if user_id and p["user_id"] == user_id:
                user_part_map[p["event_id"]] = p
        out = []
        for ev in events:
            u = umap.get(ev["created_by"], {})
            ev_id = ev["id"]
            my_part = user_part_map.get(ev_id)
            item = {
                **ev,
                "event_mode": ev.get("event_mode") or "Offline",
                "batch_target": ev.get("batch_target") or "all",
                "alumni_event_code": ev.get("alumni_event_code") or f"ASM-EVT{ev_id}-ALU",
                "student_event_code": ev.get("student_event_code") or f"ASM-EVT{ev_id}-STU",
                "organizer_name": u.get("full_name", ""),
                "total_attendees": counts.get(ev_id, 0),
                "present_count": present_counts.get(ev_id, 0),
            }
            if user_id:
                item["has_joined"] = my_part is not None
                item["my_checkin_code"] = (my_part or {}).get("checkin_code")
                item["my_attendance_status"] = (my_part or {}).get("attendance_status", "registered")
            out.append(item)
        return out

    conn = get_db_connection()
    rows = conn.execute('''
        SELECT e.*, u.full_name as organizer_name,
               (SELECT COUNT(*) FROM event_participants ep WHERE ep.event_id = e.id) as total_attendees,
               (SELECT COUNT(*) FROM event_participants ep WHERE ep.event_id = e.id AND ep.attendance_status = 'present') as present_count
        FROM events e
        JOIN users u ON e.created_by = u.id
        ORDER BY e.event_date ASC
    ''').fetchall()
    events = []
    for r in rows:
        ev = dict(r)
        ev_id = ev["id"]
        ev["event_mode"] = ev.get("event_mode") or "Offline"
        ev["batch_target"] = ev.get("batch_target") or "all"
        ev["alumni_event_code"] = ev.get("alumni_event_code") or f"ASM-EVT{ev_id}-ALU"
        ev["student_event_code"] = ev.get("student_event_code") or f"ASM-EVT{ev_id}-STU"
        events.append(ev)

    if user_id:
        my_parts = {
            r["event_id"]: dict(r) for r in conn.execute(
                "SELECT event_id, checkin_code, attendance_status FROM event_participants WHERE user_id = ?", (user_id,)
            ).fetchall()
        }
        for ev in events:
            mp = my_parts.get(ev["id"])
            ev["has_joined"] = mp is not None
            ev["my_checkin_code"] = mp.get("checkin_code") if mp else None
            ev["my_attendance_status"] = mp.get("attendance_status", "registered") if mp else "registered"

    conn.close()
    return events


def join_event(event_id: int, user_id: int, user_role: str = "student") -> bool:
    prefix = "ALU" if user_role == "alumni" else ("ADM" if user_role == "admin" else "STU")
    checkin_code = f"{prefix}-E{event_id}-U{user_id}-{secrets.token_hex(2).upper()}"
    if USE_SUPABASE_API:
        try:
            _sb_strip_missing_col("event_participants", "insert", {
                "event_id": event_id,
                "user_id": user_id,
                "checkin_code": checkin_code,
                "attendance_status": "registered",
            })
            return True
        except Exception:
            return False
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute('''
            INSERT INTO event_participants (event_id, user_id, checkin_code, attendance_status)
            VALUES (?, ?, ?, 'registered')
        ''', (event_id, user_id, checkin_code))
        conn.commit()
        success = True
    except INTEGRITY_ERRORS:
        success = False
    finally:
        conn.close()
    return success


def get_event_attendees(event_id: int) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        parts = _sb().table("event_participants").select("*").eq("event_id", event_id).order("joined_at", desc=True).execute().data or []
        uids = [p["user_id"] for p in parts]
        umap = _sb_users_map(uids)
        pmap = _sb_profiles_map(uids)
        out = []
        for part in parts:
            u = umap.get(part["user_id"], {})
            p = pmap.get(part["user_id"], {})
            out.append({
                "joined_at": part["joined_at"],
                "user_id": part["user_id"],
                "checkin_code": part.get("checkin_code") or f"E{event_id}-U{part['user_id']}",
                "attendance_status": part.get("attendance_status") or "registered",
                "checked_in_at": part.get("checked_in_at"),
                "full_name": u.get("full_name", ""),
                "role": u.get("role", ""),
                "email": u.get("email", ""),
                "company": p.get("company"),
                "designation": p.get("designation"),
                "department": p.get("department"),
                "batch_year": p.get("batch_year"),
                "roll_number": p.get("roll_number"),
            })
        return out
    conn = get_db_connection()
    rows = conn.execute('''
        SELECT ep.joined_at, ep.checkin_code, ep.attendance_status, ep.checked_in_at,
               u.id as user_id, u.full_name, u.role, u.email,
               p.company, p.designation, p.department, p.batch_year, p.roll_number
        FROM event_participants ep
        JOIN users u ON ep.user_id = u.id
        LEFT JOIN profiles p ON u.id = p.user_id
        WHERE ep.event_id = ?
        ORDER BY ep.joined_at DESC
    ''', (event_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def mark_event_attendance(event_id: int, user_id: int, status: str) -> bool:
    if status not in ("present", "absent", "registered"):
        return False
    from datetime import datetime, timezone
    now_iso = datetime.now(timezone.utc).isoformat() if status == "present" else None
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("event_participants").update({
            "attendance_status": status,
            "checked_in_at": now_iso,
        }).eq("event_id", event_id).eq("user_id", user_id).execute())
        return bool(res and res.data)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE event_participants SET attendance_status = ?, checked_in_at = ? WHERE event_id = ? AND user_id = ?",
        (status, now_iso, event_id, user_id)
    )
    ok = cur.rowcount > 0
    conn.commit()
    conn.close()
    return ok


def checkin_event_by_qr(scanned_code: str, target_event_id: Optional[int] = None, participant_email: Optional[str] = None) -> Dict[str, Any]:
    """Marks event attendance via scanned personal pass QR code or event role code."""
    code = (scanned_code or "").strip()
    if not code:
        return {"ok": False, "message": "Empty QR / event code scanned."}

    # 1. Match personal participant pass code (e.g. ALU-E1-U9-XXXX or STU-E1-U4-XXXX)
    if USE_SUPABASE_API:
        rows = _sb_safe(lambda: _sb().table("event_participants").select("*").eq("checkin_code", code).limit(1).execute().data, []) or []
        part = rows[0] if rows else None
    else:
        conn = get_db_connection()
        r = conn.execute("SELECT * FROM event_participants WHERE checkin_code = ? LIMIT 1", (code,)).fetchone()
        conn.close()
        part = dict(r) if r else None

    if part:
        mark_event_attendance(part["event_id"], part["user_id"], "present")
        u = get_user_by_id(part["user_id"]) or {}
        return {"ok": True, "message": f"Checked in {u.get('full_name', 'Participant')} ({u.get('role', '').title()}) as Present!"}

    # 2. Match Event-level Alumni / Student Event Code + participant email
    events = get_all_events()
    matched_ev = next(
        (ev for ev in events if code in (ev.get("alumni_event_code"), ev.get("student_event_code")) and (not target_event_id or ev["id"] == target_event_id)),
        None,
    )
    if matched_ev:
        expected_role = "alumni" if code == matched_ev.get("alumni_event_code") else "student"
        if not participant_email or not participant_email.strip():
            return {"ok": False, "message": f"Valid {expected_role.title()} Event Code for '{matched_ev['title']}'. Enter the {expected_role}'s email to mark their attendance."}
        u = get_user_by_email(participant_email)
        if not u or u["role"] != expected_role:
            return {"ok": False, "message": f"No {expected_role} account found with email '{participant_email}'."}
        join_event(matched_ev["id"], u["id"], u["role"])
        mark_event_attendance(matched_ev["id"], u["id"], "present")
        return {"ok": True, "message": f"Checked in {u['full_name']} ({expected_role.title()}) for '{matched_ev['title']}'!"}

    return {"ok": False, "message": "QR / Event code not recognized. Please verify the pass or event code."}


# ----------------- Notifications -----------------

def create_notification(sender_id: int, target_role: str, title: str, content: str, batch_target: str = "all") -> int:
    if USE_SUPABASE_API:
        res = _sb_strip_missing_col("notifications", "insert", {
            "sender_id": sender_id,
            "target_role": target_role,
            "batch_target": batch_target.strip() or "all",
            "title": title.strip(),
            "content": content.strip(),
        })
        return res.data[0]["id"]
    conn = get_db_connection()
    cursor = conn.cursor()
    nid = _insert_id(cursor, '''
        INSERT INTO notifications (sender_id, target_role, batch_target, title, content)
        VALUES (?, ?, ?, ?, ?)
    ''', (sender_id, target_role, batch_target.strip() or "all", title.strip(), content.strip()))
    conn.commit()
    conn.close()
    return nid


def get_notifications_for_role(role: str) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        q = _sb().table("notifications").select("*")
        if role != "admin":
            q = q.or_(f"target_role.eq.all,target_role.eq.{role}")
        rows = q.order("created_at", desc=True).execute().data or []
        umap = _sb_users_map([r["sender_id"] for r in rows])
        return [{
            **r,
            "sender_name": umap.get(r["sender_id"], {}).get("full_name", ""),
        } for r in rows]
    conn = get_db_connection()
    if role == "admin":
        rows = conn.execute('''
            SELECT n.*, u.full_name as sender_name
            FROM notifications n
            JOIN users u ON n.sender_id = u.id
            ORDER BY n.created_at DESC
        ''').fetchall()
    else:
        rows = conn.execute('''
            SELECT n.*, u.full_name as sender_name
            FROM notifications n
            JOIN users u ON n.sender_id = u.id
            WHERE n.target_role = 'all' OR n.target_role = ?
            ORDER BY n.created_at DESC
        ''', (role,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ----------------- Admin Profile Management -----------------

def delete_user(user_id: int) -> bool:
    if USE_SUPABASE_API:
        res = _sb().table("users").delete().eq("id", user_id).neq("role", "admin").execute()
        return bool(res.data)
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM users WHERE id = ? AND role != 'admin'", (user_id,))
    deleted = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return deleted


# ----------------- Password Resets -----------------

def create_password_reset(user_id: int, reset_code: str, expires_at: str) -> bool:
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("password_resets").insert({
            "user_id": user_id,
            "reset_code": reset_code,
            "expires_at": expires_at,
            "used": False,
        }).execute())
        return bool(res and res.data)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO password_resets (user_id, reset_code, expires_at, used) VALUES (?, ?, ?, 0)",
        (user_id, reset_code, expires_at),
    )
    conn.commit()
    conn.close()
    return True


def consume_password_reset(email: str, reset_code: str, new_password_hash: str) -> Optional[str]:
    user = get_user_by_email(email)
    if not user:
        return "No account found with that email address."
    from datetime import datetime, timezone
    now_iso = datetime.now(timezone.utc).isoformat()
    if USE_SUPABASE_API:
        rows = _sb_safe(lambda: _sb().table("password_resets").select("*").eq("user_id", user["id"]).eq("reset_code", reset_code.strip()).eq("used", False).order("id", desc=True).limit(1).execute().data, []) or []
        row = rows[0] if rows else None
    else:
        conn = get_db_connection()
        r = conn.execute(
            "SELECT * FROM password_resets WHERE user_id = ? AND reset_code = ? AND used = 0 ORDER BY id DESC LIMIT 1",
            (user["id"], reset_code.strip()),
        ).fetchone()
        conn.close()
        row = dict(r) if r else None

    if not row:
        return "Invalid or already used reset code."
    if str(row.get("expires_at", "")) < now_iso:
        return "This reset code has expired. Please request a new one."

    update_user_password(user["id"], new_password_hash)
    if USE_SUPABASE_API:
        _sb_safe(lambda: _sb().table("password_resets").update({"used": True}).eq("id", row["id"]).execute())
    else:
        conn = get_db_connection()
        conn.execute("UPDATE password_resets SET used = 1 WHERE id = ?", (row["id"],))
        conn.commit()
        conn.close()
    return None


# ----------------- Email OTPs (centralised verification service) -----------------
# Table: email_otps — see sql/supabase_schema.sql. When the migration has not
# been applied yet, otp_service.py transparently falls back to the cache.

_OTP_TABLE_OK: Optional[bool] = None


def otp_table_available() -> bool:
    """Probes (once) whether the email_otps table exists in Supabase."""
    global _OTP_TABLE_OK
    if not USE_SUPABASE_API:
        return False
    if _OTP_TABLE_OK is None:
        try:
            _sb().table("email_otps").select("id").limit(1).execute()
            _OTP_TABLE_OK = True
            logger.info("Supabase table email_otps found — OTP codes persisted in database.")
        except Exception:
            _OTP_TABLE_OK = False
            logger.info(
                "Optional Supabase schema object missing (email_otps). "
                "Run sql/supabase_schema.sql — using cache storage for OTPs."
            )
    return _OTP_TABLE_OK


def _iso_to_epoch(value: Any) -> int:
    from datetime import datetime as _dt
    try:
        return int(_dt.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except Exception:
        return 0


def _otp_row_to_rec(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "code_hash": row.get("code_hash", ""),
        "attempts": int(row.get("attempts") or 0),
        "created": _iso_to_epoch(row.get("created_at")),
        "expires": _iso_to_epoch(row.get("expires_at")),
        "context": row.get("context") or {},
        "user_id": row.get("user_id"),
    }


def otp_replace(email: str, purpose: str, rec: Dict[str, Any]) -> None:
    """Stores the (single active) OTP record for an email+purpose. Raises on failure."""
    from datetime import datetime as _dt, timezone as _tz
    payload = {
        "email": email,
        "purpose": purpose,
        "code_hash": rec.get("code_hash", ""),
        "attempts": int(rec.get("attempts") or 0),
        "context": rec.get("context") or {},
        "user_id": rec.get("user_id"),
        "expires_at": _dt.fromtimestamp(int(rec.get("expires", 0)), tz=_tz.utc).isoformat(),
    }
    # One active code per (email, purpose): clear the old row first
    _sb().table("email_otps").delete().eq("email", email).eq("purpose", purpose).execute()
    _sb().table("email_otps").insert(payload).execute()


def otp_latest(email: str, purpose: str) -> Optional[Dict[str, Any]]:
    rows = (_sb().table("email_otps").select("*")
            .eq("email", email).eq("purpose", purpose)
            .order("created_at", desc=True).limit(1).execute().data)
    return _otp_row_to_rec(rows[0]) if rows else None


def otp_bump_attempts(email: str, purpose: str, attempts: int) -> None:
    _sb().table("email_otps").update({"attempts": attempts}) \
        .eq("email", email).eq("purpose", purpose).execute()


def otp_delete(email: str, purpose: str) -> None:
    _sb().table("email_otps").delete().eq("email", email).eq("purpose", purpose).execute()


# ----------------- Career Timeline -----------------

def add_timeline_item(user_id: int, title: str, organization: str, kind: str, start_year: str, end_year: str, description: str) -> int:
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("career_timeline").insert({
            "user_id": user_id,
            "title": title.strip(),
            "organization": organization.strip(),
            "kind": kind.strip() or "Work",
            "start_year": start_year.strip(),
            "end_year": end_year.strip() or "Present",
            "description": description.strip(),
        }).execute())
        return res.data[0]["id"] if res and res.data else 0
    conn = get_db_connection()
    cur = conn.cursor()
    tid = _insert_id(cur, '''
        INSERT INTO career_timeline (user_id, title, organization, kind, start_year, end_year, description)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (user_id, title.strip(), organization.strip(), kind.strip() or "Work", start_year.strip(), end_year.strip() or "Present", description.strip()))
    conn.commit()
    conn.close()
    return tid


def get_timeline(user_id: int) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        return _sb_safe(lambda: _sb().table("career_timeline").select("*").eq("user_id", user_id).order("start_year", desc=True).execute().data, []) or []
    conn = get_db_connection()
    rows = conn.execute("SELECT * FROM career_timeline WHERE user_id = ? ORDER BY start_year DESC, id DESC", (user_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def delete_timeline_item(item_id: int, user_id: int) -> bool:
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("career_timeline").delete().eq("id", item_id).eq("user_id", user_id).execute())
        return bool(res and res.data)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM career_timeline WHERE id = ? AND user_id = ?", (item_id, user_id))
    ok = cur.rowcount > 0
    conn.commit()
    conn.close()
    return ok


# ----------------- Mentorship Slots & Resume Reviews -----------------

def create_mentorship_slot(alumni_id: int, slot_date: str, slot_time: str, topic: str, mode: str, meeting_link: str) -> int:
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("mentorship_slots").insert({
            "alumni_id": alumni_id,
            "slot_date": slot_date.strip(),
            "slot_time": slot_time.strip(),
            "topic": topic.strip(),
            "mode": mode.strip() or "Online",
            "meeting_link": meeting_link.strip(),
            "status": "open",
        }).execute())
        return res.data[0]["id"] if res and res.data else 0
    conn = get_db_connection()
    cur = conn.cursor()
    sid = _insert_id(cur, '''
        INSERT INTO mentorship_slots (alumni_id, slot_date, slot_time, topic, mode, meeting_link, status)
        VALUES (?, ?, ?, ?, ?, ?, 'open')
    ''', (alumni_id, slot_date.strip(), slot_time.strip(), topic.strip(), mode.strip() or "Online", meeting_link.strip()))
    conn.commit()
    conn.close()
    return sid


def get_mentorship_slots() -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        slots = _sb_safe(lambda: _sb().table("mentorship_slots").select("*").order("slot_date", desc=False).execute().data, []) or []
        uids = [s["alumni_id"] for s in slots] + [s["booked_by"] for s in slots if s.get("booked_by")]
        umap = _sb_users_map(uids)
        pmap = _sb_profiles_map([s["alumni_id"] for s in slots])
        return [{
            **s,
            "alumni_name": umap.get(s["alumni_id"], {}).get("full_name", ""),
            "company": pmap.get(s["alumni_id"], {}).get("company", ""),
            "booked_by_name": umap.get(s["booked_by"], {}).get("full_name", "") if s.get("booked_by") else "",
        } for s in slots]
    conn = get_db_connection()
    rows = conn.execute('''
        SELECT ms.*, ua.full_name as alumni_name, p.company, ub.full_name as booked_by_name
        FROM mentorship_slots ms
        JOIN users ua ON ms.alumni_id = ua.id
        LEFT JOIN profiles p ON ua.id = p.user_id
        LEFT JOIN users ub ON ms.booked_by = ub.id
        ORDER BY ms.slot_date ASC
    ''').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def book_mentorship_slot(slot_id: int, student_id: int, note: str = "") -> bool:
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("mentorship_slots").update({
            "status": "booked",
            "booked_by": student_id,
            "booking_note": note.strip(),
        }).eq("id", slot_id).eq("status", "open").execute())
        return bool(res and res.data)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE mentorship_slots SET status = 'booked', booked_by = ?, booking_note = ? WHERE id = ? AND status = 'open'",
        (student_id, note.strip(), slot_id),
    )
    ok = cur.rowcount > 0
    conn.commit()
    conn.close()
    return ok


def create_resume_review(student_id: int, reviewer_id: int, resume_url: str, target_role: str, notes: str) -> int:
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("resume_reviews").insert({
            "student_id": student_id,
            "reviewer_id": reviewer_id,
            "resume_url": resume_url.strip(),
            "target_role": target_role.strip(),
            "notes": notes.strip(),
            "status": "pending",
        }).execute())
        return res.data[0]["id"] if res and res.data else 0
    conn = get_db_connection()
    cur = conn.cursor()
    rid = _insert_id(cur, '''
        INSERT INTO resume_reviews (student_id, reviewer_id, resume_url, target_role, notes, status)
        VALUES (?, ?, ?, ?, ?, 'pending')
    ''', (student_id, reviewer_id, resume_url.strip(), target_role.strip(), notes.strip()))
    conn.commit()
    conn.close()
    return rid


def get_resume_reviews(student_id: Optional[int] = None, reviewer_id: Optional[int] = None) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        def _run():
            q = _sb().table("resume_reviews").select("*")
            if student_id:
                q = q.eq("student_id", student_id)
            if reviewer_id:
                q = q.eq("reviewer_id", reviewer_id)
            return q.order("created_at", desc=True).execute().data
        rows = _sb_safe(_run, []) or []
        uids = [r["student_id"] for r in rows] + [r["reviewer_id"] for r in rows]
        umap = _sb_users_map(uids)
        return [{
            **r,
            "student_name": umap.get(r["student_id"], {}).get("full_name", ""),
            "reviewer_name": umap.get(r["reviewer_id"], {}).get("full_name", ""),
        } for r in rows]
    conn = get_db_connection()
    query = '''
        SELECT rr.*, us.full_name as student_name, ur.full_name as reviewer_name
        FROM resume_reviews rr
        JOIN users us ON rr.student_id = us.id
        JOIN users ur ON rr.reviewer_id = ur.id
        WHERE 1=1
    '''
    params: List[Any] = []
    if student_id:
        query += " AND rr.student_id = ?"
        params.append(student_id)
    if reviewer_id:
        query += " AND rr.reviewer_id = ?"
        params.append(reviewer_id)
    query += " ORDER BY rr.created_at DESC"
    rows = conn.execute(query, tuple(params)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def submit_resume_feedback(review_id: int, reviewer_id: int, feedback: str) -> bool:
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("resume_reviews").update({
            "feedback": feedback.strip(),
            "status": "reviewed",
        }).eq("id", review_id).eq("reviewer_id", reviewer_id).execute())
        return bool(res and res.data)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE resume_reviews SET feedback = ?, status = 'reviewed', updated_at = CURRENT_TIMESTAMP WHERE id = ? AND reviewer_id = ?",
        (feedback.strip(), review_id, reviewer_id),
    )
    ok = cur.rowcount > 0
    conn.commit()
    conn.close()
    return ok


# ----------------- Community Posts, Groups, Moderation, Surveys & Audit -----------------

def create_community_post(author_id: int, post_type: str, title: str, company: str, content: str, resource_url: str = "", event_date: str = "", tags: str = "") -> int:
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("community_posts").insert({
            "author_id": author_id,
            "post_type": post_type,
            "title": title.strip(),
            "company": company.strip(),
            "content": content.strip(),
            "resource_url": resource_url.strip(),
            "event_date": event_date.strip(),
            "tags": tags.strip(),
        }).execute())
        return res.data[0]["id"] if res and res.data else 0
    conn = get_db_connection()
    cur = conn.cursor()
    pid = _insert_id(cur, '''
        INSERT INTO community_posts (author_id, post_type, title, company, content, resource_url, event_date, tags)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ''', (author_id, post_type, title.strip(), company.strip(), content.strip(), resource_url.strip(), event_date.strip(), tags.strip()))
    conn.commit()
    conn.close()
    return pid


def get_community_posts(post_type: Optional[str] = None) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        def _run():
            q = _sb().table("community_posts").select("*")
            if post_type:
                q = q.eq("post_type", post_type)
            return q.order("created_at", desc=True).execute().data
        rows = _sb_safe(_run, []) or []
        umap = _sb_users_map([r["author_id"] for r in rows])
        return [{
            **r,
            "author_name": umap.get(r["author_id"], {}).get("full_name", ""),
            "author_role": umap.get(r["author_id"], {}).get("role", ""),
        } for r in rows]
    conn = get_db_connection()
    query = "SELECT cp.*, u.full_name as author_name, u.role as author_role FROM community_posts cp JOIN users u ON cp.author_id = u.id"
    params: List[Any] = []
    if post_type:
        query += " WHERE cp.post_type = ?"
        params.append(post_type)
    query += " ORDER BY cp.created_at DESC"
    rows = conn.execute(query, tuple(params)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def delete_community_post(post_id: int) -> bool:
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("community_posts").delete().eq("id", post_id).execute())
        return bool(res and res.data)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM community_posts WHERE id = ?", (post_id,))
    ok = cur.rowcount > 0
    conn.commit()
    conn.close()
    return ok


def create_discussion_group(name: str, category: str, batch_year: str, description: str, created_by: int) -> int:
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("discussion_groups").insert({
            "name": name.strip(),
            "category": category.strip() or "Interest",
            "batch_year": batch_year.strip(),
            "description": description.strip(),
            "created_by": created_by,
        }).execute())
        return res.data[0]["id"] if res and res.data else 0
    conn = get_db_connection()
    cur = conn.cursor()
    gid = _insert_id(cur, '''
        INSERT INTO discussion_groups (name, category, batch_year, description, created_by)
        VALUES (?, ?, ?, ?, ?)
    ''', (name.strip(), category.strip() or "Interest", batch_year.strip(), description.strip(), created_by))
    conn.commit()
    conn.close()
    return gid


def get_discussion_groups() -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        return _sb_safe(lambda: _sb().table("discussion_groups").select("*").order("created_at", desc=True).execute().data, []) or []
    conn = get_db_connection()
    rows = conn.execute("SELECT * FROM discussion_groups ORDER BY id DESC").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def post_group_message(group_id: int, user_id: int, content: str) -> int:
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("discussion_messages").insert({
            "group_id": group_id,
            "user_id": user_id,
            "content": content.strip(),
        }).execute())
        return res.data[0]["id"] if res and res.data else 0
    conn = get_db_connection()
    cur = conn.cursor()
    mid = _insert_id(cur, "INSERT INTO discussion_messages (group_id, user_id, content) VALUES (?, ?, ?)", (group_id, user_id, content.strip()))
    conn.commit()
    conn.close()
    return mid


def get_group_messages(group_id: Optional[int] = None) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        def _run():
            q = _sb().table("discussion_messages").select("*")
            if group_id:
                q = q.eq("group_id", group_id)
            return q.order("created_at", desc=False).execute().data
        rows = _sb_safe(_run, []) or []
        umap = _sb_users_map([r["user_id"] for r in rows])
        return [{**r, "full_name": umap.get(r["user_id"], {}).get("full_name", ""), "role": umap.get(r["user_id"], {}).get("role", "")} for r in rows]
    conn = get_db_connection()
    query = "SELECT dm.*, u.full_name, u.role FROM discussion_messages dm JOIN users u ON dm.user_id = u.id"
    params: List[Any] = []
    if group_id:
        query += " WHERE dm.group_id = ?"
        params.append(group_id)
    query += " ORDER BY dm.created_at ASC"
    rows = conn.execute(query, tuple(params)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def create_moderation_report(reporter_id: int, target_type: str, target_id: int, reason: str) -> int:
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("moderation_reports").insert({
            "reporter_id": reporter_id,
            "target_type": target_type,
            "target_id": target_id,
            "reason": reason.strip(),
            "status": "open",
        }).execute())
        return res.data[0]["id"] if res and res.data else 0
    conn = get_db_connection()
    cur = conn.cursor()
    rid = _insert_id(cur, '''
        INSERT INTO moderation_reports (reporter_id, target_type, target_id, reason, status)
        VALUES (?, ?, ?, ?, 'open')
    ''', (reporter_id, target_type, target_id, reason.strip()))
    conn.commit()
    conn.close()
    return rid


def get_moderation_reports() -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        rows = _sb_safe(lambda: _sb().table("moderation_reports").select("*").order("created_at", desc=True).execute().data, []) or []
        umap = _sb_users_map([r["reporter_id"] for r in rows])
        return [{**r, "reporter_name": umap.get(r["reporter_id"], {}).get("full_name", "")} for r in rows]
    conn = get_db_connection()
    rows = conn.execute('''
        SELECT mr.*, u.full_name as reporter_name
        FROM moderation_reports mr
        JOIN users u ON mr.reporter_id = u.id
        ORDER BY mr.created_at DESC
    ''').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def resolve_moderation_report(report_id: int, resolved_by: int, status: str) -> bool:
    if status not in ("resolved", "dismissed"):
        return False
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("moderation_reports").update({
            "status": status,
            "resolved_by": resolved_by,
        }).eq("id", report_id).execute())
        return bool(res and res.data)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("UPDATE moderation_reports SET status = ?, resolved_by = ? WHERE id = ?", (status, resolved_by, report_id))
    ok = cur.rowcount > 0
    conn.commit()
    conn.close()
    return ok


def create_survey(created_by: int, title: str, question: str, target_role: str = "all") -> int:
    if USE_SUPABASE_API:
        res = _sb_safe(lambda: _sb().table("surveys").insert({
            "created_by": created_by,
            "title": title.strip(),
            "question": question.strip(),
            "target_role": target_role,
        }).execute())
        return res.data[0]["id"] if res and res.data else 0
    conn = get_db_connection()
    cur = conn.cursor()
    sid = _insert_id(cur, "INSERT INTO surveys (created_by, title, question, target_role) VALUES (?, ?, ?, ?)", (created_by, title.strip(), question.strip(), target_role))
    conn.commit()
    conn.close()
    return sid


def get_surveys(role: str = "all", user_id: Optional[int] = None) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        surveys = _sb_safe(lambda: _sb().table("surveys").select("*").order("created_at", desc=True).execute().data, []) or []
        resps = _sb_safe(lambda: _sb().table("survey_responses").select("*").execute().data, []) or []
    else:
        conn = get_db_connection()
        surveys = [dict(r) for r in conn.execute("SELECT * FROM surveys ORDER BY created_at DESC").fetchall()]
        resps = [dict(r) for r in conn.execute("SELECT * FROM survey_responses").fetchall()]
        conn.close()

    out = []
    for s in surveys:
        if role != "admin" and s.get("target_role") not in ("all", role):
            continue
        s_resps = [r for r in resps if r["survey_id"] == s["id"]]
        avg = round(sum(r["rating"] for r in s_resps) / len(s_resps), 1) if s_resps else 0
        out.append({
            **s,
            "response_count": len(s_resps),
            "avg_rating": avg,
            "has_responded": any(r["user_id"] == user_id for r in s_resps) if user_id else False,
            "responses": s_resps,
        })
    return out


def submit_survey_response(survey_id: int, user_id: int, rating: int, comment: str) -> bool:
    r_val = max(1, min(5, int(rating)))
    if USE_SUPABASE_API:
        try:
            _sb_safe(lambda: _sb().table("survey_responses").insert({
                "survey_id": survey_id,
                "user_id": user_id,
                "rating": r_val,
                "comment": comment.strip(),
            }).execute())
            return True
        except Exception:
            return False
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("INSERT INTO survey_responses (survey_id, user_id, rating, comment) VALUES (?, ?, ?, ?)", (survey_id, user_id, r_val, comment.strip()))
        conn.commit()
        ok = True
    except INTEGRITY_ERRORS:
        ok = False
    finally:
        conn.close()
    return ok


def log_audit(actor_id: Optional[int], action: str, details: str = ""):
    if USE_SUPABASE_API:
        _sb_safe(lambda: _sb().table("audit_logs").insert({
            "actor_id": actor_id,
            "action": action,
            "details": details[:300],
        }).execute())
        return
    conn = get_db_connection()
    conn.execute("INSERT INTO audit_logs (actor_id, action, details) VALUES (?, ?, ?)", (actor_id, action, details[:300]))
    conn.commit()
    conn.close()


def get_audit_logs(limit: int = 50) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        rows = _sb_safe(lambda: _sb().table("audit_logs").select("*").order("created_at", desc=True).limit(limit).execute().data, []) or []
        umap = _sb_users_map([r["actor_id"] for r in rows if r.get("actor_id")])
        return [{**r, "actor_name": umap.get(r.get("actor_id"), {}).get("full_name", "System")} for r in rows]
    conn = get_db_connection()
    rows = conn.execute('''
        SELECT al.*, COALESCE(u.full_name, 'System') as actor_name
        FROM audit_logs al
        LEFT JOIN users u ON al.actor_id = u.id
        ORDER BY al.created_at DESC
        LIMIT ?
    ''', (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_gamification_stats() -> Tuple[Dict[int, int], Dict[int, int]]:
    """Returns (accepted_connections_count_by_user, attendance_count_by_user)."""
    conn_counts: Dict[int, int] = {}
    att_counts: Dict[int, int] = {}
    if USE_SUPABASE_API:
        reqs = _sb_safe(lambda: _sb().table("message_requests").select("sender_id,receiver_id").eq("status", "accepted").execute().data, []) or []
        parts = _sb_safe(lambda: _sb().table("event_participants").select("user_id,attendance_status").execute().data, []) or []
    else:
        conn = get_db_connection()
        reqs = [dict(r) for r in conn.execute("SELECT sender_id, receiver_id FROM message_requests WHERE status = 'accepted'").fetchall()]
        parts = [dict(r) for r in conn.execute("SELECT user_id, attendance_status FROM event_participants").fetchall()]
        conn.close()
    for r in reqs:
        conn_counts[r["sender_id"]] = conn_counts.get(r["sender_id"], 0) + 1
        conn_counts[r["receiver_id"]] = conn_counts.get(r["receiver_id"], 0) + 1
    for p in parts:
        att_counts[p["user_id"]] = att_counts.get(p["user_id"], 0) + 1
    return conn_counts, att_counts
