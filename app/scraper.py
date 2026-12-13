"""Multi-platform active job-opening scraper ingesting Panniantong/Agent-Reach (LinkedIn, Naukri, Indeed, Workday, Glassdoor, X, Reddit — Past 1 week)."""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

# Prefer the ingested GitHub repository at ./vendor/Agent-Reach
_REPO_ROOT = Path(__file__).resolve().parent.parent
_VENDOR_AGENT_REACH = _REPO_ROOT / "vendor" / "Agent-Reach"
if _VENDOR_AGENT_REACH.exists() and str(_VENDOR_AGENT_REACH) not in sys.path:
    sys.path.insert(0, str(_VENDOR_AGENT_REACH))

from agent_reach.channels import get_channel  # noqa: E402
from agent_reach.channels.web import _exa_call, _parse_exa_text  # noqa: E402
from agent_reach.runtime import state as ar_state  # noqa: E402
from agent_reach.runtime.dispatch import run_action  # noqa: E402
from agent_reach.runtime.manage import is_added  # noqa: E402
from agent_reach.utils.url import host_matches  # noqa: E402

from app.llm_matcher import evaluate_jobs_with_llm, llm_enabled  # noqa: E402

TARGET_RESULTS = 500
WINDOW_DAYS = 7
WINDOW_HOURS = WINDOW_DAYS * 24  # 168 hours (1 week)
_UA = "LeadAgentReach/1.0 (+https://github.com/Panniantong/Agent-Reach)"

# Exa hosted MCP tolerates modest concurrency better than a large burst.
_EXA_SEMAPHORE = threading.Semaphore(3)

# Avoid repeating 22s opencli checks when login is missing; retry after TTL
_LOGIN_SKIP_UNTIL: Dict[str, float] = {}
_LOGIN_SKIP_TTL = 180.0

_PLATFORM_HOSTS: Dict[str, tuple[str, ...]] = {
    "linkedin": ("linkedin.com",),
    "naukri": ("naukri.com",),
    "indeed": ("indeed.com",),
    "workday": ("myworkdayjobs.com",),
    "glassdoor": ("glassdoor.com", "glassdoor.co.in", "glassdoor.co.uk", "glassdoor.ca"),
    "twitter": ("x.com", "twitter.com"),
    "reddit": ("reddit.com", "redd.it"),
}

_ACTIVE_HIRING_RE = re.compile(
    r"\b(?:hiring|we(?:'re| are) hiring|job opening|open role|open position|"
    r"actively recruiting|apply now|send (?:your )?(?:cv|resume)|"
    r"looking to hire|seeking a\b|vacancy|vacancies)\b|\[hiring\]",
    re.IGNORECASE,
)

_HIRING_SIGNAL_RE = re.compile(
    r"\b(?:hiring|job|jobs|opening|openings|role|position|apply|career|careers|"
    r"looking for|recruit(?:ing|er)?|remote|full[\s-]*time|contract|intern(?:ship)?|vacancy)\b",
    re.IGNORECASE,
)

_JOB_SEEKER_RE = re.compile(
    r"\[for\s*hire\]|\b(?:open to work|looking for (?:a )?(?:job|role|work|opportunities)|"
    r"seeking (?:a )?(?:job|new role|opportunities)|available for hire)\b",
    re.IGNORECASE,
)

_CLOSED_JOB_RE = re.compile(
    r"no longer accepting applications|job is closed|job has expired|"
    r"position has been filled|role has been filled|applications (?:are )?closed|"
    r"this job is no longer available|application deadline has passed|"
    r"position closed|expired job|posting has been removed|job you are looking for is no longer",
    re.IGNORECASE,
)

_REL_OLDER_RE = re.compile(
    r"\b(?:(?:[8-9]|\d{2,})\s*days?\s*ago|\d+\s*(?:weeks?|months?|years?)\s*ago)\b",
    re.IGNORECASE,
)
_REL_HOURS_RE = re.compile(r"\b(\d+)\s*(?:hours?|hrs?)\s*ago\b", re.IGNORECASE)
_REL_MINS_RE = re.compile(r"\b(\d+)\s*(?:minutes?|mins?)\s*ago\b|just now|today", re.IGNORECASE)
_REL_DAYS_RE = re.compile(r"\b([1-7])\s*days?\s*ago\b", re.IGNORECASE)
_REL_YESTERDAY_RE = re.compile(r"\byesterday\b", re.IGNORECASE)

_SENIORITY_MISMATCH_RE = re.compile(
    r"\b(?:principal|staff|director|vp|head of|lead|architect|manager)\b",
    re.IGNORECASE,
)
_EXP_REQ_RE = re.compile(
    r"\b(\d+)\s*(?:\+|-\s*\d+|to\s*\d+)?\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_GENERIC_LIST_TITLE_RE = re.compile(r"^\d[\d,]*\+\s+.*\bjobs\b", re.IGNORECASE)
_MD_H1_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)

_LINKEDIN_ACTIVITY_RE = re.compile(r"activity-(\d{19})")
_TWITTER_STATUS_RE = re.compile(r"/status/(\d{18,20})")
_NAUKRI_DATE_RE = re.compile(r"-(\d{2})(\d{2})(\d{2})\d{6}(?:[?#]|$)")


@dataclass
class PlatformReport:
    platform: str
    label: str
    status: str  # pending | running | ok | empty | error
    count: int = 0
    backend: str = ""
    elapsed_ms: int = 0
    note: str = ""


@dataclass
class ScrapeJob:
    job_id: str
    query: str
    resume_profile: Optional[Dict[str, Any]] = None
    target_limit: int = TARGET_RESULTS
    window_days: int = WINDOW_DAYS
    window_hours: int = WINDOW_HOURS
    status: str = "running"  # running | done | error
    created_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    total_raw: int = 0
    filtered_old: int = 0
    llm_meta: Dict[str, Any] = field(default_factory=dict)
    results: List[Dict[str, Any]] = field(default_factory=list)
    platforms: Dict[str, PlatformReport] = field(default_factory=dict)
    active_platform: str = "Parsing resume & initializing..."
    error: Optional[str] = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _seen_urls: set[str] = field(default_factory=set, repr=False)


def clear_login_cooldown(platform: str) -> None:
    _LOGIN_SKIP_UNTIL.pop(platform, None)


def _normalize_url(url: Optional[str]) -> str:
    if not url:
        return ""
    u = url.strip()
    if u.endswith("/"):
        u = u[:-1]
    return u.lower()


def _clean_text(text: Optional[str], limit: int = 600) -> str:
    if not text:
        return ""
    compact = re.sub(r"\s+", " ", str(text)).strip()
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + "…"


def _extract_clean_job_title(title: str, text: str, url: str) -> str:
    t = title.strip()
    if t and not _GENERIC_LIST_TITLE_RE.match(t):
        return t
    m_h1 = _MD_H1_RE.search(text[:1200])
    if m_h1:
        heading = m_h1.group(1).strip()
        if heading and not _GENERIC_LIST_TITLE_RE.match(heading):
            return heading
    if "/jobs/view/" in url:
        slug = url.rstrip("/").split("/jobs/view/")[-1]
        slug = re.sub(r"-\d+$", "", slug)
        slug = urllib.parse.unquote(slug).replace("-", " ").strip()
        if slug:
            return slug.title()
    return t or url


def _extract_url_dt(url: str) -> Optional[datetime]:
    """Decode exact creation timestamp from LinkedIn activity ID, X status ID, or Naukri URL."""
    m_li = _LINKEDIN_ACTIVITY_RE.search(url)
    if m_li:
        try:
            aid = int(m_li.group(1))
            dt = datetime.fromtimestamp((aid >> 22) / 1000.0, tz=timezone.utc)
            if 2020 <= dt.year <= 2035:
                return dt
        except (ValueError, OSError):
            pass

    m_tw = _TWITTER_STATUS_RE.search(url)
    if m_tw:
        try:
            tid = int(m_tw.group(1))
            dt = datetime.fromtimestamp(((tid >> 22) + 1288834974657) / 1000.0, tz=timezone.utc)
            if 2015 <= dt.year <= 2035:
                return dt
        except (ValueError, OSError):
            pass

    m_nk = _NAUKRI_DATE_RE.search(url)
    if m_nk:
        try:
            dd, mm, yy = int(m_nk.group(1)), int(m_nk.group(2)), 2000 + int(m_nk.group(3))
            dt = datetime(yy, mm, dd, 23, 59, 59, tzinfo=timezone.utc)
            if 2020 <= dt.year <= 2035:
                return dt
        except ValueError:
            pass

    return None


def _parse_datetime_utc(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (ValueError, OSError):
            return None
    s = str(value).strip()
    if not s or s.upper() == "N/A":
        return None
    s_clean = s.split(" (", 1)[0].strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s_clean):
        try:
            dt = datetime.strptime(s_clean, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            return dt + timedelta(hours=23, minutes=59, seconds=59)
        except ValueError:
            return None
    try:
        iso = s_clean.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
        if dt.hour == 0 and dt.minute == 0 and dt.second == 0:
            return dt + timedelta(hours=23, minutes=59, seconds=59)
        return dt
    except ValueError:
        return None


def _extract_relative_dt(text: str, now_utc: datetime) -> Optional[datetime]:
    head = text[:1000]
    if _REL_OLDER_RE.search(head):
        return now_utc - timedelta(days=14)
    m_h = _REL_HOURS_RE.search(head)
    if m_h:
        return now_utc - timedelta(hours=int(m_h.group(1)))
    if _REL_MINS_RE.search(head):
        return now_utc - timedelta(minutes=15)
    if _REL_YESTERDAY_RE.search(head):
        return now_utc - timedelta(days=1)
    m_d = _REL_DAYS_RE.search(head)
    if m_d:
        return now_utc - timedelta(days=int(m_d.group(1)))
    return None


def _resolve_and_check_window(
    item: Dict[str, Any],
    *,
    is_live_browser: bool,
    cutoff_utc: datetime,
    now_utc: datetime,
) -> tuple[bool, Optional[str]]:
    url = str(item.get("url") or "")
    text = str(item.get("text") or "")
    title = str(item.get("title") or "")
    if _CLOSED_JOB_RE.search(f"{title}\n{text}"):
        return False, None

    # 1) Exact URL-encoded timestamps (LinkedIn activity ID, X status ID, Naukri DDMMYY)
    url_dt = _extract_url_dt(url)
    if url_dt is not None:
        ok = cutoff_utc <= url_dt <= (now_utc + timedelta(hours=6))
        return ok, url_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    # 2) Explicit published_at metadata from live API or search index
    pub = item.get("published_at")
    dt = _parse_datetime_utc(pub)
    if dt is not None:
        ok = cutoff_utc <= dt <= (now_utc + timedelta(hours=6))
        return ok, pub

    # 3) Relative age ("2 days ago") is ONLY reliable on live browser scrapes
    if is_live_browser:
        rel_dt = _extract_relative_dt(text, now_utc)
        if rel_dt is not None:
            ok = cutoff_utc <= rel_dt <= (now_utc + timedelta(hours=6))
            return ok, rel_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    return False, None


def _is_active_job_opening(
    platform: str,
    url: str,
    title: str,
    text: str,
    *,
    is_live_browser: bool,
) -> bool:
    if not url:
        return False
    hosts = _PLATFORM_HOSTS.get(platform)
    if hosts and not host_matches(url, *hosts):
        return False

    combined = f"{title} {text[:800]}"
    if _CLOSED_JOB_RE.search(combined) or _JOB_SEEKER_RE.search(combined):
        return False

    u_low = url.lower()
    if platform == "linkedin":
        if any(seg in u_low for seg in ("/in/", "/school/", "/jobs/search", "/jobs/collections", "/pulse/")):
            return False
        if "/jobs/view/" in u_low:
            return is_live_browser
        if "/posts/" in u_low:
            return bool(_ACTIVE_HIRING_RE.search(combined))
        return False

    if platform == "naukri":
        return "/job-listings-" in u_low

    if platform == "indeed":
        return "/viewjob" in u_low or "/rc/clk" in u_low

    if platform == "workday":
        return "/job/" in u_low

    if platform == "glassdoor":
        return "/job-listing/" in u_low or "jl=" in u_low

    if platform in {"twitter", "reddit"}:
        return bool(_ACTIVE_HIRING_RE.search(combined))

    return False


def _window_objective(now_utc: datetime, cutoff_utc: datetime, resume_profile: Optional[Dict[str, Any]]) -> str:
    d_start = cutoff_utc.strftime("%B %d, %Y")
    d_end = now_utc.strftime("%B %d, %Y")
    skills = ", ".join((resume_profile or {}).get("skills", [])[:8])
    exp = (resume_profile or {}).get("experience_display", "")
    level = (resume_profile or {}).get("experience_level", "")
    extra = ""
    if skills:
        extra = (
            f" Only return active, currently open job listings and hiring posts matching "
            f"skills ({skills}) suitable for {exp} ({level}) experience. "
            f"Exclude closed jobs, expired posts, and job-seeker profiles."
        )
    return (
        f"Only return active job openings posted within the past 1 week / {WINDOW_DAYS} days "
        f"(between {d_start} and {d_end}).{extra}"
    )


def _score_relevance(
    title: str,
    snippet: str,
    url: str,
    resume_profile: Optional[Dict[str, Any]],
) -> tuple[int, List[str]]:
    if not resume_profile:
        return 0, []
    hay = f"{title} {snippet} {url}".lower()
    matched: List[str] = []
    for skill in resume_profile.get("skills", []):
        variants = [v.strip().lower() for v in str(skill).split("/") if len(v.strip()) >= 2]
        if any(
            re.search(rf"(?<!\w){re.escape(v)}(?!\w)", hay) if v.isalnum() else (v in hay)
            for v in variants
        ):
            matched.append(skill)

    score = min(55, len(matched) * 12)
    if any(role.lower() in hay for role in resume_profile.get("role_hints", [])):
        score += 15
    if any(seg in url.lower() for seg in ("/jobs/view/", "/job-listings-", "/viewjob", "/job/", "/job-listing/")):
        score += 10
    if _HIRING_SIGNAL_RE.search(hay):
        score += 5

    cand_years = float(resume_profile.get("total_years") or 0.0)
    if cand_years < 2.5:
        req_years = [int(m.group(1)) for m in _EXP_REQ_RE.finditer(f"{title} {snippet[:300]} {url}")]
        if _SENIORITY_MISMATCH_RE.search(title):
            score -= 25
        elif any(y >= 4 for y in req_years):
            score -= 25
        elif any(0 <= y <= 3 for y in req_years) or re.search(
            r"\b(?:junior|entry|associate|fresher|0-2|0 to 2|1-3|1 to 3)\b", hay, re.IGNORECASE
        ):
            score += 15
        else:
            score += 8
    else:
        score += 15

    return max(0, min(100, score)), matched[:10]


def _format_item(
    item: Dict[str, Any],
    *,
    platform: str,
    platform_label: str,
    backend: str,
    resolved_pub: Optional[str],
    resume_profile: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    url = (item.get("url") or "").strip()
    raw_title = (item.get("title") or "").strip()
    text = (item.get("text") or "").strip()
    if not url and not raw_title and not text:
        return None
    title = _extract_clean_job_title(raw_title, text, url)
    snippet = _clean_text(text, 480)
    match_score, matched_skills = _score_relevance(title, snippet, url, resume_profile)
    return {
        "platform": platform,
        "platform_label": platform_label,
        "backend": backend,
        "title": title,
        "url": url,
        "author": item.get("author") or None,
        "published_at": resolved_pub or item.get("published_at") or None,
        "snippet": snippet,
        "match_score": match_score,
        "matched_skills": matched_skills,
        "raw": item.get("raw"),
    }


def _exa_search_batch(
    query: str,
    objective: str,
    num_results: int,
    timeout: float = 25.0,
) -> List[Dict[str, Any]]:
    with _EXA_SEMAPHORE:
        text = _exa_call(
            "web_search_exa",
            {"query": query, "objective": objective, "numResults": num_results},
            timeout,
        )
    return _parse_exa_text(text)


def _channel_ready_for_site(name: str) -> bool:
    if os.environ.get("VERCEL"):
        return False
    if time.time() < _LOGIN_SKIP_UNTIL.get(name, 0.0):
        return False
    try:
        ch = get_channel(name)
        return bool(ch and is_added(ch, ar_state.load()))
    except Exception:
        return False


def _try_live_opencli(channel_name: str, action_name: str, params: dict) -> tuple[List[Dict[str, Any]], bool, str]:
    """Attempt live site-native opencli search; cache NEED_LOGIN briefly to avoid repeated 22s stalls."""
    if not _channel_ready_for_site(channel_name):
        return [], False, f"Run `agent-reach login {channel_name}` for live {channel_name} results"
    ch = get_channel(channel_name)
    out = run_action(ch, action_name, params, timeout=28.0, only_backend="opencli")
    if out.get("ok") and out.get("items"):
        items = out["items"]
        for it in items:
            it["_live_browser"] = True
        return items, True, ""
    err = out.get("error") or {}
    if err.get("code") == "NEED_LOGIN":
        _LOGIN_SKIP_UNTIL[channel_name] = time.time() + _LOGIN_SKIP_TTL
        return [], False, f"Login required (`agent-reach login {channel_name}`) for live {channel_name} jobs"
    return [], False, err.get("message") or ""


def _build_job_queries(
    base_query: str,
    resume_profile: Optional[Dict[str, Any]],
) -> List[str]:
    if not resume_profile:
        return [f"{base_query} hiring job"]

    llm_queries = [str(q).strip() for q in (resume_profile.get("llm_search_queries") or []) if str(q).strip()]
    if llm_queries:
        return llm_queries[:4]

    skills = [s.split(" / ")[0] for s in resume_profile.get("skills", [])]
    roles = resume_profile.get("role_hints") or []
    cand_years = float(resume_profile.get("total_years") or 0.0)
    exp_tag = "junior OR associate OR 0-2 years OR 1 year" if cand_years < 2.5 else "engineer"

    has_ai = any(
        k in " ".join(skills).lower()
        for k in ("llm", "langchain", "langgraph", "ai agent", "rag", "mcp")
    )
    queries = []
    if has_ai:
        queries.append(f"Python AI Agent OR LangGraph OR FastAPI {exp_tag}")
    if roles:
        queries.append(f"{roles[0]} {' '.join(skills[:3])}")
    queries.append(f"{' '.join(skills[:4])} developer")
    if len(skills) > 4:
        queries.append(f"{' '.join(skills[4:8])} developer")
    return queries[:4]


# ── Platform Collectors (Past 1 Week Active Openings) ──


def _collect_linkedin(
    query: str,
    resume_profile: Optional[Dict[str, Any]],
    now_utc: datetime,
    cutoff_utc: datetime,
) -> tuple[str, List[Dict[str, Any]], str]:
    items: List[Dict[str, Any]] = []
    backend = "public-web/exa-7d"
    obj = _window_objective(now_utc, cutoff_utc, resume_profile)
    job_queries = _build_job_queries(query, resume_profile)

    live_items, got_live, login_note = _try_live_opencli(
        "linkedin", "jobs", {"query": job_queries[0], "limit": 50}
    )
    if got_live:
        items.extend(live_items)
        backend = "opencli-live"

    post_queries = [
        (f"{job_queries[0]} hiring site:linkedin.com/posts/", 100),
        (f"{job_queries[-1]} hiring site:linkedin.com/posts/", 100),
    ]
    errors: List[str] = []
    for q, n in post_queries:
        try:
            items.extend(_exa_search_batch(q, obj, n, timeout=25.0))
        except Exception as exc:
            errors.append(str(exc))
            if "429" in str(exc) or "rate" in str(exc).lower():
                break

    note = login_note if not got_live else ""
    if not items and errors and not note:
        note = errors[0]
    return backend, items, note


def _collect_portal_exa(
    site_filter: str,
    *,
    num_results: int = 80,
    date_hint: bool = False,
) -> Callable[[str, Optional[Dict[str, Any]], datetime, datetime], tuple[str, List[Dict[str, Any]], str]]:
    def _runner(
        query: str,
        resume_profile: Optional[Dict[str, Any]],
        now_utc: datetime,
        cutoff_utc: datetime,
    ) -> tuple[str, List[Dict[str, Any]], str]:
        items: List[Dict[str, Any]] = []
        obj = _window_objective(now_utc, cutoff_utc, resume_profile)
        job_queries = _build_job_queries(query, resume_profile)
        month_hint = f" {now_utc.strftime('%B %Y')}" if date_hint else ""
        errors: List[str] = []
        for jq in job_queries[:2]:
            try:
                items.extend(
                    _exa_search_batch(f"{jq} ({site_filter}){month_hint}", obj, num_results, timeout=25.0)
                )
            except Exception as exc:
                errors.append(str(exc))
                if "429" in str(exc) or "rate" in str(exc).lower():
                    break
        note = "" if items else (errors[0] if errors else "No matching listings in past 7 days")
        return "public-web/exa-7d", items, note

    return _runner


def _collect_twitter(
    query: str,
    resume_profile: Optional[Dict[str, Any]],
    now_utc: datetime,
    cutoff_utc: datetime,
) -> tuple[str, List[Dict[str, Any]], str]:
    items: List[Dict[str, Any]] = []
    backend = "public-web/exa-7d"
    obj = _window_objective(now_utc, cutoff_utc, resume_profile)
    job_queries = _build_job_queries(query, resume_profile)

    live_items, got_live, login_note = _try_live_opencli(
        "twitter", "search", {"query": f"{job_queries[0]} hiring", "limit": 50}
    )
    if got_live:
        items.extend(live_items)
        backend = "opencli-live"

    queries = [
        (f"{job_queries[0]} hiring (site:x.com/*/status/ OR site:twitter.com/*/status/)", 80),
        (f"hiring Python OR FastAPI OR AI engineer (site:x.com/*/status/ OR site:twitter.com/*/status/)", 80),
    ]
    errors: List[str] = []
    for q, n in queries:
        try:
            items.extend(_exa_search_batch(q, obj, n, timeout=25.0))
        except Exception as exc:
            errors.append(str(exc))
            if "429" in str(exc) or "rate" in str(exc).lower():
                break

    note = login_note if not got_live else ""
    if not items and errors and not note:
        note = errors[0]
    return backend, items, note


def _collect_reddit(
    query: str,
    resume_profile: Optional[Dict[str, Any]],
    now_utc: datetime,
    cutoff_utc: datetime,
) -> tuple[str, List[Dict[str, Any]], str]:
    items: List[Dict[str, Any]] = []
    backend = "public-web/exa-7d"
    obj = _window_objective(now_utc, cutoff_utc, resume_profile)
    job_queries = _build_job_queries(query, resume_profile)

    live_items, got_live, login_note = _try_live_opencli(
        "reddit", "search", {"query": f"{job_queries[0]} hiring", "limit": 50}
    )
    if got_live:
        items.extend(live_items)
        backend = "opencli-live"

    queries = [
        (f"{job_queries[0]} hiring (site:reddit.com/r/forhire/ OR site:reddit.com/r/hiring/ OR site:reddit.com/r/PythonJobs/)", 80),
        (f"hiring Python OR Node.js OR AI developer site:reddit.com/r/", 80),
    ]
    errors: List[str] = []
    for q, n in queries:
        try:
            items.extend(_exa_search_batch(q, obj, n, timeout=25.0))
        except Exception as exc:
            errors.append(str(exc))
            if "429" in str(exc) or "rate" in str(exc).lower():
                break

    note = login_note if not got_live else ""
    if not items and errors and not note:
        note = errors[0]
    return backend, items, note


PLATFORM_SPECS: List[
    tuple[
        str,
        str,
        Callable[[str, Optional[Dict[str, Any]], datetime, datetime], tuple[str, List[Dict[str, Any]], str]],
    ]
] = [
    ("linkedin", "LinkedIn", _collect_linkedin),
    ("indeed", "Indeed", _collect_portal_exa("site:indeed.com/viewjob OR site:in.indeed.com/viewjob", num_results=80)),
    ("workday", "Workday", _collect_portal_exa("site:myworkdayjobs.com", num_results=80)),
    ("glassdoor", "Glassdoor", _collect_portal_exa("site:glassdoor.co.in/job-listing OR site:glassdoor.com/job-listing", num_results=80)),
    ("twitter", "X / Twitter", _collect_twitter),
    ("reddit", "Reddit", _collect_reddit),
]


def run_scrape_job(job: ScrapeJob) -> None:
    """Execute active job-opening scraping across LinkedIn, Naukri, Indeed, Workday, Glassdoor, X, Reddit."""
    query = job.query.strip()
    now_utc = datetime.now(timezone.utc)
    cutoff_utc = now_utc - timedelta(days=job.window_days)

    with job._lock:
        for key, label, _ in PLATFORM_SPECS:
            job.platforms[key] = PlatformReport(platform=key, label=label, status="pending")

    def _run_one(
        key: str,
        label: str,
        fn: Callable[[str, Optional[Dict[str, Any]], datetime, datetime], tuple[str, List[Dict[str, Any]], str]],
    ) -> None:
        with job._lock:
            if len(job.results) >= job.target_limit:
                job.platforms[key].status = "ok"
                job.platforms[key].note = "Skipped — 500 result cap reached"
                return
            job.platforms[key].status = "running"
            job.active_platform = label

        t0 = time.monotonic()
        try:
            backend, raw_items, note = fn(query, job.resume_profile, now_utc, cutoff_utc)
            added, dropped_old = _ingest_items(
                job, key, label, backend, raw_items, cutoff_utc, now_utc
            )
            with job._lock:
                rep = job.platforms[key]
                rep.backend = backend
                rep.count = added
                rep.elapsed_ms = int((time.monotonic() - t0) * 1000)
                if dropped_old > 0:
                    extra = f"{dropped_old} closed/older items excluded"
                    rep.note = f"{note} · {extra}" if note else extra
                else:
                    rep.note = note
                rep.status = "ok" if added > 0 else ("error" if note and "failed" in note.lower() else "empty")
        except Exception as exc:
            with job._lock:
                rep = job.platforms[key]
                rep.status = "error"
                rep.elapsed_ms = int((time.monotonic() - t0) * 1000)
                rep.note = str(exc)[:200]

    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(_run_one, key, label, fn) for key, label, fn in PLATFORM_SPECS]
        for fut in as_completed(futures):
            try:
                fut.result()
            except Exception:
                pass

    with job._lock:
        def _sort_key(item: Dict[str, Any]) -> tuple[int, float]:
            dt = _parse_datetime_utc(item.get("published_at"))
            return (int(item.get("match_score") or 0), dt.timestamp() if dt else 0.0)

        job.results.sort(key=_sort_key, reverse=True)
        for idx, item in enumerate(job.results, start=1):
            item["index"] = idx
        candidate_snapshot = list(job.results)
        resume_snapshot = dict(job.resume_profile) if job.resume_profile else None
        if llm_enabled() and resume_snapshot and candidate_snapshot:
            job.active_platform = "AI Evaluating Resume Fit"

    if llm_enabled() and resume_snapshot and candidate_snapshot:
        good_jobs, meta = evaluate_jobs_with_llm(resume_snapshot, candidate_snapshot)
        with job._lock:
            job.llm_meta = meta
            if meta.get("used"):
                job.results = good_jobs
                kept_counts: Dict[str, int] = {}
                for item in good_jobs:
                    p = item.get("platform") or ""
                    kept_counts[p] = kept_counts.get(p, 0) + 1
                for key, rep in job.platforms.items():
                    rep.count = kept_counts.get(key, 0)
                    if rep.count == 0 and rep.status == "ok":
                        rep.status = "empty"

    with job._lock:
        job.status = "done"
        job.finished_at = time.time()
        job.active_platform = "Completed"


def _ingest_items(
    job: ScrapeJob,
    platform: str,
    platform_label: str,
    backend: str,
    raw_items: List[Dict[str, Any]],
    cutoff_utc: datetime,
    now_utc: datetime,
) -> tuple[int, int]:
    added = 0
    dropped_old = 0
    with job._lock:
        for raw in raw_items:
            if len(job.results) >= job.target_limit:
                break
            item_url = (raw.get("url") or "").strip()
            item_title = (raw.get("title") or "").strip()
            item_text = (raw.get("text") or "").strip()
            is_live_browser = bool(raw.get("_live_browser"))
            if not _is_active_job_opening(
                platform, item_url, item_title, item_text, is_live_browser=is_live_browser
            ):
                continue
            ok_window, resolved_pub = _resolve_and_check_window(
                raw, is_live_browser=is_live_browser, cutoff_utc=cutoff_utc, now_utc=now_utc
            )
            if not ok_window:
                dropped_old += 1
                job.filtered_old += 1
                continue
            formatted = _format_item(
                raw,
                platform=platform,
                platform_label=platform_label,
                backend=backend,
                resolved_pub=resolved_pub,
                resume_profile=job.resume_profile,
            )
            if not formatted:
                continue
            job.total_raw += 1
            dedup_key = _normalize_url(formatted["url"]) or f"{platform}:{formatted['title'].lower()}"
            if dedup_key in job._seen_urls:
                continue
            job._seen_urls.add(dedup_key)
            formatted["index"] = len(job.results) + 1
            job.results.append(formatted)
            added += 1
    return added, dropped_old
