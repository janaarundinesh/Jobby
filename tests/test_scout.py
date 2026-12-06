"""The job scout and the fit checker, with the job boards and Claude stubbed."""

import base64

import server
from jobby import fit, runner, scout
from jobby.crew import list_queue, list_runs, save_candidate
from jobby.applications import list_applications


ENGLISH = ("We are looking for a junior engineer to join our team. You will work with C++ and MPI "
           "on our simulation code, and your skills in Python are a plus. Our team is friendly and "
           "you will learn a lot with us. Experience is not required for this role and we offer training.")
GERMAN = ("Wir suchen für unser Team eine Fachkraft für die Betreuung der IT. Sie sind zuständig für "
          "die Pflege der Systeme und die Unterstützung der Kollegen. Ihre Aufgaben sind vielfältig und "
          "wir bieten Ihnen eine gute Einarbeitung mit Kenntnisse in der IT und der Netzwerk Technik.")


def fake_boards(url, headers=None):
    if url.startswith(scout.BA_DETAILS):
        ref = base64.b64decode(url[len(scout.BA_DETAILS):]).decode()
        text = GERMAN if ref == "R-2" else ENGLISH
        return {"stellenangebotsBeschreibung": "<p>" + text + "</p>"}
    if url.startswith(scout.BA_SEARCH):
        assert headers == {"X-API-Key": "jobboerse-jobsuche"}
        if "HPC" not in url:
            return {"stellenangebote": []}
        return {"stellenangebote": [
            {"refnr": "R-1", "titel": "Junior HPC Engineer (m/w/d)", "arbeitgeber": "Fraunhofer SCAI",
             "arbeitsort": {"ort": "Sankt Augustin", "region": "Nordrhein-Westfalen"}},
            {"refnr": "R-2", "titel": "HPC Engineer IT-Betreuung", "arbeitgeber": "Stadtwerke",
             "arbeitsort": {"ort": "Köln"}},
            {"refnr": "R-3", "titel": "Senior HPC Engineer", "arbeitgeber": "Big Corp",
             "arbeitsort": {"ort": "Berlin"}},
        ]}
    if url.startswith(scout.ARBEITNOW):
        return {"data": [
            {"slug": "a", "company_name": "Remote GmbH", "title": "C++ Developer (Junior)", "remote": True,
             "url": "https://www.arbeitnow.com/jobs/a", "tags": ["C++"], "location": "Berlin",
             "description": "<p>" + ENGLISH + "</p>"},
            {"slug": "b", "company_name": "Shop AG", "title": "Marketing Manager", "remote": False,
             "url": "https://www.arbeitnow.com/jobs/b", "tags": [], "location": "Hamburg", "description": ""},
        ], "links": {"next": None}}
    raise AssertionError(url)


def fake_claude(prompt, system="", model="sonnet"):
    assert "Only true source" not in prompt  # the facts are quoted, not paraphrased
    assert "MPI solver" in prompt
    if "Fraunhofer" in prompt:
        return {"match_pct": 84, "verdict": "apply", "years_required": 0, "entry_level": True,
                "german_required": "none", "posting_language": "en",
                "reasons": ["MPI and C++ match"], "gaps": ["No Slurm"]}
    return {"match_pct": 80, "verdict": "apply", "years_required": 3, "entry_level": False,
            "german_required": "none", "posting_language": "en", "reasons": ["C++"], "gaps": []}


def _setup(db_path):
    save_candidate(db_path, 1, {
        "facts": "- MSc thesis: MPI solver in C++ scaled to 512 cores\n- Python, MATLAB",
        "conditions": {"roles": ["HPC Engineer", "C++ Developer"], "locations": ["Anywhere in Germany"],
                       "level": "entry", "english_only": True, "german_level": "A2"},
    })


def test_rules_drop_what_breaks_your_conditions():
    conditions = {"roles": ["HPC Engineer"], "level": "entry", "work_modes": ["remote", "hybrid"],
                  "exclude_keywords": ["Werkstudent"], "locations": ["Berlin"], "english_only": True}
    base = {"company": "X", "role": "HPC Engineer", "location": "Berlin", "work_mode": "hybrid", "tags": ""}
    assert scout.rule_check(base, conditions) == ""
    assert "entry" in scout.rule_check(dict(base, role="Senior HPC Engineer"), conditions)
    assert "Werkstudent" in scout.rule_check(dict(base, role="Werkstudent HPC Engineer"), conditions)
    assert scout.rule_check(dict(base, work_mode="onsite"), conditions) == "onsite job"
    assert scout.rule_check(dict(base, location="Munich"), conditions) == "outside your places"
    assert scout.rule_check(dict(base, location="Munich", work_mode="remote"), conditions) == ""
    assert scout.rule_check(dict(base, language="de"), conditions) == "posting is in German"
    assert scout.language_of(ENGLISH) == "en" and scout.language_of(GERMAN) == "de"
    assert scout.matches_role("Software Developer C++ (m/w/d)", ["Junior C++ Developer"])
    assert not scout.matches_role("Marketing Manager", ["Junior C++ Developer"])


def test_fit_rules_cap_what_the_ai_says():
    conditions = {"level": "entry", "german_level": "A2"}
    match, verdict, extra = fit.apply_rules({"match_pct": 90, "verdict": "apply", "years_required": 5}, conditions)
    assert match == 40 and verdict == "skip" and "5 years" in extra[0]
    match, verdict, extra = fit.apply_rules({"match_pct": 90, "german_required": "C1", "entry_level": True}, conditions)
    assert match == 45 and verdict == "skip" and "German C1" in extra[0]
    match, verdict, extra = fit.apply_rules({"match_pct": 77, "verdict": "apply", "german_required": "B1"}, conditions)
    assert (match, verdict, extra) == (77, "apply", [])


def test_find_jobs_saves_checks_queues_and_trashes(api):
    db = server.Handler.db_path
    _setup(db)
    runner.start(db, 1, "job-scout", sources={"fetch": fake_boards}, ask=fake_claude, background=False)

    runs = list_runs(db, 1)
    scout_run = [run for run in runs if run["agent"] == "job-scout"][0]
    assert scout_run["status"] == "done", scout_run["log"]
    assert scout_run["summary"] == "2 new jobs saved to To apply"
    assert "Skipped 1: not an entry-level title" in scout_run["log"]
    assert "Skipped 1: posting is in German" in scout_run["log"]

    fit_run = [run for run in runs if run["agent"] == "fit-checker"][0]
    assert fit_run["status"] == "done", fit_run["log"]
    assert fit_run["ai_calls"] == 2

    kept = list_applications(db, 1)
    assert [job["company"] for job in kept] == ["Fraunhofer SCAI"]
    assert kept[0]["match_pct"] == 84
    assert kept[0]["fit_reasons"] == "- MPI and C++ match"
    assert kept[0]["description"].startswith("We are looking")
    assert kept[0]["job_url"] == scout.BA_PUBLIC + "R-1"
    trashed = list_applications(db, 1, trashed=True)
    assert [job["company"] for job in trashed] == ["Remote GmbH"]
    assert trashed[0]["fit_gaps"].startswith("- Asks for 3 years")

    queue = list_queue(db, 1)
    assert len(queue) == 1 and queue[0]["application_id"] == kept[0]["id"]

    # A second run finds nothing new: both postings are on the list already.
    runner.start(db, 1, "job-scout", sources={"fetch": fake_boards}, ask=fake_claude, background=False)
    latest = [run for run in list_runs(db, 1) if run["agent"] == "job-scout"][0]
    assert latest["summary"] == "0 new jobs saved to To apply"
    assert "already on your list" in latest["log"]


def test_the_fit_checker_stops_at_the_daily_limit(api):
    db = server.Handler.db_path
    _setup(db)
    save_candidate(db, 1, {"engine": {"daily_calls": 1}})
    runner.start(db, 1, "job-scout", sources={"fetch": fake_boards}, ask=fake_claude, background=False)
    fit_run = [run for run in list_runs(db, 1) if run["agent"] == "fit-checker"][0]
    assert fit_run["ai_calls"] == 1
    assert "Daily AI limit reached; 1 more wait for tomorrow" in fit_run["log"]


def test_the_scout_needs_roles_and_the_api_starts_it(api):
    db = server.Handler.db_path
    run = runner.start(db, 1, "job-scout", sources={"fetch": fake_boards}, ask=fake_claude, background=False)
    assert run is not None
    assert list_runs(db, 1)[0]["summary"].startswith("Add the roles")
    assert api.post("/api/crew/agents/nobody/run").status == 404
    assert not runner.due_for_daily(db, 1)  # no roles yet
