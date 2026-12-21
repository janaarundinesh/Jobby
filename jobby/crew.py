"""Jobby — What the agents work from, what they did, and what waits for you.

Three things live here, per profile:

- The **candidate**: the facts bank (your real experience, the only source a
  writer may draw on and the reviewer checks against), your master resume, and
  your conditions (roles, places, salary floor, languages, what to skip).
- **Runs**: one row each time an agent works, with a short summary, its log and
  how many AI calls it used. The calls counted today are what the daily cap
  measures.
- The **queue**: things an agent wants you to decide, such as a job it thinks
  fits or a draft that passed review. Nothing an agent proposes is acted on
  until you approve it.
"""

import json
import re

from jobby.config import ApiError, now_iso
from jobby.db import connect
from jobby.llm import DEFAULT_ENGINE, MODELS, PROVIDERS, engine_status


FACTS_LIMIT = 50000
RESUME_LIMIT = 100000
RUN_LOG_LIMIT = 50000
LIST_LIMIT = 40  # entries in one condition list
ITEM_LIMIT = 120  # characters in one entry

LANGUAGE_LEVELS = ["", "none", "A1", "A2", "B1", "B2", "C1", "C2", "native"]

WORK_MODES = ["remote", "hybrid", "onsite"]

CAREER_LEVELS = ["", "entry", "mid", "senior"]

DEFAULT_CONDITIONS = {
    "roles": [],
    "locations": [],
    "work_modes": ["remote", "hybrid", "onsite"],
    "min_salary": None,
    "level": "",
    "english_only": False,
    "german_level": "",
    "english_level": "",
    "visa": "",
    "exclude_keywords": [],
    "exclude_companies": [],
    "notes": "",
}

RUN_STATES = ["running", "done", "failed"]

QUEUE_STATES = ["pending", "approved", "rejected"]

QUEUE_KINDS = ["job", "draft", "note"]


# -- candidate -----------------------------------------------------------

def _row(conn, profile_id):
    return conn.execute(
        "SELECT * FROM candidate WHERE profile_id = ?", (profile_id,)
    ).fetchone()


def _loads(text, default):
    try:
        value = json.loads(text or "")
    except ValueError:
        return dict(default)
    if not isinstance(value, dict):
        return dict(default)
    merged = dict(default)
    merged.update({key: value[key] for key in default if key in value})
    return merged


def get_candidate(db_path, profile_id):
    conn = connect(db_path)
    try:
        row = _row(conn, profile_id)
    finally:
        conn.close()
    if row is None:
        return {
            "facts": "",
            "resume": "",
            "conditions": dict(DEFAULT_CONDITIONS),
            "engine": dict(DEFAULT_ENGINE),
            "updated_at": None,
        }
    return {
        "facts": row["facts"],
        "resume": row["resume"],
        "conditions": _loads(row["conditions"], DEFAULT_CONDITIONS),
        "engine": _loads(row["engine"], DEFAULT_ENGINE),
        "updated_at": row["updated_at"],
    }


# -- what the agents may treat as true ----------------------------------------

# A line only the untouched starter resume has: a starter is placeholders, not facts.
STARTER_MARK = "One short paragraph on who you are"

_LAYOUT = re.compile(
    r"\\(?:vspace|hspace|vskip|hskip|setlength|addtolength|begin|end|includegraphics"
    r"|usepackage|documentclass|newcommand|renewcommand|pagestyle|thispagestyle)\*?"
    r"(?:\[[^\]]*\]|\{[^{}]*\})*"
)


def latex_to_text(source):
    """The words of a LaTeX resume, without the markup, for the agents to read."""
    text = source or ""
    body = re.search(r"\\begin\{document\}(.*?)(?:\\end\{document\}|$)", text, re.S)
    if body:
        text = body.group(1)
    text = re.sub(r"(?<!\\)%.*", "", text)
    text = re.sub(r"\\href\{[^{}]*\}\{([^{}]*)\}", r"\1", text)
    text = _LAYOUT.sub("", text)
    text = re.sub(r"\\item\b(?:\[[^\]]*\])?", "\n- ", text)
    text = re.sub(r"\\\\(?:\[[^\]]*\])?|\\newline\b|\\par\b", "\n", text)
    text = re.sub(r"\\([&%$#_{}])", r"\1", text)
    text = re.sub(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])?", " ", text)
    text = text.replace("{", " ").replace("}", " ").replace("~", " ")
    text = text.replace("---", "\u2014").replace("--", "\u2013")
    lines = (re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line and line != "-")


def editor_master(db_path, profile_id):
    """The newest master in the LaTeX Editor that you have written in, or None."""
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, source FROM resumes WHERE profile_id = ? AND application_id IS NULL"
            " AND source LIKE '%documentclass%' ORDER BY updated_at DESC, id DESC",
            (profile_id,),
        ).fetchall()
    finally:
        conn.close()
    for row in rows:
        if STARTER_MARK not in row["source"]:
            return row["source"]
    return None


def working_facts(db_path, profile_id, candidate=None):
    """What the agents treat as your facts, and where it came from.

    The facts bank wins. When it is empty, your master resume stands in: the
    newest one in the LaTeX Editor, else the one pasted on the Agents tab.
    """
    if candidate is None:
        candidate = get_candidate(db_path, profile_id)
    if candidate["facts"].strip():
        return {"text": candidate["facts"].strip(), "source": "facts"}
    master = editor_master(db_path, profile_id)
    if master:
        text = latex_to_text(master)
        if text:
            return {"text": text[:FACTS_LIMIT], "source": "editor"}
    pasted = candidate.get("resume", "").strip()
    if pasted:
        text = latex_to_text(pasted) if "\\documentclass" in pasted else pasted
        if text:
            return {"text": text[:FACTS_LIMIT], "source": "pasted"}
    return {"text": "", "source": ""}


def with_working_facts(db_path, profile_id, candidate):
    """The candidate, with the facts the agents may use filled in."""
    facts = working_facts(db_path, profile_id, candidate)
    return dict(candidate, facts=facts["text"], facts_source=facts["source"])


def _text(payload, key, limit):
    value = payload[key]
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ApiError(400, "%s must be text" % key)
    if len(value) > limit:
        raise ApiError(400, "%s is longer than %d characters" % (key, limit))
    return value


def _list(value, key, allowed=None):
    if value is None:
        return []
    if isinstance(value, str):
        value = [part for part in value.replace("\n", ",").split(",")]
    if not isinstance(value, list):
        raise ApiError(400, "conditions.%s must be a list" % key)
    out: list = []
    for item in value:
        if not isinstance(item, str):
            raise ApiError(400, "conditions.%s holds text only" % key)
        item = " ".join(item.split())[:ITEM_LIMIT]
        if not item or item.lower() in (seen.lower() for seen in out):
            continue
        if allowed is not None and item not in allowed:
            raise ApiError(400, "conditions.%s: unknown value %r" % (key, item))
        out.append(item)
    if len(out) > LIST_LIMIT:
        raise ApiError(400, "conditions.%s holds at most %d entries" % (key, LIST_LIMIT))
    return out


def clean_conditions(raw, current):
    if not isinstance(raw, dict):
        raise ApiError(400, "conditions must be an object")
    result = dict(current)
    for key in ("roles", "locations", "exclude_keywords", "exclude_companies"):
        if key in raw:
            result[key] = _list(raw[key], key)
    if "work_modes" in raw:
        result["work_modes"] = _list(raw["work_modes"], "work_modes", WORK_MODES)
    if "min_salary" in raw:
        value = raw["min_salary"]
        if value in (None, ""):
            result["min_salary"] = None
        else:
            try:
                number = int(str(value).replace(".", "").replace(",", "").strip())
            except ValueError:
                raise ApiError(400, "conditions.min_salary must be a whole number of euros a year")
            if number < 0 or number > 10000000:
                raise ApiError(400, "conditions.min_salary is out of range")
            result["min_salary"] = number
    if "level" in raw:
        if raw["level"] not in CAREER_LEVELS:
            raise ApiError(400, "conditions.level must be entry, mid, senior or empty")
        result["level"] = raw["level"]
    if "english_only" in raw:
        result["english_only"] = bool(raw["english_only"])
    for key in ("german_level", "english_level"):
        if key in raw:
            value = raw[key] or ""
            if value not in LANGUAGE_LEVELS:
                raise ApiError(400, "conditions.%s must be one of %s" % (key, ", ".join(level for level in LANGUAGE_LEVELS if level)))
            result[key] = value
    for key, limit in (("visa", 200), ("notes", 2000)):
        if key in raw:
            value = raw[key] or ""
            if not isinstance(value, str) or len(value) > limit:
                raise ApiError(400, "conditions.%s must be text of at most %d characters" % (key, limit))
            result[key] = value.strip()
    return result


def clean_engine(raw, current):
    if not isinstance(raw, dict):
        raise ApiError(400, "engine must be an object")
    result = dict(current)
    if "provider" in raw:
        if raw["provider"] not in PROVIDERS:
            raise ApiError(400, "engine.provider must be one of %s" % ", ".join(PROVIDERS))
        result["provider"] = raw["provider"]
    if "model" in raw:
        if raw["model"] not in MODELS:
            raise ApiError(400, "engine.model must be one of %s" % ", ".join(MODELS))
        result["model"] = raw["model"]
    if "daily_calls" in raw:
        try:
            calls = int(raw["daily_calls"])
        except (TypeError, ValueError):
            raise ApiError(400, "engine.daily_calls must be a whole number")
        if calls < 0 or calls > 1000:
            raise ApiError(400, "engine.daily_calls must be between 0 and 1000")
        result["daily_calls"] = calls
    if "auto_daily" in raw:
        result["auto_daily"] = bool(raw["auto_daily"])
    return result


def save_candidate(db_path, profile_id, payload):
    if not isinstance(payload, dict):
        raise ApiError(400, "Expected a JSON object")
    current = get_candidate(db_path, profile_id)
    facts = _text(payload, "facts", FACTS_LIMIT) if "facts" in payload else current["facts"]
    resume = _text(payload, "resume", RESUME_LIMIT) if "resume" in payload else current["resume"]
    conditions = current["conditions"]
    if "conditions" in payload:
        conditions = clean_conditions(payload["conditions"], conditions)
    engine = current["engine"]
    if "engine" in payload:
        engine = clean_engine(payload["engine"], engine)
    conn = connect(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO candidate (profile_id, facts, resume, conditions, engine, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(profile_id) DO UPDATE SET facts = excluded.facts,"
                " resume = excluded.resume, conditions = excluded.conditions,"
                " engine = excluded.engine, updated_at = excluded.updated_at",
                (profile_id, facts, resume, json.dumps(conditions), json.dumps(engine), now_iso()),
            )
    finally:
        conn.close()
    return get_candidate(db_path, profile_id)


# -- runs ------------------------------------------------------------------

def _run_dict(row):
    return {
        "id": row["id"],
        "agent": row["agent"],
        "status": row["status"],
        "summary": row["summary"],
        "log": row["log"],
        "ai_calls": row["ai_calls"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }


def calls_today(db_path, profile_id):
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT COALESCE(SUM(ai_calls), 0) AS calls FROM agent_runs"
            " WHERE profile_id = ? AND substr(started_at, 1, 10) = ?",
            (profile_id, now_iso()[:10]),
        ).fetchone()
    finally:
        conn.close()
    return row["calls"]


def list_runs(db_path, profile_id, limit=30):
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM agent_runs WHERE profile_id = ? ORDER BY id DESC LIMIT ?",
            (profile_id, limit),
        ).fetchall()
    finally:
        conn.close()
    return [_run_dict(row) for row in rows]


def start_run(db_path, profile_id, agent, summary=""):
    conn = connect(db_path)
    try:
        with conn:
            cursor = conn.execute(
                "INSERT INTO agent_runs (profile_id, agent, status, summary, log, ai_calls, started_at)"
                " VALUES (?, ?, 'running', ?, '', 0, ?)",
                (profile_id, agent, (summary or "")[:500], now_iso()),
            )
            run_id = cursor.lastrowid
        return _run_dict(conn.execute("SELECT * FROM agent_runs WHERE id = ?", (run_id,)).fetchone())
    finally:
        conn.close()


def update_run(db_path, profile_id, run_id, payload):
    """Append to a run's log, count its AI calls, and close it when it is done."""
    if not isinstance(payload, dict):
        raise ApiError(400, "Expected a JSON object")
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM agent_runs WHERE id = ? AND profile_id = ?", (run_id, profile_id)
        ).fetchone()
        if row is None:
            raise ApiError(404, "Run not found")
        status = payload.get("status", row["status"])
        if status not in RUN_STATES:
            raise ApiError(400, "status must be one of %s" % ", ".join(RUN_STATES))
        summary = payload.get("summary", row["summary"])
        if not isinstance(summary, str):
            raise ApiError(400, "summary must be text")
        log = row["log"]
        line = payload.get("log")
        if line:
            if not isinstance(line, str):
                raise ApiError(400, "log must be text")
            log = (log + ("\n" if log else "") + line)[-RUN_LOG_LIMIT:]
        added = payload.get("ai_calls", 0)
        if not isinstance(added, int) or added < 0 or added > 1000:
            raise ApiError(400, "ai_calls must be a small whole number")
        finished = row["finished_at"]
        if status != "running" and not finished:
            finished = now_iso()
        with conn:
            conn.execute(
                "UPDATE agent_runs SET status = ?, summary = ?, log = ?,"
                " ai_calls = ai_calls + ?, finished_at = ? WHERE id = ?",
                (status, summary[:500], log, added, finished, run_id),
            )
        return _run_dict(conn.execute("SELECT * FROM agent_runs WHERE id = ?", (run_id,)).fetchone())
    finally:
        conn.close()


# -- queue -----------------------------------------------------------------

def _item_dict(row):
    return {
        "id": row["id"],
        "application_id": row["application_id"],
        "agent": row["agent"],
        "kind": row["kind"],
        "title": row["title"],
        "detail": row["detail"],
        "state": row["state"],
        "created_at": row["created_at"],
        "decided_at": row["decided_at"],
    }


def list_queue(db_path, profile_id, state="pending", limit=100):
    conn = connect(db_path)
    try:
        if state == "all":
            rows = conn.execute(
                "SELECT * FROM agent_queue WHERE profile_id = ? ORDER BY id DESC LIMIT ?",
                (profile_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM agent_queue WHERE profile_id = ? AND state = ? ORDER BY id DESC LIMIT ?",
                (profile_id, state, limit),
            ).fetchall()
    finally:
        conn.close()
    return [_item_dict(row) for row in rows]


def add_queue_item(db_path, profile_id, agent, payload):
    if not isinstance(payload, dict):
        raise ApiError(400, "Expected a JSON object")
    kind = payload.get("kind", "note")
    if kind not in QUEUE_KINDS:
        raise ApiError(400, "kind must be one of %s" % ", ".join(QUEUE_KINDS))
    title = payload.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ApiError(400, "A title is required")
    detail = payload.get("detail") or ""
    if not isinstance(detail, str) or len(detail) > 20000:
        raise ApiError(400, "detail must be text of at most 20000 characters")
    app_id = payload.get("application_id")
    conn = connect(db_path)
    try:
        if app_id is not None:
            if not isinstance(app_id, int):
                raise ApiError(400, "application_id must be a job id")
            found = conn.execute(
                "SELECT id FROM applications WHERE id = ? AND profile_id = ?", (app_id, profile_id)
            ).fetchone()
            if found is None:
                raise ApiError(404, "Application not found")
            # One open question per job and kind: a rerun refreshes it.
            existing = conn.execute(
                "SELECT id FROM agent_queue WHERE profile_id = ? AND application_id = ?"
                " AND kind = ? AND state = 'pending'",
                (profile_id, app_id, kind),
            ).fetchone()
            if existing is not None:
                with conn:
                    conn.execute(
                        "UPDATE agent_queue SET title = ?, detail = ?, agent = ? WHERE id = ?",
                        (title.strip()[:300], detail, agent, existing["id"]),
                    )
                return _item_dict(conn.execute(
                    "SELECT * FROM agent_queue WHERE id = ?", (existing["id"],)
                ).fetchone())
        with conn:
            cursor = conn.execute(
                "INSERT INTO agent_queue (profile_id, application_id, agent, kind, title, detail, state, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
                (profile_id, app_id, agent, kind, title.strip()[:300], detail, now_iso()),
            )
            item_id = cursor.lastrowid
        return _item_dict(conn.execute("SELECT * FROM agent_queue WHERE id = ?", (item_id,)).fetchone())
    finally:
        conn.close()


def decide_queue_item(db_path, profile_id, item_id, payload):
    if not isinstance(payload, dict):
        raise ApiError(400, "Expected a JSON object")
    state = payload.get("state")
    if state not in QUEUE_STATES:
        raise ApiError(400, "state must be one of %s" % ", ".join(QUEUE_STATES))
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM agent_queue WHERE id = ? AND profile_id = ?", (item_id, profile_id)
        ).fetchone()
        if row is None:
            raise ApiError(404, "Queue item not found")
        with conn:
            conn.execute(
                "UPDATE agent_queue SET state = ?, decided_at = ? WHERE id = ?",
                (state, None if state == "pending" else now_iso(), item_id),
            )
        return _item_dict(conn.execute("SELECT * FROM agent_queue WHERE id = ?", (item_id,)).fetchone())
    finally:
        conn.close()


# -- the Agents tab ----------------------------------------------------------

def crew_overview(db_path, profile_id):
    """Everything the Agents tab draws in one request."""
    candidate = get_candidate(db_path, profile_id)
    facts = working_facts(db_path, profile_id, candidate)
    engine = candidate["engine"]
    used = calls_today(db_path, profile_id)
    return {
        "engine": engine,
        "ai": engine_status(engine),
        "calls_today": used,
        "calls_left": max(0, engine["daily_calls"] - used),
        "runs": list_runs(db_path, profile_id),
        "queue": list_queue(db_path, profile_id),
        "facts_ready": bool(facts["text"]),
        "facts_source": facts["source"],
    }
