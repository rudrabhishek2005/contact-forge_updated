from __future__ import annotations

import asyncio
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, wait as futures_wait
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from .enrichment import hunter_hr_search
from .extractors import EMAIL_RE, JUNK_EMAIL_HOST_PARTS, JUNK_EMAIL_PREFIXES
from .intelligence_store import (
    _now_iso,
    get_job_posting,
    is_fresher_or_internship_job,
    is_job_open as _is_job_open,
    record_monitor_run,
    update_job_emails,
    upsert_job_posting,
)
from .resolver import USER_AGENT, _normalize_domain, resolve_company

_executor = ThreadPoolExecutor(max_workers=4)

TARGET_ROLES: list[str] = [
    "Software Engineer",
    "Software Developer",
    "Full Stack Developer",
    "Frontend Developer",
    "Backend Developer",
    "AI Engineer",
    "Machine Learning Engineer",
    "Data Scientist",
    "Data Analyst",
    "Cloud Engineer",
    "DevOps Engineer",
    "Cybersecurity Engineer",
    "Graduate Engineer Trainee",
    "Associate Software Engineer",
    "Software Engineering Intern",
]

TECH_SKILLS: tuple[str, ...] = (
    "Python", "Java", "JavaScript", "TypeScript", "React", "Angular", "Vue",
    "Node.js", "Next.js", "Django", "Flask", "FastAPI", "Spring Boot",
    "C++", "C#", ".NET", "Go", "Rust", "SQL", "PostgreSQL", "MySQL",
    "MongoDB", "Redis", "AWS", "Azure", "GCP", "Docker", "Kubernetes",
    "Terraform", "CI/CD", "Linux", "Git", "TensorFlow", "PyTorch",
    "Machine Learning", "Deep Learning", "NLP", "LLM", "GenAI", "LangChain",
    "Power BI", "Tableau", "Spark", "Kafka", "Cybersecurity", "REST API",
)

RECRUITMENT_PREFIXES = ("careers", "career", "jobs", "job", "hr", "talent", "recruitment", "recruiting", "hiring", "campus", "people")

INDIA_LOCATIONS = (
    "bengaluru", "bangalore", "hyderabad", "pune", "chennai", "mumbai",
    "gurugram", "gurgaon", "noida", "delhi", "new delhi", "kolkata",
    "ahmedabad", "jaipur", "kochi", "chandigarh", "indore", "india", "remote",
)


def _detect_platform(url: str) -> str:
    host = (urlparse(url).netloc or "").lower()
    if "linkedin.com" in host:
        return "LinkedIn"
    if "naukri.com" in host:
        return "Naukri"
    if "greenhouse.io" in host:
        return "Greenhouse"
    if "lever.co" in host:
        return "Lever"
    if "workday" in host:
        return "Workday"
    if "ashbyhq.com" in host:
        return "Ashby"
    if "remotive.com" in host:
        return "Remotive API"
    if "internshala.com" in host:
        return "Internshala"
    if "cutshort.io" in host:
        return "Cutshort"
    if "freshersworld.com" in host:
        return "Freshersworld"
    if "wellfound.com" in host:
        return "Wellfound"
    if "indeed." in host:
        return "Indeed"
    return "Career Page / Web"


def _extract_skills(text: str) -> list[str]:
    found: list[str] = []
    lower = text.lower()
    for skill in TECH_SKILLS:
        pat = r"(?<![a-z0-9])" + re.escape(skill.lower()) + r"(?![a-z0-9])"
        if re.search(pat, lower):
            found.append(skill)
        if len(found) >= 12:
            break
    return found


def _extract_experience(text: str) -> str:
    m = re.search(r"(\d+\s*[-–to]+\s*\d+\s*(?:years?|yrs?))", text, re.I)
    if m:
        return m.group(1).strip()
    m2 = re.search(r"(\d+\+?\s*(?:years?|yrs?)\s*(?:of\s+)?experience)", text, re.I)
    if m2:
        return m2.group(1).strip()
    if re.search(r"\b(fresher|freshers|entry[\s-]level|graduate|trainee|0\s*years?|intern)\b", text, re.I):
        return "Fresher / 0-2 years"
    return ""


def _extract_qualification(text: str) -> str:
    matches = re.findall(
        r"\b(B\.?Tech|M\.?Tech|MCA|BCA|B\.?Sc|M\.?Sc|Bachelor'?s|Master'?s|Computer Science|Information Technology)\b",
        text,
        re.I,
    )
    # Case-sensitive check for B.E. / B.E / IT so English words "be" and "it" never match
    cs_matches = re.findall(r"\b(B\.E\.?|M\.E\.?|IT)\b", text)
    combined = matches + cs_matches
    if not combined:
        return ""
    seen: list[str] = []
    for m in combined:
        clean = m.strip()
        if clean.lower() not in {s.lower() for s in seen}:
            seen.append(clean)
    return ", ".join(seen[:4])


def _extract_salary(text: str) -> str:
    patterns = (
        r"(?:₹|INR|Rs\.?)\s*[\d,.]+\s*(?:[-–to]+\s*(?:₹|INR|Rs\.?)?\s*[\d,.]+)?\s*(?:LPA|lakhs?|crore|per annum|p\.a\.|k|/month|/mo|per month)?",
        r"(?:CTC|Salary|Stipend|Compensation|Package)\s*[:\-]?\s*(?:₹|INR|Rs\.?|\$)?\s*[\d,.]+\s*(?:[-–to]+\s*[\d,.]+)?\s*(?:LPA|lakhs?|k|/month|per month|p\.a\.)?",
        r"\b\d+(?:\.\d+)?\s*[-–to]+\s*\d+(?:\.\d+)?\s*(?:LPA|lakhs?\s*p\.?a\.?)\b",
        r"\$\s*[\d,.]+k?\s*(?:[-–to]+\s*\$?[\d,.]+k?)?",
    )
    for pat in patterns:
        m = re.search(pat, text, re.I)
        if m:
            val = m.group(0).strip(" .,-:")
            if any(ch.isdigit() for ch in val):
                return val
    return ""


def _extract_employment_type(text: str, title: str) -> str:
    blob = f"{title} {text}".lower()
    if "intern" in blob:
        return "Internship"
    if "contract" in blob or "freelance" in blob:
        return "Contract"
    if "part-time" in blob or "part time" in blob:
        return "Part-time"
    return "Full-time"


def _extract_location(text: str, default_loc: str = "India") -> str:
    lower = text.lower()
    found = []
    for city in INDIA_LOCATIONS:
        if re.search(r"\b" + re.escape(city) + r"\b", lower):
            found.append(city.title() if city != "india" else "India")
    if found:
        # Prefer specific cities over generic "India"
        specific = [c for c in found if c != "India"]
        return ", ".join(specific[:2]) if specific else "India"
    return default_loc


def _extract_poster_name(text: str) -> str | None:
    patterns = [
        r"(?:posted by|hiring manager|recruiter|contact person)\s*[:\-]\s*([A-Z][a-z]{1,20}\s+[A-Z][a-z]{1,20})",
        r"reach out to\s+([A-Z][a-z]{1,20}\s+[A-Z][a-z]{1,20})",
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            return m.group(1).strip()
    return None


TECH_ROLE_KEYWORDS = (
    "software", "developer", "engineer", "full stack", "fullstack", "frontend", "front-end",
    "backend", "back-end", "ai ", "artificial intelligence", "machine learning", "ml ",
    "data scientist", "data analyst", "cloud", "devops", "cybersecurity", "security",
    "intern", "trainee", "sde", "programmer", "python", "java", "react", "node",
)


def _is_target_tech_role(title: str) -> bool:
    t = (title or "").lower()
    return any(k in t for k in TECH_ROLE_KEYWORDS)


def _clean_employment_type(raw: str, title: str = "") -> str:
    val = (raw or "").strip().lower().replace("_", "-")
    if "intern" in val or "intern" in (title or "").lower():
        return "Internship"
    if "contract" in val or "freelance" in val:
        return "Contract"
    if "part" in val:
        return "Part-time"
    return "Full-time"


def _clean_date_str(raw: str) -> str:
    s = (raw or "").strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    return m.group(1) if m else s[:20]


def _extract_deadline(text: str) -> str:
    m = re.search(r"(?:deadline|apply by|last date|closing date)\s*[:\-]?\s*([A-Za-z0-9,\s/-]{4,25})", text, re.I)
    if m:
        return _clean_date_str(m.group(1).strip(" .,"))
    return ""


def _parse_title_and_company(raw_title: str, url: str, body: str) -> tuple[str, str]:
    title = re.sub(r"\s*[|\-–•·]\s*(LinkedIn|Naukri\.com|Indeed|Glassdoor|Internshala).*$", "", raw_title, flags=re.I).strip()

    # Common LinkedIn / Naukri patterns: "Company hiring Role in Location" or "Role at Company" or "Role - Company"
    m_hiring = re.match(r"^(.+?)\s+hiring\s+(.+?)(?:\s+in\s+.+)?$", title, re.I)
    if m_hiring:
        return m_hiring.group(2).strip(), m_hiring.group(1).strip()

    m_at = re.match(r"^(.+?)\s+(?:at|@)\s+(.+?)(?:\s+in\s+.+)?$", title, re.I)
    if m_at:
        comp_clean = re.split(r"\s*[—–|]\s*|\s*\.\.\.$", m_at.group(2).strip())[0].strip()
        return m_at.group(1).strip(), comp_clean or m_at.group(2).strip()

    parts = re.split(r"\s+[-–|]\s+", title)
    if len(parts) >= 2:
        p0, p1 = parts[0].strip(), parts[1].strip()
        if any(k in p1.lower() for k in ("engineer", "developer", "analyst", "scientist", "intern", "trainee")):
            return p1, p0
        return p0, p1

    # Fallback: try domain name
    host = (urlparse(url).netloc or "").lower().replace("www.", "")
    if host and not any(b in host for b in ("linkedin.com", "naukri.com", "indeed.", "greenhouse.io", "lever.co")):
        return title, host.split(".")[0].capitalize()

    m_body = re.search(r"\bat\s+([A-Z][A-Za-z0-9&.\- ]{2,35})", body)
    if m_body:
        return title, m_body.group(1).strip()

    return title, "Unknown Company"


# Open-job filtering imported from intelligence_store.is_job_open


def _serper_job_search_sync(queries: list[tuple[str, int, str | None, str]]) -> list[dict]:
    serper_key = os.getenv("SERPER_API_KEY", "").strip()
    if not serper_key:
        return []
    hits: list[dict] = []
    with httpx.Client(timeout=10.0) as client:
        for q, limit, timelimit, plat_hint in queries:
            try:
                payload: dict[str, Any] = {"q": q, "num": min(limit, 10), "gl": "in"}
                if timelimit == "d":
                    payload["tbs"] = "qdr:d"
                elif timelimit == "w":
                    payload["tbs"] = "qdr:w"
                resp = client.post(
                    "https://google.serper.dev/search",
                    headers={"X-API-KEY": serper_key, "Content-Type": "application/json"},
                    json=payload,
                )
                if resp.status_code == 200:
                    for item in resp.json().get("organic", []):
                        hits.append({
                            "title": item.get("title", ""),
                            "body": item.get("snippet", ""),
                            "href": item.get("link", ""),
                            "_timelimit": timelimit or "",
                            "_platform_hint": plat_hint,
                        })
            except Exception:
                continue
    return hits


def _ddgs_job_search_sync(queries: list[tuple[str, int, str | None, str]]) -> list[dict]:
    hits = _serper_job_search_sync(queries)
    if hits:
        return hits
    try:
        from ddgs import DDGS
        ddgs = DDGS()
        for q, limit, timelimit, plat_hint in queries:
            try:
                kwargs: dict[str, Any] = {"max_results": limit}
                if timelimit:
                    kwargs["timelimit"] = timelimit
                for r in ddgs.text(q, **kwargs):
                    r["_timelimit"] = timelimit or ""
                    r["_platform_hint"] = plat_hint
                    hits.append(r)
            except Exception:
                continue
    except Exception:
        pass
    return hits


def _extract_posted_date(snippet: str, timelimit: str = "") -> str:
    today_str = datetime.now(timezone.utc).date().isoformat()
    if timelimit == "d" or re.search(r"\b(today|just now|\d+\s*(?:hours?|hrs?|minutes?|mins?)\s*ago)\b", snippet, re.I):
        return today_str
    return ""


async def _fetch_job_page_details(client: httpx.AsyncClient, url: str) -> dict[str, Any]:
    details: dict[str, Any] = {"emails": [], "recruitment_emails": []}
    try:
        resp = await client.get(url, follow_redirects=True, timeout=6.0)
        if resp.status_code != 200:
            return details
        html = resp.text[:350_000]
        soup = BeautifulSoup(html, "html.parser")

        # Try JSON-LD JobPosting
        for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
            try:
                payload = json.loads(script.string or "")
                items = payload if isinstance(payload, list) else [payload]
                for item in items:
                    if isinstance(item, dict) and item.get("@type") == "JobPosting":
                        details["job_title"] = item.get("title") or details.get("job_title")
                        org = item.get("hiringOrganization")
                        if isinstance(org, dict) and org.get("name"):
                            details["company_name"] = org.get("name")
                        if isinstance(org, dict) and org.get("sameAs"):
                            details["company_domain"] = _normalize_domain(org.get("sameAs"))
                        if item.get("description"):
                            clean_desc = BeautifulSoup(item["description"], "html.parser").get_text(" ", strip=True)
                            details["job_description"] = clean_desc[:1200]
                        if item.get("datePosted"):
                            details["posted_date"] = _clean_date_str(str(item["datePosted"]))
                        if item.get("validThrough"):
                            details["application_deadline"] = _clean_date_str(str(item["validThrough"]))
                        if item.get("employmentType"):
                            details["employment_type"] = _clean_employment_type(str(item["employmentType"]), str(details.get("job_title") or ""))
            except Exception:
                continue

        text = soup.get_text(" ", strip=True)
        if not details.get("job_description") and text:
            details["job_description"] = text[:1200]

        poster = _extract_poster_name(text)
        if poster:
            details["poster_name"] = poster

        # Extract any emails directly on the job posting page
        for email in EMAIL_RE.findall(html):
            em = email.lower().strip()
            if any(part in em for part in JUNK_EMAIL_HOST_PARTS):
                continue
            local = em.split("@")[0]
            if local in RECRUITMENT_PREFIXES:
                if em not in details["recruitment_emails"]:
                    details["recruitment_emails"].append(em)
            elif local not in JUNK_EMAIL_PREFIXES:
                if em not in details["emails"]:
                    details["emails"].append(em)
    except Exception:
        pass
    return details


async def _fetch_remotive_india_jobs(client: httpx.AsyncClient, role_filter: str) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    param_sets = (
        [{"search": role_filter, "limit": 15}]
        if role_filter
        else [{"category": "software-dev", "limit": 20}, {"category": "data", "limit": 10}]
    )
    for params in param_sets:
        try:
            resp = await client.get(
                "https://remotive.com/api/remote-jobs",
                params=params,
                timeout=8.0,
            )
            if resp.status_code != 200:
                continue
            data = resp.json()
            for item in data.get("jobs", []):
                title = item.get("title") or ""
                if not _is_target_tech_role(title):
                    continue
                loc = item.get("candidate_required_location") or ""
                if loc and not any(k in loc.lower() for k in ("india", "worldwide", "anywhere", "apac", "asia")):
                    continue
                desc = BeautifulSoup(item.get("description") or "", "html.parser").get_text(" ", strip=True)
                if not _is_job_open(title, desc):
                    continue
                jobs.append({
                    "company_name": item.get("company_name") or "",
                    "job_title": title,
                    "job_description": desc[:1000],
                    "location": loc or "Remote (India eligible)",
                    "experience": _extract_experience(desc) or "Fresher / 0-2 years",
                    "skills": _extract_skills(desc + " " + " ".join(item.get("tags") or [])),
                    "qualification": _extract_qualification(desc),
                    "employment_type": _clean_employment_type(item.get("job_type") or "", title),
                    "salary": item.get("salary") or "",
                    "posted_date": _clean_date_str(item.get("publication_date") or ""),
                    "application_deadline": "",
                    "posting_url": item.get("url") or "",
                    "source_platform": "Remotive API",
                })
        except Exception:
            continue
    return jobs


def _format_api_salary(min_s: Any, max_s: Any, currency: str = "", period: str = "") -> str:
    try:
        lo = int(float(min_s)) if min_s else 0
        hi = int(float(max_s)) if max_s else 0
    except (TypeError, ValueError):
        return ""
    if not lo and not hi:
        return ""
    cur = (currency or "$").strip()
    per = f"/{period.lower()}" if period else ""
    if lo and hi and lo != hi:
        return f"{cur} {lo:,} - {hi:,}{per}".strip()
    return f"{cur} {(lo or hi):,}{per}".strip()


def _epoch_or_iso_to_date(val: Any) -> str:
    if isinstance(val, (int, float)) and val > 1_000_000_000:
        return datetime.fromtimestamp(float(val), tz=timezone.utc).date().isoformat()
    return _clean_date_str(str(val or ""))


async def _fetch_himalayas_jobs(client: httpx.AsyncClient, role_filter: str) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    try:
        resp = await client.get("https://himalayas.app/jobs/api", params={"limit": 30}, timeout=8.0)
        if resp.status_code != 200:
            return jobs
        for item in resp.json().get("jobs", []):
            title = (item.get("title") or "").strip()
            if not _is_target_tech_role(title):
                continue
            if role_filter and role_filter.lower() not in title.lower():
                continue
            locs = item.get("locationRestrictions") or []
            loc_str = ", ".join(locs) if isinstance(locs, list) and locs else "Worldwide / Remote"
            if locs and not any(k in loc_str.lower() for k in ("india", "worldwide", "anywhere", "apac", "asia", "remote")):
                continue
            seniority = " ".join(item.get("seniority") or []) if isinstance(item.get("seniority"), list) else str(item.get("seniority") or "")
            if seniority and any(s in seniority.lower() for s in ("senior", "lead", "principal", "director", "executive")):
                continue
            desc = BeautifulSoup(item.get("description") or item.get("excerpt") or "", "html.parser").get_text(" ", strip=True)
            deadline = _epoch_or_iso_to_date(item.get("expiryDate"))
            if not _is_job_open(title, desc, deadline):
                continue
            emp_type = _clean_employment_type(item.get("employmentType") or "", title)
            jobs.append({
                "company_name": (item.get("companyName") or "").strip(),
                "job_title": title,
                "job_description": desc[:1000],
                "location": loc_str,
                "experience": _extract_experience(desc) or ("Internship" if emp_type == "Internship" else "Fresher / 0-2 years"),
                "skills": _extract_skills(desc),
                "qualification": _extract_qualification(desc),
                "employment_type": emp_type,
                "salary": _format_api_salary(item.get("minSalary"), item.get("maxSalary"), item.get("currency") or "", item.get("salaryPeriod") or ""),
                "posted_date": _epoch_or_iso_to_date(item.get("pubDate")),
                "application_deadline": deadline,
                "posting_url": (item.get("applicationLink") or item.get("guid") or "").strip(),
                "source_platform": "Himalayas",
            })
    except Exception:
        pass
    return jobs


async def _fetch_jobicy_jobs(client: httpx.AsyncClient, role_filter: str) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    try:
        params: dict[str, Any] = {"count": 25}
        if role_filter:
            params["tag"] = role_filter.split()[0].lower()
        resp = await client.get("https://jobicy.com/api/v2/remote-jobs", params=params, timeout=8.0)
        if resp.status_code != 200:
            return jobs
        for item in resp.json().get("jobs", []):
            title = (item.get("jobTitle") or "").strip()
            if not _is_target_tech_role(title):
                continue
            geo = (item.get("jobGeo") or "").strip()
            if geo and not any(k in geo.lower() for k in ("india", "anywhere", "worldwide", "apac", "asia")):
                continue
            level = (item.get("jobLevel") or "").lower()
            if any(s in level for s in ("senior", "lead", "director", "executive")):
                continue
            desc = BeautifulSoup(item.get("jobDescription") or item.get("jobExcerpt") or "", "html.parser").get_text(" ", strip=True)
            deadline = _clean_date_str(str(item.get("expiryDate") or ""))
            if not _is_job_open(title, desc, deadline):
                continue
            jt = item.get("jobType")
            jt_str = ", ".join(jt) if isinstance(jt, list) else str(jt or "")
            emp_type = _clean_employment_type(jt_str, title)
            jobs.append({
                "company_name": (item.get("companyName") or "").strip(),
                "job_title": title,
                "job_description": desc[:1000],
                "location": geo or "Anywhere (India eligible)",
                "experience": _extract_experience(desc) or ("Internship" if emp_type == "Internship" else "Fresher / 0-2 years"),
                "skills": _extract_skills(desc),
                "qualification": _extract_qualification(desc),
                "employment_type": emp_type,
                "salary": _format_api_salary(item.get("salaryMin"), item.get("salaryMax"), item.get("salaryCurrency") or "", item.get("salaryPeriod") or ""),
                "posted_date": _clean_date_str(str(item.get("pubDate") or "")),
                "application_deadline": deadline,
                "posting_url": (item.get("url") or "").strip(),
                "source_platform": "Jobicy",
            })
    except Exception:
        pass
    return jobs


async def _fetch_arbeitnow_jobs(client: httpx.AsyncClient, role_filter: str) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    try:
        resp = await client.get("https://www.arbeitnow.com/api/job-board-api", timeout=8.0)
        if resp.status_code != 200:
            return jobs
        for item in resp.json().get("data", [])[:80]:
            title = (item.get("title") or "").strip()
            if not _is_target_tech_role(title):
                continue
            if role_filter and role_filter.lower() not in title.lower():
                continue
            is_remote = bool(item.get("remote"))
            loc = (item.get("location") or "").strip()
            if not is_remote and "india" not in loc.lower():
                continue
            desc = BeautifulSoup(item.get("description") or "", "html.parser").get_text(" ", strip=True)
            if not _is_job_open(title, desc):
                continue
            jt = " ".join(item.get("job_types") or []) if isinstance(item.get("job_types"), list) else ""
            emp_type = _clean_employment_type(jt, title)
            jobs.append({
                "company_name": (item.get("company_name") or "").strip(),
                "job_title": title,
                "job_description": desc[:1000],
                "location": f"{loc} (Remote)" if (is_remote and loc) else ("Remote" if is_remote else loc),
                "experience": _extract_experience(desc) or ("Internship" if emp_type == "Internship" else "Fresher / 0-2 years"),
                "skills": _extract_skills(desc + " " + " ".join(item.get("tags") or [])),
                "qualification": _extract_qualification(desc),
                "employment_type": emp_type,
                "salary": _extract_salary(desc),
                "posted_date": _epoch_or_iso_to_date(item.get("created_at")),
                "application_deadline": "",
                "posting_url": (item.get("url") or "").strip(),
                "source_platform": "Arbeitnow",
            })
    except Exception:
        pass
    return jobs


async def _scrape_company_career_emails(
    client: httpx.AsyncClient,
    domain: str,
) -> tuple[list[str], list[str]]:
    """Priority 2 & 3 fallback: scrape company official website / career / contact pages."""
    hr_emails: list[str] = []
    recruitment_emails: list[str] = []
    paths = ("", "/careers", "/jobs", "/contact", "/contact-us", "/about")
    base = f"https://{domain}"
    for path in paths:
        try:
            resp = await client.get(urljoin(base, path), follow_redirects=True, timeout=5.0)
            if resp.status_code != 200:
                continue
            for em_raw in EMAIL_RE.findall(resp.text[:250_000]):
                em = em_raw.lower().strip()
                if any(part in em for part in JUNK_EMAIL_HOST_PARTS):
                    continue
                local = em.split("@")[0]
                if local in RECRUITMENT_PREFIXES:
                    if em not in recruitment_emails:
                        recruitment_emails.append(em)
                elif any(k in local for k in ("hr", "recruit", "talent", "people")) and em not in hr_emails:
                    hr_emails.append(em)
                elif local not in JUNK_EMAIL_PREFIXES and domain in em and em not in hr_emails:
                    hr_emails.append(em)
            if hr_emails and recruitment_emails:
                break
        except Exception:
            continue
    return hr_emails, recruitment_emails


async def _hunter_find_poster_email(
    client: httpx.AsyncClient,
    domain: str,
    poster_name: str,
    hunter_keys: list[str],
) -> str | None:
    parts = poster_name.strip().split()
    if len(parts) < 2 or not hunter_keys:
        return None
    first_name, last_name = parts[0], parts[-1]
    for key in hunter_keys[:2]:
        try:
            resp = await client.get(
                "https://api.hunter.io/v2/email-finder",
                params={
                    "domain": domain,
                    "first_name": first_name,
                    "last_name": last_name,
                    "api_key": key,
                },
                timeout=8.0,
            )
            if resp.status_code == 200:
                data = resp.json().get("data") or {}
                email = (data.get("email") or "").strip().lower()
                if email:
                    return email
        except Exception:
            continue
    return None


async def discover_job_emails(
    job: dict[str, Any],
    hunter_api_keys: list[str] | None = None,
    active_key_index: int = 0,
    key_states: list[dict] | None = None,
) -> dict[str, Any]:
    """
    Discover contact emails following strict priority:
      1. Job Poster Email (if poster name identified & verified)
      2. HR / Recruiter Email (via Hunter.io HR search + official career/contact pages)
      3. Company Recruitment Email (careers@, jobs@, hr@, talent@, etc.)
    """
    company_name = (job.get("company_name") or "").strip()
    domain = (job.get("company_domain") or "").strip() or None
    poster_name = (job.get("poster_name") or "").strip() or None
    poster_email = (job.get("poster_email") or "").strip() or None
    hr_email = (job.get("hr_email") or "").strip() or None
    recruitment_email = (job.get("recruitment_email") or "").strip() or None
    email_source = job.get("email_source") or ""

    keys = [k.strip() for k in (hunter_api_keys or []) if k.strip()]

    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}) as client:
        if not domain and company_name and company_name.lower() != "unknown company":
            resolved = await resolve_company(company_name)
            domain = resolved.get("domain")

        # Priority 1: Job Poster Email
        if poster_name and not poster_email and domain and keys:
            found_poster = await _hunter_find_poster_email(client, domain, poster_name, keys)
            if found_poster:
                poster_email = found_poster
                email_source = "Hunter Email Finder (Job Poster)"

        # Priority 2 & 3: Scrape official website / career pages
        if domain and (not hr_email or not recruitment_email):
            scraped_hr, scraped_rec = await _scrape_company_career_emails(client, domain)
            if not hr_email and scraped_hr:
                hr_email = scraped_hr[0]
                if not email_source:
                    email_source = f"Official Website ({domain})"
            if not recruitment_email and scraped_rec:
                recruitment_email = scraped_rec[0]
                if not email_source:
                    email_source = f"Official Career Page ({domain})"

        # Priority 2 (cont.): Hunter.io HR / Recruiter Search if still no HR email
        if domain and not hr_email and keys:
            try:
                hunter_res = await hunter_hr_search(
                    domain,
                    company_name,
                    max_results=10,
                    hunter_api_keys=keys,
                    active_key_index=active_key_index,
                    key_states=key_states,
                )
                for c in hunter_res.get("contacts", []):
                    em = (c.get("email") or "").strip().lower()
                    if not em:
                        continue
                    local = em.split("@")[0]
                    if local in RECRUITMENT_PREFIXES:
                        if not recruitment_email:
                            recruitment_email = em
                    elif not hr_email:
                        hr_email = em
                        email_source = "Hunter.io HR Search"
                        break
            except Exception:
                pass

    best_email = None
    priority = "none"
    if poster_email:
        best_email = poster_email
        priority = "poster"
    elif hr_email:
        best_email = hr_email
        priority = "hr"
    elif recruitment_email:
        best_email = recruitment_email
        priority = "recruitment"

    return {
        "company_domain": domain,
        "poster_name": poster_name,
        "poster_email": poster_email,
        "hr_email": hr_email,
        "recruitment_email": recruitment_email,
        "best_contact_email": best_email,
        "email_priority": priority,
        "email_source": email_source or None,
    }


async def run_job_discovery(
    role: str = "",
    location: str = "India",
    max_jobs: int = 12,
    enrich_emails: bool = True,
    hunter_api_keys: list[str] | None = None,
    active_key_index: int = 0,
    key_states: list[dict] | None = None,
    job_type: str = "all",
) -> dict[str, Any]:
    started_at = _now_iso()
    role_query = role.strip() or "Software Engineer OR Full Stack Developer OR AI Engineer OR Graduate Engineer Trainee"
    loc_query = location.strip() or "India"

    if job_type == "internship":
        fresher_clause = '("intern" OR "internship" OR "summer intern" OR "winter intern")'
    elif job_type == "fresher":
        fresher_clause = '("fresher" OR "freshers" OR "0-1" OR "0-2" OR "entry level" OR "graduate" OR "trainee")'
    else:
        fresher_clause = '("fresher" OR "0-1" OR "0-2" OR "entry level" OR "graduate" OR "trainee" OR "intern" OR "internship")'

    if role.strip():
        queries = [
            (f'site:linkedin.com/jobs/view ({role_query}) {fresher_clause} "{loc_query}"', 10, "d", "LinkedIn"),
            (f'site:naukri.com/job-listings ({role_query}) {fresher_clause} "{loc_query}"', 10, "w", "Naukri"),
            (f'site:cutshort.io/job ({role_query}) "{loc_query}"', 6, "w", "Cutshort"),
            (f'site:freshersworld.com/jobs ({role_query}) "{loc_query}"', 6, "w", "Freshersworld"),
        ]
    else:
        queries = [
            (f'site:naukri.com/job-listings ("fresher" OR "0-1" OR "0-2" OR "intern" OR "internship") ("Software" OR "Developer" OR "Engineer" OR "AI" OR "Data") "{loc_query}"', 10, "w", "Naukri"),
            (f'site:linkedin.com/jobs/view ("Software Engineer" OR "Full Stack" OR "AI Engineer" OR "Intern") {fresher_clause} "{loc_query}"', 10, "d", "LinkedIn"),
            (f'site:linkedin.com/jobs/view ("Data Scientist" OR "Cloud" OR "DevOps" OR "Cybersecurity" OR "Graduate Engineer Trainee") {fresher_clause} "{loc_query}"', 10, "d", "LinkedIn"),
            (f'site:cutshort.io/job ("Software" OR "Developer" OR "AI" OR "Intern") "{loc_query}"', 8, "w", "Cutshort"),
            (f'site:freshersworld.com/jobs ("Software" OR "Developer" OR "Graduate Engineer" OR "Trainee") "{loc_query}"', 8, "w", "Freshersworld"),
        ]

    loop = asyncio.get_event_loop()
    ddg_task = loop.run_in_executor(None, _ddgs_job_search_sync, queries)

    candidates: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}) as client:
        ddg_hits, rem_jobs, him_jobs, jobicy_jobs, arb_jobs = await asyncio.gather(
            ddg_task,
            _fetch_remotive_india_jobs(client, role.strip()),
            _fetch_himalayas_jobs(client, role.strip()),
            _fetch_jobicy_jobs(client, role.strip()),
            _fetch_arbeitnow_jobs(client, role.strip()),
        )

        ddg_by_platform: dict[str, list[dict[str, Any]]] = {}
        for hit in ddg_hits:
            url = (hit.get("href") or hit.get("link") or "").strip()
            if (
                not url
                or url in seen_urls
                or "bing.com/aclick" in url
                or "google.com/aclk" in url
                or any(seg in url.lower() for seg in ("/jobs/category/", "/jobs/categories", "/jobs/companies"))
            ):
                continue
            seen_urls.add(url)

            raw_title = (hit.get("title") or "").strip()
            snippet = (hit.get("body") or hit.get("snippet") or "").strip()
            job_title, company_name = _parse_title_and_company(raw_title, url, snippet)
            platform = _detect_platform(url)
            if platform == "Career Page / Web" and hit.get("_platform_hint"):
                platform = str(hit["_platform_hint"])
            exp = _extract_experience(f"{raw_title} {snippet}")
            emp_type = _extract_employment_type(snippet, job_title)

            deadline = _extract_deadline(snippet)
            if not is_fresher_or_internship_job(job_title, snippet, exp, emp_type):
                continue
            if not _is_job_open(job_title, snippet, deadline):
                continue
            if job_type == "internship" and emp_type != "Internship":
                continue
            if job_type == "fresher" and emp_type == "Internship":
                continue

            ddg_by_platform.setdefault(platform, []).append({
                "company_name": company_name,
                "job_title": job_title,
                "job_description": snippet,
                "location": _extract_location(f"{raw_title} {snippet}", default_loc=loc_query),
                "experience": exp or ("Internship" if emp_type == "Internship" else "Fresher / 0-2 years"),
                "skills": _extract_skills(f"{raw_title} {snippet}"),
                "qualification": _extract_qualification(f"{raw_title} {snippet}"),
                "employment_type": emp_type,
                "salary": _extract_salary(snippet),
                "posted_date": _extract_posted_date(snippet, hit.get("_timelimit", "")),
                "application_deadline": deadline,
                "posting_url": url,
                "source_platform": platform,
                "poster_name": _extract_poster_name(snippet),
                "discovered_at": _now_iso(),
            })

        def _filter_api_list(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for aj in items:
                u = aj.get("posting_url") or ""
                if not u or u in seen_urls:
                    continue
                if not is_fresher_or_internship_job(
                    aj.get("job_title", ""),
                    aj.get("job_description", ""),
                    aj.get("experience", ""),
                    aj.get("employment_type", ""),
                ):
                    continue
                emp = aj.get("employment_type", "")
                if job_type == "internship" and emp != "Internship":
                    continue
                if job_type == "fresher" and emp == "Internship":
                    continue
                seen_urls.add(u)
                out.append(aj)
            return out

        api_buckets = list(ddg_by_platform.values()) + [
            _filter_api_list(him_jobs),
            _filter_api_list(jobicy_jobs),
            _filter_api_list(arb_jobs),
            _filter_api_list(rem_jobs),
        ]

        # Interleave round-robin across all platforms so every source is represented
        idx = 0
        while len(candidates) < max_jobs:
            added_any = False
            for bucket in api_buckets:
                if idx < len(bucket):
                    candidates.append(bucket[idx])
                    added_any = True
                    if len(candidates) >= max_jobs:
                        break
            if not added_any:
                break
            idx += 1

        # Enrich postings concurrently (page details + priority email discovery)
        sem = asyncio.Semaphore(6)

        async def _enrich_one(job: dict[str, Any]) -> tuple[bool, bool] | None:
            async with sem:
                page_details = await _fetch_job_page_details(client, job["posting_url"])
                for k in ("job_title", "company_name", "company_domain", "job_description", "posted_date", "application_deadline", "employment_type", "poster_name"):
                    if page_details.get(k) and (not job.get(k) or job.get(k) == "Unknown Company"):
                        job[k] = page_details[k]

                if page_details.get("job_description"):
                    combined = f"{job.get('job_title', '')} {page_details['job_description']}"
                    if not job.get("skills"):
                        job["skills"] = _extract_skills(combined)
                    extracted_exp = _extract_experience(combined)
                    if extracted_exp:
                        job["experience"] = extracted_exp
                    if not job.get("qualification"):
                        job["qualification"] = _extract_qualification(combined)
                    if not job.get("salary"):
                        job["salary"] = _extract_salary(combined)

                if not is_fresher_or_internship_job(
                    job.get("job_title", ""),
                    job.get("job_description", ""),
                    job.get("experience", ""),
                    job.get("employment_type", ""),
                ):
                    return None
                if not _is_job_open(
                    job.get("job_title", ""),
                    job.get("job_description", ""),
                    job.get("application_deadline", ""),
                ):
                    return None

                if page_details.get("recruitment_emails"):
                    job["recruitment_email"] = page_details["recruitment_emails"][0]
                    job["email_source"] = "Job Posting Page"
                if page_details.get("emails"):
                    job["hr_email"] = page_details["emails"][0]
                    job["email_source"] = "Job Posting Page"

                if enrich_emails:
                    email_info = await discover_job_emails(
                        job,
                        hunter_api_keys=hunter_api_keys,
                        active_key_index=active_key_index,
                        key_states=key_states,
                    )
                    job.update(email_info)

                is_new, _ = upsert_job_posting(job)
                has_em = bool(job.get("best_contact_email"))
                return is_new, has_em

        results = await asyncio.gather(*[_enrich_one(j) for j in candidates], return_exceptions=True)
        valid_results = [r for r in results if isinstance(r, tuple)]
        new_count = sum(1 for is_new, _ in valid_results if is_new)
        emails_found = sum(1 for _, has_em in valid_results if has_em)
        kept_count = len(valid_results)

    summary = f"Found {kept_count} open fresher/internship postings ({new_count} new), {emails_found} with contact emails."
    record_monitor_run("jobs", "completed", kept_count, new_count, emails_found, started_at, summary)
    return {
        "items_found": kept_count,
        "new_items": new_count,
        "emails_found": emails_found,
        "summary": summary,
    }


async def enrich_single_job_email(
    job_id: int,
    hunter_api_keys: list[str] | None = None,
    active_key_index: int = 0,
    key_states: list[dict] | None = None,
) -> dict[str, Any] | None:
    job = get_job_posting(job_id)
    if not job:
        return None
    email_info = await discover_job_emails(
        job,
        hunter_api_keys=hunter_api_keys,
        active_key_index=active_key_index,
        key_states=key_states,
    )
    update_job_emails(job_id, email_info)
    return get_job_posting(job_id)
