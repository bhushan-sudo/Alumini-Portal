import sqlite3
import logging
import os
import tempfile
import threading
from typing import Optional, List, Dict, Any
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
        title TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (sender_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')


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
            INSERT INTO users (email, password_hash, role, full_name)
            VALUES (?, ?, 'admin', 'Dr. Ramesh Sharma (HOD - CSE)')
        ''', ("admin@portal.edu", admin_pwd))
        cursor.execute('''
            INSERT INTO profiles (user_id, department, designation, bio)
            VALUES (?, 'Computer Science & Engineering', 'Head of Department (HOD)', 'Overseeing student career guidance and alumni networking.')
        ''', (admin_id,))
        cursor.execute('''
            INSERT INTO notifications (sender_id, target_role, title, content)
            VALUES (?, 'all', 'Welcome to Alumni Tracking & Networking Portal', 'Welcome to the centralized portal for Alumni, Students, and Administration. Connect, mentor, and explore opportunities!')
        ''', (admin_id,))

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


def create_user(email: str, password_hash: str, role: str, full_name: str) -> int:
    if USE_SUPABASE_API:
        rows = _sb().table("users").insert({
            "email": email.strip().lower(),
            "password_hash": password_hash,
            "role": role,
            "full_name": full_name.strip(),
        }).execute().data
        return rows[0]["id"]
    conn = get_db_connection()
    cursor = conn.cursor()
    user_id = _insert_id(
        cursor,
        "INSERT INTO users (email, password_hash, role, full_name) VALUES (?, ?, ?, ?)",
        (email.strip().lower(), password_hash, role, full_name.strip())
    )
    conn.commit()
    conn.close()
    return user_id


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
        "skills", "bio"
    ]
    if USE_SUPABASE_API:
        payload = {"user_id": user_id}
        for f in fields:
            if f in profile_data:
                payload[f] = profile_data[f]
        _sb().table("profiles").upsert(payload, on_conflict="user_id").execute()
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


def get_all_profiles(role: Optional[str] = None) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        q = _sb().table("users").select("id,email,role,full_name,created_at")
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
                "created_at": u["created_at"],
                "avatar_url": p.get("avatar_url"),
                "department": p.get("department"),
                "company": p.get("company"),
                "designation": p.get("designation"),
                "batch_year": p.get("batch_year"),
                "roll_number": p.get("roll_number"),
                "current_semester": p.get("current_semester"),
                "cgpa": p.get("cgpa"),
                "skills": p.get("skills"),
                "phone": p.get("phone"),
                "bio": p.get("bio"),
                "linkedin_url": p.get("linkedin_url"),
            })
        return result

    conn = get_db_connection()
    query = '''
        SELECT u.id as user_id, u.email, u.role, u.full_name, u.created_at,
               p.avatar_url, p.department, p.company, p.designation, p.batch_year,
               p.roll_number, p.current_semester, p.cgpa, p.skills, p.phone, p.bio, p.linkedin_url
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
    notifs = get_notifications_for_role(role)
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

def create_job(posted_by: int, title: str, company: str, location: str, job_type: str, salary_range: str, description: str, requirements: str, apply_link: str) -> int:
    if USE_SUPABASE_API:
        rows = _sb().table("jobs").insert({
            "posted_by": posted_by,
            "title": title.strip(),
            "company": company.strip(),
            "location": location.strip(),
            "job_type": job_type,
            "salary_range": salary_range.strip(),
            "description": description.strip(),
            "requirements": requirements.strip(),
            "apply_link": apply_link.strip(),
        }).execute().data
        return rows[0]["id"]
    conn = get_db_connection()
    cursor = conn.cursor()
    job_id = _insert_id(cursor, '''
        INSERT INTO jobs (posted_by, title, company, location, job_type, salary_range, description, requirements, apply_link)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (posted_by, title.strip(), company.strip(), location.strip(), job_type, salary_range.strip(), description.strip(), requirements.strip(), apply_link.strip()))
    conn.commit()
    conn.close()
    return job_id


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

def create_event(created_by: int, title: str, description: str, event_date: str, event_time: str, venue: str, category: str) -> int:
    if USE_SUPABASE_API:
        rows = _sb().table("events").insert({
            "created_by": created_by,
            "title": title.strip(),
            "description": description.strip(),
            "event_date": event_date.strip(),
            "event_time": event_time.strip(),
            "venue": venue.strip(),
            "category": category.strip(),
        }).execute().data
        return rows[0]["id"]
    conn = get_db_connection()
    cursor = conn.cursor()
    event_id = _insert_id(cursor, '''
        INSERT INTO events (created_by, title, description, event_date, event_time, venue, category)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (created_by, title.strip(), description.strip(), event_date.strip(), event_time.strip(), venue.strip(), category.strip()))
    conn.commit()
    conn.close()
    return event_id


def get_all_events(user_id: Optional[int] = None) -> List[Dict[str, Any]]:
    if USE_SUPABASE_API:
        events = _sb().table("events").select("*").order("event_date", desc=False).execute().data or []
        umap = _sb_users_map([e["created_by"] for e in events])
        parts = _sb().table("event_participants").select("event_id,user_id").execute().data or []
        counts: Dict[int, int] = {}
        joined_events = set()
        for p in parts:
            counts[p["event_id"]] = counts.get(p["event_id"], 0) + 1
            if user_id and p["user_id"] == user_id:
                joined_events.add(p["event_id"])
        out = []
        for ev in events:
            u = umap.get(ev["created_by"], {})
            item = {
                **ev,
                "organizer_name": u.get("full_name", ""),
                "total_attendees": counts.get(ev["id"], 0),
            }
            if user_id:
                item["has_joined"] = ev["id"] in joined_events
            out.append(item)
        return out

    conn = get_db_connection()
    rows = conn.execute('''
        SELECT e.*, u.full_name as organizer_name,
               (SELECT COUNT(*) FROM event_participants ep WHERE ep.event_id = e.id) as total_attendees
        FROM events e
        JOIN users u ON e.created_by = u.id
        ORDER BY e.event_date ASC
    ''').fetchall()
    events = [dict(r) for r in rows]

    if user_id:
        joined_events = {
            r["event_id"] for r in conn.execute(
                "SELECT event_id FROM event_participants WHERE user_id = ?", (user_id,)
            ).fetchall()
        }
        for ev in events:
            ev["has_joined"] = ev["id"] in joined_events

    conn.close()
    return events


def join_event(event_id: int, user_id: int) -> bool:
    if USE_SUPABASE_API:
        try:
            _sb().table("event_participants").insert({
                "event_id": event_id,
                "user_id": user_id,
            }).execute()
            return True
        except Exception:
            return False
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute('''
            INSERT INTO event_participants (event_id, user_id)
            VALUES (?, ?)
        ''', (event_id, user_id))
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
        SELECT ep.joined_at, u.id as user_id, u.full_name, u.role, u.email,
               p.company, p.designation, p.department, p.batch_year, p.roll_number
        FROM event_participants ep
        JOIN users u ON ep.user_id = u.id
        LEFT JOIN profiles p ON u.id = p.user_id
        WHERE ep.event_id = ?
        ORDER BY ep.joined_at DESC
    ''', (event_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ----------------- Notifications -----------------

def create_notification(sender_id: int, target_role: str, title: str, content: str) -> int:
    if USE_SUPABASE_API:
        rows = _sb().table("notifications").insert({
            "sender_id": sender_id,
            "target_role": target_role,
            "title": title.strip(),
            "content": content.strip(),
        }).execute().data
        return rows[0]["id"]
    conn = get_db_connection()
    cursor = conn.cursor()
    nid = _insert_id(cursor, '''
        INSERT INTO notifications (sender_id, target_role, title, content)
        VALUES (?, ?, ?, ?)
    ''', (sender_id, target_role, title.strip(), content.strip()))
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
