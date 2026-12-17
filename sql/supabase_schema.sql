

-- ─── EXTENSIONS ─────────────────────────────────────────────
CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- ─── ENUM TYPES ──────────────────────────────────────────────
DO $$ BEGIN
  CREATE TYPE user_role AS ENUM ('admin', 'alumni', 'student');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
  CREATE TYPE request_status AS ENUM ('pending', 'accepted', 'rejected');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
  CREATE TYPE job_type AS ENUM ('Full-Time', 'Internship', 'Part-Time');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
  CREATE TYPE notif_target AS ENUM ('all', 'alumni', 'student');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- ─── TABLE: users ────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS users (
    id              BIGSERIAL    PRIMARY KEY,
    email           TEXT         UNIQUE NOT NULL,
    password_hash   TEXT         NOT NULL,
    role            user_role    NOT NULL,
    full_name       TEXT         NOT NULL,
    approval_status TEXT         NOT NULL DEFAULT 'approved',
    email_verified  INTEGER      NOT NULL DEFAULT 0,
    is_active       BOOLEAN      NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

ALTER TABLE users ADD COLUMN IF NOT EXISTS approval_status TEXT NOT NULL DEFAULT 'approved';
ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS idx_users_email ON users (LOWER(email));
CREATE INDEX IF NOT EXISTS idx_users_role  ON users (role);

-- ─── TABLE: profiles ─────────────────────────────────────────
CREATE TABLE IF NOT EXISTS profiles (
    id                BIGSERIAL   PRIMARY KEY,
    user_id           BIGINT      UNIQUE NOT NULL
                                  REFERENCES users(id) ON DELETE CASCADE,
    avatar_url        TEXT,
    phone             TEXT,
    department        TEXT,
    -- Alumni-specific
    batch_year        INTEGER,
    company           TEXT,
    designation       TEXT,
    experience_years  INTEGER,
    linkedin_url      TEXT,
    -- Student-specific
    roll_number       TEXT,
    current_semester  INTEGER,
    cgpa              TEXT,
    resume_url        TEXT,
    career_interest   TEXT,
    -- Shared
    skills            TEXT,
    bio               TEXT,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_profiles_user ON profiles (user_id);

-- Auto-update updated_at on every row change
CREATE OR REPLACE FUNCTION set_updated_at()
RETURNS TRIGGER AS $$
BEGIN NEW.updated_at = NOW(); RETURN NEW; END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_profiles_updated ON profiles;
CREATE TRIGGER trg_profiles_updated
    BEFORE UPDATE ON profiles
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ─── TABLE: message_requests ─────────────────────────────────
-- Chat is LOCKED until receiver explicitly accepts this request
CREATE TABLE IF NOT EXISTS message_requests (
    id               BIGSERIAL       PRIMARY KEY,
    sender_id        BIGINT          NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    receiver_id      BIGINT          NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    initial_message  TEXT,
    status           request_status  NOT NULL DEFAULT 'pending',
    created_at       TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_msg_request  UNIQUE (sender_id, receiver_id),
    CONSTRAINT chk_no_self_req CHECK  (sender_id <> receiver_id)
);

CREATE INDEX IF NOT EXISTS idx_msg_req_receiver ON message_requests (receiver_id, status);
CREATE INDEX IF NOT EXISTS idx_msg_req_sender   ON message_requests (sender_id,   status);

DROP TRIGGER IF EXISTS trg_msgreq_updated ON message_requests;
CREATE TRIGGER trg_msgreq_updated
    BEFORE UPDATE ON message_requests
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ─── TABLE: messages ─────────────────────────────────────────
-- Only inserted when ACCEPTED message_request exists (enforced in app layer)
CREATE TABLE IF NOT EXISTS messages (
    id           BIGSERIAL   PRIMARY KEY,
    sender_id    BIGINT      NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    receiver_id  BIGINT      NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    content      TEXT        NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_messages_pair
    ON messages (sender_id, receiver_id, created_at);
CREATE INDEX IF NOT EXISTS idx_messages_pair_rev
    ON messages (receiver_id, sender_id, created_at);

-- ─── TABLE: jobs ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS jobs (
    id            BIGSERIAL   PRIMARY KEY,
    posted_by     BIGINT      NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title         TEXT        NOT NULL,
    company       TEXT        NOT NULL,
    location      TEXT,
    job_type      job_type    NOT NULL DEFAULT 'Full-Time',
    salary_range  TEXT,
    description   TEXT        NOT NULL,
    requirements  TEXT,
    apply_link    TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_jobs_posted_by  ON jobs (posted_by);
CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs (created_at DESC);

-- ─── TABLE: job_applications ─────────────────────────────────
CREATE TABLE IF NOT EXISTS job_applications (
    id          BIGSERIAL   PRIMARY KEY,
    job_id      BIGINT      NOT NULL REFERENCES jobs(id)  ON DELETE CASCADE,
    student_id  BIGINT      NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    note        TEXT,
    status      TEXT        NOT NULL DEFAULT 'applied',
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_job_application UNIQUE (job_id, student_id)
);

CREATE INDEX IF NOT EXISTS idx_job_app_student ON job_applications (student_id);
CREATE INDEX IF NOT EXISTS idx_job_app_job     ON job_applications (job_id);

-- ─── TABLE: events ───────────────────────────────────────────
CREATE TABLE IF NOT EXISTS events (
    id           BIGSERIAL   PRIMARY KEY,
    created_by   BIGINT      NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title        TEXT        NOT NULL,
    description  TEXT        NOT NULL,
    event_date   DATE        NOT NULL,
    event_time   TEXT        NOT NULL,
    venue        TEXT        NOT NULL,
    category     TEXT        NOT NULL DEFAULT 'Alumni Meet',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_events_date ON events (event_date ASC);

-- ─── TABLE: event_participants ───────────────────────────────
CREATE TABLE IF NOT EXISTS event_participants (
    id        BIGSERIAL   PRIMARY KEY,
    event_id  BIGINT      NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    user_id   BIGINT      NOT NULL REFERENCES users(id)  ON DELETE CASCADE,
    status    TEXT        NOT NULL DEFAULT 'joined',
    joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_event_participant UNIQUE (event_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_event_part_user ON event_participants (user_id);

-- ─── TABLE: notifications ────────────────────────────────────
CREATE TABLE IF NOT EXISTS notifications (
    id           BIGSERIAL     PRIMARY KEY,
    sender_id    BIGINT        NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    target_role  notif_target  NOT NULL DEFAULT 'all',
    title        TEXT          NOT NULL,
    content      TEXT          NOT NULL,
    created_at   TIMESTAMPTZ   NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_notif_target ON notifications (target_role, created_at DESC);

-- ─── SEED: Default Admin / HOD ───────────────────────────────
-- STEP 1: Run this in your project terminal to get the hash:
--   python -c "from auth import hash_password; print(hash_password('admin123'))"
-- STEP 2: Replace the placeholder below with the printed output, then run this file.
INSERT INTO users (email, password_hash, role, full_name)
VALUES (
    'admin@portal.edu',
    'REPLACE_WITH_OUTPUT_OF_hash_password_admin123',
    'admin',
    'Dr. Ramesh Sharma (HOD - CSE)'
)
ON CONFLICT (email) DO NOTHING;

INSERT INTO profiles (user_id, department, designation, bio)
SELECT id,
       'Computer Science & Engineering',
       'Head of Department (HOD)',
       'Overseeing student career guidance and alumni networking.'
FROM   users WHERE email = 'admin@portal.edu'
ON CONFLICT (user_id) DO NOTHING;

INSERT INTO notifications (sender_id, target_role, title, content)
SELECT id, 'all',
       'Welcome to Alumni Tracking & Networking Portal',
       'Welcome! This is the centralized portal for Alumni, Students, and Administration.'
FROM   users WHERE email = 'admin@portal.edu';

-- ─── ROW LEVEL SECURITY ──────────────────────────────────────
ALTER TABLE users              ENABLE ROW LEVEL SECURITY;
ALTER TABLE profiles           ENABLE ROW LEVEL SECURITY;
ALTER TABLE message_requests   ENABLE ROW LEVEL SECURITY;
ALTER TABLE messages           ENABLE ROW LEVEL SECURITY;
ALTER TABLE jobs               ENABLE ROW LEVEL SECURITY;
ALTER TABLE job_applications   ENABLE ROW LEVEL SECURITY;
ALTER TABLE events             ENABLE ROW LEVEL SECURITY;
ALTER TABLE event_participants ENABLE ROW LEVEL SECURITY;
ALTER TABLE notifications      ENABLE ROW LEVEL SECURITY;

-- Allow backend service role key full access (bypasses RLS)
CREATE POLICY "svc_users"              ON users              FOR ALL TO service_role USING (true);
CREATE POLICY "svc_profiles"           ON profiles           FOR ALL TO service_role USING (true);
CREATE POLICY "svc_message_requests"   ON message_requests   FOR ALL TO service_role USING (true);
CREATE POLICY "svc_messages"           ON messages           FOR ALL TO service_role USING (true);
CREATE POLICY "svc_jobs"               ON jobs               FOR ALL TO service_role USING (true);
CREATE POLICY "svc_job_applications"   ON job_applications   FOR ALL TO service_role USING (true);
CREATE POLICY "svc_events"             ON events             FOR ALL TO service_role USING (true);
CREATE POLICY "svc_event_participants" ON event_participants FOR ALL TO service_role USING (true);
CREATE POLICY "svc_notifications"      ON notifications      FOR ALL TO service_role USING (true);

-- ─── HELPER VIEWS ────────────────────────────────────────────
CREATE OR REPLACE VIEW active_connections AS
SELECT
    mr.id            AS request_id,
    mr.sender_id,
    mr.receiver_id,
    us.full_name     AS sender_name,
    us.role          AS sender_role,
    ur.full_name     AS receiver_name,
    ur.role          AS receiver_role,
    mr.updated_at    AS accepted_at
FROM  message_requests mr
JOIN  users us ON us.id = mr.sender_id
JOIN  users ur ON ur.id = mr.receiver_id
WHERE mr.status = 'accepted';

CREATE OR REPLACE VIEW job_summary AS
SELECT
    j.*,
    u.full_name     AS poster_name,
    u.role          AS poster_role,
    COUNT(ja.id)    AS total_applicants
FROM  jobs j
JOIN  users u              ON u.id  = j.posted_by
LEFT JOIN job_applications ja ON ja.job_id = j.id
GROUP BY j.id, u.full_name, u.role
ORDER BY j.created_at DESC;

-- ─── V2 EXTENSIONS: ATTENDANCE, QR, TIMELINE, MENTORSHIP, ANALYTICS & COMMUNITY ───
ALTER TABLE users              ADD COLUMN IF NOT EXISTS approval_status     TEXT NOT NULL DEFAULT 'approved';
ALTER TABLE profiles           ADD COLUMN IF NOT EXISTS city                TEXT;
ALTER TABLE profiles           ADD COLUMN IF NOT EXISTS country             TEXT DEFAULT 'India';
ALTER TABLE profiles           ADD COLUMN IF NOT EXISTS industry            TEXT;
ALTER TABLE profiles           ADD COLUMN IF NOT EXISTS privacy_level       TEXT NOT NULL DEFAULT 'public';
ALTER TABLE profiles           ADD COLUMN IF NOT EXISTS is_verified         BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE profiles           ADD COLUMN IF NOT EXISTS target_role         TEXT;
ALTER TABLE events             ADD COLUMN IF NOT EXISTS event_mode          TEXT NOT NULL DEFAULT 'Offline';
ALTER TABLE events             ADD COLUMN IF NOT EXISTS batch_target        TEXT NOT NULL DEFAULT 'all';
ALTER TABLE events             ADD COLUMN IF NOT EXISTS alumni_event_code   TEXT;
ALTER TABLE events             ADD COLUMN IF NOT EXISTS student_event_code  TEXT;
ALTER TABLE event_participants ADD COLUMN IF NOT EXISTS checkin_code        TEXT;
ALTER TABLE event_participants ADD COLUMN IF NOT EXISTS attendance_status   TEXT NOT NULL DEFAULT 'registered';
ALTER TABLE event_participants ADD COLUMN IF NOT EXISTS checked_in_at       TIMESTAMPTZ;
ALTER TABLE jobs               ADD COLUMN IF NOT EXISTS is_referral         BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE jobs               ADD COLUMN IF NOT EXISTS referred_student_id BIGINT;
ALTER TABLE notifications      ADD COLUMN IF NOT EXISTS batch_target        TEXT NOT NULL DEFAULT 'all';

CREATE TABLE IF NOT EXISTS password_resets (
    id          BIGSERIAL PRIMARY KEY,
    user_id     BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    reset_code  TEXT NOT NULL,
    expires_at  TIMESTAMPTZ NOT NULL,
    used        BOOLEAN NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS career_timeline (
    id           BIGSERIAL PRIMARY KEY,
    user_id      BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title        TEXT NOT NULL,
    organization TEXT NOT NULL,
    kind         TEXT NOT NULL DEFAULT 'Work',
    start_year   TEXT,
    end_year     TEXT,
    description  TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS mentorship_slots (
    id           BIGSERIAL PRIMARY KEY,
    alumni_id    BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    slot_date    TEXT NOT NULL,
    slot_time    TEXT NOT NULL,
    topic        TEXT NOT NULL,
    mode         TEXT NOT NULL DEFAULT 'Online',
    meeting_link TEXT,
    status       TEXT NOT NULL DEFAULT 'open',
    booked_by    BIGINT REFERENCES users(id) ON DELETE SET NULL,
    booking_note TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS resume_reviews (
    id          BIGSERIAL PRIMARY KEY,
    student_id  BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    reviewer_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    resume_url  TEXT NOT NULL,
    target_role TEXT,
    notes       TEXT,
    feedback    TEXT,
    status      TEXT NOT NULL DEFAULT 'pending',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS community_posts (
    id           BIGSERIAL PRIMARY KEY,
    author_id    BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    post_type    TEXT NOT NULL DEFAULT 'story',
    title        TEXT NOT NULL,
    company      TEXT,
    content      TEXT NOT NULL,
    resource_url TEXT,
    event_date   TEXT,
    tags         TEXT,
    likes_count  INTEGER NOT NULL DEFAULT 0,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS discussion_groups (
    id          BIGSERIAL PRIMARY KEY,
    name        TEXT NOT NULL,
    category    TEXT NOT NULL DEFAULT 'Interest',
    batch_year  TEXT,
    description TEXT,
    created_by  BIGINT REFERENCES users(id) ON DELETE SET NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS discussion_messages (
    id         BIGSERIAL PRIMARY KEY,
    group_id   BIGINT NOT NULL REFERENCES discussion_groups(id) ON DELETE CASCADE,
    user_id    BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    content    TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS moderation_reports (
    id          BIGSERIAL PRIMARY KEY,
    reporter_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    target_type TEXT NOT NULL,
    target_id   BIGINT NOT NULL,
    reason      TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'open',
    resolved_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS surveys (
    id          BIGSERIAL PRIMARY KEY,
    created_by  BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title       TEXT NOT NULL,
    question    TEXT NOT NULL,
    target_role TEXT NOT NULL DEFAULT 'all',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS survey_responses (
    id         BIGSERIAL PRIMARY KEY,
    survey_id  BIGINT NOT NULL REFERENCES surveys(id) ON DELETE CASCADE,
    user_id    BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    rating     INTEGER NOT NULL DEFAULT 5,
    comment    TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_survey_user UNIQUE (survey_id, user_id)
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id         BIGSERIAL PRIMARY KEY,
    actor_id   BIGINT REFERENCES users(id) ON DELETE SET NULL,
    action     TEXT NOT NULL,
    details    TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE password_resets     ENABLE ROW LEVEL SECURITY;
ALTER TABLE career_timeline     ENABLE ROW LEVEL SECURITY;
ALTER TABLE mentorship_slots    ENABLE ROW LEVEL SECURITY;
ALTER TABLE resume_reviews      ENABLE ROW LEVEL SECURITY;
ALTER TABLE community_posts     ENABLE ROW LEVEL SECURITY;
ALTER TABLE discussion_groups   ENABLE ROW LEVEL SECURITY;
ALTER TABLE discussion_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE moderation_reports  ENABLE ROW LEVEL SECURITY;
ALTER TABLE surveys             ENABLE ROW LEVEL SECURITY;
ALTER TABLE survey_responses    ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_logs          ENABLE ROW LEVEL SECURITY;

DO $$ BEGIN CREATE POLICY "svc_password_resets"     ON password_resets     FOR ALL TO service_role USING (true); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE POLICY "svc_career_timeline"     ON career_timeline     FOR ALL TO service_role USING (true); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE POLICY "svc_mentorship_slots"    ON mentorship_slots    FOR ALL TO service_role USING (true); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE POLICY "svc_resume_reviews"      ON resume_reviews      FOR ALL TO service_role USING (true); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE POLICY "svc_community_posts"     ON community_posts     FOR ALL TO service_role USING (true); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE POLICY "svc_discussion_groups"   ON discussion_groups   FOR ALL TO service_role USING (true); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE POLICY "svc_discussion_messages" ON discussion_messages FOR ALL TO service_role USING (true); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE POLICY "svc_moderation_reports"  ON moderation_reports  FOR ALL TO service_role USING (true); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE POLICY "svc_surveys"             ON surveys             FOR ALL TO service_role USING (true); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE POLICY "svc_survey_responses"    ON survey_responses    FOR ALL TO service_role USING (true); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE POLICY "svc_audit_logs"          ON audit_logs          FOR ALL TO service_role USING (true); EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- ─── TABLE: email_otps (centralised email verification service) ───────
-- Shared by Student, Alumni and Admin modules. Stores only HMAC-SHA256
-- hashes of 6-digit codes (never the raw code). 5-minute expiry, 5 attempts,
-- single active row per (email, purpose) — enforced by otp_service.py.
-- user_id is NULL for "register" OTPs (the account does not exist yet).
CREATE TABLE IF NOT EXISTS email_otps (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email       TEXT        NOT NULL,
    purpose     TEXT        NOT NULL CHECK (purpose IN ('register', 'reset', 'admin_create')),
    code_hash   TEXT        NOT NULL,
    attempts    INTEGER     NOT NULL DEFAULT 0,
    context     JSONB,
    user_id     BIGINT      REFERENCES users(id) ON DELETE SET NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at  TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_email_otps_lookup ON email_otps (email, purpose, created_at DESC);

ALTER TABLE email_otps ENABLE ROW LEVEL SECURITY;
DO $$ BEGIN CREATE POLICY "svc_email_otps" ON email_otps FOR ALL TO service_role USING (true); EXCEPTION WHEN duplicate_object THEN NULL; END $$;

GRANT ALL ON ALL TABLES IN SCHEMA public TO service_role;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO service_role;

