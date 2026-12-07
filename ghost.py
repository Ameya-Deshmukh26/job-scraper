"""
Repost and ghost-job signals.

A ghost job is a posting that stays up, or keeps coming back, without the
role really being filled: kept open to collect resumes, or re-posted to look
active. Nothing in a posting says so outright, so this reports what the
scans have observed and calls a job a likely ghost only on strong evidence:

    reposted     the same company and title came back under a new ID on a
                 LATER day (tracker.RECOUNT_SQL counts distinct days, so a
                 burst of copies on one day counts once)
    copies       extra copies on the original's own day, usually one listing
                 per city or state: shown, but not a ghost signal
    open N days  from when it was posted (or first seen) to the last scan
                 that still listed it

    likely ghost   reposted 2+ times
                   or open 45+ days and still listed in the last week
                   or reposted once and open 30+ days
"""
from __future__ import annotations

from datetime import datetime, timezone

REPOSTS_GHOST = 2        # this many reposts alone is a likely ghost
OPEN_DAYS_GHOST = 45     # open this long and still listed
OPEN_DAYS_NOTE = 30      # worth noting; a ghost if also reposted
STILL_LISTED_DAYS = 7    # "still listed" means seen in a scan this recently


def _when(value) -> datetime | None:
    if not value:
        return None
    s = str(value).strip().replace("Z", "+00:00")
    if " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)        # SQLite CURRENT_TIMESTAMP is UTC "YYYY-MM-DD HH:MM:SS"
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        try:
            d = datetime.fromisoformat(s[:10])
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def signals(job: dict, now: datetime | None = None) -> dict:
    """
    {"reposts": n, "open_days": n or None, "likely_ghost": bool, "labels": [...]}
    for a saved job row (needs repost_count, posted_at, seen_at, last_seen_at).
    """
    now = now or datetime.now(timezone.utc)
    reposts = int(job.get("repost_count") or 0)

    first = _when(job.get("posted_at")) or _when(job.get("seen_at"))
    last_seen = _when(job.get("last_seen_at")) or _when(job.get("last_reposted_at")) or _when(job.get("seen_at"))
    open_days = None
    if first and last_seen and last_seen >= first:
        open_days = (last_seen - first).days
    still_listed = bool(last_seen and (now - last_seen).days <= STILL_LISTED_DAYS)

    copies = int(job.get("same_day_copies") or 0)
    labels = []
    if reposts:
        labels.append(f"Reposted on {reposts} days" if reposts > 1 else "Reposted")
    if copies >= 2:
        labels.append(f"Posted in {copies + 1} places")
    if open_days is not None and open_days >= OPEN_DAYS_NOTE:
        labels.append(f"Open {open_days} days")

    likely = (reposts >= REPOSTS_GHOST
              or (open_days is not None and open_days >= OPEN_DAYS_GHOST and still_listed)
              or (reposts >= 1 and open_days is not None and open_days >= OPEN_DAYS_NOTE))
    return {"reposts": reposts, "copies": copies, "open_days": open_days,
            "likely_ghost": likely, "labels": labels}
