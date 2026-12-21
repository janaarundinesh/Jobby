"""The facts bank, the agents' run log and the approval queue."""

import json
import subprocess

import server
from jobby import llm
from jobby.agents import ensure_agent_key


def _agent(api, method, path, payload=None, name="job-scout"):
    key = ensure_agent_key(server.Handler.db_path)
    headers = {"Authorization": "Bearer " + key, "X-Jobby-Agent": name}
    return api.request(method, path, payload, headers=headers, origin="", token="")


def test_the_candidate_starts_empty_and_keeps_what_is_saved(api):
    empty = api.get("/api/candidate").data
    assert empty["facts"] == ""
    assert empty["conditions"]["roles"] == []
    assert empty["engine"]["provider"] == "claude-cli"

    saved = api.request("PUT", "/api/candidate", {
        "facts": "- Built a test rig that cut release time by 40%",
        "conditions": {
            "roles": "QA Engineer, Test Automation Engineer, QA Engineer",
            "locations": ["Berlin", "Remote (Germany)"],
            "work_modes": ["remote", "hybrid"],
            "min_salary": "55.000",
            "german_level": "B1",
            "exclude_keywords": ["Werkstudent"],
        },
        "engine": {"model": "haiku", "daily_calls": 12},
    })
    assert saved.status == 200, saved.data
    conditions = saved.data["conditions"]
    assert conditions["roles"] == ["QA Engineer", "Test Automation Engineer"]
    assert conditions["min_salary"] == 55000
    assert conditions["german_level"] == "B1"
    assert saved.data["engine"] == {"provider": "claude-cli", "model": "haiku", "daily_calls": 12, "auto_daily": True}

    # A partial save leaves the rest alone.
    api.request("PATCH", "/api/candidate", {"resume": "\\documentclass{article}"})
    again = api.get("/api/candidate").data
    assert again["facts"].startswith("- Built")
    assert again["resume"].startswith("\\documentclass")


def test_bad_conditions_are_refused(api):
    assert api.request("PUT", "/api/candidate", {"conditions": {"german_level": "fluent"}}).status == 400
    assert api.request("PUT", "/api/candidate", {"conditions": {"work_modes": ["office"]}}).status == 400
    assert api.request("PUT", "/api/candidate", {"engine": {"model": "gpt"}}).status == 400
    assert api.request("PUT", "/api/candidate", {"engine": {"provider": "openai"}}).status == 400


def test_an_agent_logs_a_run_and_its_calls_count_today(api):
    run = _agent(api, "POST", "/api/v1/crew/runs", {"summary": "Looking for jobs"})
    assert run.status == 201
    assert run.data["agent"] == "job-scout" and run.data["status"] == "running"
    path = "/api/v1/crew/runs/%d" % run.data["id"]
    _agent(api, "PATCH", path, {"log": "Arbeitnow: 40 postings", "ai_calls": 2})
    done = _agent(api, "PATCH", path, {"log": "Saved 3", "status": "done", "summary": "3 new jobs", "ai_calls": 1})
    assert done.data["status"] == "done" and done.data["finished_at"]
    assert done.data["log"] == "Arbeitnow: 40 postings\nSaved 3"

    overview = api.get("/api/crew").data
    assert overview["calls_today"] == 3
    assert overview["calls_left"] == 27
    assert overview["runs"][0]["summary"] == "3 new jobs"
    assert _agent(api, "PATCH", path, {"status": "lost"}).status == 400


def test_the_queue_waits_for_a_decision_and_one_question_per_job(api):
    job = _agent(api, "POST", "/api/v1/applications", {"company": "Zalando", "role": "QA", "phase": "to_apply"}).data
    first = _agent(api, "POST", "/api/v1/crew/queue", {"kind": "job", "application_id": job["id"], "title": "78% fit"}, name="fit-checker")
    assert first.status == 201
    again = _agent(api, "POST", "/api/v1/crew/queue", {"kind": "job", "application_id": job["id"], "title": "81% fit"}, name="fit-checker")
    assert again.data["id"] == first.data["id"] and again.data["title"] == "81% fit"
    assert [item["title"] for item in api.get("/api/crew/queue").data] == ["81% fit"]

    decided = api.request("PATCH", "/api/crew/queue/%d" % first.data["id"], {"state": "approved"})
    assert decided.data["state"] == "approved" and decided.data["decided_at"]
    assert api.get("/api/crew/queue").data == []
    assert len(api.get("/api/crew/queue?state=all").data) == 1
    assert _agent(api, "POST", "/api/v1/crew/queue", {"title": ""}).status == 400
    assert _agent(api, "POST", "/api/v1/crew/queue", {"title": "x", "application_id": 9999}).status == 404


def test_ask_runs_claude_with_no_tools_and_reads_its_answer(monkeypatch):
    monkeypatch.setattr(llm, "find_claude", lambda: "/usr/bin/claude")
    seen = {}

    def fake_run(command, **kwargs):
        seen["command"] = command
        seen["input"] = kwargs["input"]
        body = json.dumps({"type": "result", "is_error": False, "result": '```json\n{"score": 7}\n```'})
        return subprocess.CompletedProcess(command, 0, stdout=body, stderr="")

    assert llm.ask_json("Rate this", system="Be brief", model="haiku", runner=fake_run) == {"score": 7}
    command = seen["command"]
    assert command[:2] == ["/usr/bin/claude", "-p"]
    assert command[command.index("--tools") + 1] == ""
    assert command[command.index("--model") + 1] == "haiku"
    assert "--no-session-persistence" in command
    assert seen["input"] == "Rate this"


def test_ask_reports_a_failed_answer(monkeypatch):
    monkeypatch.setattr(llm, "find_claude", lambda: "/usr/bin/claude")

    def failing(command, **kwargs):
        body = json.dumps({"is_error": True, "result": "Usage limit reached"})
        return subprocess.CompletedProcess(command, 1, stdout=body, stderr="")

    try:
        llm.ask("hi", runner=failing)
    except llm.LlmError as error:
        assert "Usage limit reached" in str(error)
    else:
        raise AssertionError("expected LlmError")

    monkeypatch.setattr(llm, "find_claude", lambda: "")
    assert llm.engine_status({"provider": "claude-cli"})["available"] is False
    assert llm.engine_status({"provider": "off"})["provider"] == "off"


def test_the_master_resume_stands_in_for_an_empty_facts_bank(api):
    from jobby.crew import latex_to_text, save_candidate, working_facts
    from jobby.resumes import create_resume, update_resume

    db = server.Handler.db_path
    assert working_facts(db, 1) == {"text": "", "source": ""}
    assert api.get("/api/crew").data["facts_source"] == ""

    # An untouched starter in the LaTeX Editor is placeholders, not facts.
    starter = create_resume(db, 1, {"name": "master.tex"})
    assert working_facts(db, 1)["source"] == ""

    save_candidate(db, 1, {"resume": "Asha Rao\nQA Engineer, Acme GmbH, 2022 - now"})
    assert working_facts(db, 1) == {"text": "Asha Rao\nQA Engineer, Acme GmbH, 2022 - now", "source": "pasted"}

    update_resume(db, 1, starter["id"], {"source": (
        "\\documentclass{article}\\usepackage{enumitem}\n\\begin{document}\n"
        "\\textbf{Asha Rao} \\\\ \\href{mailto:a@b.c}{a@b.c} % a comment\n"
        "\\begin{itemize}[leftmargin=*]\n\\item QA Engineer, Acme GmbH, 2022 -- now\n"
        "\\item Cut test time by 50\\% \\vspace{2pt}\n\\end{itemize}\n\\end{document}"
    )})
    facts = working_facts(db, 1)
    assert facts["source"] == "editor"
    assert facts["text"] == "Asha Rao\na@b.c\n- QA Engineer, Acme GmbH, 2022 \u2013 now\n- Cut test time by 50%"
    overview = api.get("/api/crew").data
    assert overview["facts_ready"] and overview["facts_source"] == "editor"

    # Your own facts always win.
    save_candidate(db, 1, {"facts": "- Real fact"})
    assert working_facts(db, 1) == {"text": "- Real fact", "source": "facts"}
    assert latex_to_text("plain") == "plain"
