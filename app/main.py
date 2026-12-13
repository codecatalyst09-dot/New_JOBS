"""FastAPI backend serving the web UI, Telegram webhook, and IST digest cron."""

from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

load_dotenv()

from app.llm_matcher import detect_llm_config, enrich_resume_profile_with_llm  # noqa: E402
from app.resume_parser import parse_resume_pdf  # noqa: E402
from app.scraper import ScrapeJob, TARGET_RESULTS, clear_login_cooldown, run_scrape_job  # noqa: E402
from app.storage import get_sqlite_path, init_storage, load_job_payload, save_job_payload  # noqa: E402
from app.telegram_bot import handle_telegram_update, run_ist_digest  # noqa: E402

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
MAX_PDF_BYTES = 10 * 1024 * 1024  # 10 MB

app = FastAPI(title="Reach — Resume & Telegram Job Bot", version="3.0.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

_JOBS: Dict[str, ScrapeJob] = {}
_JOBS_LOCK = threading.Lock()

init_storage()


def _persist_job(job: ScrapeJob) -> None:
    payload = _serialize_job(job, include_results=True)
    save_job_payload(
        job.job_id,
        job.query,
        job.status,
        job.created_at,
        job.finished_at,
        job.total_raw,
        payload,
    )


def _serialize_job(job: ScrapeJob, *, include_results: bool = True) -> Dict[str, Any]:
    with job._lock:
        elapsed = round((job.finished_at or time.time()) - job.created_at, 2)
        platforms = [asdict(p) for p in job.platforms.values()]
        done_count = sum(1 for p in platforms if p["status"] in {"ok", "empty", "error"})
        public_profile = (
            {k: v for k, v in job.resume_profile.items() if k != "raw_text"}
            if job.resume_profile
            else None
        )
        data: Dict[str, Any] = {
            "job_id": job.job_id,
            "query": job.query,
            "resume_profile": public_profile,
            "status": job.status,
            "target_limit": job.target_limit,
            "window_days": job.window_days,
            "window_hours": job.window_hours,
            "result_count": len(job.results),
            "total_raw": job.total_raw,
            "filtered_old": job.filtered_old,
            "llm_meta": job.llm_meta,
            "elapsed_seconds": elapsed,
            "active_platform": job.active_platform,
            "platforms_total": len(platforms),
            "platforms_done": done_count,
            "platforms": platforms,
            "error": job.error,
        }
        if include_results:
            data["results"] = list(job.results)
        return data


def _run_job_and_persist(job: ScrapeJob) -> None:
    try:
        run_scrape_job(job)
    except Exception as exc:
        with job._lock:
            job.status = "error"
            job.error = str(exc)
            job.finished_at = time.time()
    finally:
        try:
            _persist_job(job)
        except Exception:
            pass


@app.get("/", response_class=HTMLResponse)
def home_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/results", response_class=HTMLResponse)
def results_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "results.html")


@app.post("/api/upload-resume")
async def upload_resume(file: UploadFile = File(...)) -> Dict[str, Any]:
    filename = (file.filename or "resume.pdf").strip()
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF resumes (.pdf) are accepted.")

    pdf_bytes = await file.read(MAX_PDF_BYTES + 1)
    if len(pdf_bytes) > MAX_PDF_BYTES:
        raise HTTPException(status_code=400, detail="PDF file exceeds the 10 MB limit.")
    if not pdf_bytes:
        raise HTTPException(status_code=400, detail="Uploaded PDF file is empty.")

    try:
        profile = parse_resume_pdf(pdf_bytes, filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    profile_dict = enrich_resume_profile_with_llm(asdict(profile))
    job_id = uuid.uuid4().hex[:12]
    job = ScrapeJob(
        job_id=job_id,
        query=profile.search_query,
        resume_profile=profile_dict,
        target_limit=TARGET_RESULTS,
    )
    with _JOBS_LOCK:
        _JOBS[job_id] = job

    if os.environ.get("VERCEL"):
        _run_job_and_persist(job)
        return _serialize_job(job, include_results=True)
    else:
        threading.Thread(target=_run_job_and_persist, args=(job,), daemon=True).start()

    return {
        "job_id": job_id,
        "status": job.status,
        "resume_profile": {k: v for k, v in profile_dict.items() if k != "raw_text"},
    }


@app.get("/api/search/{job_id}")
def get_search_status(
    job_id: str,
    include_results: bool = Query(True),
) -> Dict[str, Any]:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
    if job is not None:
        return _serialize_job(job, include_results=include_results)

    persisted = load_job_payload(job_id)
    if persisted is not None:
        if not include_results:
            persisted = {k: v for k, v in persisted.items() if k != "results"}
        return persisted

    raise HTTPException(status_code=404, detail="Search job not found.")


@app.get("/api/search/{job_id}/export")
def export_results(job_id: str, format: str = Query("json")) -> Response:
    data = get_search_status(job_id, include_results=True)
    results: List[Dict[str, Any]] = data.get("results", [])

    if format.lower() == "csv":
        buf = io.StringIO()
        writer = csv.DictWriter(
            buf,
            fieldnames=[
                "index",
                "platform_label",
                "match_score",
                "llm_verdict",
                "llm_reason",
                "matched_skills",
                "title",
                "url",
                "author",
                "published_at",
                "snippet",
            ],
        )
        writer.writeheader()
        for row in results:
            writer.writerow(
                {
                    "index": row.get("index"),
                    "platform_label": row.get("platform_label"),
                    "match_score": row.get("match_score", 0),
                    "llm_verdict": row.get("llm_verdict") or "",
                    "llm_reason": row.get("llm_reason") or "",
                    "matched_skills": ", ".join(row.get("matched_skills") or []),
                    "title": row.get("title"),
                    "url": row.get("url"),
                    "author": row.get("author") or "",
                    "published_at": row.get("published_at") or "",
                    "snippet": row.get("snippet") or "",
                }
            )
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="resume-matches-{job_id}.csv"'
            },
        )

    return Response(
        content=json.dumps(data, indent=2, ensure_ascii=False),
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="resume-matches-{job_id}.json"'
        },
    )


@app.post("/api/connect/{platform}")
def connect_platform(platform: str) -> Dict[str, Any]:
    """Launch Agent-Reach browser login for the user to sign in themselves (local mode only)."""
    if os.environ.get("VERCEL"):
        raise HTTPException(
            status_code=400,
            detail="Browser login is only supported when running locally.",
        )
    if platform not in {"linkedin", "twitter", "reddit"}:
        raise HTTPException(status_code=400, detail="Unsupported platform.")
    clear_login_cooldown(platform)

    def _run_login() -> None:
        try:
            subprocess.run(
                [sys.executable, "-m", "agent_reach.cli", "login", platform],
                timeout=300,
                check=False,
            )
        except Exception:
            pass
        finally:
            clear_login_cooldown(platform)

    threading.Thread(target=_run_login, daemon=True).start()
    return {
        "status": "browser_opened",
        "platform": platform,
        "message": f"Browser opened for {platform} login. Sign in, then click Re-run Live Search.",
    }


@app.post("/api/recheck/{job_id}")
def recheck_job(job_id: str) -> Dict[str, Any]:
    """Re-run matching using the saved resume profile from an earlier job."""
    existing = get_search_status(job_id, include_results=False)
    profile_dict = existing.get("resume_profile")
    if not profile_dict:
        raise HTTPException(status_code=400, detail="No resume profile attached to this job.")

    for p in ("linkedin", "twitter", "reddit"):
        clear_login_cooldown(p)

    new_job_id = uuid.uuid4().hex[:12]
    job = ScrapeJob(
        job_id=new_job_id,
        query=profile_dict.get("search_query") or existing.get("query") or "Software Engineer",
        resume_profile=profile_dict,
        target_limit=TARGET_RESULTS,
    )
    with _JOBS_LOCK:
        _JOBS[new_job_id] = job

    if os.environ.get("VERCEL"):
        _run_job_and_persist(job)
    else:
        threading.Thread(target=_run_job_and_persist, args=(job,), daemon=True).start()

    return {"job_id": new_job_id, "status": job.status}


@app.post("/api/telegram/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(None),
) -> Dict[str, Any]:
    expected_secret = (os.environ.get("TELEGRAM_WEBHOOK_SECRET") or "").strip()
    if expected_secret and x_telegram_bot_api_secret_token != expected_secret:
        raise HTTPException(status_code=401, detail="Invalid Telegram webhook secret.")
    update = await request.json()
    return handle_telegram_update(update)


@app.get("/api/cron/digest")
def cron_digest(
    slot: str = Query("scheduled"),
    authorization: Optional[str] = Header(None),
) -> Dict[str, Any]:
    expected_secret = (os.environ.get("CRON_SECRET") or "").strip()
    if expected_secret and authorization != f"Bearer {expected_secret}":
        raise HTTPException(status_code=401, detail="Unauthorized cron request.")
    return run_ist_digest(slot=slot)


@app.get("/api/health")
def health() -> Dict[str, Any]:
    llm_cfg = detect_llm_config()
    return {
        "status": "ok",
        "engine": "Panniantong/Agent-Reach",
        "storage": "sqlite",
        "db_path": str(get_sqlite_path()),
        "telegram_configured": bool((os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()),
        "telegram_public": os.environ.get("RESTRICT_TELEGRAM_USERS", "").strip().lower() != "true",
        "llm_configured": llm_cfg is not None,
        "llm_provider": llm_cfg["provider"] if llm_cfg else None,
        "llm_model": llm_cfg["model"] if llm_cfg else None,
    }
