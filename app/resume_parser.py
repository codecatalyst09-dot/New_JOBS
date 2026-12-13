"""PDF-only resume parser extracting skills, work date ranges, and total experience."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from pypdf import PdfReader

_MONTH_MAP: Dict[str, int] = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

# Curated cross-domain skill dictionary (canonical display name -> regex pattern)
_CANONICAL_SKILLS: List[Tuple[str, str]] = [
    ("Python", r"\bpython\b"),
    ("JavaScript", r"\bjavascript\b|\bjs\b"),
    ("TypeScript", r"\btypescript\b|\bts\b"),
    ("React", r"\breact(?:\.js|js)?\b"),
    ("Next.js", r"\bnext(?:\.js|js)\b"),
    ("Node.js", r"\bnode(?:\.js|js)\b"),
    ("FastAPI", r"\bfastapi\b"),
    ("Django", r"\bdjango\b"),
    ("Flask", r"\bflask\b"),
    ("Java", r"\bjava\b"),
    ("Spring Boot", r"\bspring\s*boot\b"),
    ("Go", r"\bgolang\b|\bgo\s+language\b"),
    ("Rust", r"\brust\b"),
    ("C++", r"c\+\+"),
    ("C#", r"c#|\.net\b"),
    ("SQL", r"\bsql\b"),
    ("PostgreSQL", r"\bpostgres(?:ql)?\b"),
    ("MySQL", r"\bmysql\b"),
    ("MongoDB", r"\bmongodb\b"),
    ("Redis", r"\bredis\b"),
    ("GraphQL", r"\bgraphql\b"),
    ("REST API", r"\brest(?:ful)?\s*apis?\b"),
    ("Docker", r"\bdocker\b"),
    ("Kubernetes", r"\bkubernetes\b|\bk8s\b"),
    ("AWS", r"\baws\b|amazon web services"),
    ("GCP", r"\bgcp\b|google cloud"),
    ("Azure", r"\bazure\b"),
    ("Terraform", r"\bterraform\b"),
    ("CI/CD", r"\bci/cd\b|\bgithub actions\b"),
    ("Linux", r"\blinux\b"),
    ("Git", r"\bgit\b"),
    ("HTML/CSS", r"\bhtml5?\b|\bcss3?\b|\btailwind(?:\s*css)?\b"),
    ("Machine Learning", r"\bmachine learning\b|\bml\b"),
    ("Deep Learning", r"\bdeep learning\b"),
    ("PyTorch", r"\bpytorch\b"),
    ("TensorFlow", r"\btensorflow\b"),
    ("LLM / GenAI", r"\bllm(?:s)?\b|\bgenerative ai\b|\bgenai\b|\brag\b"),
    ("LangChain / LangGraph", r"\blangchain\b|\blanggraph\b"),
    ("NLP", r"\bnlp\b|natural language processing"),
    ("Data Engineering", r"\bdata engineering\b|\bspark\b|\bairflow\b|\bkafka\b"),
    ("Pandas", r"\bpandas\b"),
    ("NumPy", r"\bnumpy\b"),
    ("Power BI / Tableau", r"\bpower\s*bi\b|\btableau\b"),
    ("Playwright / Scraping", r"\bplaywright\b|\bselenium\b|\bweb scraping\b|\bpuppeteer\b"),
    ("Flutter / Dart", r"\bflutter\b|\bdart\b"),
    ("React Native", r"\breact native\b"),
    ("Swift / iOS", r"\bswift\b|\bios\b"),
    ("Kotlin / Android", r"\bkotlin\b|\bandroid\b"),
    ("Figma / UI/UX", r"\bfigma\b|\bui/ux\b|\bproduct design\b"),
    ("Product Management", r"\bproduct management\b|\bproduct manager\b"),
    ("Digital Marketing / SEO", r"\bseo\b|\bdigital marketing\b|\bgrowth marketing\b"),
    ("Sales / B2B Outbound", r"\bb2b sales\b|\bcold email\b|\blead generation\b|\bcrm\b|\bsalesforce\b|\bhubspot\b"),
]

_SECTION_HEADERS = (
    "experience",
    "work experience",
    "professional experience",
    "employment history",
    "work history",
    "career history",
    "education",
    "academic",
    "skills",
    "technical skills",
    "core competencies",
    "projects",
    "certifications",
    "summary",
    "profile",
    "achievements",
    "awards",
)

_DATE_TOKEN = (
    r"(?:"
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"[\s.,'-]*\d{2,4}"
    r"|"
    r"(?:0?[1-9]|1[0-2])[/-]\d{4}"
    r"|"
    r"(?:19|20)\d{2}"
    r")"
)
_END_TOKEN = rf"(?:present|current|now|till\s*date|ongoing|{_DATE_TOKEN})"
_RANGE_RE = re.compile(
    rf"(?P<start>{_DATE_TOKEN})\s*(?:-|–|—|to)\s*(?P<end>{_END_TOKEN})",
    re.IGNORECASE,
)
_EXPLICIT_EXP_RE = re.compile(
    r"(?:total\s+(?:work\s+)?experience\s*(?:of|:)?\s*|over\s+|with\s+)?"
    r"(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)\s*(?:of\s+)?(?:work\s+|professional\s+|industry\s+)?experience",
    re.IGNORECASE,
)


@dataclass
class ResumeProfile:
    filename: str
    skills: List[str]
    total_years: float
    total_months: int
    experience_display: str
    experience_level: str
    date_ranges: List[str] = field(default_factory=list)
    stated_years: Optional[float] = None
    role_hints: List[str] = field(default_factory=list)
    search_query: str = ""
    raw_char_count: int = 0
    raw_text: str = ""
    llm_summary: str = ""
    llm_search_queries: List[str] = field(default_factory=list)


def extract_pdf_text(pdf_bytes: bytes) -> str:
    if not pdf_bytes.startswith(b"%PDF-"):
        raise ValueError("Uploaded file is not a valid PDF document.")
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
    except Exception as exc:
        raise ValueError(f"Could not read PDF: {exc}") from exc

    pages_text: List[str] = []
    for page in reader.pages:
        try:
            txt = page.extract_text() or ""
        except Exception:
            txt = ""
        if txt.strip():
            pages_text.append(txt)

    full_text = "\n".join(pages_text).strip()
    if len(full_text) < 20:
        raise ValueError(
            "Could not extract readable text from this PDF (it may be a scanned image PDF)."
        )
    return full_text


def _split_sections(text: str) -> Dict[str, str]:
    sections: Dict[str, List[str]] = {"_preamble": []}
    current = "_preamble"
    for line in text.splitlines():
        clean = re.sub(r"[:|\-–—•]+$", "", line.strip()).strip().lower()
        if clean in _SECTION_HEADERS and len(line.strip()) <= 42:
            current = clean
            sections.setdefault(current, [])
            continue
        sections.setdefault(current, []).append(line)
    return {k: "\n".join(v) for k, v in sections.items()}


def _parse_month_year(token: str, now_dt: datetime, *, is_end: bool = False) -> Optional[int]:
    t = token.strip().lower()
    if t in {"present", "current", "now", "ongoing"} or "till" in t:
        return now_dt.year * 12 + now_dt.month

    m_slash = re.fullmatch(r"(0?[1-9]|1[0-2])[/-](\d{4})", t)
    if m_slash:
        month, year = int(m_slash.group(1)), int(m_slash.group(2))
        return year * 12 + month

    m_word = re.fullmatch(
        r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
        r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
        r"[\s.,'-]*(\d{2,4})",
        t,
    )
    if m_word:
        month = _MONTH_MAP[m_word.group(1)]
        yr_raw = m_word.group(2)
        year = int(yr_raw) if len(yr_raw) == 4 else (2000 + int(yr_raw))
        return year * 12 + month

    if re.fullmatch(r"(?:19|20)\d{2}", t):
        year = int(t)
        return year * 12 + (12 if is_end else 1)

    return None


def _extract_experience(text: str, sections: Dict[str, str]) -> Tuple[int, float, List[str], Optional[float]]:
    now_dt = datetime.now(timezone.utc)
    max_ym = now_dt.year * 12 + now_dt.month

    exp_blocks = [
        body
        for key, body in sections.items()
        if "experience" in key or "employment" in key or "history" in key
    ]
    target_text = "\n".join(exp_blocks).strip()
    if not target_text:
        # Exclude education/academic blocks so degree years aren't counted as work experience
        non_edu = [
            body
            for key, body in sections.items()
            if "education" not in key and "academic" not in key
        ]
        target_text = "\n".join(non_edu)

    intervals: List[Tuple[int, int]] = []
    range_labels: List[str] = []
    for match in _RANGE_RE.finditer(target_text):
        s_raw = match.group("start").strip()
        e_raw = match.group("end").strip()
        start_ym = _parse_month_year(s_raw, now_dt, is_end=False)
        end_ym = _parse_month_year(e_raw, now_dt, is_end=True)
        if start_ym is None or end_ym is None:
            continue
        end_ym = min(end_ym, max_ym)
        if end_ym < start_ym:
            continue
        span = (end_ym - start_ym) + 1
        if span > 45 * 12:
            continue
        intervals.append((start_ym, end_ym))
        range_labels.append(f"{s_raw} – {e_raw}")

    # Merge overlapping intervals so parallel jobs are never double-counted
    merged: List[Tuple[int, int]] = []
    for s, e in sorted(intervals):
        if not merged or s > merged[-1][1] + 1:
            merged.append((s, e))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))

    total_months = sum((e - s) + 1 for s, e in merged)

    stated_matches = [float(m.group(1)) for m in _EXPLICIT_EXP_RE.finditer(text)]
    stated_years = max(stated_matches) if stated_matches else None

    if total_months == 0 and stated_years is not None:
        total_months = int(round(stated_years * 12))

    total_years = round(total_months / 12.0, 1)
    return total_months, total_years, range_labels, stated_years


def _extract_skills(text: str, sections: Dict[str, str]) -> List[str]:
    found: List[str] = []
    seen_lower: set[str] = set()

    def _add(skill: str) -> None:
        clean = re.sub(r"\s+", " ", skill).strip(" •·|-:,.;()[]{}")
        if not clean or len(clean) < 2 or len(clean) > 36:
            return
        key = clean.lower()
        if key in seen_lower:
            return
        # Skip adding standalone sub-token if already represented in a canonical "A / B" skill
        if any(key in existing.split(" / ") or existing in key.split(" / ") for existing in seen_lower):
            return
        seen_lower.add(key)
        found.append(clean)

    # 1) Canonical skills matched across the resume
    for label, pattern in _CANONICAL_SKILLS:
        if re.search(pattern, text, re.IGNORECASE):
            _add(label)

    # 2) Explicit Skills section tokens (catch domain-specific tools not in canonical list)
    skill_blocks = [
        body
        for key, body in sections.items()
        if "skill" in key or "competenc" in key
    ]
    for block in skill_blocks:
        for line in block.splitlines():
            # Strip category prefixes like "Languages: Python, Go"
            if ":" in line:
                line = line.split(":", 1)[1]
            for part in re.split(r"[,|•·/]+", line):
                part_clean = part.strip()
                if 2 <= len(part_clean) <= 28 and not re.search(r"\d{4}", part_clean):
                    _add(part_clean)

    return found[:30]


def _extract_role_hints(text: str, skills: List[str]) -> List[str]:
    role_patterns = [
        ("Full Stack Developer", r"\bfull[\s-]*stack\b"),
        ("Backend Engineer", r"\bback[\s-]*end\b"),
        ("Frontend Engineer", r"\bfront[\s-]*end\b"),
        ("AI Engineer", r"\bai engineer\b|\bllm\b|\bgenerative ai\b|\bmachine learning\b"),
        ("Data Scientist", r"\bdata scientist\b"),
        ("Data Engineer", r"\bdata engineer\b"),
        ("Data Analyst", r"\bdata analyst\b"),
        ("DevOps Engineer", r"\bdevops\b|\bsite reliability\b|\bsre\b"),
        ("Software Engineer", r"\bsoftware engineer\b|\bsoftware developer\b"),
        ("Product Manager", r"\bproduct manager\b"),
        ("UI/UX Designer", r"\bui/ux\b|\bproduct designer\b"),
        ("Growth / Marketing", r"\bgrowth\b|\bmarketing\b"),
        ("Sales / SDR", r"\bsales\b|\bbusiness development\b|\bsdr\b"),
    ]
    hints = [label for label, pat in role_patterns if re.search(pat, text, re.IGNORECASE)]
    if not hints and skills:
        hints.append(f"{skills[0]} Developer")
    return hints[:3]


def _format_experience(months: int, years: float) -> Tuple[str, str]:
    if months <= 0:
        return "0 yrs (Entry-level / Fresher)", "Entry-level"
    yrs = months // 12
    rem = months % 12
    if yrs == 0:
        disp = f"{rem} mos"
    elif rem == 0:
        disp = f"{yrs} yr{'s' if yrs != 1 else ''}"
    else:
        disp = f"{yrs} yr{'s' if yrs != 1 else ''} {rem} mos"

    if years < 1.5:
        level = "Junior / Entry-level"
    elif years < 4.0:
        level = "Mid-level"
    elif years < 7.0:
        level = "Senior"
    else:
        level = "Lead / Staff"
    return disp, level


def parse_resume_pdf(pdf_bytes: bytes, filename: str) -> ResumeProfile:
    text = extract_pdf_text(pdf_bytes)
    sections = _split_sections(text)

    total_months, total_years, date_ranges, stated_years = _extract_experience(text, sections)
    skills = _extract_skills(text, sections)
    role_hints = _extract_role_hints(text, skills)
    exp_display, exp_level = _format_experience(total_months, total_years)

    # Build a clean search query combining primary role + top skills + experience level
    top_skills = [s.split(" / ")[0] for s in skills[:4]]
    parts = []
    if role_hints:
        parts.append(role_hints[0])
    parts.extend(top_skills)
    if total_years >= 1.5:
        parts.append(exp_level.split(" / ")[0])
    search_query = " ".join(dict.fromkeys(parts)) if parts else "Software Developer hiring"

    return ResumeProfile(
        filename=filename,
        skills=skills,
        total_years=total_years,
        total_months=total_months,
        experience_display=exp_display,
        experience_level=exp_level,
        date_ranges=date_ranges,
        stated_years=stated_years,
        role_hints=role_hints,
        search_query=search_query,
        raw_char_count=len(text),
        raw_text=text[:8000],
    )
