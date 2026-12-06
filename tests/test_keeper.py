"""The dashboard keeper: closed postings leave, the digest counts the day."""

import urllib.error
from datetime import date

import server
from extract import ExtractionError
from jobby import runner, scout
from jobby.applications import clean_create, create_application, list_applications
from jobby.crew import list_runs
from jobby.keeper import digest


def _job(db, company, url, deadline=None):
    return create_application(db, 1, clean_create({
        "company": company, "role": "Engineer", "phase": "to_apply", "job_url": url, "deadline": deadline,
    }))


def fake_html(url):
    if "gone" in url:
        raise ExtractionError("That posting could not be found (404).")
    if "filled" in url:
        return "<html><body><h1>Sorry, this position has been filled</h1></body></html>", url
    if "down" in url:
        raise ExtractionError("That site took too long to respond.")
    return "<html><body>Apply now</body></html>", url


def fake_json(url, headers=None):
    raise urllib.error.HTTPError(url, 404, "Not Found", None, None)


def test_the_keeper_moves_closed_postings_to_the_trash(api):
    db = server.Handler.db_path
    _job(db, "Open", "https://example.com/open")
    _job(db, "Gone", "https://example.com/gone")
    _job(db, "Filled", "https://example.com/filled")
    _job(db, "Down", "https://example.com/down")
    _job(db, "Federal", scout.BA_PUBLIC + "10000-1-S")
    _job(db, "Late", "https://example.com/open2", deadline="2020-01-01")

    sources = {"fetch_html": fake_html, "fetch": fake_json}
    runner.start(db, 1, "keeper", sources=sources, background=False)
    run = list_runs(db, 1)[0]
    assert run["status"] == "done", run["log"]
    assert run["summary"] == "Checked 5 links, moved 4 gone postings to Trash"
    left = sorted(job["company"] for job in list_applications(db, 1))
    assert left == ["Down", "Open"]

    # Checked links rest for a week.
    runner.start(db, 1, "keeper", sources=sources, background=False)
    assert list_runs(db, 1)[0]["summary"] == "Checked 0 links, moved 0 gone postings to Trash"

    today = digest(db, 1, today=date(2020, 1, 1))
    assert today["found_today"] == 0
    assert today["trashed_today"] == 4


def test_the_overview_gets_the_digest(api):
    db = server.Handler.db_path
    _job(db, "Soon", "https://example.com/a", deadline=date.today().isoformat())
    data = api.get("/api/crew").data
    assert data["digest"]["closing_soon"][0]["company"] == "Soon"
    assert data["digest"]["fits_waiting"] == 0
