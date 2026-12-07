"""
Link old repost records to the job they repeat, and recount reposts.

Before repost tracking, a repost was saved with its title overwritten as
"__repost__" and no pointer back, so the history could not be counted. For
LinkedIn and Workday the title is still inside the saved link:

    linkedin.com/jobs/view/data-analyst-bangkok-based-at-agoda-4410545146
    ...myworkdayjobs.com/en-US/<board>/job/<city>/Data-Engineer_ATCI-5142158

so each such record is matched to the earliest saved job from the same
company whose title gives the same slug. Safe to re-run: it only fills
missing links, then recounts every job from the links.

    python backfill_reposts.py
"""
from __future__ import annotations

import re
import sqlite3
from urllib.parse import unquote, urlparse

from tracker import DB_PATH, RECOUNT_SQL, JobTracker


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def title_slug_from_url(url: str, company: str) -> str:
    """The title, as a slug, from a LinkedIn or Workday link. "" if it has none."""
    path = unquote(urlparse(url or "").path)
    m = re.search(r"/jobs/view/([^/?]+)-\d{6,}/?$", path)            # LinkedIn
    if m:
        s = m.group(1)
        co = slug(company)
        if co and s.endswith("-at-" + co):
            return s[: -len("-at-" + co)]
        return s.rsplit("-at-", 1)[0] if "-at-" in s else ""
    m = re.search(r"/job/[^/]+/([^/?]+)$", path)                     # Workday
    if m:
        return slug(m.group(1).rsplit("_", 1)[0])
    return ""


def backfill(db_path=DB_PATH) -> dict:
    JobTracker().close()                       # make sure the new columns exist
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row

    originals: dict[tuple[str, str], str] = {}
    for r in c.execute("SELECT job_id, company, title FROM seen_jobs "
                       "WHERE title != '__repost__' ORDER BY seen_at"):
        originals.setdefault((slug(r["company"]), slug(r["title"])), r["job_id"])

    linked = unmatched = no_title = 0
    for r in c.execute("SELECT job_id, company, url FROM seen_jobs "
                       "WHERE title = '__repost__' AND repost_of IS NULL").fetchall():
        t = title_slug_from_url(r["url"], r["company"])
        if not t:
            no_title += 1
            continue
        orig = originals.get((slug(r["company"]), t))
        if orig:
            c.execute("UPDATE seen_jobs SET repost_of = ? WHERE job_id = ?", (orig, r["job_id"]))
            linked += 1
        else:
            unmatched += 1

    # Recount from the links, with the same rule live counting uses
    c.execute(RECOUNT_SQL.format(where="title != '__repost__'"))
    c.commit()
    reposted = c.execute("SELECT count(*) FROM seen_jobs WHERE repost_count > 0").fetchone()[0]
    c.close()
    return {"linked": linked, "no title in link": no_title, "no original found": unmatched,
            "jobs with reposts": reposted}


if __name__ == "__main__":
    print(backfill())
