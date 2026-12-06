"""Jobby — Scripts on this computer that work on the list: their key and their trail.

The dashboard proves who it is with a token only its own page can read and an
Origin only its own page sends. A script has neither, so it presents the agent
key instead: a random string kept in a file beside the database. Anything that
can read that file can already read the database itself, so the key grants
nothing the file system had not; what it adds is that a web page in a browser
cannot get it, which is what the dashboard's checks are there to stop.

A request made with the key names the agent behind it (X-Jobby-Agent), and the
changes it makes to a job are written to that job's activity, so the timeline
shows what a script did and which one did it.
"""

import hmac
import os
import re
import secrets
import threading

from jobby.db import connect
from jobby.config import now_iso


AGENT_KEY_FILE = "agent-key"

DEFAULT_AGENT = "agent"

_lock = threading.Lock()


def agent_key_path(db_path):
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), AGENT_KEY_FILE)


def ensure_agent_key(db_path):
    """The agent key for this database, made the first time it is asked for."""
    path = agent_key_path(db_path)
    with _lock:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                key = handle.read().strip()
            if key:
                return key
        except FileNotFoundError:
            pass
        key = secrets.token_urlsafe(32)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # Readable by this user only, like the database it opens.
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(key + "\n")
        return key


def agent_key_matches(db_path, presented):
    presented = (presented or "").strip()
    if not presented:
        return False
    return hmac.compare_digest(presented, ensure_agent_key(db_path))


def clean_agent_name(value):
    """An agent's name as the timeline shows it: short, plain, never empty."""
    text = re.sub(r"[^A-Za-z0-9 _.\-]+", "", str(value or "")).strip()
    text = " ".join(text.split())[:40]
    return text or DEFAULT_AGENT


# What the timeline calls each field an agent can change.
FIELD_LABELS = {
    "company": "company",
    "role": "role",
    "status": "stage",
    "phase": "phase",
    "work_mode": "location type",
    "location": "location",
    "source": "source",
    "job_url": "link",
    "salary": "salary",
    "contact_name": "contact",
    "contact_email": "contact",
    "next_step": "next step",
    "next_step_on": "next step",
    "deadline": "apply-by date",
    "applied_on": "applied date",
    "description": "description",
    "notes": "notes",
    "match_pct": "match",
    "fit_reasons": "fit",
    "fit_gaps": "fit",
    "reviewed_at": "review",
}


def changed_fields(data, before):
    """The labels of the fields a change actually altered, in a stable order."""
    labels = []
    for key, label in FIELD_LABELS.items():
        if key not in data:
            continue
        if before is not None and key in before and before[key] == data[key]:
            continue
        if label not in labels:
            labels.append(label)
    return labels


def log_activity(db_path, app_id, actor, action, detail="", conn=None):
    own = conn is None
    if own:
        conn = connect(db_path)
    try:
        conn.execute(
            "INSERT INTO job_activity (application_id, actor, action, detail, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (app_id, actor, action, detail[:300], now_iso()),
        )
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def list_activity(conn, app_id):
    return [
        {key: row[key] for key in row.keys()}
        for row in conn.execute(
            "SELECT id, actor, action, detail, created_at FROM job_activity"
            " WHERE application_id = ? ORDER BY id ASC",
            (app_id,),
        ).fetchall()
    ]
