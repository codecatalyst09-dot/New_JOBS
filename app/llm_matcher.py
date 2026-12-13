"""LLM integration for deep resume understanding and strict good-fit job filtering."""

from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

import requests


def detect_llm_config() -> Optional[Dict[str, str]]:
    """Auto-detect configured LLM provider & API key from environment variables."""
    explicit_key = (os.environ.get("LLM_API_KEY") or "").strip()
    explicit_provider = (os.environ.get("LLM_PROVIDER") or "").strip().lower()
    explicit_model = (os.environ.get("LLM_MODEL") or "").strip()
    explicit_base = (os.environ.get("LLM_BASE_URL") or "").strip()

    gemini_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    openai_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    groq_key = (os.environ.get("GROQ_API_KEY") or "").strip()
    anthropic_key = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()

    if explicit_key:
        if not explicit_provider:
            if explicit_key.startswith("AIza"):
                explicit_provider = "gemini"
            elif explicit_key.startswith("gsk_"):
                explicit_provider = "groq"
            elif explicit_key.startswith("sk-ant-"):
                explicit_provider = "anthropic"
            else:
                explicit_provider = "openai"
        return {
            "provider": explicit_provider,
            "api_key": explicit_key,
            "model": explicit_model or _default_model(explicit_provider),
            "base_url": explicit_base or _default_base_url(explicit_provider),
        }

    if gemini_key:
        return {
            "provider": "gemini",
            "api_key": gemini_key,
            "model": explicit_model or _default_model("gemini"),
            "base_url": explicit_base or _default_base_url("gemini"),
        }
    if openai_key:
        return {
            "provider": "openai",
            "api_key": openai_key,
            "model": explicit_model or _default_model("openai"),
            "base_url": explicit_base or _default_base_url("openai"),
        }
    if groq_key:
        return {
            "provider": "groq",
            "api_key": groq_key,
            "model": explicit_model or _default_model("groq"),
            "base_url": explicit_base or _default_base_url("groq"),
        }
    if anthropic_key:
        return {
            "provider": "anthropic",
            "api_key": anthropic_key,
            "model": explicit_model or _default_model("anthropic"),
            "base_url": explicit_base or _default_base_url("anthropic"),
        }
    return None


def _default_model(provider: str) -> str:
    return {
        "gemini": "gemini-flash-latest",
        "openai": "gpt-4o-mini",
        "groq": "llama-3.3-70b-versatile",
        "anthropic": "claude-sonnet-4-5",
    }.get(provider, "gpt-4o-mini")


def _default_base_url(provider: str) -> str:
    return {
        "gemini": "https://generativelanguage.googleapis.com/v1beta",
        "openai": "https://api.openai.com/v1",
        "groq": "https://api.groq.com/openai/v1",
        "anthropic": "https://api.anthropic.com/v1",
    }.get(provider, "https://api.openai.com/v1")


def llm_enabled() -> bool:
    return detect_llm_config() is not None


def _call_llm_json(system_prompt: str, user_prompt: str, *, timeout: float = 35.0) -> Any:
    cfg = detect_llm_config()
    if not cfg:
        raise RuntimeError("No LLM API key configured.")

    provider = cfg["provider"]
    api_key = cfg["api_key"]
    model = cfg["model"]
    base_url = cfg["base_url"].rstrip("/")

    if provider == "gemini":
        url = f"{base_url}/models/{model}:generateContent?key={api_key}"
        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        resp = requests.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json", "Connection": "close"},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        text = (
            data.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
        )
        return _extract_json(text)

    if provider == "anthropic":
        url = f"{base_url}/messages"
        payload = {
            "model": model,
            "max_tokens": 3000,
            "temperature": 0.1,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        resp = requests.post(
            url,
            json=payload,
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
                "Connection": "close",
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        text = "".join(
            blk.get("text", "")
            for blk in data.get("content", [])
            if blk.get("type") == "text"
        )
        return _extract_json(text)

    # OpenAI / Groq / OpenAI-compatible
    url = f"{base_url}/chat/completions"
    payload = {
        "model": model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    resp = requests.post(
        url,
        json=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Connection": "close",
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    text = data["choices"][0]["message"]["content"]
    return _extract_json(text)


def _extract_json(text: str) -> Any:
    clean = (text or "").strip()
    if clean.startswith("```"):
        clean = re.sub(r"^```(?:json)?\s*", "", clean)
        clean = re.sub(r"\s*```$", "", clean)
    return json.loads(clean)


def enrich_resume_profile_with_llm(profile_dict: Dict[str, Any]) -> Dict[str, Any]:
    """Read the full resume text with an LLM to refine summary, target roles, and search queries."""
    raw_text = (profile_dict.get("raw_text") or "").strip()
    if not raw_text or not llm_enabled():
        return profile_dict

    system_prompt = (
        "You are an expert technical recruiter and career advisor. "
        "Read the candidate's full resume carefully and return valid JSON only."
    )
    user_prompt = (
        "Analyze this complete resume and return a JSON object with exactly these keys:\n"
        "- candidate_summary: 2 concise sentences summarizing their true seniority, core stack, projects, and domain strengths.\n"
        "- ideal_roles: array of 2-4 specific job titles they are genuinely qualified for right now.\n"
        "- core_skills: array of up to 15 most marketable skills from their resume.\n"
        "- search_queries: array of 3 concise job-board search strings (3-6 words each) optimized for finding fitting active jobs.\n\n"
        f"Deterministic experience calculated from dates: {profile_dict.get('experience_display')} "
        f"({profile_dict.get('total_years')} yrs, {profile_dict.get('experience_level')}).\n\n"
        f"FULL RESUME:\n{raw_text[:7000]}"
    )

    try:
        parsed = _call_llm_json(system_prompt, user_prompt, timeout=25.0)
        if not isinstance(parsed, dict):
            return profile_dict

        summary = str(parsed.get("candidate_summary") or "").strip()
        if summary:
            profile_dict["llm_summary"] = summary[:500]

        ideal_roles = [str(r).strip() for r in (parsed.get("ideal_roles") or []) if str(r).strip()]
        if ideal_roles:
            profile_dict["role_hints"] = ideal_roles[:4]

        core_skills = [str(s).strip() for s in (parsed.get("core_skills") or []) if str(s).strip()]
        if core_skills:
            # Merge LLM-discovered skills ahead of remaining deterministic skills
            merged = list(dict.fromkeys(core_skills + list(profile_dict.get("skills") or [])))
            profile_dict["skills"] = merged[:25]

        queries = [str(q).strip() for q in (parsed.get("search_queries") or []) if str(q).strip()]
        if queries:
            profile_dict["llm_search_queries"] = queries[:4]
            profile_dict["search_query"] = queries[0]
    except Exception:
        # Keep deterministic profile if LLM call fails transiently
        pass

    return profile_dict


def evaluate_jobs_with_llm(
    resume_profile: Dict[str, Any],
    jobs: List[Dict[str, Any]],
    *,
    min_keep_score: int = 55,
    max_candidates: int = 50,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Have the LLM read the full resume and decide which jobs are truly good fits and why.

    Returns (filtered_good_jobs, meta_dict).
    """
    cfg = detect_llm_config()
    if not cfg or not jobs:
        return jobs, {"used": False, "reason": "no_llm_key_or_empty"}

    raw_text = (resume_profile.get("raw_text") or "").strip()
    resume_context = raw_text[:6000] if raw_text else json.dumps(
        {
            "experience": resume_profile.get("experience_display"),
            "level": resume_profile.get("experience_level"),
            "roles": resume_profile.get("role_hints"),
            "skills": resume_profile.get("skills"),
        },
        ensure_ascii=False,
    )

    candidates = jobs[:max_candidates]
    batch_size = 25
    batches = [candidates[i : i + batch_size] for i in range(0, len(candidates), batch_size)]

    system_prompt = (
        "You are a strict, honest career coach evaluating job openings against a candidate's full resume. "
        "Decide carefully whether each job is genuinely a GOOD FIT for this candidate's real skills, "
        "projects, and total years of experience. Reject jobs that require far more years of experience "
        "(e.g., asking 4-8+ years for a 1-year candidate, or Staff/Principal/Lead/Director roles), "
        "reject unrelated tech stacks (e.g., PHP/SAP/Mainframe when candidate knows Python/AI/Node.js), "
        "and reject non-engineering/scam/irrelevant listings. Return valid JSON only."
    )

    decisions: Dict[int, Dict[str, Any]] = {}

    def _eval_batch(batch: List[Dict[str, Any]]) -> None:
        compact_jobs = [
            {
                "id": j.get("index"),
                "platform": j.get("platform_label") or j.get("platform"),
                "title": j.get("title"),
                "snippet": (j.get("snippet") or "")[:360],
                "url": j.get("url"),
            }
            for j in batch
        ]
        user_prompt = (
            f"CANDIDATE EXPERIENCE: {resume_profile.get('experience_display')} "
            f"({resume_profile.get('total_years')} yrs, {resume_profile.get('experience_level')})\n"
            f"CANDIDATE SUMMARY: {resume_profile.get('llm_summary') or ''}\n\n"
            f"FULL RESUME:\n{resume_context}\n\n"
            "Evaluate each job below and return a JSON object with key `evaluations` containing an array of objects, "
            "one per job:\n"
            '{"evaluations": [{"id": <int>, "is_good_fit": <bool>, "score": <int 0-100>, '
            '"reason": "<1 crisp sentence explaining why this job fits or why it does not fit>"}]}\n\n'
            f"JOBS TO EVALUATE:\n{json.dumps(compact_jobs, ensure_ascii=False)}"
        )
        res = _call_llm_json(system_prompt, user_prompt, timeout=35.0)
        rows = res.get("evaluations", []) if isinstance(res, dict) else (res if isinstance(res, list) else [])
        for row in rows:
            if not isinstance(row, dict) or row.get("id") is None:
                continue
            try:
                jid = int(row["id"])
            except (TypeError, ValueError):
                continue
            decisions[jid] = {
                "is_good_fit": bool(row.get("is_good_fit")),
                "score": max(0, min(100, int(row.get("score") or 0))),
                "reason": str(row.get("reason") or "").strip()[:260],
            }

    try:
        with ThreadPoolExecutor(max_workers=min(3, len(batches))) as pool:
            futs = [pool.submit(_eval_batch, b) for b in batches]
            for fut in as_completed(futs):
                fut.result()
    except Exception as exc:
        # Fallback cleanly if API call fails (quota / network / invalid key)
        return jobs, {"used": False, "provider": cfg["provider"], "error": str(exc)[:200]}

    if not decisions:
        return jobs, {"used": False, "provider": cfg["provider"], "error": "empty_llm_response"}

    good_jobs: List[Dict[str, Any]] = []
    rejected_count = 0
    for item in candidates:
        jid = int(item.get("index") or 0)
        verdict = decisions.get(jid)
        if not verdict:
            continue
        if verdict["is_good_fit"] and verdict["score"] >= min_keep_score:
            enriched = dict(item)
            enriched["match_score"] = verdict["score"]
            enriched["llm_verdict"] = "good_fit"
            enriched["llm_reason"] = verdict["reason"]
            good_jobs.append(enriched)
        else:
            rejected_count += 1

    good_jobs.sort(key=lambda x: int(x.get("match_score") or 0), reverse=True)
    for idx, item in enumerate(good_jobs, start=1):
        item["index"] = idx

    return good_jobs, {
        "used": True,
        "provider": cfg["provider"],
        "model": cfg["model"],
        "evaluated": len(candidates),
        "kept": len(good_jobs),
        "rejected": rejected_count,
    }
