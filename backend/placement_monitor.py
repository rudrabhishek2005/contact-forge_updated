from __future__ import annotations

import asyncio
import os
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from pathlib import Path
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv

from .intelligence_store import _now_iso, record_monitor_run, upsert_placement_company

load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)

_executor = ThreadPoolExecutor(max_workers=2)

PLACEMENT_PATTERNS = (
    re.compile(
        r"\b(?i:placed|selected|hired|recruited|offered a role|got an offer)\s+(?i:at|in|by|with|from)\s+([A-Z][A-Za-z0-9&.\- ]{1,42}?)(?=\s+(?i:as|for|via|through|during|in|at|with|on|to)\b|[.,!|;:\n]|$)",
    ),
    re.compile(
        r"\b(?i:joined|joining|delighted to join|thrilled to join|excited to join|starting at|started at)\s+([A-Z][A-Za-z0-9&.\- ]{1,42}?)(?=\s+(?i:as|for|in|at|with|on|to)\b|[.,!|;:\n]|$)",
    ),
    re.compile(
        r"\b(?i:offer from|placed with|campus placement at)\s+([A-Z][A-Za-z0-9&.\- ]{1,42}?)(?=\s+(?i:as|for|via|through|during)\b|[.,!|;:\n]|$)",
    ),
)

STOPWORDS_COMPANY = {
    "india", "linkedin", "google", "campus", "college", "university", "institute",
    "technology", "engineering", "software", "developer", "engineer", "intern",
    "internship", "fresher", "graduate", "placement", "placements", "btech", "mtech",
    "mca", "bca", "my", "the", "this", "that", "one", "top", "leading", "dream",
    "first", "new", "their", "our", "his", "her", "an", "a", "on", "in", "at",
}


def _detect_source_platform(url: str) -> str:
    host = (urlparse(url).netloc or "").lower()
    if "linkedin.com" in host:
        return "LinkedIn Post"
    if "twitter.com" in host or "x.com" in host:
        return "X / Twitter"
    if "reddit.com" in host:
        return "Reddit"
    if "medium.com" in host:
        return "Medium"
    if "quora.com" in host:
        return "Quora"
    return "Public Web / College"


def extract_company_from_announcement(text: str) -> str | None:
    """Extract ONLY the company name from a public placement announcement."""
    if not text:
        return None

    for pat in PLACEMENT_PATTERNS:
        m = pat.search(text)
        if not m:
            continue
        candidate = m.group(1).strip(" .,-|!?:;\"'()[]{}")
        candidate = re.split(r"\s+[-–|]\s+", candidate)[0].strip()
        # Trim trailing generic role/location words if captured
        candidate = re.sub(
            r"\s+(?:India|Pvt|Ltd|Private|Limited|Team|Family|Office|Campus|Drive|Role|Position)$",
            "",
            candidate,
            flags=re.I,
        ).strip()
        if not candidate or len(candidate) < 2 or len(candidate) > 45:
            continue
        if re.match(r"^(?:Rs\.?|INR|\$|₹|\d)", candidate, re.I) or re.search(r"\b(?:lakh|lakhs|crore|lpa|package|salary)\b", candidate, re.I):
            continue
        words = candidate.split()
        if len(words) > 5:
            continue
        if candidate.lower() in STOPWORDS_COMPANY:
            continue
        if all(w.lower() in STOPWORDS_COMPANY for w in words):
            continue
        return candidate
    return None


def _google_or_serper_search_sync(queries: list[tuple[str, int, str | None]]) -> list[dict]:
    """Use Google Search via Serper.dev or Google Custom Search JSON API if configured."""
    hits: list[dict] = []
    serper_key = os.getenv("SERPER_API_KEY", "").strip()
    google_key = os.getenv("GOOGLE_CSE_API_KEY", "").strip()
    google_cx = os.getenv("GOOGLE_CSE_ID", "").strip()

    if serper_key:
        with httpx.Client(timeout=10.0) as client:
            for q, limit, _ in queries:
                try:
                    resp = client.post(
                        "https://google.serper.dev/search",
                        headers={"X-API-KEY": serper_key, "Content-Type": "application/json"},
                        json={"q": q, "num": min(limit, 10), "tbs": "qdr:w", "gl": "in"},
                    )
                    if resp.status_code == 200:
                        for item in resp.json().get("organic", []):
                            hits.append({
                                "title": item.get("title", ""),
                                "body": item.get("snippet", ""),
                                "href": item.get("link", ""),
                            })
                except Exception:
                    continue
        return hits

    if google_key and google_cx:
        with httpx.Client(timeout=10.0) as client:
            for q, limit, _ in queries:
                try:
                    resp = client.get(
                        "https://www.googleapis.com/customsearch/v1",
                        params={
                            "key": google_key,
                            "cx": google_cx,
                            "q": q,
                            "num": min(limit, 10),
                            "dateRestrict": "w1",
                            "gl": "in",
                        },
                    )
                    if resp.status_code == 200:
                        for item in resp.json().get("items", []):
                            hits.append({
                                "title": item.get("title", ""),
                                "body": item.get("snippet", ""),
                                "href": item.get("link", ""),
                            })
                except Exception:
                    continue
        return hits

    return hits


def _google_news_rss_fallback(extra: str = "") -> list[dict]:
    """Zero-key 7-day Google News RSS fallback for India placement announcements."""
    hits: list[dict] = []
    q = f'("placed at" OR "campus placement") India {extra}'.strip()
    try:
        from xml.etree import ElementTree as ET
        resp = httpx.get(
            "https://news.google.com/rss/search",
            params={"q": f"{q} when:7d", "hl": "en-IN", "gl": "IN", "ceid": "IN:en"},
            timeout=10.0,
            follow_redirects=True,
        )
        if resp.status_code == 200:
            root = ET.fromstring(resp.text)
            for item in root.findall(".//item")[:20]:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                desc = (item.findtext("description") or "").strip()
                if title and link:
                    hits.append({"title": title, "body": desc, "href": link})
    except Exception:
        pass
    return hits


def _ddgs_placement_search_sync(queries: list[tuple[str, int, str | None]], extra: str = "") -> list[dict]:
    hits = _google_or_serper_search_sync(queries)
    if hits:
        return hits
    try:
        from ddgs import DDGS
        ddgs = DDGS()
        for q, limit, timelimit in queries:
            try:
                kwargs: dict[str, Any] = {"max_results": limit, "backend": "duckduckgo"}
                if timelimit:
                    kwargs["timelimit"] = timelimit
                res = list(ddgs.text(q, **kwargs))
                hits.extend(res)
            except Exception:
                continue
    except Exception:
        pass
    if not hits:
        hits = _google_news_rss_fallback(extra)
    return hits


async def run_placement_discovery(
    focus_query: str = "",
    max_results: int = 20,
) -> dict[str, Any]:
    started_at = _now_iso()
    extra = focus_query.strip()

    queries = [
        (f'site:linkedin.com/posts "placed at" India {extra}'.strip(), 15, "w"),
        (f'site:linkedin.com/posts "placed at" "Software" {extra}'.strip(), 15, "w"),
        (f'site:linkedin.com/posts ("got placed at" OR "selected at" OR "joining") ("Engineer" OR "Developer" OR "Intern" OR "B.Tech") {extra}'.strip(), 12, "w"),
    ]

    loop = asyncio.get_event_loop()
    hits = await loop.run_in_executor(_executor, _ddgs_placement_search_sync, queries, extra)

    seen_urls: set[str] = set()
    extracted_count = 0
    new_count = 0

    for hit in hits:
        url = (hit.get("href") or hit.get("link") or "").strip()
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)

        title = (hit.get("title") or "").strip()
        body = (hit.get("body") or hit.get("snippet") or "").strip()
        company_name = extract_company_from_announcement(f"{title}. {body}")
        if not company_name:
            continue

        platform = _detect_source_platform(url)
        is_new, _ = upsert_placement_company(
            company_name=company_name,
            source_url=url,
            source_platform=platform,
        )
        extracted_count += 1
        if is_new:
            new_count += 1
        if extracted_count >= max_results:
            break

    summary = f"Extracted {extracted_count} placement company mentions ({new_count} new companies)."
    record_monitor_run("placements", "completed", extracted_count, new_count, 0, started_at, summary)
    return {
        "items_found": extracted_count,
        "new_items": new_count,
        "summary": summary,
    }
