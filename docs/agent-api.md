# The agent API

How a script on this computer — a job scout, a fit checker, a resume or
cover-letter writer — reads and changes your Jobby list.

Everything here is the same HTTP API the dashboard uses (the full list is in the
[README](../README.md#http-api)); this page is the part a script needs, with
examples.

## Connecting

The server answers on `http://127.0.0.1:8787` while Jobby is open. A script
proves it runs on this computer with the **agent key**:

```bash
python3 server.py --agent-key     # prints the key (and makes it the first time)
cat data/agent-key                # the same key, from the file
```

Every request sends two headers:

| Header | Value |
| --- | --- |
| `Authorization` | `Bearer <the key>` |
| `X-Jobby-Agent` | a short name for the script, e.g. `job-scout`. It is what the job's timeline shows. Letters, digits, spaces, `.`, `_` and `-`; 40 characters at most. Without it the name is `agent`. |

Use the `/api/v1/` prefix: it is the same API under a name that will keep
working if the API ever changes shape.

**Profiles.** Without `X-Profile-Id`, requests work on the first profile. Send
`X-Profile-Id: <id>` to pick another (`GET /api/v1/profiles` lists them). The key
opens a PIN-locked profile too: it is read from the same folder as the database
the PIN guards, so the PIN would not stop whoever holds it.

**Keep the key on this computer.** It is a password to your whole list. It is
made once and kept; to change it, stop Jobby, delete `data/agent-key`, and start
Jobby again.

A wrong or missing key answers `401`; leaving the key out altogether gets the
dashboard's checks, which a script cannot pass (`403`).

## What the timeline records

Each change made with the key is written to the job's history, under the
agent's name, and shows in the drawer's **Timeline**:

| Request | Timeline line |
| --- | --- |
| `POST /applications` | *job-scout* saved it to apply (or *added it*, for an application already sent) |
| `POST /import` | *job-scout* imported it, on each job written |
| `PATCH /applications/<id>` | *fit-checker* updated: match, fit — only the fields that actually changed; a PATCH that changes nothing writes no line |
| `POST /applications/<id>/documents` | *writer* attached: cover-letter.pdf |
| `DELETE /applications/<id>` | *job-scout* moved it to the trash |

`GET /api/v1/applications/<id>` returns the same lines under `"activity"`.
Changes made in the dashboard are yours and are not logged there.

## Recipes

The examples use Python's standard library so they run anywhere Jobby does.

```python
import json
import pathlib
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8787/api/v1"
KEY = pathlib.Path("data/agent-key").read_text().strip()


def call(method, path, payload=None, agent="job-scout"):
    request = urllib.request.Request(
        BASE + path,
        data=None if payload is None else json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + KEY,
            "X-Jobby-Agent": agent,
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null")
```

### Save a posting to apply to

```python
status, job = call("POST", "/applications", {
    "company": "Siemens AG",
    "role": "Software Engineer – Test Automation (m/w/d)",
    "phase": "to_apply",
    "location": "Erlangen, Germany",
    "work_mode": "hybrid",              # remote | hybrid | onsite
    "job_url": "https://jobs.siemens.com/careers/job/563156",
    "source": "Company site",
    "deadline": "2027-01-15",           # last day it takes applications, or omit
    "description": "…the posting's text…",
})
```

`201` returns the job. `409` means it is already on the list:

```json
{"error": "That posting is already on your list",
 "matches": [{"id": 12, "company": "Siemens", "role": "Software Engineer - Test Automation",
              "phase": "to_apply", "status": "applied", "applied_on": "", "reason": "url"}]}
```

`reason` is `"url"` when the link points at the same posting once tracking
parameters are stripped, and `"name"` when company and role match once legal
forms (*GmbH*, *AG*), gender notes (*(m/w/d)*) and casing are ignored. Add
`"force": true` to save a second copy anyway — usually the right move is to
skip it, or PATCH the job that exists.

### Check a batch before saving it

```python
status, check = call("POST", "/import", {"applications": postings, "dry_run": True})
for duplicate in check["duplicates"]:
    # {"row": 3, "company": …, "role": …, "reason": "url"|"name",
    #  "existing_id": 12}   — or existing_id None and "existing_row": 1
    #                          when it repeats an earlier row of the same batch
    ...
```

A dry run writes nothing. Send the same body without `dry_run` to save the rows
that are not duplicates (duplicates are skipped and listed again), or with
`"force": true` to save every row.

Import rows take the same fields as `POST /applications`, plus what other tools
call them: `why_it_matches` → `fit_reasons`, `important_missing_requirements` /
`gaps` → `fit_gaps`, `estimated_match_pct` → `match_pct`, `apply_by` /
`closing_date` / `valid_through` → `deadline`. A row with no `phase` or `status`
is saved to apply.

### Record a fit check

```python
call("PATCH", "/applications/%d" % job_id, {
    "match_pct": 78,                                   # 0–100, "" clears it
    "fit_reasons": "- C++17 simulation work\n- Jenkins and Linux daily",
    "fit_gaps": "- German C1 asked for\n- No AUTOSAR",
}, agent="fit-checker")
```

Both texts are up to 10,000 characters. Lines starting with `- ` show as a list
in the drawer's **Fit** card, and the **first line of `fit_gaps`** shows under the
role in the *To apply* table — put the gap that matters most first.

### Attach a draft

```python
import base64

pdf = pathlib.Path("out/siemens-cover-letter.pdf").read_bytes()
call("POST", "/applications/%d/documents" % job_id, {
    "kind": "cover_letter",                # resume | cover_letter | other
    "filename": "siemens-cover-letter.pdf",
    "content_type": "application/pdf",
    "data": base64.b64encode(pdf).decode("ascii"),
}, agent="writer")
```

Files are limited to 10 MB.

### Read the list

```python
status, jobs = call("GET", "/applications")              # every job not in the trash
saved = [job for job in jobs if job["phase"] == "to_apply"]
status, detail = call("GET", "/applications/%d" % job_id) # + events, documents, activity
```

Each job carries `company`, `role`, `phase` (`to_apply` | `applied`), `status`
(`applied` | `screening` | `interview` | `offer` | `rejected` | `withdrawn`),
`location`, `work_mode`, `job_url`, `source`, `salary`, `description`, `notes`,
`match_pct`, `fit_reasons`, `fit_gaps`, `deadline`, `applied_on`,
`next_step`, `next_step_on`, `created_at` and `updated_at`.

### Mark one as applied

```python
call("PATCH", "/applications/%d" % job_id, {"phase": "applied"})  # applied_on defaults to today
```

Only do this once the application has really been sent: it starts the job's
place in the pipeline, the goals and the streak.

## The Agents tab: facts, runs and approvals

The **Agents** tab shows what agents did and what waits for you. Agents use
these endpoints (all under `/api/v1/`, with the same headers as above):

| Request | What it does |
| --- | --- |
| `GET /candidate` | The facts bank (`facts`), the master resume (`resume`), your `conditions` (roles, locations, work_modes, min_salary, german_level, english_level, visa, exclude_keywords, exclude_companies, notes) and the AI `engine` settings (provider, model, daily_calls). |
| `GET /crew` | The Agents tab in one call: engine status, `calls_today`, `calls_left`, recent runs and the pending queue. An agent checks `calls_left` before it asks the AI anything. |
| `POST /crew/runs` | Start a run: `{"summary": "Looking for jobs"}`. The agent's name comes from `X-Jobby-Agent`. |
| `PATCH /crew/runs/<id>` | Add to it: `{"log": "a line", "ai_calls": 1}`, and finish it with `{"status": "done" \| "failed", "summary": "3 new jobs"}`. |
| `POST /crew/queue` | Ask you to decide: `{"kind": "job" \| "draft" \| "note", "title": "…", "detail": "…", "application_id": 12}`. One pending question per job and kind: posting again updates it. |
| `GET /crew/queue?state=approved` | What you approved (or `pending`, `rejected`, `all`), so the next agent can pick it up. |

`jobby/llm.py` is how an agent asks Claude: `ask(prompt, system, model)` and
`ask_json(...)` call the `claude` command that is signed in on this computer,
with every tool turned off, so the work counts against your Claude plan.

## The built-in agents

Two agents ship with Jobby and run inside it, so they need no key. Start them
from the Agents tab (**Find jobs now**, **Check fit**) or with
`POST /api/crew/agents/<job-scout|fit-checker>/run`.

- **job-scout** (`jobby/scout.py`) searches the Bundesagentur für Arbeit job
  board once per role in your conditions, and Arbeitnow. It spends no AI. It
  skips postings that break your conditions, are already on your list or in the
  Trash, and saves up to 20 of the best (by a keyword score against your facts)
  to To apply, then hands over to the fit checker. While Jobby is open it runs
  once a day unless you switch that off.
- **fit-checker** (`jobby/fit.py`) asks Claude about each To apply job that has
  no match yet, writes the match, fit reasons and gaps, and caps the match by
  rule when a posting asks for more years or more German than your conditions
  allow. Fits of 70% or more go to **Waiting for you**; a "skip" or anything
  under 45% goes to the Trash with the reason in its gaps. It stops at the
  day's AI call limit.
- **writer** (`jobby/writer.py`) starts when you approve a job on the Agents
  tab. It drafts a tailored LaTeX resume (from the newest master in the LaTeX
  editor, else the one in the facts bank) and a cover letter, using only your
  facts bank. The reviewer then counts the posting's keywords you can honestly
  claim, flags numbers that are not in your facts and posting terms you never
  mention, and has Claude check every claim for being unsupported or
  overstated. A failed draft goes back with the notes, up to three rounds. The
  resume appears in the LaTeX editor under the job, the cover letter and the
  review are attached to the job, and a "draft" item waits for you.
- **keeper** (`jobby/keeper.py`) runs once a day (or **Tidy list**). It opens
  the link of each job you saved to apply, at most once a week per job and with
  no AI, and moves it to the Trash when the page answers 404 or 410, says the
  job is no longer available, or its apply-by date has passed. A link that
  only fails to load is left alone. The Overview's **Agents today** panel shows
  its digest: strong fits and drafts waiting, jobs found today, postings moved
  to the Trash, and saved jobs closing within three days.
