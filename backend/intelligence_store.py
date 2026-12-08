from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .key_store import _pg_connect, _use_postgres

ROOT = Path(__file__).resolve().parent.parent
SQLITE_PATH = ROOT / "data" / "intelligence.db"

_lock = threading.Lock()
_pg_initialized = False
_sqlite_initialized = False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_company_name(name: str) -> str:
    cleaned = re.sub(r"\b(inc|ltd|pvt|llc|corp|corporation|limited|private|technologies|technology|india)\b\.?", "", name.lower())
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned).strip()
    return cleaned or name.strip().lower()


SENIOR_TITLE_RE = re.compile(
    r"\b(senior|sr\.?|staff|principal|lead|tech lead|team lead|manager|director|vp|head of|architect|chief|iii|iv|sde[\s-]?2|sde[\s-]?ii|sde[\s-]?3|sde[\s-]?iii|level\s*[234])\b",
    re.I,
)
EXP_RANGE_RE = re.compile(r"(\d+)\s*(?:[-–to]+\s*(\d+))?\s*\+?\s*(?:years?|yrs?)", re.I)


CLOSED_JOB_RE = re.compile(
    r"\b(no longer accepting applications|applications?\s+(?:are|is)\s+closed|position\s+(?:has\s+been\s+|is\s+)filled|job\s+is\s+closed|posting\s+expired|recruitment\s+closed)\b",
    re.I,
)


def is_job_open(title: str, description: str = "", deadline: str = "") -> bool:
    blob = f"{title} {description}"
    if CLOSED_JOB_RE.search(blob):
        return False
    if deadline and re.match(r"^\d{4}-\d{2}-\d{2}$", deadline):
        today_str = datetime.now(timezone.utc).date().isoformat()
        if deadline < today_str:
            return False
    return True


def is_fresher_or_internship_job(
    title: str,
    description: str = "",
    experience: str = "",
    employment_type: str = "",
) -> bool:
    """Return True only for internships or fresher/entry-level jobs (0-2 years)."""
    t = (title or "").strip()
    if SENIOR_TITLE_RE.search(t):
        return False

    blob = f"{t} {experience} {description}".lower()
    if "intern" in employment_type.lower() or re.search(r"\b(intern|internship|trainee|apprentice)\b", blob):
        return True

    for m in EXP_RANGE_RE.finditer(f"{experience} {description}"):
        if int(m.group(1)) >= 2:
            return False

    return True


def _sqlite_connect() -> sqlite3.Connection:
    SQLITE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(SQLITE_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_tables() -> None:
    global _pg_initialized, _sqlite_initialized
    if _use_postgres():
        if _pg_initialized:
            return
        with _lock:
            if _pg_initialized:
                return
            conn = _pg_connect()
            try:
                with conn:
                    with conn.cursor() as cur:
                        cur.execute("""
                            CREATE TABLE IF NOT EXISTS job_postings (
                                id SERIAL PRIMARY KEY,
                                company_name TEXT NOT NULL,
                                company_domain TEXT,
                                job_title TEXT NOT NULL,
                                job_description TEXT,
                                location TEXT,
                                experience TEXT,
                                skills_json TEXT DEFAULT '[]',
                                qualification TEXT,
                                employment_type TEXT,
                                salary TEXT,
                                posted_date TEXT,
                                application_deadline TEXT,
                                posting_url TEXT UNIQUE NOT NULL,
                                source_platform TEXT,
                                poster_name TEXT,
                                poster_email TEXT,
                                hr_email TEXT,
                                recruitment_email TEXT,
                                best_contact_email TEXT,
                                email_priority TEXT DEFAULT 'none',
                                email_source TEXT,
                                discovered_at TEXT NOT NULL
                            )
                        """)
                        cur.execute("""
                            CREATE TABLE IF NOT EXISTS placement_companies (
                                id SERIAL PRIMARY KEY,
                                company_name TEXT NOT NULL,
                                normalized_name TEXT UNIQUE NOT NULL,
                                source_url TEXT NOT NULL,
                                source_platform TEXT,
                                mention_count INTEGER DEFAULT 1,
                                first_discovered_at TEXT NOT NULL,
                                last_seen_at TEXT NOT NULL
                            )
                        """)
                        cur.execute("""
                            CREATE TABLE IF NOT EXISTS monitor_runs (
                                id SERIAL PRIMARY KEY,
                                module TEXT NOT NULL,
                                status TEXT NOT NULL,
                                items_found INTEGER DEFAULT 0,
                                new_items INTEGER DEFAULT 0,
                                emails_found INTEGER DEFAULT 0,
                                started_at TEXT NOT NULL,
                                finished_at TEXT,
                                summary TEXT
                            )
                        """)
                _pg_initialized = True
            finally:
                conn.close()
    else:
        if _sqlite_initialized:
            return
        with _lock:
            if _sqlite_initialized:
                return
            conn = _sqlite_connect()
            try:
                with conn:
                    conn.execute("""
                        CREATE TABLE IF NOT EXISTS job_postings (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            company_name TEXT NOT NULL,
                            company_domain TEXT,
                            job_title TEXT NOT NULL,
                            job_description TEXT,
                            location TEXT,
                            experience TEXT,
                            skills_json TEXT DEFAULT '[]',
                            qualification TEXT,
                            employment_type TEXT,
                            salary TEXT,
                            posted_date TEXT,
                            application_deadline TEXT,
                            posting_url TEXT UNIQUE NOT NULL,
                            source_platform TEXT,
                            poster_name TEXT,
                            poster_email TEXT,
                            hr_email TEXT,
                            recruitment_email TEXT,
                            best_contact_email TEXT,
                            email_priority TEXT DEFAULT 'none',
                            email_source TEXT,
                            discovered_at TEXT NOT NULL
                        )
                    """)
                    conn.execute("""
                        CREATE TABLE IF NOT EXISTS placement_companies (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            company_name TEXT NOT NULL,
                            normalized_name TEXT UNIQUE NOT NULL,
                            source_url TEXT NOT NULL,
                            source_platform TEXT,
                            mention_count INTEGER DEFAULT 1,
                            first_discovered_at TEXT NOT NULL,
                            last_seen_at TEXT NOT NULL
                        )
                    """)
                    conn.execute("""
                        CREATE TABLE IF NOT EXISTS monitor_runs (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            module TEXT NOT NULL,
                            status TEXT NOT NULL,
                            items_found INTEGER DEFAULT 0,
                            new_items INTEGER DEFAULT 0,
                            emails_found INTEGER DEFAULT 0,
                            started_at TEXT NOT NULL,
                            finished_at TEXT,
                            summary TEXT
                        )
                    """)
                _sqlite_initialized = True
            finally:
                conn.close()


def _row_to_job(row: dict[str, Any]) -> dict[str, Any]:
    skills = []
    try:
        skills = json.loads(row.get("skills_json") or "[]")
    except Exception:
        skills = []
    posted_raw = (row.get("posted_date") or "").strip()
    deadline_raw = (row.get("application_deadline") or "").strip()
    emp_raw = (row.get("employment_type") or "").strip().lower().replace("_", "-")
    emp_clean = (
        "Internship"
        if "intern" in emp_raw
        else "Contract"
        if "contract" in emp_raw
        else "Part-time"
        if "part" in emp_raw
        else "Full-time"
        if emp_raw
        else ""
    )
    return {
        "id": row["id"],
        "company_name": row.get("company_name") or "",
        "company_domain": row.get("company_domain") or "",
        "job_title": row.get("job_title") or "",
        "job_description": row.get("job_description") or "",
        "location": row.get("location") or "",
        "experience": row.get("experience") or "",
        "skills": skills if isinstance(skills, list) else [],
        "qualification": row.get("qualification") or "",
        "employment_type": emp_clean,
        "salary": row.get("salary") or "",
        "posted_date": posted_raw[:10] if re.match(r"\d{4}-\d{2}-\d{2}", posted_raw) else posted_raw,
        "application_deadline": deadline_raw[:10] if re.match(r"\d{4}-\d{2}-\d{2}", deadline_raw) else deadline_raw,
        "posting_url": row.get("posting_url") or "",
        "source_platform": row.get("source_platform") or "",
        "poster_name": row.get("poster_name") or "",
        "poster_email": row.get("poster_email") or "",
        "hr_email": row.get("hr_email") or "",
        "recruitment_email": row.get("recruitment_email") or "",
        "best_contact_email": row.get("best_contact_email") or "",
        "email_priority": row.get("email_priority") or "none",
        "email_source": row.get("email_source") or "",
        "discovered_at": row.get("discovered_at") or "",
    }


def upsert_job_posting(job: dict[str, Any]) -> tuple[bool, int]:
    ensure_tables()
    now = job.get("discovered_at") or _now_iso()
    skills_json = json.dumps(job.get("skills") or [])
    posting_url = (job.get("posting_url") or "").strip()
    if not posting_url:
        raise ValueError("posting_url is required")

    params = (
        (job.get("company_name") or "Unknown Company").strip(),
        (job.get("company_domain") or "").strip() or None,
        (job.get("job_title") or "Software Role").strip(),
        (job.get("job_description") or "").strip(),
        (job.get("location") or "India").strip(),
        (job.get("experience") or "").strip(),
        skills_json,
        (job.get("qualification") or "").strip(),
        (job.get("employment_type") or "").strip(),
        (job.get("salary") or "").strip(),
        (job.get("posted_date") or "").strip(),
        (job.get("application_deadline") or "").strip(),
        posting_url,
        (job.get("source_platform") or "Web").strip(),
        (job.get("poster_name") or "").strip() or None,
        (job.get("poster_email") or "").strip() or None,
        (job.get("hr_email") or "").strip() or None,
        (job.get("recruitment_email") or "").strip() or None,
        (job.get("best_contact_email") or "").strip() or None,
        (job.get("email_priority") or "none").strip(),
        (job.get("email_source") or "").strip() or None,
        now,
    )

    if _use_postgres():
        conn = _pg_connect()
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT id FROM job_postings WHERE posting_url = %s", (posting_url,))
                    existing = cur.fetchone()
                    if existing:
                        cur.execute("""
                            UPDATE job_postings SET
                                company_name = COALESCE(NULLIF(%s, ''), company_name),
                                company_domain = COALESCE(%s, company_domain),
                                job_title = COALESCE(NULLIF(%s, ''), job_title),
                                job_description = COALESCE(NULLIF(%s, ''), job_description),
                                location = COALESCE(NULLIF(%s, ''), location),
                                experience = COALESCE(NULLIF(%s, ''), experience),
                                skills_json = CASE WHEN %s <> '[]' THEN %s ELSE skills_json END,
                                qualification = COALESCE(NULLIF(%s, ''), qualification),
                                employment_type = COALESCE(NULLIF(%s, ''), employment_type),
                                salary = COALESCE(NULLIF(%s, ''), salary),
                                posted_date = COALESCE(NULLIF(%s, ''), posted_date),
                                application_deadline = COALESCE(NULLIF(%s, ''), application_deadline),
                                poster_name = COALESCE(%s, poster_name),
                                poster_email = COALESCE(%s, poster_email),
                                hr_email = COALESCE(%s, hr_email),
                                recruitment_email = COALESCE(%s, recruitment_email),
                                best_contact_email = COALESCE(%s, best_contact_email),
                                email_priority = CASE WHEN %s <> 'none' THEN %s ELSE email_priority END,
                                email_source = COALESCE(%s, email_source)
                            WHERE id = %s
                        """, (
                            params[0], params[1], params[2], params[3], params[4], params[5],
                            params[6], params[6], params[7], params[8], params[9], params[10], params[11],
                            params[14], params[15], params[16], params[17], params[18],
                            params[19], params[19], params[20], existing[0],
                        ))
                        return False, int(existing[0])
                    cur.execute("""
                        INSERT INTO job_postings (
                            company_name, company_domain, job_title, job_description, location,
                            experience, skills_json, qualification, employment_type, salary,
                            posted_date, application_deadline, posting_url, source_platform,
                            poster_name, poster_email, hr_email, recruitment_email,
                            best_contact_email, email_priority, email_source, discovered_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING id
                    """, params)
                    new_id = cur.fetchone()[0]
                    return True, int(new_id)
        finally:
            conn.close()
    else:
        with _lock:
            conn = _sqlite_connect()
            try:
                with conn:
                    cur = conn.execute("SELECT id FROM job_postings WHERE posting_url = ?", (posting_url,))
                    existing = cur.fetchone()
                    if existing:
                        conn.execute("""
                            UPDATE job_postings SET
                                company_name = COALESCE(NULLIF(?, ''), company_name),
                                company_domain = COALESCE(?, company_domain),
                                job_title = COALESCE(NULLIF(?, ''), job_title),
                                job_description = COALESCE(NULLIF(?, ''), job_description),
                                location = COALESCE(NULLIF(?, ''), location),
                                experience = COALESCE(NULLIF(?, ''), experience),
                                skills_json = CASE WHEN ? <> '[]' THEN ? ELSE skills_json END,
                                qualification = COALESCE(NULLIF(?, ''), qualification),
                                employment_type = COALESCE(NULLIF(?, ''), employment_type),
                                salary = COALESCE(NULLIF(?, ''), salary),
                                posted_date = COALESCE(NULLIF(?, ''), posted_date),
                                application_deadline = COALESCE(NULLIF(?, ''), application_deadline),
                                poster_name = COALESCE(?, poster_name),
                                poster_email = COALESCE(?, poster_email),
                                hr_email = COALESCE(?, hr_email),
                                recruitment_email = COALESCE(?, recruitment_email),
                                best_contact_email = COALESCE(?, best_contact_email),
                                email_priority = CASE WHEN ? <> 'none' THEN ? ELSE email_priority END,
                                email_source = COALESCE(?, email_source)
                            WHERE id = ?
                        """, (
                            params[0], params[1], params[2], params[3], params[4], params[5],
                            params[6], params[6], params[7], params[8], params[9], params[10], params[11],
                            params[14], params[15], params[16], params[17], params[18],
                            params[19], params[19], params[20], existing["id"],
                        ))
                        return False, int(existing["id"])
                    cur = conn.execute("""
                        INSERT INTO job_postings (
                            company_name, company_domain, job_title, job_description, location,
                            experience, skills_json, qualification, employment_type, salary,
                            posted_date, application_deadline, posting_url, source_platform,
                            poster_name, poster_email, hr_email, recruitment_email,
                            best_contact_email, email_priority, email_source, discovered_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, params)
                    return True, int(cur.lastrowid)
            finally:
                conn.close()


def get_job_posting(job_id: int) -> dict[str, Any] | None:
    ensure_tables()
    if _use_postgres():
        conn = _pg_connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM job_postings WHERE id = %s", (job_id,))
                row = cur.fetchone()
                if not row:
                    return None
                cols = [d[0] for d in cur.description]
                return _row_to_job(dict(zip(cols, row)))
        finally:
            conn.close()
    else:
        conn = _sqlite_connect()
        try:
            cur = conn.execute("SELECT * FROM job_postings WHERE id = ?", (job_id,))
            row = cur.fetchone()
            return _row_to_job(dict(row)) if row else None
        finally:
            conn.close()


def update_job_emails(job_id: int, email_info: dict[str, Any]) -> None:
    ensure_tables()
    vals = (
        email_info.get("company_domain") or None,
        email_info.get("poster_name") or None,
        email_info.get("poster_email") or None,
        email_info.get("hr_email") or None,
        email_info.get("recruitment_email") or None,
        email_info.get("best_contact_email") or None,
        email_info.get("email_priority") or "none",
        email_info.get("email_source") or None,
        job_id,
    )
    if _use_postgres():
        conn = _pg_connect()
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        UPDATE job_postings SET
                            company_domain = COALESCE(%s, company_domain),
                            poster_name = COALESCE(%s, poster_name),
                            poster_email = COALESCE(%s, poster_email),
                            hr_email = COALESCE(%s, hr_email),
                            recruitment_email = COALESCE(%s, recruitment_email),
                            best_contact_email = COALESCE(%s, best_contact_email),
                            email_priority = %s,
                            email_source = COALESCE(%s, email_source)
                        WHERE id = %s
                    """, vals)
        finally:
            conn.close()
    else:
        with _lock:
            conn = _sqlite_connect()
            try:
                with conn:
                    conn.execute("""
                        UPDATE job_postings SET
                            company_domain = COALESCE(?, company_domain),
                            poster_name = COALESCE(?, poster_name),
                            poster_email = COALESCE(?, poster_email),
                            hr_email = COALESCE(?, hr_email),
                            recruitment_email = COALESCE(?, recruitment_email),
                            best_contact_email = COALESCE(?, best_contact_email),
                            email_priority = ?,
                            email_source = COALESCE(?, email_source)
                        WHERE id = ?
                    """, vals)
            finally:
                conn.close()


def list_job_postings(
    query: str = "",
    platform: str = "",
    has_email: bool = False,
    job_type: str = "all",
    posted_today: bool = False,
    limit: int = 200,
) -> list[dict[str, Any]]:
    ensure_tables()
    q = query.strip().lower()
    plat = platform.strip().lower()
    jt = job_type.strip().lower()
    today_str = datetime.now(timezone.utc).date().isoformat()

    if _use_postgres():
        conn = _pg_connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM job_postings ORDER BY id DESC LIMIT %s", (limit * 2,))
                cols = [d[0] for d in cur.description]
                rows = [_row_to_job(dict(zip(cols, r))) for r in cur.fetchall()]
        finally:
            conn.close()
    else:
        conn = _sqlite_connect()
        try:
            cur = conn.execute("SELECT * FROM job_postings ORDER BY id DESC LIMIT ?", (limit * 2,))
            rows = [_row_to_job(dict(r)) for r in cur.fetchall()]
        finally:
            conn.close()

    filtered: list[dict[str, Any]] = []
    for r in rows:
        if not is_fresher_or_internship_job(
            r.get("job_title", ""),
            r.get("job_description", ""),
            r.get("experience", ""),
            r.get("employment_type", ""),
        ):
            continue
        if not is_job_open(
            r.get("job_title", ""),
            r.get("job_description", ""),
            r.get("application_deadline", ""),
        ):
            continue
        is_intern = "intern" in (r.get("employment_type") or "").lower() or "intern" in (r.get("job_title") or "").lower()
        if jt == "internship" and not is_intern:
            continue
        if jt == "fresher" and is_intern:
            continue
        if has_email and not r.get("best_contact_email"):
            continue
        posted_d = (r.get("posted_date") or "").strip()
        is_today = posted_d.startswith(today_str) if posted_d else (r.get("discovered_at") or "").startswith(today_str)
        r["is_today"] = is_today
        if posted_today and not is_today:
            continue
        if plat and plat not in (r.get("source_platform") or "").lower():
            continue
        if q:
            blob = " ".join([
                r.get("company_name", ""),
                r.get("job_title", ""),
                r.get("location", ""),
                " ".join(r.get("skills") or []),
                r.get("best_contact_email", ""),
                r.get("source_platform", ""),
            ]).lower()
            if q not in blob:
                continue
        filtered.append(r)
        if len(filtered) >= limit:
            break
    filtered.sort(key=lambda item: (1 if item.get("is_today") else 0, item.get("id") or 0), reverse=True)
    return filtered


def upsert_placement_company(
    company_name: str,
    source_url: str,
    source_platform: str = "Web",
) -> tuple[bool, int]:
    ensure_tables()
    cleaned_name = company_name.strip()
    norm = normalize_company_name(cleaned_name)
    now = _now_iso()

    if _use_postgres():
        conn = _pg_connect()
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT id FROM placement_companies WHERE normalized_name = %s", (norm,))
                    existing = cur.fetchone()
                    if existing:
                        cur.execute("""
                            UPDATE placement_companies SET
                                mention_count = mention_count + 1,
                                last_seen_at = %s
                            WHERE id = %s
                        """, (now, existing[0]))
                        return False, int(existing[0])
                    cur.execute("""
                        INSERT INTO placement_companies (
                            company_name, normalized_name, source_url, source_platform,
                            mention_count, first_discovered_at, last_seen_at
                        ) VALUES (%s, %s, %s, %s, 1, %s, %s)
                        RETURNING id
                    """, (cleaned_name, norm, source_url, source_platform, now, now))
                    return True, int(cur.fetchone()[0])
        finally:
            conn.close()
    else:
        with _lock:
            conn = _sqlite_connect()
            try:
                with conn:
                    cur = conn.execute("SELECT id FROM placement_companies WHERE normalized_name = ?", (norm,))
                    existing = cur.fetchone()
                    if existing:
                        conn.execute("""
                            UPDATE placement_companies SET
                                mention_count = mention_count + 1,
                                last_seen_at = ?
                            WHERE id = ?
                        """, (now, existing["id"]))
                        return False, int(existing["id"])
                    cur = conn.execute("""
                        INSERT INTO placement_companies (
                            company_name, normalized_name, source_url, source_platform,
                            mention_count, first_discovered_at, last_seen_at
                        ) VALUES (?, ?, ?, ?, 1, ?, ?)
                    """, (cleaned_name, norm, source_url, source_platform, now, now))
                    return True, int(cur.lastrowid)
            finally:
                conn.close()


def list_placement_companies(query: str = "", limit: int = 300) -> list[dict[str, Any]]:
    ensure_tables()
    q = query.strip().lower()
    if _use_postgres():
        conn = _pg_connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM placement_companies ORDER BY mention_count DESC, id DESC LIMIT %s", (limit * 2,))
                cols = [d[0] for d in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        finally:
            conn.close()
    else:
        conn = _sqlite_connect()
        try:
            cur = conn.execute("SELECT * FROM placement_companies ORDER BY mention_count DESC, id DESC LIMIT ?", (limit * 2,))
            rows = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    if not q:
        return rows[:limit]
    return [
        r for r in rows
        if q in (r.get("company_name") or "").lower() or q in (r.get("source_platform") or "").lower()
    ][:limit]


def record_monitor_run(
    module: str,
    status: str,
    items_found: int,
    new_items: int,
    emails_found: int,
    started_at: str,
    summary: str = "",
) -> None:
    ensure_tables()
    finished_at = _now_iso()
    vals = (module, status, items_found, new_items, emails_found, started_at, finished_at, summary)
    if _use_postgres():
        conn = _pg_connect()
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO monitor_runs (
                            module, status, items_found, new_items, emails_found,
                            started_at, finished_at, summary
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """, vals)
        finally:
            conn.close()
    else:
        with _lock:
            conn = _sqlite_connect()
            try:
                with conn:
                    conn.execute("""
                        INSERT INTO monitor_runs (
                            module, status, items_found, new_items, emails_found,
                            started_at, finished_at, summary
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, vals)
            finally:
                conn.close()


def get_intelligence_stats() -> dict[str, Any]:
    ensure_tables()
    if _use_postgres():
        conn = _pg_connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*), COUNT(best_contact_email) FROM job_postings")
                jobs_total, jobs_with_email = cur.fetchone()
                cur.execute("SELECT COUNT(*), COALESCE(SUM(mention_count), 0) FROM placement_companies")
                companies_total, total_mentions = cur.fetchone()
                cur.execute("SELECT module, status, items_found, new_items, emails_found, finished_at, summary FROM monitor_runs ORDER BY id DESC LIMIT 6")
                cols = [d[0] for d in cur.description]
                runs = [dict(zip(cols, r)) for r in cur.fetchall()]
        finally:
            conn.close()
    else:
        conn = _sqlite_connect()
        try:
            jobs_total, jobs_with_email = conn.execute(
                "SELECT COUNT(*), COUNT(best_contact_email) FROM job_postings"
            ).fetchone()
            companies_total, total_mentions = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(mention_count), 0) FROM placement_companies"
            ).fetchone()
            runs = [
                dict(r)
                for r in conn.execute(
                    "SELECT module, status, items_found, new_items, emails_found, finished_at, summary FROM monitor_runs ORDER BY id DESC LIMIT 6"
                ).fetchall()
            ]
        finally:
            conn.close()

    return {
        "jobs_total": int(jobs_total or 0),
        "jobs_with_email": int(jobs_with_email or 0),
        "placement_companies_total": int(companies_total or 0),
        "placement_mentions_total": int(total_mentions or 0),
        "recent_runs": runs,
    }
