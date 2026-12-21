"""The writer and the reviewer, with Claude stubbed."""

import server
from jobby import runner, writer
from jobby.applications import create_application, clean_create, get_application
from jobby.crew import add_queue_item, decide_queue_item, list_queue, list_runs, save_candidate
from jobby.resumes import list_resumes

FACTS = "- MSc Computational Science, TU Munich, 2025\n- MPI solver in C++ scaled to 512 cores\n- Python, MATLAB"
POSTING = "Junior HPC engineer. You know C++, MPI and Python. Slurm and Kubernetes are a plus."
MASTER = "\\documentclass{article}\\begin{document}Master\\end{document}"


def test_keywords_and_numbers_are_checked_by_code():
    report = writer.keyword_report(POSTING, FACTS, "I wrote C++ and Python code, and ran Kubernetes")
    assert set(report["claimable"]) >= {"c++", "mpi", "python"}
    assert "mpi" in report["missing"] and "c++" in report["used"]
    assert report["risky"] == ["kubernetes"]
    assert writer.unsupported_numbers("Scaled to 512 cores, cut runtime by 70%", FACTS) == ["70"]
    assert writer.unsupported_numbers("\\vspace{12pt} Since 2025", FACTS) == []


def _fake_claude():
    calls = {"write": 0, "review": 0}

    def ask(prompt, system="", model="sonnet"):
        if system == writer.WRITER_SYSTEM:
            calls["write"] += 1
            if calls["write"] == 1:
                text = "Led a team of 10 building an MPI solver in C++ that scaled to 4096 cores"
            else:
                assert "REJECTED" in prompt and "4096" in prompt
                text = "Built an MPI solver in C++ and Python that scaled to 512 cores"
            return {"resume_latex": "\\documentclass{article}\\begin{document}" + text + "\\end{document}",
                    "cover_letter": "Dear hiring team,\n\n" + text + ".\n\nAsha", "changes": ["Put HPC first"]}
        calls["review"] += 1
        if "4096" in prompt:
            return {"unsupported": [{"claim": "Led a team of 10", "why": "facts show solo thesis work"}],
                    "exaggerated": [], "other": [], "verdict": "rewrite"}
        return {"unsupported": [], "exaggerated": [], "other": [], "verdict": "pass"}

    return ask, calls


def test_an_approved_job_gets_reviewed_documents(api):
    db = server.Handler.db_path
    save_candidate(db, 1, {"facts": FACTS, "resume": MASTER})
    job = create_application(db, 1, clean_create({
        "company": "Fraunhofer SCAI", "role": "Junior HPC Engineer", "phase": "to_apply", "description": POSTING,
    }))
    item = add_queue_item(db, 1, "fit-checker", {"kind": "job", "application_id": job["id"], "title": "fit"})
    decide_queue_item(db, 1, item["id"], {"state": "approved"})

    ask, calls = _fake_claude()
    runner.start(db, 1, "writer", ask=ask, background=False)
    run = list_runs(db, 1)[0]
    assert run["status"] == "done", run["log"]
    assert run["summary"] == "Drafted documents for 1 job"
    assert calls == {"write": 2, "review": 2} and run["ai_calls"] == 4
    assert "round 1: sent back" in run["log"] and "round 2: passed" in run["log"]

    tailored = [resume for resume in list_resumes(db, 1) if resume.get("application_id") == job["id"]]
    assert len(tailored) == 1
    _, _, documents = get_application(db, 1, job["id"])
    names = sorted(doc["filename"] for doc in documents)
    assert names == ["cover-letter-Fraunhofer-SCAI.txt", "review-Fraunhofer-SCAI.txt"]

    drafts = [entry for entry in list_queue(db, 1) if entry["kind"] == "draft"]
    assert len(drafts) == 1 and "ready" in drafts[0]["title"]
    assert "passed after 2 rounds" in drafts[0]["detail"]

    # Nothing left to write: a second run does not draft the job again.
    runner.start(db, 1, "writer", ask=ask, background=False)
    assert list_runs(db, 1)[0]["summary"] == "No approved jobs waiting for documents"


def test_the_writer_uses_the_master_resume_when_the_facts_bank_is_empty(api):
    from jobby.resumes import create_resume

    db = server.Handler.db_path
    create_resume(db, 1, {"name": "master.tex", "source":
        "\\documentclass{article}\\begin{document}\\section{Education}MSc Computational Science, TU Munich, 2025"
        "\\\\ MPI solver in C++ scaled to 512 cores\\end{document}"})
    job = create_application(db, 1, clean_create({
        "company": "Fraunhofer SCAI", "role": "Junior HPC Engineer", "phase": "to_apply", "description": POSTING,
    }))
    item = add_queue_item(db, 1, "fit-checker", {"kind": "job", "application_id": job["id"], "title": "fit"})
    decide_queue_item(db, 1, item["id"], {"state": "approved"})

    prompts = []

    def ask(prompt, system="", model="sonnet"):
        prompts.append(prompt)
        if system == writer.WRITER_SYSTEM:
            return {"resume_latex": "\\documentclass{article}\\begin{document}MPI solver in C++, 512 cores\\end{document}",
                    "cover_letter": "Dear hiring team,\n\nHello.", "changes": []}
        return {"unsupported": [], "exaggerated": [], "other": [], "verdict": "pass"}

    runner.start(db, 1, "writer", ask=ask, background=False)
    run = list_runs(db, 1)[0]
    assert run["status"] == "done", run["log"]
    assert "master resume stands in" in run["log"]
    assert "FACTS (the only true source):\nEducation MSc Computational Science, TU Munich, 2025\nMPI solver" in prompts[0]
