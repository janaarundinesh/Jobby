"""Jobby — Running the agents: one at a time, in the background, inside budget.

`start(db_path, profile_id, name)` begins an agent's run on a thread and returns
the run at once; the Agents tab polls the run log. The job scout hands over to
the fit checker when it is done, so "Find jobs" is one click.

Every AI call is counted on the run, and the fit checker stops when the day's
calls are used up; the next run picks up where it stopped.
"""

import calendar
import threading
import time

from jobby.agents import log_activity
from jobby.applications import (
    clean_create, clean_patch, create_application, duplicate_jobs, job_key,
    list_applications, url_key, soft_delete_application, update_application,
)
from jobby.crew import add_queue_item, calls_today, get_candidate, list_runs, start_run, update_run
from jobby.fit import check_fit
from jobby.llm import LlmError, ask_json
from jobby import scout


AGENTS = ["job-scout", "fit-checker"]

MAX_NEW = 20          # postings the scout saves in one run
MAX_DETAILS = 60      # Arbeitsagentur postings it reads in full
APPLY_AT = 70         # a fit at or above this goes to your queue
TRASH_BELOW = 45      # below this (or a "skip") it goes to the trash
AUTO_EVERY = 20 * 60 * 60  # the daily run, in seconds

_running: set = set()
_lock = threading.Lock()


class Run:
    """A run's log, written to the database as it goes."""

    def __init__(self, db_path, profile_id, run_id):
        self.db_path = db_path
        self.profile_id = profile_id
        self.id = run_id

    def log(self, line):
        update_run(self.db_path, self.profile_id, self.id, {"log": line})

    def called(self, count=1):
        update_run(self.db_path, self.profile_id, self.id, {"ai_calls": count})

    def finish(self, summary, ok=True):
        update_run(self.db_path, self.profile_id, self.id,
                   {"status": "done" if ok else "failed", "summary": summary})


def start(db_path, profile_id, name, sources=None, ask=ask_json, background=True):
    """Begin an agent's run. Refuses a second run of the same agent."""
    if name not in AGENTS:
        raise ValueError(name)
    key = (db_path, profile_id, name)
    with _lock:
        if key in _running:
            return None
        _running.add(key)
    run = start_run(db_path, profile_id, name,
                    "Looking for new jobs" if name == "job-scout" else "Checking fit")
    target = run_scout if name == "job-scout" else run_fit

    def work():
        try:
            target(db_path, profile_id, Run(db_path, profile_id, run["id"]), sources=sources, ask=ask)
        finally:
            with _lock:
                _running.discard(key)

    if background:
        threading.Thread(target=work, name="jobby-" + name, daemon=True).start()
    else:
        work()
    return run


def is_running(db_path, profile_id):
    with _lock:
        return [name for (path, profile, name) in _running if path == db_path and profile == profile_id]


# -- the job scout -------------------------------------------------------------

def run_scout(db_path, profile_id, run, sources=None, ask=ask_json):
    try:
        candidate = get_candidate(db_path, profile_id)
        conditions = candidate["conditions"]
        if not conditions.get("roles"):
            run.finish("Add the roles you want on the Agents tab first", ok=False)
            return
        fetch = (sources or {}).get("fetch", scout.fetch_json)
        found = scout.from_arbeitsagentur(conditions, fetch=fetch, log=run.log)
        found += scout.from_arbeitnow(conditions, fetch=fetch, log=run.log)
        run.log("Found %d postings matching your roles" % len(found))

        kept: list = []
        dropped: dict = {}
        seen = set()
        # What you (or the fit checker) already threw away stays away.
        binned = set()
        for job in list_applications(db_path, profile_id, trashed=True):
            binned.add(job_key(job["company"], job["role"]))
            if url_key(job["job_url"]):
                binned.add(url_key(job["job_url"]))
        for posting in found:
            key = (posting["company"].lower(), posting["role"].lower())
            if key in seen:
                continue
            seen.add(key)
            reason = scout.rule_check(posting, conditions)
            if reason:
                dropped[reason] = dropped.get(reason, 0) + 1
                continue
            if job_key(posting["company"], posting["role"]) in binned or (
                url_key(posting["job_url"]) and url_key(posting["job_url"]) in binned
            ):
                dropped["already in your Trash"] = dropped.get("already in your Trash", 0) + 1
                continue
            if duplicate_jobs(db_path, profile_id, posting["company"], posting["role"], posting["job_url"]):
                dropped["already on your list"] = dropped.get("already on your list", 0) + 1
                continue
            kept.append(posting)

        # The federal board's search has no text: read it for the likeliest ones.
        kept.sort(key=lambda p: scout.keyword_score(p, conditions["roles"], candidate["facts"]), reverse=True)
        details = 0
        final = []
        for posting in kept:
            if posting["source"] == "Arbeitsagentur" and not posting["description"]:
                if details >= MAX_DETAILS:
                    continue
                details += 1
                try:
                    posting["description"] = scout.arbeitsagentur_details(posting, fetch=fetch)
                except Exception as error:
                    run.log("Could not read %s: %s" % (posting["job_url"], error))
            posting["language"] = scout.language_of(posting["description"])
            reason = scout.rule_check(posting, conditions)
            if reason:
                dropped[reason] = dropped.get(reason, 0) + 1
                continue
            final.append(posting)
        final.sort(key=lambda p: scout.keyword_score(p, conditions["roles"], candidate["facts"]), reverse=True)

        for reason, count in sorted(dropped.items(), key=lambda item: -item[1]):
            run.log("Skipped %d: %s" % (count, reason))

        saved = 0
        for posting in final[:MAX_NEW]:
            data = clean_create({
                "company": posting["company"],
                "role": posting["role"],
                "phase": "to_apply",
                "location": posting["location"],
                "work_mode": posting["work_mode"],
                "job_url": posting["job_url"],
                "source": posting["source"],
                "description": posting["description"],
            })
            created = create_application(db_path, profile_id, data)
            log_activity(db_path, created["id"], "job-scout", "saved it to apply", posting["source"])
            saved += 1
            run.log("Saved: %s, %s" % (posting["company"], posting["role"]))
        if len(final) > MAX_NEW:
            run.log("%d more passed your rules; the next run will look again" % (len(final) - MAX_NEW))
        run.finish("%d new job%s saved to To apply" % (saved, "" if saved == 1 else "s"))
    except Exception as error:  # a run must end, whatever went wrong
        run.log("Stopped: %r" % (error,))
        run.finish("The scout stopped: %s" % error, ok=False)
        return
    start(db_path, profile_id, "fit-checker", sources=sources, ask=ask, background=False)


# -- the fit checker -------------------------------------------------------------

def unchecked_jobs(db_path, profile_id):
    """Jobs to apply to that have no match yet, newest first."""
    jobs = [job for job in list_applications(db_path, profile_id)
            if job["phase"] == "to_apply" and job.get("match_pct") is None]
    jobs.sort(key=lambda job: job["id"], reverse=True)
    return jobs


def run_fit(db_path, profile_id, run, sources=None, ask=ask_json):
    try:
        candidate = get_candidate(db_path, profile_id)
        engine = candidate["engine"]
        if engine["provider"] == "off":
            run.finish("AI is switched off, so nothing was checked", ok=False)
            return
        if not (candidate["facts"].strip() or candidate["resume"].strip()):
            run.finish("Fill in your facts bank first: the fit is judged against it", ok=False)
            return
        jobs = unchecked_jobs(db_path, profile_id)
        if not jobs:
            run.finish("No new jobs to check")
            return
        checked = queued = trashed = 0
        for job in jobs:
            left = engine["daily_calls"] - calls_today(db_path, profile_id)
            if left <= 0:
                run.log("Daily AI limit reached; %d more wait for tomorrow" % (len(jobs) - checked))
                break
            try:
                result = check_fit(candidate, job, model=engine["model"], ask=ask)
            except LlmError as error:
                run.called()
                run.log("%s, %s: %s" % (job["company"], job["role"], error))
                if "limit" in str(error).lower():
                    break
                continue
            run.called()
            checked += 1
            update_application(db_path, profile_id, job["id"], clean_patch({
                "match_pct": result["match_pct"],
                "fit_reasons": result["fit_reasons"],
                "fit_gaps": result["fit_gaps"],
            }))
            log_activity(db_path, job["id"], "fit-checker", "updated", "match, fit")
            line = "%s, %s: %d%% (%s)" % (job["company"], job["role"], result["match_pct"], result["verdict"])
            if result["verdict"] == "skip" or result["match_pct"] < TRASH_BELOW:
                soft_delete_application(db_path, profile_id, job["id"])
                log_activity(db_path, job["id"], "fit-checker", "moved it to the trash", "weak fit")
                trashed += 1
                line += ", moved to Trash"
            elif result["match_pct"] >= APPLY_AT:
                add_queue_item(db_path, profile_id, "fit-checker", {
                    "kind": "job",
                    "application_id": job["id"],
                    "title": "%s: %s, %d%% fit" % (job["company"], job["role"], result["match_pct"]),
                    "detail": "\n".join(part for part in (result["fit_reasons"], result["fit_gaps"]) if part),
                })
                queued += 1
                line += ", sent to you"
            run.log(line)
        run.finish("Checked %d: %d strong fit%s for you, %d moved to Trash"
                   % (checked, queued, "" if queued == 1 else "s", trashed))
    except Exception as error:
        run.log("Stopped: %r" % (error,))
        run.finish("The fit checker stopped: %s" % error, ok=False)


# -- the daily run ------------------------------------------------------------------

def due_for_daily(db_path, profile_id, now=None):
    candidate = get_candidate(db_path, profile_id)
    if not candidate["engine"].get("auto_daily") or not candidate["conditions"].get("roles"):
        return False
    for run in list_runs(db_path, profile_id, limit=50):
        if run["agent"] == "job-scout":
            started = calendar.timegm(time.strptime(run["started_at"][:19], "%Y-%m-%dT%H:%M:%S"))
            return (now or time.time()) - started >= AUTO_EVERY
    return True


def daily_loop(db_path, profile_ids, delay=90, every=30 * 60, sleep=time.sleep):
    """While Jobby is open: once a day, find and check new jobs for each profile."""
    sleep(delay)
    while True:
        for profile_id in profile_ids():
            try:
                if due_for_daily(db_path, profile_id):
                    start(db_path, profile_id, "job-scout")
            except Exception:
                pass
        sleep(every)
