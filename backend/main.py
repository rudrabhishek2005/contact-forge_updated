from __future__ import annotations

import asyncio
import csv
import io
import os
import re
from pathlib import Path

import openpyxl
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware

from .auth import AUTH_SECRET_KEY, is_public_path, verify_credentials
from .enrichment import _env_hunter_keys, check_hunter_keys, enrichment_status
from .intelligence_store import (
    ensure_tables,
    get_intelligence_stats,
    list_job_postings,
    list_placement_companies,
)
from .job_monitor import TARGET_ROLES, enrich_single_job_email, run_job_discovery
from .key_store import load_user_keys, save_user_keys
from .models import (
    CandidateResolveRequest,
    CandidateResolveResponse,
    CheckKeysRequest,
    ExcelExportRequest,
    JobEmailEnrichRequest,
    JobScanRequest,
    KeyStorePayload,
    LoginRequest,
    PlacementScanRequest,
    SearchRequest,
    SearchResponse,
)
from .placement_monitor import run_placement_discovery
from .resolver import search_company_candidates
from .scraper import find_employee_contacts

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"

app = FastAPI(
    title="ContactForge — HR Contact Finder",
    description="Find HR, talent acquisition, and leadership contacts via Hunter.io.",
    version="2.0.0",
)


@app.on_event("startup")
async def _startup_intelligence():
    ensure_tables()
    try:
        stats = get_intelligence_stats()
        if stats.get("jobs_total", 0) == 0:
            asyncio.create_task(run_job_discovery(role="", location="India", max_jobs=20, enrich_emails=True))
        if stats.get("placement_companies_total", 0) == 0:
            asyncio.create_task(run_placement_discovery(focus_query="", max_results=20))
    except Exception:
        pass


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if is_public_path(request.url.path):
            return await call_next(request)

        if not request.session.get("authenticated"):
            if request.url.path.startswith("/api/"):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Authentication required"},
                )
            return RedirectResponse(url="/login", status_code=302)

        return await call_next(request)


app.add_middleware(AuthMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(
    SessionMiddleware,
    secret_key=AUTH_SECRET_KEY,
    max_age=60 * 60 * 24 * 7,
    same_site="lax",
    https_only=os.getenv("RENDER") == "true" or os.getenv("SESSION_HTTPS_ONLY", "").lower() == "true",
)


@app.post("/api/auth/login")
async def login(req: LoginRequest, request: Request):
    if not verify_credentials(req.email, req.password):
        raise HTTPException(status_code=401, detail="Invalid email or password")

    request.session["authenticated"] = True
    request.session["email"] = req.email.strip().lower()
    return {"ok": True, "email": request.session["email"]}


@app.post("/api/auth/logout")
async def logout(request: Request):
    request.session.clear()
    return {"ok": True}


@app.get("/api/auth/me")
async def auth_me(request: Request):
    if not request.session.get("authenticated"):
        raise HTTPException(status_code=401, detail="Not authenticated")
    return {"email": request.session.get("email")}


@app.get("/api/health")
async def health():
    from .key_store import _use_postgres, DATABASE_URL
    db_status = "postgres" if _use_postgres() else ("no_url" if not DATABASE_URL else "psycopg2_missing")
    return {
        "status": "ok",
        "db": db_status,
        "serper_configured": bool(os.getenv("SERPER_API_KEY", "").strip()),
        **enrichment_status(),
    }


@app.get("/api/hunter/keys")
async def get_saved_keys(request: Request):
    email = request.session.get("email")
    if not email:
        raise HTTPException(status_code=401, detail="Authentication required")
    return load_user_keys(email)


@app.put("/api/hunter/keys")
async def put_saved_keys(payload: KeyStorePayload, request: Request):
    email = request.session.get("email")
    if not email:
        raise HTTPException(status_code=401, detail="Authentication required")
    try:
        saved = save_user_keys(email, payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, **saved}


@app.post("/api/hunter/check-keys")
async def api_check_keys(req: CheckKeysRequest):
    keys = [k.strip() for k in req.hunter_api_keys if k.strip()]
    if not keys:
        raise HTTPException(status_code=400, detail="At least one API key is required")
    try:
        results = await asyncio.wait_for(check_hunter_keys(keys), timeout=120.0)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Credit check timed out. Try again.")
    return {"keys": results}


@app.post("/api/company/candidates", response_model=CandidateResolveResponse)
async def get_company_candidates(req: CandidateResolveRequest):
    query = req.query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Query is required")
    try:
        candidates = await asyncio.wait_for(search_company_candidates(query), timeout=25.0)
    except asyncio.TimeoutError:
        candidates = []
    return CandidateResolveResponse(query=query, candidates=candidates)


def _resolve_combined_keys(request: Request, req_keys_raw: list[str]) -> list[str]:
    req_keys = [k.strip() for k in req_keys_raw if k.strip()]
    email = request.session.get("email")
    stored_keys = []
    if email:
        user_store = load_user_keys(email)
        for entry in user_store.get("keys", []):
            if isinstance(entry, dict) and entry.get("key"):
                k = entry["key"].strip()
                if k and k not in stored_keys:
                    stored_keys.append(k)
    env_keys = _env_hunter_keys()
    combined: list[str] = []
    for k in req_keys + stored_keys + env_keys:
        if k and k not in combined:
            combined.append(k)
    return combined


@app.post("/api/search", response_model=SearchResponse)
async def search(req: SearchRequest, request: Request):
    name = req.company_name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Company name is required")

    combined_keys = _resolve_combined_keys(request, req.hunter_api_keys)

    if not combined_keys:
        raise HTTPException(
            status_code=400,
            detail="Add at least one Hunter.io API key in Manage keys at the bottom or set HUNTER_API_KEY environment variable.",
        )

    try:
        key_states = [s.model_dump() for s in req.key_states]
        result = await asyncio.wait_for(
            find_employee_contacts(
                name,
                max_results=req.max_results,
                hunter_api_keys=combined_keys,
                active_key_index=req.active_key_index,
                key_states=key_states,
                target_domain=req.domain,
            ),
            timeout=120.0,
        )
        return SearchResponse(**result)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Search timed out. Try again.")
    except Exception as exc:
        import traceback
        tb = traceback.format_exc()
        raise HTTPException(status_code=500, detail=f"Search failed: {exc}\n\nTrace:\n{tb}") from exc


def _detect_column(columns: list[str], candidates: tuple[str, ...]) -> str | None:
    normalized = {col: re.sub(r"[^a-z0-9]+", " ", col.lower()).strip() for col in columns}
    for cand in candidates:
        for col, norm in normalized.items():
            if norm == cand:
                return col
    for cand in candidates:
        for col, norm in normalized.items():
            if cand in norm:
                return col
    return None


@app.post("/api/parse-excel")
async def parse_excel(file: UploadFile = File(...)):
    filename = (file.filename or "upload.xlsx").strip()
    ext = Path(filename).suffix.lower()
    if ext not in {".xlsx", ".xls", ".csv"}:
        raise HTTPException(
            status_code=400,
            detail="Unsupported file type. Please upload an .xlsx, .xls, or .csv file.",
        )

    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    try:
        buf = io.BytesIO(raw)
        if ext == ".csv":
            text = raw.decode("utf-8-sig", errors="replace")
            reader = csv.reader(io.StringIO(text))
            raw_rows = list(reader)
        elif ext == ".xlsx":
            wb = openpyxl.load_workbook(buf, read_only=True, data_only=True)
            ws = wb.active
            raw_rows = [
                ["" if cell is None else str(cell).strip() for cell in row]
                for row in ws.iter_rows(values_only=True)
            ]
            wb.close()
        else:
            import pandas as pd
            df = pd.read_excel(buf, dtype=str, keep_default_na=False)
            raw_rows = [list(df.columns)] + df.values.tolist()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not read file: {exc}") from exc

    non_empty_rows = [
        [str(c).strip() if c is not None else "" for c in row]
        for row in raw_rows
        if any(str(c).strip() if c is not None else "" for c in row)
    ]

    if not non_empty_rows:
        raise HTTPException(status_code=400, detail="No rows found in the uploaded file.")

    headers = [val or f"Column {i + 1}" for i, val in enumerate(non_empty_rows[0])]
    # Deduplicate header names if a sheet repeats a column name
    seen_headers: dict[str, int] = {}
    columns: list[str] = []
    for h in headers:
        cnt = seen_headers.get(h, 0) + 1
        seen_headers[h] = cnt
        columns.append(h if cnt == 1 else f"{h} ({cnt})")

    data_rows = non_empty_rows[1:]
    parsed_rows: list[dict[str, str]] = []
    for row in data_rows[:500]:
        padded = row + [""] * max(0, len(columns) - len(row))
        record = {columns[i]: padded[i] for i in range(len(columns))}
        if any(record.values()):
            parsed_rows.append(record)

    company_col = _detect_column(
        columns,
        ("company name", "company", "organization", "organisation", "employer", "account", "business", "firm", "name"),
    ) or columns[0]

    domain_col = _detect_column(
        columns,
        ("domain", "company domain", "website", "company website", "url", "site", "web"),
    )
    if domain_col == company_col:
        domain_col = None

    return {
        "filename": filename,
        "columns": columns,
        "company_column": company_col,
        "domain_column": domain_col,
        "rows": parsed_rows,
        "total_rows": len(data_rows),
    }


@app.post("/api/export-excel")
async def export_excel(payload: ExcelExportRequest):
    if not payload.contacts:
        raise HTTPException(status_code=400, detail="No contacts to export.")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Contacts"

    headers = ["Company name", "Name", "Email", "Designation", "Confidence", "Source"]
    ws.append(headers)
    for c in payload.contacts:
        conf = f"{round(c.confidence * 100)}%" if isinstance(c.confidence, (int, float)) else ""
        ws.append([
            c.company or "",
            c.name or "",
            c.email or "",
            c.designation or "",
            conf,
            c.source or "",
        ])

    widths = {"A": 26, "B": 28, "C": 36, "D": 32, "E": 14, "F": 20}
    for col_letter, width in widths.items():
        ws.column_dimensions[col_letter].width = width

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", (payload.filename or "contacts.xlsx")).strip("_") or "contacts.xlsx"
    if not safe_name.lower().endswith(".xlsx"):
        safe_name += ".xlsx"

    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


# ---------------------------------------------------------------------------
# Job & Placement Intelligence Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/intelligence/stats")
async def intelligence_stats():
    return {**get_intelligence_stats(), "target_roles": TARGET_ROLES}


@app.get("/api/intelligence/jobs")
async def intelligence_list_jobs(
    q: str = "",
    platform: str = "",
    has_email: bool = False,
    job_type: str = "all",
    posted_today: bool = False,
    limit: int = 200,
):
    jobs = list_job_postings(
        query=q,
        platform=platform,
        has_email=has_email,
        job_type=job_type,
        posted_today=posted_today,
        limit=min(max(limit, 1), 500),
    )
    return {"jobs": jobs, "count": len(jobs)}


@app.post("/api/intelligence/jobs/scan")
async def intelligence_scan_jobs(req: JobScanRequest, request: Request):
    combined_keys = _resolve_combined_keys(request, req.hunter_api_keys)
    key_states = [s.model_dump() for s in req.key_states]
    try:
        result = await asyncio.wait_for(
            run_job_discovery(
                role=req.role,
                location=req.location,
                max_jobs=req.max_jobs,
                enrich_emails=req.enrich_emails,
                hunter_api_keys=combined_keys,
                active_key_index=req.active_key_index,
                key_states=key_states,
                job_type=req.job_type,
            ),
            timeout=120.0,
        )
        return {**result, "stats": get_intelligence_stats()}
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Job discovery scan timed out. Try a smaller batch.")


@app.post("/api/intelligence/jobs/{job_id}/enrich-email")
async def intelligence_enrich_job_email(job_id: int, req: JobEmailEnrichRequest, request: Request):
    combined_keys = _resolve_combined_keys(request, req.hunter_api_keys)
    key_states = [s.model_dump() for s in req.key_states]
    updated = await enrich_single_job_email(
        job_id,
        hunter_api_keys=combined_keys,
        active_key_index=req.active_key_index,
        key_states=key_states,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Job posting not found")
    return {"job": updated}


@app.get("/api/intelligence/jobs/export")
async def intelligence_export_jobs(
    q: str = "",
    platform: str = "",
    has_email: bool = False,
    job_type: str = "all",
    posted_today: bool = False,
):
    jobs = list_job_postings(
        query=q,
        platform=platform,
        has_email=has_email,
        job_type=job_type,
        posted_today=posted_today,
        limit=500,
    )
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Job Intelligence"
    ws.append([
        "Company Name", "Job Title", "Location", "Experience", "Skills",
        "Qualification", "Employment Type", "Salary", "Best Contact Email",
        "Email Priority", "Poster Email", "HR Email", "Recruitment Email",
        "Source Platform", "Job URL", "Discovered At",
    ])
    for j in jobs:
        ws.append([
            j.get("company_name", ""),
            j.get("job_title", ""),
            j.get("location", ""),
            j.get("experience", ""),
            ", ".join(j.get("skills") or []),
            j.get("qualification", ""),
            j.get("employment_type", ""),
            j.get("salary", ""),
            j.get("best_contact_email", ""),
            j.get("email_priority", ""),
            j.get("poster_email", ""),
            j.get("hr_email", ""),
            j.get("recruitment_email", ""),
            j.get("source_platform", ""),
            j.get("posting_url", ""),
            j.get("discovered_at", ""),
        ])
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="india_job_intelligence.xlsx"'},
    )


@app.get("/api/intelligence/placements")
async def intelligence_list_placements(q: str = "", limit: int = 300):
    companies = list_placement_companies(query=q, limit=min(max(limit, 1), 500))
    return {"companies": companies, "count": len(companies)}


@app.post("/api/intelligence/placements/scan")
async def intelligence_scan_placements(req: PlacementScanRequest):
    try:
        result = await asyncio.wait_for(
            run_placement_discovery(focus_query=req.focus_query, max_results=req.max_results),
            timeout=90.0,
        )
        return {**result, "stats": get_intelligence_stats()}
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Placement discovery scan timed out.")


@app.get("/api/intelligence/placements/export")
async def intelligence_export_placements(q: str = ""):
    companies = list_placement_companies(query=q, limit=500)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Placement Companies"
    ws.append(["Company Name", "Mentions", "Source Platform", "Original Post URL", "First Discovered", "Last Seen"])
    for c in companies:
        ws.append([
            c.get("company_name", ""),
            c.get("mention_count", 1),
            c.get("source_platform", ""),
            c.get("source_url", ""),
            c.get("first_discovered_at", ""),
            c.get("last_seen_at", ""),
        ])
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="placement_companies_india.xlsx"'},
    )


@app.get("/login")
async def login_page():
    login_path = FRONTEND / "login.html"
    if not login_path.exists():
        raise HTTPException(status_code=404, detail="Login page not found")
    return FileResponse(login_path)


@app.get("/")
async def index():
    index_path = FRONTEND / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Frontend not found")
    return FileResponse(index_path)


if FRONTEND.exists():
    app.mount("/static", StaticFiles(directory=FRONTEND), name="static")
