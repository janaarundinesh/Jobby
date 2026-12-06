"""Jobby — The dashboard keeper: tidy the list and say what needs you today.

Once a day it opens the link of each job you saved but have not applied to yet
(no AI, a plain request), and moves a job to the Trash when its posting is
clearly gone: the page answers 404 or 410, or says the job is no longer
available, or its apply-by date has passed. A link that merely fails to load is
left alone. A job is looked at again a week later at the earliest.

`digest()` is the summary the Overview shows: new jobs found today, strong fits
and drafts waiting for you, and saved jobs closing within three days.
"""

import base64
import re
from datetime import date, datetime, timedelta, timezone

from extract import ExtractionError, fetch_page
from jobby.agents import log_activity
from jobby.applications import list_applications, soft_delete_application
from jobby.crew import list_queue
from jobby.db import connect
from jobby import scout


CHECK_EVERY_DAYS = 7
MAX_CHECKS = 40

GONE = re.compile(
    r"(no longer (available|accepting|active|online)|position has been filled|job has expired|"
    r"posting (has )?expired|this job is closed|job (is )?not found|"
    r"nicht mehr (verfügbar|verfuegbar|aktiv|online)|stelle (ist )?(bereits )?besetzt|"
    r"stellenangebot (wurde )?nicht gefunden|anzeige ist abgelaufen)",
    re.I,
)


def _recently_checked(db_path, app_ids, since):
    if not app_ids:
        return set()
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT DISTINCT application_id FROM job_activity WHERE actor = 'keeper'"
            " AND action = 'checked the link' AND created_at >= ? AND application_id IN (%s)"
            % ",".join("?" * len(app_ids)),
            [since] + list(app_ids),
        ).fetchall()
    finally:
        conn.close()
    return {row["application_id"] for row in rows}


def posting_status(job, fetch_html=fetch_page, fetch_json=scout.fetch_json):
    """'gone', 'open' or 'unknown' for a job's link."""
    url = (job.get("job_url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return "unknown"
    if url.startswith(scout.BA_PUBLIC):
        ref = url[len(scout.BA_PUBLIC):].split("?")[0].strip("/")
        code = base64.b64encode(ref.encode("utf-8")).decode("ascii")
        try:
            fetch_json(scout.BA_DETAILS + code, {"X-API-Key": scout.BA_KEY})
        except Exception as error:
            return "gone" if getattr(error, "code", None) in (404, 410) else "unknown"
        return "open"
    try:
        html, _ = fetch_html(url)
    except ExtractionError as error:
        return "gone" if "(404)" in str(error) or "(410)" in str(error) else "unknown"
    except Exception:
        return "unknown"
    text = re.sub(r"<[^>]+>", " ", html[:200000])
    return "gone" if GONE.search(text) else "open"


def run_keeper(db_path, profile_id, run, today=None, fetch_html=fetch_page, fetch_json=scout.fetch_json):
    today = today or date.today()
    jobs = [job for job in list_applications(db_path, profile_id) if job["phase"] == "to_apply"]
    removed = checked = 0

    # An apply-by date in the past needs no request.
    for job in list(jobs):
        if job.get("deadline") and job["deadline"] < today.isoformat():
            soft_delete_application(db_path, profile_id, job["id"])
            log_activity(db_path, job["id"], "keeper", "moved it to the trash", "apply-by date passed")
            run.log("%s, %s: apply-by date passed, moved to Trash" % (job["company"], job["role"]))
            jobs.remove(job)
            removed += 1

    since = (datetime.now(timezone.utc) - timedelta(days=CHECK_EVERY_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    fresh = _recently_checked(db_path, [job["id"] for job in jobs], since)
    for job in jobs:
        if checked >= MAX_CHECKS:
            run.log("Checked %d links; the rest wait for the next run" % MAX_CHECKS)
            break
        if job["id"] in fresh or not job.get("job_url"):
            continue
        checked += 1
        status = posting_status(job, fetch_html=fetch_html, fetch_json=fetch_json)
        log_activity(db_path, job["id"], "keeper", "checked the link", status)
        if status == "gone":
            soft_delete_application(db_path, profile_id, job["id"])
            log_activity(db_path, job["id"], "keeper", "moved it to the trash", "the posting is gone")
            run.log("%s, %s: posting is gone, moved to Trash" % (job["company"], job["role"]))
            removed += 1
    run.finish("Checked %d link%s, moved %d gone posting%s to Trash"
               % (checked, "" if checked == 1 else "s", removed, "" if removed == 1 else "s"))


def digest(db_path, profile_id, today=None):
    """What the Overview's Agents panel shows."""
    today = today or date.today()
    utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn = connect(db_path)
    try:
        found = conn.execute(
            "SELECT COUNT(*) AS count FROM job_activity a JOIN applications j ON j.id = a.application_id"
            " WHERE j.profile_id = ? AND a.actor = 'job-scout' AND a.action = 'saved it to apply'"
            " AND substr(a.created_at, 1, 10) = ?",
            (profile_id, utc_today),
        ).fetchone()["count"]
        gone = conn.execute(
            "SELECT COUNT(*) AS count FROM job_activity a JOIN applications j ON j.id = a.application_id"
            " WHERE j.profile_id = ? AND a.actor IN ('keeper', 'fit-checker')"
            " AND a.action = 'moved it to the trash' AND substr(a.created_at, 1, 10) = ?",
            (profile_id, utc_today),
        ).fetchone()["count"]
    finally:
        conn.close()
    queue = list_queue(db_path, profile_id)
    soon = (today + timedelta(days=3)).isoformat()
    closing = [
        {"id": job["id"], "company": job["company"], "role": job["role"], "deadline": job["deadline"]}
        for job in list_applications(db_path, profile_id)
        if job["phase"] == "to_apply" and job.get("deadline") and today.isoformat() <= job["deadline"] <= soon
    ]
    closing.sort(key=lambda job: job["deadline"])
    return {
        "found_today": found,
        "trashed_today": gone,
        "fits_waiting": sum(1 for item in queue if item["kind"] == "job"),
        "drafts_waiting": sum(1 for item in queue if item["kind"] == "draft"),
        "closing_soon": closing[:5],
    }
