import base64
import csv
import io
import json
import math
import os
import re
import smtplib
import urllib.request
from collections import Counter
from email.message import EmailMessage
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

import qrcode
from openpyxl import Workbook, load_workbook
from pypdf import PdfReader

# ─── Validation Rules ────────────────────────────────────────────────────────

NAME_RE = re.compile(r"^[A-Za-z][A-Za-z\s.'-]{1,79}$")
STUDENT_EMAIL_RE = re.compile(r"^mca2026\.[a-z][a-z0-9._-]*@asmedu\.org$")
ALUMNI_EMAIL_RE = re.compile(r"^[a-z][a-z0-9._]*[0-9][a-z0-9._]*@gmail\.com$")
GENERAL_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
PHONE_RE = re.compile(r"^[+\d\s()-]{7,20}$")


def validate_role_email(role: str, email: str) -> Optional[str]:
    clean = (email or "").strip().lower()
    if not clean or len(clean) > 150 or not GENERAL_EMAIL_RE.match(clean):
        return "Please enter a valid email address."
    if role == "student":
        if not STUDENT_EMAIL_RE.match(clean):
            return "Student email must follow the format mca2026.studentname@asmedu.org."
    elif role == "alumni":
        if not ALUMNI_EMAIL_RE.match(clean):
            return "Alumni email must start with your name, include at least one number, and end with @gmail.com (e.g. rahul2024@gmail.com)."
    return None


def validate_registration_input(role: str, full_name: str, email: str, password: str, confirm_password: str) -> Optional[str]:
    clean_name = (full_name or "").strip()
    if len(clean_name) < 2 or len(clean_name) > 80:
        return "Full name must be between 2 and 80 characters."
    if not NAME_RE.match(clean_name):
        return "Full name must start with a letter and contain only letters, spaces, dots, hyphens, or apostrophes."

    email_err = validate_role_email(role, email)
    if email_err:
        return email_err

    if any(ch.isspace() for ch in (password or "")):
        return "Password must not contain spaces."
    if len(password or "") < 8 or len(password or "") > 64:
        return "Password must be between 8 and 64 characters long."
    if not re.search(r"[A-Z]", password) or not re.search(r"[a-z]", password) or not re.search(r"\d", password):
        return "Password must include at least one uppercase letter, one lowercase letter, and one number."
    if password != confirm_password:
        return "Passwords do not match. Please try again."
    return None


def validate_profile_input(role: str, data: Dict[str, Any]) -> Optional[str]:
    full_name = (data.get("full_name") or "").strip()
    if full_name:
        if len(full_name) < 2 or len(full_name) > 80 or not NAME_RE.match(full_name):
            return "Full name must be 2–80 characters and start with a letter."

    phone = (data.get("phone") or "").strip()
    if phone and not PHONE_RE.match(phone):
        return "Please enter a valid phone number (7–20 digits/characters)."

    for url_field in ("linkedin_url", "resume_url"):
        val = (data.get(url_field) or "").strip()
        if val and not val.startswith(("http://", "https://")):
            return f"{url_field.replace('_', ' ').title()} must start with http:// or https://."

    if role == "alumni":
        batch = data.get("batch_year")
        if batch is not None and (batch < 1983 or batch > 2030):
            return "Graduation batch year must be between 1983 and 2030."
        exp = data.get("experience_years")
        if exp is not None and (exp < 0 or exp > 50):
            return "Experience years must be between 0 and 50."

    if role == "student":
        cgpa = (data.get("cgpa") or "").strip()
        if cgpa:
            try:
                num = float(cgpa.split("/")[0].strip().rstrip("%"))
                if num < 0 or num > 100:
                    return "CGPA / Percentage must be between 0 and 100."
            except ValueError:
                return "CGPA / Percentage must be a valid number (e.g. 8.5 or 82%)."
    return None


# ─── QR Code Generation ──────────────────────────────────────────────────────

@lru_cache(maxsize=512)
def generate_qr_data_uri(payload: str) -> str:
    """Generates a cached base64 PNG data URI for a QR code payload."""
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=7,
        border=2,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#1e4d9b", back_color="#ffffff")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


# ─── Smart Resume Parser ─────────────────────────────────────────────────────

KNOWN_SKILLS = [
    "Python", "Java", "JavaScript", "TypeScript", "C++", "C#", "Go", "Rust",
    "FastAPI", "Django", "Flask", "React", "Angular", "Vue", "Node.js", "Next.js",
    "HTML", "CSS", "SQL", "PostgreSQL", "MySQL", "MongoDB", "Supabase", "Redis",
    "Docker", "Kubernetes", "AWS", "Azure", "GCP", "Git", "Linux", "CI/CD",
    "Machine Learning", "Deep Learning", "Data Science", "NLP", "TensorFlow", "PyTorch",
    "Power BI", "Tableau", "Excel", "Pandas", "REST API", "GraphQL", "Microservices",
    "Cyber Security", "Spring Boot", "Android", "Flutter", "Testing", "Agile",
]


def extract_profile_from_resume(filename: str, content: bytes) -> Dict[str, Any]:
    """Extracts profile details from an uploaded PDF or TXT resume."""
    text = ""
    lower_name = (filename or "").lower()
    if lower_name.endswith(".pdf"):
        reader = PdfReader(io.BytesIO(content))
        parts = []
        for page in reader.pages[:6]:
            parts.append(page.extract_text() or "")
        text = "\n".join(parts)
    else:
        text = content.decode("utf-8", errors="ignore")

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    phone_match = re.search(r"(\+?\d[\d\s()-]{8,15}\d)", text)
    linkedin_match = re.search(r"(https?://(?:www\.)?linkedin\.com/in/[A-Za-z0-9_-]+)", text, re.I)
    years = [int(y) for y in re.findall(r"\b(20[0-2]\d|19[89]\d)\b", text)]
    lower_text = text.lower()
    found_skills = [s for s in KNOWN_SKILLS if re.search(rf"\b{re.escape(s.lower())}\b", lower_text)]

    exp_match = re.search(r"(\d{1,2})\+?\s*(?:years?|yrs?)\s+(?:of\s+)?experience", lower_text)
    bio_lines = " ".join(lines[:4])[:280] if lines else ""

    return {
        "phone": phone_match.group(1).strip() if phone_match else "",
        "linkedin_url": linkedin_match.group(1).strip() if linkedin_match else "",
        "skills": ", ".join(found_skills[:12]),
        "batch_year": min(years) if years else None,
        "experience_years": int(exp_match.group(1)) if exp_match else None,
        "bio": bio_lines,
        "raw_preview": text[:500],
    }


# ─── AI Matching & Skill-Gap Analysis ────────────────────────────────────────

def _tokenize(text: str) -> List[str]:
    return [t for t in re.findall(r"[a-z0-9+#.]{2,}", (text or "").lower()) if t not in {"and", "the", "for", "with", "from", "into"}]


def _cosine_tfidf(query_tokens: List[str], docs_tokens: List[List[str]]) -> List[float]:
    if not query_tokens or not docs_tokens:
        return [0.0 for _ in docs_tokens]
    n_docs = len(docs_tokens) + 1
    df: Counter = Counter(set(query_tokens))
    for dt in docs_tokens:
        df.update(set(dt))

    def vec(tokens: List[str]) -> Dict[str, float]:
        tf = Counter(tokens)
        return {t: (cnt / max(len(tokens), 1)) * (math.log(n_docs / (df[t] or 1)) + 1.0) for t, cnt in tf.items()}

    q_vec = vec(query_tokens)
    q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0
    scores = []
    for dt in docs_tokens:
        d_vec = vec(dt)
        d_norm = math.sqrt(sum(v * v for v in d_vec.values())) or 1.0
        dot = sum(q_vec[k] * d_vec.get(k, 0.0) for k in q_vec)
        scores.append(dot / (q_norm * d_norm))
    return scores


def _parse_skills(skills_str: Optional[str]) -> List[str]:
    return [s.strip() for s in (skills_str or "").split(",") if s.strip()]


def compute_mentor_matches(student_profile: Optional[Dict[str, Any]], alumni_profiles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Ranks alumni mentors for a student using TF-IDF similarity and structured profile alignment."""
    sp = student_profile or {}
    q_text = " ".join([
        sp.get("skills") or "",
        sp.get("career_interest") or "",
        sp.get("target_role") or "",
        sp.get("department") or "",
        sp.get("bio") or "",
    ])
    q_tokens = _tokenize(q_text)
    docs = [
        _tokenize(" ".join([
            a.get("skills") or "",
            a.get("designation") or "",
            a.get("company") or "",
            a.get("industry") or "",
            a.get("department") or "",
            a.get("bio") or "",
        ]))
        for a in alumni_profiles
    ]
    sims = _cosine_tfidf(q_tokens, docs)
    student_skills = {s.lower() for s in _parse_skills(sp.get("skills"))}
    student_dept = (sp.get("department") or "").strip().lower()

    ranked = []
    for a, sim in zip(alumni_profiles, sims):
        alum_skills = {s.lower() for s in _parse_skills(a.get("skills"))}
        overlap = sorted(student_skills & alum_skills)
        reasons = []
        bonus = 0.0
        if overlap:
            bonus += min(0.35, 0.12 * len(overlap))
            reasons.append("Shared skills: " + ", ".join(s.title() for s in overlap[:3]))
        if student_dept and (a.get("department") or "").strip().lower() == student_dept:
            bonus += 0.2
            reasons.append("Same department")
        if a.get("is_verified"):
            bonus += 0.08
            reasons.append("Verified alumni")
        if a.get("company"):
            reasons.append(f"Works at {a['company']}")

        score_pct = min(98, max(28, int(round((sim * 0.55 + bonus) * 100)))) if q_tokens else (68 if a.get("is_verified") else 52)
        ranked.append({
            **a,
            "match_score": score_pct,
            "match_reasons": reasons[:3] or ["Alumni mentor in network"],
        })
    ranked.sort(key=lambda x: x["match_score"], reverse=True)
    return ranked


def compute_job_recommendations(student_profile: Optional[Dict[str, Any]], jobs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Scores and ranks job opportunities against student profile skills and interests."""
    sp = student_profile or {}
    q_tokens = _tokenize(" ".join([
        sp.get("skills") or "",
        sp.get("career_interest") or "",
        sp.get("target_role") or "",
        sp.get("department") or "",
    ]))
    docs = [
        _tokenize(" ".join([
            j.get("title") or "",
            j.get("requirements") or "",
            j.get("description") or "",
            j.get("company") or "",
        ]))
        for j in jobs
    ]
    sims = _cosine_tfidf(q_tokens, docs)
    student_skills = {s.lower() for s in _parse_skills(sp.get("skills"))}

    ranked = []
    for j, sim in zip(jobs, sims):
        req_tokens = set(_tokenize(j.get("requirements") or ""))
        matched = sorted(s for s in student_skills if s in req_tokens or s in (j.get("title") or "").lower())
        bonus = min(0.35, 0.15 * len(matched))
        if j.get("is_referral"):
            bonus += 0.1
        score_pct = min(99, max(30, int(round((sim * 0.6 + bonus) * 100)))) if q_tokens else 55
        ranked.append({
            **j,
            "match_score": score_pct,
            "matched_skills": [m.title() for m in matched[:4]],
        })
    ranked.sort(key=lambda x: x["match_score"], reverse=True)
    return ranked


ROLE_BENCHMARKS = {
    "Software Engineer": ["Python", "Java", "SQL", "Git", "Data Structures", "REST API", "Docker"],
    "Full Stack Developer": ["JavaScript", "React", "Node.js", "Python", "SQL", "HTML", "CSS", "Git"],
    "Data Scientist / AI": ["Python", "SQL", "Machine Learning", "Pandas", "TensorFlow", "Statistics", "Power BI"],
    "Cloud / DevOps Engineer": ["Linux", "Docker", "Kubernetes", "AWS", "CI/CD", "Python", "Git"],
    "Business / Data Analyst": ["SQL", "Excel", "Power BI", "Tableau", "Python", "Communication"],
}


def analyze_skill_gap(
    student_profile: Optional[Dict[str, Any]],
    target_role: Optional[str],
    alumni_profiles: List[Dict[str, Any]],
) -> Dict[str, Any]:
    sp = student_profile or {}
    chosen_role = (target_role or sp.get("target_role") or sp.get("career_interest") or "Software Engineer").strip()
    benchmark = ROLE_BENCHMARKS.get(chosen_role)
    if not benchmark:
        skill_freq: Counter = Counter()
        for a in alumni_profiles:
            for sk in _parse_skills(a.get("skills")):
                skill_freq[sk.strip()] += 1
        benchmark = [s for s, _ in skill_freq.most_common(7)] or ROLE_BENCHMARKS["Software Engineer"]

    student_skills_lower = {s.lower() for s in _parse_skills(sp.get("skills"))}
    matched = [s for s in benchmark if s.lower() in student_skills_lower]
    missing = [s for s in benchmark if s.lower() not in student_skills_lower]
    readiness = int(round((len(matched) / max(len(benchmark), 1)) * 100))

    return {
        "target_role": chosen_role,
        "available_roles": list(ROLE_BENCHMARKS.keys()),
        "benchmark_skills": benchmark,
        "matched_skills": matched,
        "missing_skills": missing,
        "readiness_pct": readiness,
    }


# ─── Geocoding for Alumni World Map ──────────────────────────────────────────

CITY_COORDS: Dict[str, Tuple[float, float]] = {
    "pune": (18.5204, 73.8567),
    "mumbai": (19.0760, 72.8777),
    "bengaluru": (12.9716, 77.5946),
    "bangalore": (12.9716, 77.5946),
    "hyderabad": (17.3850, 78.4867),
    "chennai": (13.0827, 80.2707),
    "delhi": (28.6139, 77.2090),
    "new delhi": (28.6139, 77.2090),
    "noida": (28.5355, 77.3910),
    "gurugram": (28.4595, 77.0266),
    "gurgaon": (28.4595, 77.0266),
    "ahmedabad": (23.0225, 72.5714),
    "kolkata": (22.5726, 88.3639),
    "nagpur": (21.1458, 79.0882),
    "nashik": (19.9975, 73.7898),
    "indore": (22.7196, 75.8577),
    "jaipur": (26.9124, 75.7873),
    "san francisco": (37.7749, -122.4194),
    "new york": (40.7128, -74.0060),
    "seattle": (47.6062, -122.3321),
    "austin": (30.2672, -97.7431),
    "toronto": (43.6532, -79.3832),
    "london": (51.5072, -0.1276),
    "berlin": (52.5200, 13.4050),
    "dubai": (25.2048, 55.2708),
    "singapore": (1.3521, 103.8198),
    "tokyo": (35.6762, 139.6503),
    "sydney": (-33.8688, 151.2093),
}


def build_alumni_map_points(alumni_profiles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    grouped: Dict[str, Dict[str, Any]] = {}
    for a in alumni_profiles:
        city_raw = (a.get("city") or "").strip()
        if not city_raw:
            continue
        key = city_raw.lower()
        coords = CITY_COORDS.get(key)
        if not coords:
            for k, v in CITY_COORDS.items():
                if k in key:
                    coords = v
                    break
        if not coords:
            coords = (18.5204, 73.8567)  # Default ASM Pune hub

        if key not in grouped:
            grouped[key] = {
                "city": city_raw,
                "country": a.get("country") or "India",
                "lat": coords[0],
                "lng": coords[1],
                "count": 0,
                "alumni": [],
            }
        grouped[key]["count"] += 1
        grouped[key]["alumni"].append({
            "name": a.get("full_name", ""),
            "company": a.get("company") or "Alumni",
            "designation": a.get("designation") or "",
            "batch": a.get("batch_year") or "",
        })
    return list(grouped.values())


# ─── Bulk CSV / Excel Import & NAAC/NBA Reports ──────────────────────────────

def parse_bulk_users_file(filename: str, content: bytes) -> List[Dict[str, str]]:
    """Parses CSV or XLSX rows into normalized user dicts."""
    lower = (filename or "").lower()
    rows: List[Dict[str, str]] = []
    if lower.endswith(".xlsx"):
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        ws = wb.active
        all_rows = list(ws.iter_rows(values_only=True))
        if not all_rows:
            return []
        headers = [str(h or "").strip().lower() for h in all_rows[0]]
        for r in all_rows[1:]:
            if not any(r):
                continue
            item = {headers[i]: str(r[i] if r[i] is not None else "").strip() for i in range(min(len(headers), len(r)))}
            rows.append(item)
    else:
        text = content.decode("utf-8-sig", errors="ignore")
        reader = csv.DictReader(io.StringIO(text))
        for r in reader:
            rows.append({(k or "").strip().lower(): (v or "").strip() for k, v in r.items()})
    return rows


def generate_accreditation_report_bytes(
    fmt: str,
    report_type: str,
    alumni_list: List[Dict[str, Any]],
    student_list: List[Dict[str, Any]],
    jobs: List[Dict[str, Any]],
    events: List[Dict[str, Any]],
) -> Tuple[bytes, str, str]:
    """Generates CSV or XLSX accreditation export for NAAC / NBA."""
    headers = ["Category", "Name", "Email", "Department", "Batch / Sem", "Company / Roll No", "Designation / CGPA", "City", "Verified"]
    rows_out: List[List[Any]] = []
    for a in alumni_list:
        rows_out.append([
            "Alumni", a.get("full_name"), a.get("email"), a.get("department") or "-",
            a.get("batch_year") or "-", a.get("company") or "-", a.get("designation") or "-",
            a.get("city") or "-", "Yes" if a.get("is_verified") else "Pending",
        ])
    for s in student_list:
        rows_out.append([
            "Student", s.get("full_name"), s.get("email"), s.get("department") or "-",
            f"Sem {s.get('current_semester') or '-'}", s.get("roll_number") or "-",
            s.get("cgpa") or "-", s.get("city") or "-", "Active",
        ])

    if fmt == "xlsx":
        wb = Workbook()
        ws = wb.active
        ws.title = f"{report_type.upper()} Summary"
        ws.append([f"ASM Alumni Portal - {report_type.upper()} Accreditation Report"])
        ws.append(["Total Alumni", len(alumni_list), "Total Students", len(student_list), "Job Drives", len(jobs), "Events", len(events)])
        ws.append([])
        ws.append(headers)
        for r in rows_out:
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", f"{report_type.lower()}_accreditation_report.xlsx"

    buf_str = io.StringIO()
    writer = csv.writer(buf_str)
    writer.writerow(headers)
    writer.writerows(rows_out)
    return buf_str.getvalue().encode("utf-8"), "text/csv", f"{report_type.lower()}_accreditation_report.csv"


# ─── Email Sender: Brevo API (primary) → SMTP (fallback) ─────────────────────

def send_brevo_email(to_email: str, subject: str, body: str) -> bool:
    """Sends via the Brevo (formerly Sendinblue) SMTP v3 API.
    Requires BREVO_API_KEY in .env. Returns True on 2xx."""
    api_key = os.environ.get("BREVO_API_KEY", "").strip()
    sender_email = os.environ.get("BREVO_SENDER", "").strip() or os.environ.get("SMTP_USER", "").strip()
    sender_name = os.environ.get("BREVO_SENDER_NAME", "ASM Alumni Portal").strip()
    if not (api_key and sender_email and to_email):
        return False
    payload = json.dumps({
        "sender": {"name": sender_name, "email": sender_email},
        "to": [{"email": to_email}],
        "subject": subject,
        "textContent": body,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "accept": "application/json",
            "api-key": api_key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def send_email_notification(to_email: str, subject: str, body: str) -> bool:
    """Brevo API first, then SMTP fallback. False = no channel configured."""
    if send_brevo_email(to_email, subject, body):
        return True
    host = os.environ.get("SMTP_HOST", "").strip()
    user = os.environ.get("SMTP_USER", "").strip()
    pwd = os.environ.get("SMTP_PASS", "").strip()
    port = int(os.environ.get("SMTP_PORT", "587") or 587)
    if not (host and user and pwd and to_email):
        return False
    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = user
        msg["To"] = to_email
        msg.set_content(body)
        with smtplib.SMTP(host, port, timeout=5) as server:
            server.starttls()
            server.login(user, pwd)
            server.send_message(msg)
        return True
    except Exception:
        return False


# ─── Gamification Badges & Leaderboard ───────────────────────────────────────

def compute_leaderboard(
    users: List[Dict[str, Any]],
    jobs: List[Dict[str, Any]],
    posts: List[Dict[str, Any]],
    connections_counts: Dict[int, int],
    attendance_counts: Dict[int, int],
) -> List[Dict[str, Any]]:
    jobs_by_user: Counter = Counter(j.get("posted_by") for j in jobs)
    posts_by_user: Counter = Counter(p.get("author_id") for p in posts)

    board = []
    for u in users:
        uid = u.get("user_id") or u.get("id")
        if u.get("role") == "admin":
            continue
        j_cnt = jobs_by_user.get(uid, 0)
        p_cnt = posts_by_user.get(uid, 0)
        c_cnt = connections_counts.get(uid, 0)
        e_cnt = attendance_counts.get(uid, 0)

        points = j_cnt * 25 + p_cnt * 15 + c_cnt * 20 + e_cnt * 10 + (30 if u.get("is_verified") else 0)
        badges = []
        if u.get("is_verified"):
            badges.append("Verified Alumni")
        if c_cnt >= 2:
            badges.append("Top Mentor" if u.get("role") == "alumni" else "Active Networker")
        if j_cnt >= 1:
            badges.append("Job Referrer")
        if p_cnt >= 1:
            badges.append("Community Voice")
        if e_cnt >= 1:
            badges.append("Event Regular")
        if not badges and points > 0:
            badges.append("Rising Star")

        board.append({
            "user_id": uid,
            "full_name": u.get("full_name", ""),
            "role": u.get("role", ""),
            "company": u.get("company") or "",
            "points": points,
            "badges": badges,
        })
    board.sort(key=lambda x: (-x["points"], x["full_name"]))
    return board
