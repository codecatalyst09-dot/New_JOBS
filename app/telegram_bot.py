"""Telegram Bot integration: PDF resume upload -> Top 10 + CSV + 10 AM / 10 PM IST alerts."""

from __future__ import annotations

import csv
import html
import io
import os
import time
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import requests

from app.llm_matcher import enrich_resume_profile_with_llm  # noqa: E402
from app.resume_parser import parse_resume_pdf
from app.scraper import ScrapeJob, TARGET_RESULTS, run_scrape_job
from app.storage import (
    claim_telegram_update,
    filter_unseen_and_mark_sent,
    get_subscriber,
    list_alert_subscribers,
    save_job_payload,
    set_alerts_enabled,
    upsert_subscriber_resume,
)

_IST = ZoneInfo("Asia/Kolkata")
_TG_API_BASE = "https://api.telegram.org"
_MAX_TG_PDF_BYTES = 10 * 1024 * 1024


def _bot_token() -> str:
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN environment variable is not set.")
    return token


def _allowed_user_ids() -> set[int]:
    if os.environ.get("RESTRICT_TELEGRAM_USERS", "").strip().lower() != "true":
        return set()
    raw = (os.environ.get("ALLOWED_TELEGRAM_USER_IDS") or "").strip()
    ids: set[int] = set()
    for part in raw.split(","):
        p = part.strip()
        if p.lstrip("-").isdigit():
            ids.add(int(p))
    return ids


def _tg_request(http_method: str, url: str, **kwargs: Any) -> requests.Response:
    """Execute a Telegram HTTP call with automatic retry on transient TCP resets."""
    headers = dict(kwargs.pop("headers", {}) or {})
    headers.setdefault("Connection", "close")
    last_exc: Optional[Exception] = None
    for attempt in range(3):
        try:
            return requests.request(http_method, url, headers=headers, **kwargs)
        except (requests.ConnectionError, requests.Timeout) as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def _tg_call(method: str, *, json_body: Optional[dict] = None, timeout: float = 20.0) -> dict:
    url = f"{_TG_API_BASE}/bot{_bot_token()}/{method}"
    resp = _tg_request("POST", url, json=json_body or {}, timeout=timeout)
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API {method} failed: {data}")
    return data


def tg_send_message(
    chat_id: int,
    html_text: str,
    *,
    disable_web_page_preview: bool = True,
) -> Optional[int]:
    # Telegram caps a single message at 4096 characters
    chunks: List[str] = []
    remaining = html_text.strip()
    while len(remaining) > 3900:
        split_at = remaining.rfind("\n\n", 0, 3900)
        if split_at <= 0:
            split_at = remaining.rfind("\n", 0, 3900)
        if split_at <= 0:
            split_at = 3900
        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining:
        chunks.append(remaining)

    last_msg_id: Optional[int] = None
    for chunk in chunks:
        res = _tg_call(
            "sendMessage",
            json_body={
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": disable_web_page_preview,
            },
        )
        last_msg_id = (res.get("result") or {}).get("message_id")
    return last_msg_id


def tg_delete_message(chat_id: int, message_id: Optional[int]) -> None:
    if not message_id:
        return
    try:
        _tg_call("deleteMessage", json_body={"chat_id": chat_id, "message_id": message_id})
    except Exception:
        pass


def tg_send_document(
    chat_id: int,
    filename: str,
    file_bytes: bytes,
    caption: str = "",
) -> None:
    url = f"{_TG_API_BASE}/bot{_bot_token()}/sendDocument"
    resp = _tg_request(
        "POST",
        url,
        data={"chat_id": str(chat_id), "caption": caption[:1024], "parse_mode": "HTML"},
        files={"document": (filename, file_bytes, "text/csv")},
        timeout=30.0,
    )
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram sendDocument failed: {data}")


def tg_download_file(file_id: str) -> bytes:
    info = _tg_call("getFile", json_body={"file_id": file_id})
    file_path = (info.get("result") or {}).get("file_path")
    if not file_path:
        raise RuntimeError("Telegram did not return a file_path.")
    dl_url = f"{_TG_API_BASE}/file/bot{_bot_token()}/{file_path}"
    resp = _tg_request("GET", dl_url, timeout=30.0)
    resp.raise_for_status()
    return resp.content


def build_results_csv(results: List[Dict[str, Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf,
        fieldnames=[
            "rank",
            "platform",
            "match_score",
            "llm_verdict",
            "llm_reason",
            "matched_skills",
            "title",
            "url",
            "published_at",
            "snippet",
        ],
    )
    writer.writeheader()
    for idx, row in enumerate(results, start=1):
        writer.writerow(
            {
                "rank": idx,
                "platform": row.get("platform_label") or row.get("platform") or "",
                "match_score": row.get("match_score", 0),
                "llm_verdict": row.get("llm_verdict") or "",
                "llm_reason": row.get("llm_reason") or "",
                "matched_skills": ", ".join(row.get("matched_skills") or []),
                "title": row.get("title") or "",
                "url": row.get("url") or "",
                "published_at": row.get("published_at") or "",
                "snippet": row.get("snippet") or "",
            }
        )
    return buf.getvalue().encode("utf-8-sig")


def format_profile_summary(
    profile: Dict[str, Any],
    total_found: int,
    header: str,
    *,
    platforms: Optional[List[Dict[str, Any]]] = None,
    llm_meta: Optional[Dict[str, Any]] = None,
    include_alert_note: bool = True,
) -> str:
    skills_list = profile.get("skills", [])[:10]
    skills_chips = " · ".join(f"<code>{html.escape(s)}</code>" for s in skills_list) or "<i>General</i>"
    roles = " · ".join(profile.get("role_hints", [])) or "Software / Tech"
    exp = html.escape(str(profile.get("experience_display") or "0 yrs"))
    level = html.escape(str(profile.get("experience_level") or ""))
    fname = html.escape(str(profile.get("filename") or "resume.pdf"))
    llm_summary = str(profile.get("llm_summary") or "").strip()

    lines = [
        f"<b>✨ {html.escape(header)}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"📄 <b>Resume:</b> <code>{fname}</code>",
        f"💼 <b>Experience:</b> <b>{exp}</b> <i>({level})</i>",
        f"🎯 <b>Roles:</b> {html.escape(roles)}",
        f"🛠 <b>Top Skills:</b> {skills_chips}",
    ]
    if llm_summary:
        lines.append(f"🧠 <b>AI Resume Read:</b> <i>{html.escape(llm_summary)}</i>")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    if llm_meta and llm_meta.get("used"):
        rejected = int(llm_meta.get("rejected") or 0)
        lines.append(
            f"🤖 <b>{total_found} Good-Fit Jobs Kept</b> <i>({rejected} mismatched roles filtered out by AI)</i>"
        )
    else:
        lines.append(f"🔎 <b>{total_found} Active Jobs Found</b> <i>(Past 7 days)</i>")
    if platforms:
        counts = [
            f"{html.escape(str(p.get('label') or p.get('platform')))} ({p.get('count', 0)})"
            for p in platforms
            if p.get("count", 0) > 0
        ]
        if counts:
            lines.append("📊 " + " · ".join(counts))
    if include_alert_note:
        lines.append("🔔 <i>Daily 10:00 AM &amp; 10:00 PM IST alerts start tomorrow</i>")
    return "\n".join(lines)


def format_top_10_message(results: List[Dict[str, Any]], *, heading: str = "Top 10 Active Job Matches") -> str:
    if not results:
        return "No active matching job openings were found in the past 7 days."

    top = results[:10]
    lines = [
        f"<b>🏆 {html.escape(heading)}</b>",
        "<i>Ranked by AI resume fit &amp; skills (0–100)</i>\n",
    ]
    for idx, item in enumerate(top, start=1):
        title = html.escape((item.get("title") or "Job Opening")[:105])
        url = html.escape(item.get("url") or "")
        platform = html.escape(item.get("platform_label") or item.get("platform") or "")
        score = min(100, max(0, int(item.get("match_score") or 0)))
        dot = "🟢" if score >= 80 else ("🟡" if score >= 55 else "⚪")
        pub = html.escape(str(item.get("published_at") or "")[:10])
        matched = item.get("matched_skills") or []
        skill_chips = ", ".join(f"<code>{html.escape(s)}</code>" for s in matched[:5])
        skills_line = f"\n     <i>Matched:</i> {skill_chips}" if skill_chips else ""
        llm_reason = str(item.get("llm_reason") or "").strip()
        reason_line = f"\n     💡 <i>{html.escape(llm_reason)}</i>" if llm_reason else ""
        date_part = f" · 📅 {pub}" if pub else ""
        link_line = f'<a href="{url}"><b>{title}</b></a>' if url else f"<b>{title}</b>"
        lines.append(
            f"<b>{idx:02d}.</b> {link_line}\n"
            f"     {dot} <b>{score}/100</b> · {platform}{date_part}{skills_line}{reason_line}"
        )
    return "\n\n".join(lines)


def _execute_scrape_for_profile(profile: Dict[str, Any]) -> ScrapeJob:
    job_id = uuid.uuid4().hex[:12]
    job = ScrapeJob(
        job_id=job_id,
        query=profile.get("search_query") or "Software Developer",
        resume_profile=profile,
        target_limit=TARGET_RESULTS,
    )
    run_scrape_job(job)
    payload = {
        "job_id": job.job_id,
        "query": job.query,
        "resume_profile": job.resume_profile,
        "status": job.status,
        "target_limit": job.target_limit,
        "window_days": job.window_days,
        "window_hours": job.window_hours,
        "result_count": len(job.results),
        "total_raw": job.total_raw,
        "filtered_old": job.filtered_old,
        "llm_meta": job.llm_meta,
        "elapsed_seconds": round((job.finished_at or time.time()) - job.created_at, 2),
        "platforms": [asdict(p) for p in job.platforms.values()],
        "results": list(job.results),
    }
    try:
        save_job_payload(
            job.job_id,
            job.query,
            job.status,
            job.created_at,
            job.finished_at,
            job.total_raw,
            payload,
        )
    except Exception:
        pass
    return job


def _deliver_results_to_chat(
    chat_id: int,
    profile: Dict[str, Any],
    results: List[Dict[str, Any]],
    *,
    platforms: Optional[List[Dict[str, Any]]] = None,
    llm_meta: Optional[Dict[str, Any]] = None,
    summary_header: str,
    top_heading: str,
    csv_prefix: str = "matching-jobs",
    include_alert_note: bool = True,
) -> None:
    tg_send_message(
        chat_id,
        format_profile_summary(
            profile,
            len(results),
            summary_header,
            platforms=platforms,
            llm_meta=llm_meta,
            include_alert_note=include_alert_note,
        ),
    )
    if not results:
        if llm_meta and llm_meta.get("used"):
            msg_empty = (
                f"AI reviewed {llm_meta.get('evaluated', 0)} active postings from the past 7 days against your full resume "
                "and filtered all of them out as weak fits (wrong seniority or unrelated stack).\n"
                "Your resume is saved — I will alert you at 10:00 AM & 10:00 PM IST when a strong match appears."
            )
        else:
            msg_empty = (
                "No new active job openings found in the past 7 days right now. "
                "Your resume is saved and I will alert you at 10:00 AM & 10:00 PM IST starting tomorrow."
            )
        tg_send_message(chat_id, msg_empty)
        return

    tg_send_message(chat_id, format_top_10_message(results, heading=top_heading))
    csv_bytes = build_results_csv(results)
    stamp = datetime.now(_IST).strftime("%Y%m%d-%H%M")
    tg_send_document(
        chat_id,
        f"{csv_prefix}-{stamp}.csv",
        csv_bytes,
        caption=f"📎 <b>Full Job Export ({len(results)} active jobs)</b> — open in Excel or Google Sheets to filter all matches.",
    )


def handle_telegram_update(update: Dict[str, Any]) -> Dict[str, Any]:
    """Process one incoming Telegram webhook or polling update."""
    update_id = update.get("update_id")
    if isinstance(update_id, int) and not claim_telegram_update(update_id):
        return {"ok": True, "duplicate": True}

    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return {"ok": True, "ignored": "no_message"}

    chat = msg.get("chat") or {}
    user = msg.get("from") or {}
    chat_id = chat.get("id")
    user_id = user.get("id")
    username = user.get("username")
    if not chat_id or not user_id:
        return {"ok": True, "ignored": "missing_ids"}

    allowed = _allowed_user_ids()
    if allowed and int(user_id) not in allowed:
        tg_send_message(
            int(chat_id),
            "⛔ Unauthorized user. Add your Telegram User ID to <code>ALLOWED_TELEGRAM_USER_IDS</code>.",
        )
        return {"ok": True, "unauthorized": True}

    text = (msg.get("text") or "").strip()
    doc = msg.get("document")

    if doc:
        fname = (doc.get("file_name") or "resume.pdf").strip()
        mime = (doc.get("mime_type") or "").lower()
        size = int(doc.get("file_size") or 0)
        if not fname.lower().endswith(".pdf") and mime != "application/pdf":
            tg_send_message(int(chat_id), "⚠️ Please upload your resume in <b>PDF format (.pdf)</b> only.")
            return {"ok": True, "rejected": "not_pdf"}
        if size > _MAX_TG_PDF_BYTES:
            tg_send_message(int(chat_id), "⚠️ PDF exceeds the 10 MB limit. Please upload a smaller PDF.")
            return {"ok": True, "rejected": "too_large"}

        loader_id: Optional[int] = None
        try:
            loader_id = tg_send_message(
                int(chat_id),
                "⏳ Reading your PDF resume, totaling experience, and searching active jobs from the past 7 days…",
            )
        except Exception:
            loader_id = None

        stage = "downloading PDF"
        try:
            pdf_bytes = tg_download_file(doc["file_id"])
            stage = "parsing PDF"
            profile = enrich_resume_profile_with_llm(asdict(parse_resume_pdf(pdf_bytes, fname)))
            upsert_subscriber_resume(int(chat_id), int(user_id), username, profile)
            stage = "scraping job portals"
            job = _execute_scrape_for_profile(profile)
            # Mark delivered URLs as seen so 10 AM / 10 PM IST alerts only notify on new jobs
            filter_unseen_and_mark_sent(int(chat_id), job.results, mark_sent=True)
            tg_delete_message(int(chat_id), loader_id)
            stage = "sending results"
            _deliver_results_to_chat(
                int(chat_id),
                profile,
                job.results,
                platforms=[asdict(p) for p in job.platforms.values()],
                llm_meta=job.llm_meta,
                summary_header="Resume Profile Analyzed",
                top_heading="Top 10 Good-Fit Jobs (Past 7 Days)",
            )
        except Exception as exc:
            tg_delete_message(int(chat_id), loader_id)
            try:
                tg_send_message(
                    int(chat_id),
                    f"❌ Failed while {stage}: <code>{html.escape(str(exc)[:300])}</code>",
                )
            except Exception:
                pass
        return {"ok": True, "handled": "resume_pdf"}

    cmd = text.split()[0].lower() if text.startswith("/") else ""
    if cmd in {"/start", "/help"}:
        tg_send_message(
            int(chat_id),
            "<b>Reach Job Bot</b>\n\n"
            "Send your <b>PDF resume</b> directly in this chat.\n"
            "I will extract your skills and total experience, search active openings from the <b>past 7 days</b> across LinkedIn, Workday, Glassdoor, Indeed, X & Reddit, reply immediately with the <b>Top 10 matches + full CSV</b>, and starting <b>tomorrow</b> send updates at <b>10:00 AM & 10:00 PM IST</b>.\n\n"
            "<b>Commands:</b>\n"
            "/latest — Re-run job search with your saved resume\n"
            "/status — View saved resume & alert status\n"
            "/stopalerts — Pause 10 AM / 10 PM IST alerts\n"
            "/startalerts — Resume 10 AM / 10 PM IST alerts",
        )
        return {"ok": True, "handled": cmd}

    if cmd == "/status":
        sub = get_subscriber(int(chat_id))
        if not sub:
            tg_send_message(int(chat_id), "No resume saved yet. Upload a <b>.pdf</b> resume to get started.")
            return {"ok": True, "handled": "status_empty"}
        prof = sub["resume_profile"]
        alerts_str = "Enabled (10:00 AM & 10:00 PM IST)" if sub["alerts_enabled"] else "Paused"
        last_str = (
            datetime.fromtimestamp(sub["last_digest_at"], tz=_IST).strftime("%d %b %Y, %I:%M %p IST")
            if sub.get("last_digest_at")
            else "Never"
        )
        tg_send_message(
            int(chat_id),
            format_profile_summary(prof, 0, "Saved Resume Status", include_alert_note=False)
            + f"\n🔔 <b>Alerts:</b> {alerts_str}\n🕒 <b>Last Digest:</b> {last_str}",
        )
        return {"ok": True, "handled": "status"}

    if cmd == "/stopalerts":
        updated = set_alerts_enabled(int(chat_id), False)
        tg_send_message(
            int(chat_id),
            "🔕 10 AM & 10 PM IST alerts paused." if updated else "Upload a PDF resume first.",
        )
        return {"ok": True, "handled": "stopalerts"}

    if cmd == "/startalerts":
        updated = set_alerts_enabled(int(chat_id), True)
        tg_send_message(
            int(chat_id),
            "🔔 10 AM & 10 PM IST alerts enabled." if updated else "Upload a PDF resume first.",
        )
        return {"ok": True, "handled": "startalerts"}

    if cmd == "/latest":
        sub = get_subscriber(int(chat_id))
        if not sub:
            tg_send_message(int(chat_id), "No resume saved yet. Please upload a <b>.pdf</b> resume first.")
            return {"ok": True, "handled": "latest_empty"}
        loader_id = tg_send_message(int(chat_id), "⏳ Searching active jobs from the past 7 days…")
        try:
            profile = sub["resume_profile"]
            job = _execute_scrape_for_profile(profile)
            tg_delete_message(int(chat_id), loader_id)
            _deliver_results_to_chat(
                int(chat_id),
                profile,
                job.results,
                platforms=[asdict(p) for p in job.platforms.values()],
                llm_meta=job.llm_meta,
                summary_header="Latest Active Job Search",
                top_heading="Top 10 Good-Fit Jobs (Past 7 Days)",
                include_alert_note=False,
            )
        except Exception as exc:
            tg_delete_message(int(chat_id), loader_id)
            tg_send_message(int(chat_id), f"❌ Search failed: <code>{html.escape(str(exc)[:300])}</code>")
        return {"ok": True, "handled": "latest"}

    tg_send_message(
        int(chat_id),
        "Please upload your resume as a <b>PDF file (.pdf)</b>, or use /latest or /status.",
    )
    return {"ok": True, "handled": "fallback"}


def run_ist_digest(slot: str = "scheduled") -> Dict[str, Any]:
    """Send 10:00 AM / 10:00 PM IST job alerts starting the next IST day after resume upload."""
    subscribers = list_alert_subscribers()
    now_dt = datetime.now(_IST)
    today_ist = now_dt.strftime("%Y-%m-%d")
    now_ist = now_dt.strftime("%d %b %Y, %I:%M %p IST")
    sent_reports: List[Dict[str, Any]] = []

    for sub in subscribers:
        chat_id = sub["chat_id"]
        profile = sub["resume_profile"]
        enrolled_ist = sub.get("enrolled_date_ist")
        if enrolled_ist and enrolled_ist >= today_ist:
            sent_reports.append(
                {
                    "chat_id": chat_id,
                    "skipped": "same_day_upload",
                    "enrolled_date_ist": enrolled_ist,
                }
            )
            continue
        try:
            job = _execute_scrape_for_profile(profile)
            new_results = filter_unseen_and_mark_sent(chat_id, job.results, mark_sent=True)
            if new_results:
                _deliver_results_to_chat(
                    chat_id,
                    profile,
                    new_results,
                    platforms=[asdict(p) for p in job.platforms.values()],
                    llm_meta=job.llm_meta,
                    summary_header=f"IST Job Digest ({now_ist})",
                    top_heading=f"Top {min(10, len(new_results))} New Good-Fit Jobs",
                    csv_prefix=f"ist-digest-{slot}",
                    include_alert_note=False,
                )
            else:
                tg_send_message(
                    chat_id,
                    f"🕒 <b>IST Job Digest ({now_ist})</b>\n"
                    f"Checked {len(job.results)} active postings — no brand-new matching openings since your last digest.",
                )
            sent_reports.append({"chat_id": chat_id, "new_count": len(new_results), "total_scanned": len(job.results)})
        except Exception as exc:
            sent_reports.append({"chat_id": chat_id, "error": str(exc)[:200]})

    return {
        "ok": True,
        "slot": slot,
        "ran_at_ist": now_ist,
        "subscribers": len(subscribers),
        "reports": sent_reports,
    }
