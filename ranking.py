"""
Match scoring for the dashboard: ranks jobs by fit for the profile in
search_profile.py (target titles, preferred locations, whether visa
sponsorship matters). Pure heuristics, no LLM, so it runs on every
/api/jobs response at zero cost.

Score range 0-100. Rough bands: 75+ strong, 55-74 decent, <55 weak.
"""
import re
from datetime import datetime, timezone

from config import (NEEDS_SPONSORSHIP, NOT_STAFFING, PREFERRED_LOCATIONS,
                    RANK_BONUS_WORDS, RANK_GOOD_TITLES, RANK_TOP_TITLES,
                    SEARCH_COUNTRY)

# Title tiers — what the role actually is
_TIER_A = [t.lower() for t in RANK_TOP_TITLES]
_TIER_B = [t.lower() for t in RANK_GOOD_TITLES]
_PREFERRED = [loc.lower() for loc in PREFERRED_LOCATIONS]
_COUNTRY = SEARCH_COUNTRY.lower()

# Junior-friendly markers (fits 2-3 yrs experience)
_JUNIOR = re.compile(r"\b(junior|associate|entry[- ]level|early career|"
                     r"graduate|new grad|university|campus|i{1,2})\b\.?$|"
                     r"\b(junior|associate|entry[- ]level|early career|"
                     r"graduate|new grad)\b", re.IGNORECASE)

# Title words that line up with the searcher's strongest experience
_GENAI = [w.lower() for w in RANK_BONUS_WORDS]

# Staffing-agency tells in company names — high-volume, low-conversion
_STAFFING = re.compile(
    r"staffing|recruit|consultan|talent|jobs via|jobright|dice\b|"
    r"infotech|softech|tek\s?(doors|systems|club)|hire|\bhr\b|"
    r"solutions? (inc|llc|group)|resourc|global source|placement",
    re.IGNORECASE,
)


# Direct employers whose names trip the staffing tells above ("Tata
# Consultancy Services"). NOT_STAFFING in search_profile.py.
_NOT_STAFFING = [c.lower() for c in NOT_STAFFING]


def is_staffing(company: str) -> bool:
    """True when the company name looks like a staffing agency."""
    company = company or ""
    if any(c in company.lower() for c in _NOT_STAFFING):
        return False
    return bool(_STAFFING.search(company))


def match_score(job: dict) -> int:
    title    = (job.get("title") or "").lower()
    company  = job.get("company") or ""
    location = (job.get("location") or "").lower()
    source   = (job.get("source") or "").lower()

    score = 50.0

    # Role fit
    if any(t in title for t in _TIER_A):
        score += 20
    elif any(t in title for t in _TIER_B):
        score += 14
    else:
        score -= 8   # matched only a weak keyword like bare "analytics"

    # Level fit
    if _JUNIOR.search(job.get("title") or ""):
        score += 8

    # GenAI/LLM alignment
    if any(g in title for g in _GENAI):
        score += 5

    # Company quality
    if is_staffing(company):
        score -= 22
    # Reposted again and again, or open for months: likely a ghost job
    if job.get("likely_ghost"):
        score -= 15
    if NEEDS_SPONSORSHIP and job.get("h1b_sponsor"):
        score += 12   # sponsorship track record is critical on a visa

    # Location: only for a profile that names preferred places. With none
    # (willing to relocate anywhere) location does not move the score.
    if _PREFERRED:
        if any(loc in location for loc in _PREFERRED):
            score += 6
        elif "remote" in location or location.strip() == _COUNTRY:
            score += 4

    # Direct-ATS sources are auto-applyable and less crowded than LinkedIn
    if source in ("greenhouse", "lever", "ashby"):
        score += 5

    # Freshness (seen_at is UTC "YYYY-MM-DD HH:MM:SS")
    try:
        seen = datetime.fromisoformat(job.get("seen_at", "")).replace(tzinfo=timezone.utc)
        age_h = (datetime.now(timezone.utc) - seen).total_seconds() / 3600
        if age_h <= 2:
            score += 8
        elif age_h <= 24:
            score += 4
    except Exception:
        pass

    return max(0, min(100, round(score)))
