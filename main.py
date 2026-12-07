"""
Job Scraper: LinkedIn, Indeed, Google Jobs, Hacker News, and direct
company portals (Greenhouse, Lever, Ashby, Workday, Goldman, Deloitte, FAANG).

Usage
-----
  python main.py                  # one-shot, last 1 hour
  python main.py --hours 24       # catch-up scan
  python main.py --loop           # continuous every 15 min
  python main.py --loop --interval 10
  python main.py --history        # print last 50 seen jobs
"""

import argparse
import logging
import re
import time
from datetime import datetime, timedelta, timezone

from config import (
    ASHBY_COMPANIES,
    ENABLE_AUTO_APPLY,
    ENABLE_LINKEDIN,
    BLOCKED_COMPANIES,
    EXCLUDE_LEVELS,
    EXCLUDE_SENIOR,
    GREENHOUSE_COMPANIES,
    KEYWORDS,
    LEVER_COMPANIES,
    LOCATION_FILTER,
    LOOKBACK_HOURS,
    MAX_YEARS_REQUIRED,
    OVERNIGHT_LOOKBACK_HRS,
    OVERNIGHT_POLL_HOURS,
    POLL_INTERVAL_MINUTES,
    US_ONLY,
    WORKDAY_COMPANIES,
)
import jobmeta
from experience import required_years
from experience import too_senior as _too_senior
from notifier import notify
from sources.ashby import fetch_ashby_jobs
from sources.greenhouse import fetch_greenhouse_jobs
from sources.lever import fetch_lever_jobs
from sources.linkedin import fetch_linkedin_jobs
from sources.goldman_sachs import fetch_goldman_sachs_jobs
from sources.deloitte import fetch_deloitte_jobs
from sources.faang import fetch_faang_jobs
from sources.indeed import fetch_indeed_jobs
from sources.google_jobs import fetch_google_jobs
from sources.ziprecruiter import fetch_ziprecruiter_jobs
from sources.hackernews import fetch_hackernews_jobs
from sources.staffing import fetch_staffing_jobs
from sources.workday import fetch_workday_jobs
from tracker import JobTracker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.FileHandler("job_scraper.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)

# ── Location words that indicate non-US jobs ───────────────────────────────
_NON_US = [
    # South Asia
    "india", "bangalore", "bengaluru", "mumbai", "pune", "hyderabad",
    "delhi", "chennai", "kolkata", "noida", "gurugram", "gurgaon",
    "pakistan", "karachi", "lahore", "islamabad",
    "bangladesh", "dhaka",
    "sri lanka",
    # Europe
    "united kingdom", " uk,", "(uk)", "london", "manchester", "edinburgh",
    "germany", "berlin", "munich", "frankfurt", "hamburg",
    "france", "paris", "lyon",
    "netherlands", "amsterdam",
    "ireland", "dublin",
    "spain", "madrid", "barcelona",
    "italy", "milan", "rome",
    "sweden", "stockholm",
    "switzerland", "zurich", "geneva",
    "denmark", "copenhagen",
    "finland", "helsinki",
    "norway", "oslo",
    "belgium", "brussels",
    "austria", "vienna",
    "portugal", "lisbon",
    "poland", "warsaw", "krakow",
    "czech republic", "prague",
    "romania", "bucharest",
    "hungary", "budapest",
    "ukraine", "kyiv",
    "russia", "moscow",
    "greece", "athens",
    "turkey", "istanbul",
    # Canada
    "canada", "toronto", "vancouver", "ottawa", "montreal", "calgary",
    # Australia / NZ / Pacific
    "australia", "sydney", "melbourne", "brisbane",
    "new zealand", "auckland",
    # East Asia
    "china", "beijing", "shanghai", "shenzhen", "guangzhou", "hangzhou",
    "japan", "tokyo", "osaka",
    "south korea", "seoul",
    "taiwan", "taipei",
    "hong kong",
    # Southeast Asia
    "singapore",
    "thailand", "bangkok",
    "vietnam", "hanoi", "ho chi minh",
    "philippines", "manila",
    "malaysia", "kuala lumpur",
    "indonesia", "jakarta",
    # Middle East
    "israel", "tel aviv",
    "saudi arabia", "riyadh",
    "uae", "dubai", "abu dhabi",
    # Latin America
    "brazil", "são paulo", "sao paulo", "rio de janeiro",
    "mexico", "mexico city", "monterrey", "guadalajara",
    "argentina", "buenos aires",
    "colombia", "bogota",
    "chile", "santiago",
    # Africa
    "south africa", "johannesburg", "cape town",
    "nigeria", "lagos",
    "kenya", "nairobi",
    "egypt", "cairo",
]

# ── Filters ────────────────────────────────────────────────────────────────

def _is_us(location: str) -> bool:
    """Return False if location clearly points outside the US."""
    loc = location.lower()
    for marker in _NON_US:
        if marker in loc:
            return False
    return True


def _matches_keyword(title: str) -> bool:
    t = title.lower()
    return any(kw in t for kw in KEYWORDS)


def _phrase_re(phrases: list[str]) -> re.Pattern | None:
    """
    Match any phrase as a whole word or words, ignoring case.

    Plain substring checks missed "Staff, Data Scientist" (the list said
    "staff " with a space), "VP Fraud..." (" vp" needed a leading space) and
    "Lead Machine Learning Engineer" ("lead ml" / "lead data" only), and a
    substring "staff" would also hit "Staffing". Letters or digits may not
    touch either end, so punctuation around a phrase no longer matters.
    """
    parts = sorted({p.strip().lower() for p in phrases if p.strip()}, key=len, reverse=True)
    if not parts:
        return None
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(map(re.escape, parts)) + r")(?![a-z0-9])")


_LEVEL_RE = _phrase_re(EXCLUDE_LEVELS)
_SENIOR_RE = _phrase_re(["senior", "sr"])
_BLOCKED = [c.strip().lower() for c in BLOCKED_COMPANIES if c.strip()]


def _is_right_level(title: str) -> bool:
    """Return False if the title names a level in EXCLUDE_LEVELS, or Senior/Sr."""
    t = (title or "").lower()
    if _LEVEL_RE and _LEVEL_RE.search(t):
        return False
    if EXCLUDE_SENIOR and _SENIOR_RE.search(t):
        return False
    return True


def _is_blocked(company: str) -> bool:
    """True for employers in BLOCKED_COMPANIES (mass-posting training mills and the like)."""
    c = (company or "").lower()
    return any(b in c for b in _BLOCKED)


def _matches_location(location: str) -> bool:
    if US_ONLY and not _is_us(location):
        return False
    if not LOCATION_FILTER:
        return True
    loc = location.lower()
    return any(f in loc for f in LOCATION_FILTER)


# ── JD experience check ────────────────────────────────────────────────────
# The rule lives in experience.py: any number next to "years" is a
# requirement, ranges count by their lower bound, a choice of paths by the
# easiest, and preferred / nice-to-have mentions do not count.


def too_senior(jd: str, max_years: int | None = None) -> str | None:
    """The sentence asking for max_years or more (default MAX_YEARS_REQUIRED), or None."""
    return _too_senior(jd, MAX_YEARS_REQUIRED if max_years is None else max_years)


def _enrich_and_check(job: dict) -> tuple[bool, str]:
    """
    Fill in what the source's per-job call provides (description, real
    posting date, workplace), then check the years requirement.

    The description comes from the source whenever it sent one (Lever,
    Amazon, Google Jobs, Hacker News) or has a per-job JSON call for it
    (Greenhouse, Ashby, Workday). Only the rest fall back to fetching the
    job's web page, which returns nothing for sites that need a browser; a
    job whose description cannot be read passes, as before.

    Returns (keep, reason). Mutates job.
    """
    detail = job.pop("_detail", None)
    if detail:
        try:
            for key, value in (detail() or {}).items():
                if value:
                    job[key] = value
        except Exception as e:
            log.debug(f"detail fetch failed for {job.get('url')}: {e}")

    text = job.get("description") or ""
    if not text:
        try:
            from tailoring.jd_fetcher import fetch_jd
            text = fetch_jd(job["url"])
        except Exception:
            text = ""
        if text.startswith("[Could not"):
            text = ""
    if not text:
        return True, ""
    # A type or workplace the listing did not give may be a labelled line
    # in the description ("Employment type: Contract" on LinkedIn)
    if not job.get("job_type") or not job.get("workplace"):
        typ, place = jobmeta.labels_from_text(text)
        job["job_type"] = job.get("job_type") or typ
        job["workplace"] = job.get("workplace") or place
    need, evidence = required_years(text)
    if need is not None and need >= MAX_YEARS_REQUIRED:
        log.debug(f"JD filter: needs {need} years ({evidence!r}) - {job.get('url')}")
        return False, f"requires {need}+ years experience: {evidence}"
    return True, ""


# ── Core scan ──────────────────────────────────────────────────────────────

# Source groups so the dashboard can scan a subset (e.g. only portals)
PORTAL_SOURCE_NAMES = {"greenhouse", "lever", "ashby", "workday",
                       "goldman_sachs", "deloitte", "faang"}

# Sources that cost real money per run (Firecrawl credits). Never included in
# a broad scan - they only run when named explicitly via `only=`.
PAID_SOURCE_NAMES = {"indeed", "google_jobs", "ziprecruiter"}

# How each source fetches. Bucketing by access method shows at a glance which
# kind of access is costing the time, rather than a single opaque total.
SOURCE_METHOD = {
    "greenhouse":    "REST API",
    "lever":         "REST API",
    "faang":         "REST API",
    "staffing":      "REST API",
    "ashby":         "GraphQL",
    "workday":       "POST JSON",
    "goldman_sachs": "GraphQL",
    "linkedin":      "Guest API + HTML",
    "hackernews":    "Algolia API",
    "deloitte":      "HTML scrape",
    "indeed":        "Browser (Firecrawl, paid)",
    "google_jobs":   "SerpApi (paid)",
    "ziprecruiter":  "Firecrawl raw HTML (paid)",
}


def fetch_all_sources(cutoff: datetime, only: set | None = None,
                      stats: dict | None = None) -> tuple[list[dict], dict]:
    """
    Fetch every enabled source in parallel.
    `only` limits the run to a subset of source names (see PORTAL_SOURCE_NAMES).

    Pass `stats` (a dict) to receive per-source detail:
        {source: {jobs, seconds, tasks, method, errors}}
    `seconds` is fetch time summed over that source's tasks, not wall clock -
    greenhouse alone fans out to one task per company and they run
    concurrently. Summed time is what identifies the expensive source; wall
    time would just report the pool size. `tasks` makes the difference visible.

    Returns (jobs, per-source raw counts).
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    def want(name: str) -> bool:
        if name in PAID_SOURCE_NAMES:
            return only is not None and name in only   # explicit opt-in only
        return only is None or name in only

    tasks: list[tuple[str, callable]] = []
    if want("greenhouse"):
        tasks += [("greenhouse", lambda c=c: fetch_greenhouse_jobs(c, cutoff))
                  for c in GREENHOUSE_COMPANIES]
    if want("lever"):
        tasks += [("lever", lambda c=c: fetch_lever_jobs(c, cutoff))
                  for c in LEVER_COMPANIES]
    if want("ashby"):
        tasks += [("ashby", lambda c=c: fetch_ashby_jobs(c, cutoff))
                  for c in ASHBY_COMPANIES]
    if want("linkedin") and ENABLE_LINKEDIN:
        tasks.append(("linkedin", lambda: fetch_linkedin_jobs(cutoff, us_only=US_ONLY)))
    if want("hackernews"):
        tasks.append(("hackernews", lambda: fetch_hackernews_jobs(cutoff)))
    if want("staffing"):
        tasks.append(("staffing", lambda: fetch_staffing_jobs(cutoff)))
    if want("workday") and WORKDAY_COMPANIES:
        # One task per company — the fetcher is slow (5 keywords × 3 pages each),
        # so running the 30 boards concurrently is a huge win
        tasks += [("workday", lambda c=c: fetch_workday_jobs([c], cutoff))
                  for c in WORKDAY_COMPANIES]
    if want("goldman_sachs"):
        tasks.append(("goldman_sachs", lambda: fetch_goldman_sachs_jobs(cutoff)))
    if want("deloitte"):
        tasks.append(("deloitte", lambda: fetch_deloitte_jobs(cutoff)))
    if want("faang"):
        tasks.append(("faang", lambda: fetch_faang_jobs(cutoff)))
    if want("indeed"):
        tasks.append(("indeed", lambda: fetch_indeed_jobs(cutoff)))
    if want("google_jobs"):
        tasks.append(("google_jobs", lambda: fetch_google_jobs(cutoff)))
    if want("ziprecruiter"):
        tasks.append(("ziprecruiter", lambda: fetch_ziprecruiter_jobs(cutoff)))

    def timed(name, fn):
        """Wrap a fetch so each source reports its own wall time."""
        def run():
            t0 = time.perf_counter()
            try:
                return name, fn(), time.perf_counter() - t0, None
            except Exception as e:
                return name, [], time.perf_counter() - t0, e
        return run

    jobs: list[dict] = []
    counts: dict[str, int] = {}
    timings: dict[str, float] = {}
    errors: dict[str, int] = {}
    task_counts: dict[str, int] = {}
    for name, _ in tasks:
        task_counts[name] = task_counts.get(name, 0) + 1

    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = [pool.submit(timed(name, fn)) for name, fn in tasks]
        for fut in as_completed(futures):
            name, result, secs, err = fut.result()
            counts[name] = counts.get(name, 0) + len(result)
            timings[name] = timings.get(name, 0.0) + secs
            if err is not None:
                errors[name] = errors.get(name, 0) + 1
                log.debug(f"{name}: {err}")
            else:
                jobs.extend(result)

    detail = {
        name: {
            "jobs":    counts.get(name, 0),
            "seconds": round(timings.get(name, 0.0), 1),
            "tasks":   task_counts.get(name, 0),
            "method":  SOURCE_METHOD.get(name, "unknown"),
            "errors":  errors.get(name, 0),
        }
        for name in counts
    }
    if stats is not None:
        stats.clear()
        stats.update(detail)
    for name, st in sorted(detail.items(), key=lambda kv: -kv[1]["seconds"]):
        log.info(f"  {name:<14} {st['seconds']:>6.1f}s  {st['jobs']:>5} jobs  "
                 f"{st['tasks']:>3} req  [{st['method']}]"
                 + (f"  {st['errors']} errors" if st["errors"] else ""))

    return jobs, counts


def process_jobs(jobs: list[dict], tracker: JobTracker, jd_check: bool = True) -> list[dict]:
    """
    Filter, dedupe, JD-check (in parallel), and persist a batch of fetched jobs.
    Returns the list of genuinely new jobs. Tracker is only touched from the
    calling thread (SQLite connections are not thread-safe).
    """
    from concurrent.futures import ThreadPoolExecutor

    # Phase 1 — cheap filters + dedupe against DB and within the batch
    candidates: list[dict] = []
    batch_keys: set = set()
    still_listed: list[str] = []
    for job in jobs:
        if not _matches_keyword(job["title"]):
            continue
        if not _is_right_level(job["title"]):
            continue
        if _is_blocked(job["company"]):
            continue
        if not _matches_location(job["location"]):
            continue
        key = (job["title"].strip().lower(), job["company"].strip().lower())
        if job["id"] in batch_keys or key in batch_keys:
            continue
        if tracker.seen(job["id"]):
            still_listed.append(job["id"])      # same posting, still up
            continue
        original = tracker.original_for(job["title"], job["company"])
        if original:
            tracker.record_repost(original, job)  # same role, new posting: a repost
            continue
        if job.get("reposted"):
            # LinkedIn marks it "Reposted" but the first posting is not in the
            # database: still not saved as new, as before
            continue
        batch_keys.add(job["id"])
        batch_keys.add(key)
        candidates.append(job)

    tracker.touch_seen(still_listed)

    # Phase 2 — per-job details and the years check, parallel. Only new
    # jobs that passed the cheap filters get here, so per-job calls stay few.
    if jd_check and candidates:
        with ThreadPoolExecutor(max_workers=8) as pool:
            checked = list(pool.map(_enrich_and_check, candidates))
    else:
        for job in candidates:
            job.pop("_detail", None)
        checked = [(True, "")] * len(candidates)

    # Phase 3 — persist. A job whose description asks for too many years is
    # still saved, so it is never fetched and checked again, but flagged the
    # same way audit_experience.py flags one. The dashboard hides flagged jobs
    # unless "Show N+ yr roles" is ticked; before this they were saved
    # unflagged and shown like any other job.
    new_jobs: list[dict] = []
    for job, (ok, reason) in zip(candidates, checked):
        tracker.mark_seen(job)
        if ok:
            new_jobs.append(job)
        else:
            tracker.mark_needs_review(job["id"], reason)
    return new_jobs


def run_once(tracker: JobTracker, lookback_hours: float) -> list[dict]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)

    t0 = time.time()
    jobs, counts = fetch_all_sources(cutoff)
    log.info(f"  Fetched {len(jobs)} raw jobs from {len(counts)} sources "
             f"in {time.time() - t0:.1f}s")

    new_jobs = process_jobs(jobs, tracker)

    if new_jobs:
        log.info(f"  {len(new_jobs)} new job(s) found:")
        for job in new_jobs:
            log.info(
                f"  [{job['source']:12s}] {job['company']} — "
                f"{job['title']} | {job['location']}"
            )
            log.info(f"  {'':14s}{job['url']}")
            notify(job)
    else:
        log.info("  No new matching jobs.")

    return new_jobs


# ── Entry point ────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Job board scraper")
    parser.add_argument("--hours", type=float, default=LOOKBACK_HOURS)
    parser.add_argument("--loop",  action="store_true")
    parser.add_argument("--interval", type=int, default=POLL_INTERVAL_MINUTES)
    parser.add_argument("--history",  action="store_true")
    parser.add_argument("--overnight", action="store_true",
                        help="Overnight mode: scan every 2h, auto-apply to GH+Lever")
    args = parser.parse_args()

    tracker = JobTracker()

    if args.history:
        rows = tracker.recent(50)
        if not rows:
            print("No jobs tracked yet.")
        for r in rows:
            print(f"{r['seen_at'][:16]}  {r['company']:20s}  {r['title']}")
            print(f"                       {r['url']}")
        tracker.close()
        return

    # boards + the always-on feed sources (LinkedIn, Hacker News)
    extra = (1 if ENABLE_LINKEDIN else 0) + 1
    sources = (len(GREENHOUSE_COMPANIES) + len(LEVER_COMPANIES)
               + len(ASHBY_COMPANIES) + len(WORKDAY_COMPANIES) + extra)

    if args.overnight:
        from autoapply.runner import run_auto_apply
        log.info(
            f"OVERNIGHT MODE | scan every {OVERNIGHT_POLL_HOURS}h | "
            f"lookback {OVERNIGHT_LOOKBACK_HRS}h | auto-apply={ENABLE_AUTO_APPLY}"
        )
        while True:
            log.info("── Overnight scan ────────────────────────────────────")
            new_jobs = run_once(tracker, OVERNIGHT_LOOKBACK_HRS)
            if ENABLE_AUTO_APPLY and new_jobs:
                result = run_auto_apply(new_jobs, tracker)
                log.info(
                    f"  Auto-apply: {result['succeeded']} succeeded, "
                    f"{result['failed']} failed of {result['attempted']} attempted"
                )
            log.info(f"  Sleeping {OVERNIGHT_POLL_HOURS}h until next scan...")
            time.sleep(OVERNIGHT_POLL_HOURS * 3600)

    elif args.loop:
        log.info(f"Loop | {args.interval} min | {sources} sources | US_ONLY={US_ONLY}")
        while True:
            log.info("── Scanning ──────────────────────────────────────────")
            run_once(tracker, args.hours)
            log.info(f"Sleeping {args.interval} min...")
            time.sleep(args.interval * 60)
    else:
        log.info(f"One-shot | {args.hours}h lookback | {sources} sources | US_ONLY={US_ONLY}")
        run_once(tracker, args.hours)
        tracker.close()


if __name__ == "__main__":
    main()
