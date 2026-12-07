"""
LinkedIn Jobs — undocumented guest API, no auth required.
Works for US job listings without logging in.

f_TPR is computed from the cutoff datetime (e.g. r7200 = last 2 hours).
Easy Apply filtering: LinkedIn's f_AL=true returns ONLY Easy Apply jobs.
We fetch that set per query and subtract from the full results so only
direct-apply jobs remain — no Selenium needed.
"""
import logging
import re
import time
from datetime import datetime, timezone

import requests

import jobmeta
from bs4 import BeautifulSoup
from config import IN_US, SEARCH_COUNTRY, SEARCH_TITLES, SOURCE_QUERIES

log = logging.getLogger(__name__)

_SESSION = requests.Session()
_SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
})

# LinkedIn serves the guest job cards from two interchangeable paths. Both
# returned identical results when last measured, but they have swapped the
# canonical one before, so try them in order and remember what worked.
_SEARCH_URLS = [
    "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search-results",
    "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search",
]
_SEARCH_URL = _SEARCH_URLS[0]      # kept for callers that import it directly

# Rate-limit handling. A 429 from LinkedIn comes with a JavaScript bot-check
# page, which means the IP is throttled. Every extra request extends the
# block, so: wait once, and if it is still 429, stop LinkedIn for this run.
_PACE_SECONDS = 2.5        # gap between any two LinkedIn requests
_BACKOFF_SECONDS = 45      # one wait after the first 429 of a run
_MAX_429 = 2               # 429s allowed before LinkedIn is skipped this run


class RateLimited(Exception):
    """LinkedIn throttled this IP; stop querying for the rest of the run."""


_state = {"n429": 0, "last": 0.0}


def _pace() -> None:
    gap = time.monotonic() - _state["last"]
    if gap < _PACE_SECONDS:
        time.sleep(_PACE_SECONDS - gap)
    _state["last"] = time.monotonic()


def _fetch(params: dict) -> requests.Response | None:
    """GET the guest search API, falling back across known endpoint paths.

    Raises RateLimited when LinkedIn keeps answering 429.
    """
    global _SEARCH_URL
    ordered = [_SEARCH_URL] + [u for u in _SEARCH_URLS if u != _SEARCH_URL]
    last_status = None
    for url in ordered:
        _pace()
        try:
            r = _SESSION.get(url, params=params, timeout=15)
        except Exception as e:
            log.debug(f"LinkedIn {url.rsplit('/', 1)[-1]}: {e}")
            continue
        if r.status_code == 200 and r.text.strip():
            if url != _SEARCH_URL:
                log.info(f"LinkedIn: switched endpoint to {url.rsplit('/', 1)[-1]}")
                _SEARCH_URL = url          # stick with the one that works
            return r
        last_status = r.status_code
        # On a 429, try the other path before waiting: measured Dec 2026, one
        # path answered 429 while the other returned jobs at the same moment.
    if last_status == 429:
        _state["n429"] += 1
        if _state["n429"] >= _MAX_429:
            raise RateLimited()
        log.warning(f"LinkedIn: HTTP 429 on every path, waiting {_BACKOFF_SECONDS}s once")
        time.sleep(_BACKOFF_SECONDS)
        return _fetch(params)
    log.warning(f"LinkedIn: all endpoints failed (last HTTP {last_status})")
    return None

# Searched terms come from SEARCH_TITLES in search_profile.py
_QUERIES = list(SOURCE_QUERIES.get("linkedin") or SEARCH_TITLES)


def _get_ids(params: dict) -> set:
    """Return job IDs from one page of LinkedIn search results."""
    r = _fetch(params)
    if r is None:
        return set()
    soup = BeautifulSoup(r.text, "html.parser")
    return {d["data-entity-urn"].split(":")[-1]
            for d in soup.find_all("div", {"data-entity-urn": True})
            if d["data-entity-urn"].split(":")[-1]}


def fetch_linkedin_jobs(cutoff: datetime, us_only: bool = True) -> list[dict]:
    jobs: list[dict] = []
    seen_ids: set = set()
    # The 429 count is per run. It used to carry over for the life of the
    # dashboard, so one throttled scan disabled LinkedIn until a restart.
    _state["n429"] = 0

    # Compute f_TPR from cutoff — LinkedIn filters server-side by seconds.
    # e.g. 2h lookback → r7200, 1h → r3600. Cap at 24h (r86400).
    now = datetime.now(timezone.utc)
    seconds = int((now - cutoff).total_seconds())
    seconds = max(3600, min(seconds, 86400))  # clamp 1h–24h
    f_tpr = f"r{seconds}"
    log.debug(f"LinkedIn f_TPR={f_tpr} ({seconds // 3600:.1f}h window)")

    for query in _QUERIES:
        try:
            base_params = {
                "keywords": query,
                "location": SEARCH_COUNTRY,
                "f_TPR":    f_tpr,
                "position": 1,
                "pageNum":  0,
            }
            # geoId is LinkedIn's id for the US and only narrows a US search.
            # Other countries work from the location string alone.
            if IN_US:
                base_params["geoId"] = "103644278"

            # Collect Easy Apply IDs for this query (both pages)
            easy_ids: set = set()
            for start in [0, 25]:
                easy_ids |= _get_ids({**base_params, "start": start, "f_AL": "true"})
                time.sleep(1.0)
            log.debug(f"LinkedIn '{query}': {len(easy_ids)} Easy Apply IDs to exclude")

            # Now fetch all jobs and skip Easy Apply ones
            for start in [0, 25]:
                resp = _fetch({**base_params, "start": start})
                if resp is None:
                    break

                soup = BeautifulSoup(resp.text, "html.parser")
                cards = soup.find_all("li")
                if not cards:
                    break

                for card in cards:
                    div = card.find("div", {"data-entity-urn": True})
                    if not div:
                        continue
                    jid = div.get("data-entity-urn", "").split(":")[-1]
                    if not jid or jid in seen_ids:
                        continue

                    # Skip Easy Apply jobs
                    if jid in easy_ids:
                        continue

                    # LinkedIn shows "Reposted X hours ago" on recycled
                    # postings. They are flagged rather than dropped here so
                    # process_jobs can count them against the original; they
                    # are still never saved as a new job.
                    time_check = card.find("time")
                    reposted = bool(time_check and "repost" in time_check.get_text(" ").lower())

                    seen_ids.add(jid)

                    title_el    = card.find("h3", class_="base-search-card__title")
                    company_el  = card.find("h4", class_="base-search-card__subtitle")
                    location_el = card.find("span", class_="job-search-card__location")
                    time_el     = card.find("time")

                    title    = title_el.get_text(strip=True)    if title_el    else ""
                    company  = company_el.get_text(strip=True)  if company_el  else ""
                    location = location_el.get_text(strip=True) if location_el else ""

                    if not title:
                        continue

                    # "5 hours ago" is exact to the hour; the datetime
                    # attribute is only the date, so two jobs 15 hours apart
                    # looked equally new.
                    posted_at = ""
                    if time_el:
                        when = jobmeta.age_to_datetime(time_el.get_text(strip=True))
                        if when:
                            posted_at = when.isoformat()
                        elif time_el.get("datetime"):
                            posted_at = time_el["datetime"]

                    salary_el = card.find("span", class_="job-search-card__salary-info")
                    jobs.append({
                        "id":        f"li_{jid}",
                        "source":    "LinkedIn",
                        "company":   company,
                        "title":     title,
                        "location":  location,
                        "url":       f"https://www.linkedin.com/jobs/view/{jid}",
                        "posted_at": posted_at,
                        "pay":       re.sub(r"\s+", " ", salary_el.get_text(" ", strip=True)) if salary_el else "",
                        "job_type":  jobmeta.job_type("", title),
                        "workplace": jobmeta.workplace("", title, location),
                        "reposted":  reposted,
                    })

                time.sleep(1.2)

        except RateLimited:
            # Stop here and keep what this run already found. Caught per query
            # before, so every remaining query failed the same way, silently.
            log.warning(f"LinkedIn: rate limited, stopping after {len(jobs)} jobs "
                        f"(query {_QUERIES.index(query) + 1} of {len(_QUERIES)})")
            break
        except Exception as e:
            log.warning(f"LinkedIn query='{query}': {e}")

    # NOTE: an earlier version dropped jobs whose ID sat far below the batch
    # maximum, on the theory that LinkedIn re-dates reposts but keeps the old
    # ID. Measurement killed that idea: inside a single f_TPR=r3600 window the
    # ID span is ~82M, and a posting LinkedIn labelled "Just now" was 82M below
    # the batch max. IDs are not tightly monotonic with time, so any absolute
    # gap threshold sits in the noise and silently deletes brand-new jobs.
    #
    # Repost handling now relies only on sound signals:
    #   1. the "Reposted ..." marker in the card's <time>, handled above
    #   2. tracker.seen_by_title_company(), which catches a recycled posting
    #      the moment the same title+company reappears under a new ID
    log.info(f"LinkedIn: {len(jobs)} direct-apply jobs")
    return jobs
