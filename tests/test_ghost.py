"""
Reposts and ghost jobs. A real tracker on a temporary database; no network.

Guards the counting rules the labels rest on: a repost is a later DAY the
same role came back (so 300 same-week copies cannot read as 300 reposts),
same-day copies are a separate label, and nothing is shown or counted twice.
"""
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import backfill_reposts  # noqa: E402
import ghost  # noqa: E402
import main  # noqa: E402
import tracker as tracker_mod  # noqa: E402


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "jobs.db"
    monkeypatch.setattr(tracker_mod, "DB_PATH", path)
    monkeypatch.setattr(backfill_reposts, "DB_PATH", path)
    return path


def _job(jid, title="Data Engineer", company="Acme", **extra):
    return {"id": jid, "source": "workday", "company": company, "title": title,
            "location": "Atlanta, GA", "url": f"https://x/{jid}", "posted_at": "", **extra}


def _set_seen(path, job_id, when):
    c = sqlite3.connect(path)
    c.execute("UPDATE seen_jobs SET seen_at = ? WHERE job_id = ?", (when, job_id))
    c.commit()
    c.close()


def _row(t, job_id):
    return next(j for j in t.all_jobs() if j["job_id"] == job_id)


# ── tracker ───────────────────────────────────────────────────────────────

def test_a_repost_points_at_the_original_and_is_never_shown(db):
    t = tracker_mod.JobTracker()
    t.mark_seen(_job("a"))
    _set_seen(db, "a", "2026-10-01 09:00:00")
    assert t.original_for("Data Engineer", "acme") == "a"
    t.record_repost("a", _job("b"))
    assert [j["job_id"] for j in t.all_jobs()] == ["a"]          # the repost row is hidden
    assert _row(t, "a")["repost_count"] == 1                     # a later day
    t.record_repost("a", _job("b"))                              # same posting again: no double count
    assert _row(t, "a")["repost_count"] == 1
    t.close()


def test_same_day_copies_are_not_reposts(db):
    """One listing per city on one day is not a repost."""
    t = tracker_mod.JobTracker()
    t.mark_seen(_job("a"))
    for i in range(5):
        t.record_repost("a", _job(f"copy{i}"))                   # all today, same day as the original
    row = _row(t, "a")
    assert row["repost_count"] == 0 and row["same_day_copies"] == 5
    t.close()


def test_reposts_count_distinct_days_not_postings(db):
    t = tracker_mod.JobTracker()
    t.mark_seen(_job("a"))
    _set_seen(db, "a", "2026-09-01 09:00:00")
    for i, day in enumerate(["2026-09-05", "2026-09-05", "2026-09-05", "2026-09-12", "2026-09-20"]):
        t.record_repost("a", _job(f"r{i}"))
        _set_seen(db, f"r{i}", f"{day} 10:00:00")
    t.conn.execute(tracker_mod.RECOUNT_SQL.format(where="job_id = 'a'"))
    assert _row(t, "a")["repost_count"] == 3                     # 5 postings on 3 days
    t.close()


# ── the pipeline ──────────────────────────────────────────────────────────

def test_process_jobs_links_a_repost_and_notes_jobs_still_listed(db):
    t = tracker_mod.JobTracker()
    main.process_jobs([_job("a", description="2+ years")], t)
    _set_seen(db, "a", "2026-10-01 09:00:00")
    new = main.process_jobs([_job("a", description="2+ years"),          # same posting, still up
                             _job("b", description="2+ years")], t)      # same role, new id
    assert new == []
    row = _row(t, "a")
    assert row["repost_count"] == 1 and row["last_seen_at"]
    t.close()


def test_a_linkedin_reposted_card_counts_against_the_original_but_is_never_saved(db):
    t = tracker_mod.JobTracker()
    main.process_jobs([_job("a", description="1+ years")], t)
    _set_seen(db, "a", "2026-10-01 09:00:00")
    assert main.process_jobs([_job("li_9", reposted=True)], t) == []
    assert _row(t, "a")["repost_count"] == 1
    # with no original on file it is still not saved as new
    assert main.process_jobs([_job("li_8", title="Data Analyst", reposted=True)], t) == []
    assert "li_8" not in {j["job_id"] for j in t.all_jobs()}
    t.close()


# ── signals ───────────────────────────────────────────────────────────────

NOW = datetime(2026, 10, 27, 12, tzinfo=timezone.utc)


def _sig(**row):
    return ghost.signals({"seen_at": "2026-10-20 10:00:00", **row}, now=NOW)


def test_reposted_on_two_days_is_a_likely_ghost():
    s = _sig(repost_count=2)
    assert s["likely_ghost"] and s["labels"][0] == "Reposted on 2 days"


def test_one_repost_alone_is_only_a_note():
    s = _sig(repost_count=1)
    assert not s["likely_ghost"] and s["labels"] == ["Reposted"]


def test_open_a_long_time_and_still_listed_is_a_likely_ghost():
    s = _sig(posted_at="2026-08-01T00:00:00+00:00", last_seen_at="2026-10-26 08:00:00")
    assert s["likely_ghost"] and s["open_days"] == 86


def test_open_a_long_time_but_not_seen_lately_is_not_called_a_ghost():
    s = _sig(posted_at="2026-06-01T00:00:00+00:00", last_seen_at="2026-08-01 08:00:00")
    assert not s["likely_ghost"]            # it may simply have closed


def test_copies_are_shown_but_are_not_a_ghost_signal():
    s = _sig(same_day_copies=9)
    assert s["labels"] == ["Posted in 10 places"] and not s["likely_ghost"]


def test_a_new_job_has_no_labels():
    s = _sig(posted_at="2026-10-26T00:00:00+00:00")
    assert s["labels"] == [] and not s["likely_ghost"]


def test_likely_ghosts_rank_lower():
    import ranking
    base = {"title": "Data Scientist", "company": "Acme", "location": "Atlanta, GA", "source": "greenhouse"}
    assert ranking.match_score({**base, "likely_ghost": True}) == ranking.match_score(base) - 15


# ── history backfill ──────────────────────────────────────────────────────

@pytest.mark.parametrize("url, company, expected", [
    ("https://www.linkedin.com/jobs/view/data-analyst-bangkok-based-at-agoda-4410545146?position=5",
     "Agoda", "data-analyst-bangkok-based"),
    ("https://accenture.wd103.myworkdayjobs.com/en-US/AccentureCareers/job/Bhubaneswar/Data-Engineer_ATCI-5142158-S1909814-1",
     "Accenture", "data-engineer"),
    ("https://cvs.wd1.myworkdayjobs.com/en-US/CVS/job/NY---New-York/Lead-Director--Marketing-Strategy---Operations_R1055667-1",
     "CVS Health", "lead-director-marketing-strategy-operations"),
    ("https://www.linkedin.com/jobs/view/4410545146", "Agoda", ""),         # no title in the link
    ("https://boards.greenhouse.io/acme/jobs/123", "Acme", ""),
])
def test_titles_are_recovered_from_saved_links(url, company, expected):
    assert backfill_reposts.title_slug_from_url(url, company) == expected


def test_backfill_links_old_reposts_and_is_safe_to_rerun(db):
    t = tracker_mod.JobTracker()
    t.mark_seen({**_job("orig", title="Data Engineer", company="Accenture")})
    _set_seen(db, "orig", "2026-09-01 09:00:00")
    # an old-style repost: title overwritten, no pointer back, title only in the link
    t.mark_seen({**_job("old1", company="Accenture"), "title": "__repost__",
                 "url": "https://accenture.wd103.myworkdayjobs.com/en-US/A/job/Pune/Data-Engineer_X-1"})
    _set_seen(db, "old1", "2026-09-10 09:00:00")
    t.close()
    first = backfill_reposts.backfill(db)
    again = backfill_reposts.backfill(db)
    assert first["linked"] == 1 and again["linked"] == 0
    t = tracker_mod.JobTracker()
    assert _row(t, "orig")["repost_count"] == 1
    t.close()
