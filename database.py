import sqlite3
import os
import tempfile
from typing import Optional, List, Dict, Any
from dotenv import load_dotenv
from auth import hash_password

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
USE_POSTGRES = bool(DATABASE_URL)

if USE_POSTGRES:
    import psycopg2
    from psycopg2.extras import RealDictCursor
    INTEGRITY_ERRORS = (sqlite3.IntegrityError, psycopg2.IntegrityError)
else:
    INTEGRITY_ERRORS = (sqlite3.IntegrityError,)

if os.environ.get("VERCEL") or not os.access(BASE_DIR, os.W_OK):
    DB_PATH = os.path.join(tempfile.gettempdir(), "portal.db")
else:
    DB_PATH = os.path.join(BASE_DIR, "portal.db")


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
    """Returns a database connection (Supabase Postgres if DATABASE_URL is set, else SQLite)."""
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
    """Creates SQLite tables when running without Supabase Postgres."""
    # Users Table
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

    # Profiles Table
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

    # Message Requests Table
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

    # Messages Table (Strictly allowed only after accepted message request)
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

    # Jobs Table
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

    # Job Applications Table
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

    # Events Table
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

    # Event Participants Table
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

    # Notifications Table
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
    conn = get_db_connection()
    cursor = conn.cursor()

    if not USE_POSTGRES:
        _init_sqlite_tables(cursor)

    # Seed Default Admin (HOD)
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

        # Seed welcome notification
        cursor.execute('''
            INSERT INTO notifications (sender_id, target_role, title, content)
            VALUES (?, 'all', 'Welcome to Alumni Tracking & Networking Portal', 'Welcome to the centralized portal for Alumni, Students, and Administration. Connect, mentor, and explore opportunities!')
        ''', (admin_id,))

    conn.commit()
    conn.close()

# ----------------- User Queries -----------------

def get_user_by_email(email: str) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    user = conn.execute("SELECT * FROM users WHERE LOWER(email) = LOWER(?)", (email.strip(),)).fetchone()
    conn.close()
    return dict(user) if user else None

def get_user_by_id(user_id: int) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    conn.close()
    return dict(user) if user else None

def create_user(email: str, password_hash: str, role: str, full_name: str) -> int:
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
    conn = get_db_connection()
    cursor = conn.cursor()
    
    # Check if profile already exists
    cursor.execute("SELECT id FROM profiles WHERE user_id = ?", (user_id,))
    exists = cursor.fetchone()

    fields = [
        "avatar_url", "phone", "department", "batch_year", "company",
        "designation", "experience_years", "linkedin_url", "roll_number",
        "current_semester", "cgpa", "resume_url", "career_interest",
        "skills", "bio"
    ]
    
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
    
    # Optionally update full_name in users table if provided
    if "full_name" in profile_data and profile_data["full_name"]:
        cursor.execute("UPDATE users SET full_name = ? WHERE id = ?", (profile_data["full_name"], user_id))

    conn.commit()
    conn.close()

def get_all_profiles(role: Optional[str] = None) -> List[Dict[str, Any]]:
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
    """Checks if there is a pending or accepted message request between user_a and user_b."""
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
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute('''
            INSERT INTO message_requests (sender_id, receiver_id, initial_message, status)
            VALUES (?, ?, ?, 'pending')
        ''', (sender_id, receiver_id, initial_message.strip()))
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
    """Returns users with whom user_id has an accepted message request."""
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
    """Strictly checks that a confirmed message request exists between user_a and user_b."""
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

# ----------------- Jobs & Applications -----------------

def create_job(posted_by: int, title: str, company: str, location: str, job_type: str, salary_range: str, description: str, requirements: str, apply_link: str) -> int:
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
    conn = get_db_connection()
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
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM users WHERE id = ? AND role != 'admin'", (user_id,))
    deleted = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return deleted
