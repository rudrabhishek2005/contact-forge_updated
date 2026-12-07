from __future__ import annotations

import asyncio
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from urllib.parse import urlparse

import httpx

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)

# Thread pool for running blocking DDGS calls without blocking the event loop
_ddgs_executor = ThreadPoolExecutor(max_workers=2)


def _normalize_domain(url_or_domain: str) -> Optional[str]:
    raw = (url_or_domain or "").strip().lower()
    if not raw:
        return None
    if "://" not in raw:
        raw = "https://" + raw
    try:
        host = urlparse(raw).netloc or urlparse(raw).path
    except Exception:
        return None
    host = host.split("@")[-1].split(":")[0].strip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or "." not in host:
        return None
    return host


def _clean_title(title: str) -> str:
    cleaned = re.sub(r"\s*[-|•·]\s*(Official Website|LinkedIn|Home|Overview|Contact|About).*$", "", title, flags=re.I).strip()
    return cleaned or title


def _ddgs_search_sync(queries: list[tuple[str, int]]) -> list[tuple[str, list[dict]]]:
    """Run multiple DDGS text searches synchronously (called from thread pool)."""
    results = []
    try:
        from ddgs import DDGS
        ddgs = DDGS()
        for query, max_r in queries:
            try:
                hits = list(ddgs.text(query, max_results=max_r))
                results.append((query, hits))
            except Exception:
                results.append((query, []))
    except Exception:
        for query, _ in queries:
            results.append((query, []))
    return results


async def _ddgs_search(name: str) -> tuple[list[dict], list[dict]]:
    """Run DDGS searches in thread pool to avoid blocking and crashes."""
    loop = asyncio.get_event_loop()
    queries = [
        (f"{name} company official website", 10),
        (f"{name} site:linkedin.com/company", 5),
    ]
    try:
        all_results = await asyncio.wait_for(
            loop.run_in_executor(_ddgs_executor, _ddgs_search_sync, queries),
            timeout=12.0,
        )
        web_hits = all_results[0][1] if all_results else []
        li_hits = all_results[1][1] if len(all_results) > 1 else []
        return web_hits, li_hits
    except (asyncio.TimeoutError, Exception):
        return [], []


async def search_company_candidates(query: str) -> list[dict]:
    name = query.strip()
    if not name:
        return []

    candidates: list[dict] = []
    seen_domains: set[str] = set()

    # Direct domain check (e.g. user typed "snabbit.com")
    direct_domain = _normalize_domain(name)
    if direct_domain and "." in name:
        company_label = name.split(".")[0].capitalize()
        candidates.append({
            "company_name": company_label,
            "domain": direct_domain,
            "website": f"https://{direct_domain}",
            "logo": f"https://www.google.com/s2/favicons?domain={direct_domain}&sz=128",
            "description": f"Direct domain for {direct_domain}",
            "source": "direct",
        })
        seen_domains.add(direct_domain)

    skip_domains = (
        "linkedin.com",
        "facebook.com",
        "twitter.com",
        "x.com",
        "instagram.com",
        "youtube.com",
        "crunchbase.com",
        "bloomberg.com",
        "wikipedia.org",
        "glassdoor.com",
        "glassdoor.co.in",
        "indeed.com",
        "indeed.co.in",
        "zoominfo.com",
        "apollo.io",
        "rocketreach.co",
        "yelp.com",
        "github.com",
        "ambitionbox.com",
        "zaubacorp.com",
        "tofler.in",
        "tracxn.com",
        "justdial.com",
        "indiamart.com",
        "naukri.com",
        "owler.com",
        "dnb.com",
        "pitchbook.com",
        "craft.co",
        "comparably.com",
        "signalhire.com",
        "lusha.com",
        "clutch.co",
        "goodfirms.co",
        "g2.com",
        "capterra.com",
        "trustpilot.com",
        "mouthshut.com",
        "sulekha.com",
        "tradeindia.com",
        "exportersindia.com",
        "instafinancials.com",
        "thecompanycheck.com",
        "moneycontrol.com",
        "indiatimes.com",
        "livemint.com",
        "business-standard.com",
        "forbes.com",
        "reuters.com",
    )

    async def _fetch_clearbit() -> list[dict]:
        out: list[dict] = []
        try:
            async with httpx.AsyncClient(timeout=5.0, headers={"User-Agent": USER_AGENT}) as client:
                resp = await client.get(
                    "https://autocomplete.clearbit.com/v1/companies/suggest",
                    params={"query": name},
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, list):
                        for item in data[:6]:
                            dom = _normalize_domain(item.get("domain") or "")
                            if dom and not any(s in dom for s in skip_domains):
                                logo = item.get("logo") or f"https://www.google.com/s2/favicons?domain={dom}&sz=128"
                                out.append({
                                    "company_name": item.get("name") or name.title(),
                                    "domain": dom,
                                    "website": f"https://{dom}",
                                    "logo": logo,
                                    "description": f"Verified company domain on Clearbit ({dom})",
                                    "source": "clearbit",
                                })
        except Exception:
            pass
        return out

    cb_candidates, (web_hits, li_hits) = await asyncio.gather(
        _fetch_clearbit(),
        _ddgs_search(name),
    )

    for c in cb_candidates:
        dom = c["domain"]
        if dom not in seen_domains:
            seen_domains.add(dom)
            candidates.append(c)

    for hit in web_hits:
        href = hit.get("href") or hit.get("link") or ""
        dom = _normalize_domain(href)
        if not dom or dom in seen_domains:
            continue
        if any(s in dom for s in skip_domains):
            continue

        title = _clean_title(hit.get("title") or name.title())
        snippet = hit.get("body") or hit.get("snippet") or f"Official website: {dom}"
        seen_domains.add(dom)
        candidates.append({
            "company_name": title,
            "domain": dom,
            "website": f"https://{dom}",
            "logo": f"https://www.google.com/s2/favicons?domain={dom}&sz=128",
            "description": snippet[:180],
            "source": "duckduckgo",
        })

    for hit in li_hits:
        href = hit.get("href") or hit.get("link") or ""
        title = hit.get("title") or ""
        snippet = hit.get("body") or hit.get("snippet") or ""
        if "linkedin.com/company" in href.lower():
            comp_name = re.sub(r"[-|:•·]\s*LinkedIn.*$", "", title, flags=re.I).strip()
            comp_name = re.sub(r"\s*\(.*?\)", "", comp_name).strip()
            dom_match = re.search(r"\b([a-z0-9-]+\.(?:com|in|io|co|net|org|app|dev|ai))\b", snippet.lower())
            dom = dom_match.group(1) if dom_match else None
            if dom and dom not in seen_domains and not any(s in dom for s in skip_domains):
                seen_domains.add(dom)
                candidates.append({
                    "company_name": comp_name or name.title(),
                    "domain": dom,
                    "website": f"https://{dom}",
                    "logo": f"https://www.google.com/s2/favicons?domain={dom}&sz=128",
                    "description": f"LinkedIn: {snippet[:150]}",
                    "source": "linkedin",
                })

    # Rank candidates so exact domain/company-name matches beat unrelated Clearbit/web results
    q_tokens = [t for t in re.split(r"[^a-z0-9]+", name.lower()) if t and t not in ("pvt", "ltd", "private", "limited", "inc", "llc", "corp", "corporation", "co", "technologies", "solutions", "services", "india")]
    q_slug = "".join(q_tokens)

    def _score_candidate(c: dict) -> tuple:
        dom = (c.get("domain") or "").lower()
        dom_stem = dom.split(".")[0] if dom else ""
        cname = (c.get("company_name") or "").lower()
        exact_stem = 1 if (q_slug and dom_stem == q_slug) else 0
        stem_starts = 1 if (q_slug and dom_stem.startswith(q_slug)) else 0
        token_in_dom = sum(1 for t in q_tokens if len(t) >= 2 and t in dom_stem)
        exact_name = 1 if cname == name.lower() else 0
        is_clearbit = 1 if c.get("source") == "clearbit" else 0
        return (exact_stem, stem_starts, token_in_dom, exact_name, is_clearbit)

    candidates.sort(key=_score_candidate, reverse=True)
    return candidates


async def resolve_company(company_name: str) -> dict:
    """Resolve company name to domain/website using public sources only."""
    name = company_name.strip()
    result = {
        "company_name": name,
        "domain": None,
        "website": None,
        "logo": None,
        "sources": [],
    }

    candidates = await search_company_candidates(name)
    if candidates:
        best = candidates[0]
        result["domain"] = best["domain"]
        result["website"] = best["website"]
        result["logo"] = best.get("logo")
        result["company_name"] = best["company_name"]
        result["sources"].append(best.get("source", "search"))

    return result
