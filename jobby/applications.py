"""Jobby — Jobs: validation, storage, the trash and imports."""

from datetime import datetime
import os
import re
import shutil
from urllib.parse import parse_qsl, urlencode, urlsplit

from jobby.config import APPLICATION_COLUMNS, ApiError, DEFAULT_SETTINGS, SETTING_LIMITS, TEXT_LIMITS, _date, _match_pct, _phase, _status, _str, _work_mode, now_iso, today_iso, tolerant_match_pct, update_clause
from jobby.db import app_dict, connect, event_dict, forget_sent, record_sent, uploads_root
from jobby.documents import list_documents, resume_file_folder



def clean_create(payload):
    if not isinstance(payload, dict):
        raise ApiError(400, "Expected a JSON object")
    company = _str(payload, "company", TEXT_LIMITS["company"])
    role = _str(payload, "role", TEXT_LIMITS["role"])
    if not company:
        raise ApiError(400, "Company is required")
    if not role:
        raise ApiError(400, "Role is required")
    phase = _phase(payload, "applied")
    applied_on = _date(payload, "applied_on") or ""
    if phase == "to_apply":
        status = "applied"
        applied_on = ""
    else:
        status = _status(payload, "applied")
        applied_on = applied_on or today_iso()
    data = {
        "company": company,
        "role": role,
        "status": status,
        "phase": phase,
        "work_mode": _work_mode(payload, "onsite"),
        "applied_on": applied_on,
        "next_step_on": _date(payload, "next_step_on"),
        "deadline": _date(payload, "deadline"),
        "match_pct": _match_pct(payload),
    }
    for key, limit in TEXT_LIMITS.items():
        if key in ("company", "role"):
            continue
        data[key] = _str(payload, key, limit)
    return data




def clean_patch(payload):
    if not isinstance(payload, dict):
        raise ApiError(400, "Expected a JSON object")
    data = {}
    for key, limit in TEXT_LIMITS.items():
        if key in payload:
            data[key] = _str(payload, key, limit)
    if "company" in data and not data["company"]:
        raise ApiError(400, "Company cannot be empty")
    if "role" in data and not data["role"]:
        raise ApiError(400, "Role cannot be empty")
    if "status" in payload:
        data["status"] = _status(payload)
    if "work_mode" in payload:
        data["work_mode"] = _work_mode(payload)
    if "phase" in payload:
        data["phase"] = _phase(payload)
    if "applied_on" in payload:
        data["applied_on"] = _date(payload, "applied_on") or ""
    if "next_step_on" in payload:
        data["next_step_on"] = _date(payload, "next_step_on")
    if "deadline" in payload:
        data["deadline"] = _date(payload, "deadline")
    if payload.get("mark_reviewed") is True:
        data["reviewed_at"] = now_iso()
    if "match_pct" in payload:
        data["match_pct"] = _match_pct(payload)
    return data




# --------------------------------------------------------------------------
# Data access
# --------------------------------------------------------------------------

def get_settings(db_path, profile_id):
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT key, value FROM settings WHERE profile_id = ?", (profile_id,)
        ).fetchall()
    finally:
        conn.close()
    stored = {row["key"]: row["value"] for row in rows}
    settings = dict(DEFAULT_SETTINGS)
    for key in DEFAULT_SETTINGS:
        try:
            value = int(stored.get(key, DEFAULT_SETTINGS[key]))
        except (TypeError, ValueError):
            continue
        low, high = SETTING_LIMITS[key]
        settings[key] = max(low, min(high, value))
    return settings




def save_settings(db_path, profile_id, payload):
    if not isinstance(payload, dict):
        raise ApiError(400, "Expected a JSON object")
    updates = {}
    for key, (low, high) in SETTING_LIMITS.items():
        if key not in payload:
            continue
        raw = payload[key]
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            raise ApiError(400, "%s must be a whole number" % key)
        try:
            value = int(str(raw).strip())
        except ValueError:
            raise ApiError(400, "%s must be a whole number" % key)
        if value < low or value > high:
            raise ApiError(400, "%s must be between %d and %d" % (key, low, high))
        updates[key] = value
    if not updates:
        raise ApiError(400, "No goal values provided")
    conn = connect(db_path)
    try:
        conn.executemany(
            "INSERT INTO settings (profile_id, key, value) VALUES (?, ?, ?)"
            " ON CONFLICT(profile_id, key) DO UPDATE SET value = excluded.value",
            [(profile_id, key, str(value)) for key, value in updates.items()],
        )
        conn.commit()
    finally:
        conn.close()
    return get_settings(db_path, profile_id)




def list_applications(db_path, profile_id, trashed=False):
    conn = connect(db_path)
    try:
        if trashed:
            rows = conn.execute(
                "SELECT * FROM applications"
                " WHERE profile_id = ? AND deleted_at IS NOT NULL"
                " ORDER BY deleted_at DESC, id DESC",
                (profile_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM applications"
                " WHERE profile_id = ? AND deleted_at IS NULL"
                " ORDER BY applied_on DESC, id DESC",
                (profile_id,),
            ).fetchall()
        return [app_dict(row) for row in rows]
    finally:
        conn.close()




def get_application(db_path, profile_id, app_id):
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM applications WHERE id = ? AND profile_id = ?",
            (app_id, profile_id),
        ).fetchone()
        if row is None:
            raise ApiError(404, "Application not found")
        events = conn.execute(
            "SELECT * FROM status_events WHERE application_id = ? ORDER BY id ASC",
            (app_id,),
        ).fetchall()
        return (
            app_dict(row),
            [event_dict(event) for event in events],
            list_documents(conn, app_id),
        )
    finally:
        conn.close()




# Legal forms a company name carries in one listing and drops in the next:
# "Siemens AG" and "Siemens" are the same employer. Only whole words at the end
# of the name are removed, so "Agile Co-op" keeps its "Co-op".
COMPANY_SUFFIXES = (
    "gmbh & co kg", "ag & co kg", "se & co kg",
    "gmbh", "ggmbh", "mbh", "ag", "se", "kg", "kgaa", "ohg", "ug", "e v", "ev",
    "inc", "llc", "ltd", "limited", "corp", "corporation", "co", "company",
    "plc", "lp", "llp", "bv", "nv", "sa", "sas", "sarl", "srl", "spa", "ab", "as", "oy",
)

# The gender note German postings add to a title: (m/w/d), (f/m/x), (all genders)...
GENDER_NOTE = re.compile(
    r"\(\s*(?:[mwfdxi]\*?(?:\s*[/|,]\s*[mwfdxi]\*?)+|all\s+genders?|gn\*?|d\*?)\s*\)",
    re.IGNORECASE,
)

# Query parameters that say how you reached a posting, not which posting it is.
TRACKING_PARAMS = {
    "gclid", "fbclid", "msclkid", "dclid", "yclid", "mc_cid", "mc_eid", "_hsenc", "_hsmi",
    "trk", "trkinfo", "trackingid", "refid", "ref", "referrer", "src", "source", "gh_src",
    "lever-source", "lever-origin", "lever-via", "campaign", "cmp", "ccuid", "origin",
    "from", "position", "pagenum", "searchid", "sessionid", "eboarduid", "ebp", "share",
    "sharesource", "utm",
}


# Pages that list every opening rather than one: two jobs that both link to a
# company's careers page are not the same posting.
GENERIC_PATH_SEGMENTS = {
    "", "career", "careers", "job", "jobs", "karriere", "stellen", "stellenangebote",
    "jobsuche", "jobboerse", "vacancies", "openings", "positions", "opportunities",
    "join-us", "joinus", "work-with-us", "apply", "search", "en", "de", "index.html",
}


def _squash(value):
    return " ".join(str(value or "").split()).casefold()


def company_key(company):
    """A company name with its legal form, punctuation and casing taken off."""
    text = _squash(company).replace(".", " ").replace(",", " ")
    text = re.sub(r"[^\w&+]+", " ", text).strip()
    text = " ".join(text.split())
    changed = True
    while changed and text:
        changed = False
        for suffix in COMPANY_SUFFIXES:
            if text == suffix:
                continue
            if text.endswith(" " + suffix):
                text = text[: -len(suffix) - 1].strip()
                changed = True
    return text


def role_key(role):
    """A job title without the gender note, punctuation spacing or casing."""
    text = GENDER_NOTE.sub(" ", str(role or ""))
    text = re.sub(r"[\u2010-\u2015]", "-", text)
    text = re.sub(r"\s*([-/|,])\s*", r" \1 ", text)
    return _squash(text)


def job_key(company, role):
    """What makes two rows the same posting by name."""
    return company_key(company) + "\u0000" + role_key(role)


def url_key(url):
    """The posting a link points at, whatever tracking it picked up on the way.

    Scheme, "www.", a trailing slash, the fragment and tracking parameters do not
    count; parameters that pick the posting (?gh_jid=, ?currentJobId=) do. A value
    that is not a web address, or a link to a careers page rather than to one
    posting, gives no key, so it never matches anything.
    """
    text = str(url or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text if "://" in text else "https://" + text)
    except ValueError:
        return ""
    host = (parts.hostname or "").casefold()
    if host.startswith("www."):
        host = host[4:]
    if "." not in host:
        return ""
    query = sorted(
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=False)
        if key.casefold() not in TRACKING_PARAMS and not key.casefold().startswith("utm_")
    )
    path = re.sub(r"/+", "/", parts.path).rstrip("/")
    if not query and path.rsplit("/", 1)[-1].casefold() in GENERIC_PATH_SEGMENTS:
        return ""
    return host + path + ("?" + urlencode(query) if query else "")


class JobIndex:
    """The jobs a profile has, looked up by name and by posting link."""

    def __init__(self):
        self.by_name: dict = {}
        self.by_url: dict = {}

    def add(self, ref, company, role, url):
        self.by_name.setdefault(job_key(company, role), ref)
        key = url_key(url)
        if key:
            self.by_url.setdefault(key, ref)

    def find(self, company, role, url):
        """The job this one repeats and why, or (None, "")."""
        key = url_key(url)
        if key and key in self.by_url:
            return self.by_url[key], "url"
        ref = self.by_name.get(job_key(company, role))
        if ref is not None:
            return ref, "name"
        return None, ""


def duplicate_jobs(db_path, profile_id, company, role, job_url=""):
    """Jobs already on this profile that are the same posting.

    The same posting is the same link once tracking is stripped, or the same
    company and role once legal forms, gender notes and casing are. Trashed
    jobs do not count: a posting you threw away is one you may genuinely want
    to add again.
    """
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, company, role, job_url, status, phase, applied_on FROM applications"
            " WHERE profile_id = ? AND deleted_at IS NULL"
            " ORDER BY id ASC",
            (profile_id,),
        ).fetchall()
    finally:
        conn.close()
    name = job_key(company, role)
    link = url_key(job_url)
    matches = []
    for row in rows:
        if link and url_key(row["job_url"]) == link:
            reason = "url"
        elif job_key(row["company"], row["role"]) == name:
            reason = "name"
        else:
            continue
        matches.append(
            {
                "id": row["id"],
                "company": row["company"],
                "role": row["role"],
                "status": row["status"],
                "phase": row["phase"],
                "applied_on": row["applied_on"] or "",
                "reason": reason,
            }
        )
    return matches




def create_application(db_path, profile_id, data):
    stamp = now_iso()
    conn = connect(db_path)
    try:
        columns = list(data.keys()) + ["profile_id", "created_at", "updated_at"]
        values = list(data.values()) + [profile_id, stamp, stamp]
        placeholders = ", ".join("?" for _ in columns)
        cursor = conn.execute(
            "INSERT INTO applications (%s) VALUES (%s)"
            % (", ".join(columns), placeholders),
            values,
        )
        app_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO status_events (application_id, from_status, to_status, created_at)"
            " VALUES (?, ?, ?, ?)",
            (app_id, None, data["status"], stamp),
        )
        if data.get("phase", "applied") != "to_apply":
            record_sent(conn, profile_id, app_id, data.get("applied_on") or stamp)
        conn.commit()
        row = conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
        return app_dict(row)
    finally:
        conn.close()




def update_application(db_path, profile_id, app_id, data):
    stamp = now_iso()
    conn = connect(db_path)
    try:
        current = conn.execute(
            "SELECT * FROM applications WHERE id = ? AND profile_id = ?",
            (app_id, profile_id),
        ).fetchone()
        if current is None:
            raise ApiError(404, "Application not found")
        if not data:
            return app_dict(current)
        target_phase = data.get("phase", current["phase"])
        if target_phase == "to_apply":
            data["phase"] = "to_apply"
            data["applied_on"] = ""
            data["status"] = "applied"
        elif "phase" in data or "applied_on" in data:
            if not data.get("applied_on"):
                data["applied_on"] = current["applied_on"] or today_iso()
        assignments = update_clause(data, APPLICATION_COLUMNS)
        conn.execute(
            "UPDATE applications SET %s, updated_at = ? WHERE id = ?" % assignments,
            list(data.values()) + [stamp, app_id],
        )
        new_status = data.get("status")
        if new_status and new_status != current["status"]:
            conn.execute(
                "INSERT INTO status_events (application_id, from_status, to_status, created_at)"
                " VALUES (?, ?, ?, ?)",
                (app_id, current["status"], new_status, stamp),
            )
        row = conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
        if row["phase"] == "to_apply":
            # Back to the saved list: it was never sent after all.
            forget_sent(conn, app_id)
        else:
            record_sent(conn, profile_id, app_id, row["applied_on"] or stamp)
        conn.commit()
        return app_dict(row)
    finally:
        conn.close()




def soft_delete_application(db_path, profile_id, app_id):
    """Move a job to the trash. Its documents stay on disk until it is purged."""
    stamp = now_iso()
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM applications WHERE id = ? AND profile_id = ?",
            (app_id, profile_id),
        ).fetchone()
        if row is None:
            raise ApiError(404, "Application not found")
        if not row["deleted_at"]:
            conn.execute(
                "UPDATE applications SET deleted_at = ?, updated_at = ? WHERE id = ?",
                (stamp, stamp, app_id),
            )
            conn.commit()
        updated = conn.execute(
            "SELECT * FROM applications WHERE id = ?", (app_id,)
        ).fetchone()
        return app_dict(updated)
    finally:
        conn.close()




def restore_application(db_path, profile_id, app_id):
    stamp = now_iso()
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM applications WHERE id = ? AND profile_id = ?",
            (app_id, profile_id),
        ).fetchone()
        if row is None:
            raise ApiError(404, "Application not found")
        if not row["deleted_at"]:
            raise ApiError(400, "That job is not in the trash")
        conn.execute(
            "UPDATE applications SET deleted_at = NULL, updated_at = ? WHERE id = ?",
            (stamp, app_id),
        )
        # A job trashed before the ledger existed still counts as sent.
        conn.execute(
            "INSERT OR IGNORE INTO sent_log (application_id, profile_id, sent_on)"
            " SELECT id, profile_id, substr("
            "COALESCE(NULLIF(applied_on, ''), created_at), 1, 10)"
            " FROM applications WHERE id = ? AND phase != 'to_apply'",
            (app_id,),
        )
        conn.commit()
        updated = conn.execute(
            "SELECT * FROM applications WHERE id = ?", (app_id,)
        ).fetchone()
        return app_dict(updated)
    finally:
        conn.close()




def purge_trash(db_path, profile_id):
    """Permanently remove every trashed job, its rows and its uploaded files."""
    conn = connect(db_path)
    try:
        ids = [
            row["id"]
            for row in conn.execute(
                "SELECT id FROM applications WHERE deleted_at IS NOT NULL AND profile_id = ?",
                (profile_id,),
            ).fetchall()
        ]
        if not ids:
            return {"deleted": 0, "files": 0}
        placeholders = ",".join("?" for _ in ids)
        files = conn.execute(
            "SELECT COUNT(*) AS count FROM documents WHERE application_id IN (%s)" % placeholders,
            ids,
        ).fetchone()["count"]
        # A tailored resume belongs to its job; deleting the job deletes it too.
        resume_ids = [
            row["id"]
            for row in conn.execute(
                "SELECT id FROM resumes WHERE application_id IN (%s)" % placeholders,
                ids,
            ).fetchall()
        ]
        if resume_ids:
            conn.execute(
                "DELETE FROM resume_files WHERE resume_id IN (%s)"
                % ",".join("?" for _ in resume_ids),
                resume_ids,
            )
        conn.execute(
            "DELETE FROM resumes WHERE application_id IN (%s)" % placeholders, ids
        )
        conn.execute(
            "DELETE FROM applications WHERE deleted_at IS NOT NULL AND profile_id = ?",
            (profile_id,),
        )
        conn.commit()
    finally:
        conn.close()
    for app_id in ids:
        shutil.rmtree(os.path.join(uploads_root(db_path), str(app_id)), ignore_errors=True)
    for resume_id in resume_ids:
        shutil.rmtree(resume_file_folder(db_path, resume_id), ignore_errors=True)
    return {"deleted": len(ids), "files": files}




def purge_application(db_path, profile_id, app_id):
    """Permanently remove a trashed job, its rows and its uploaded files."""
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM applications WHERE id = ? AND profile_id = ?",
            (app_id, profile_id),
        ).fetchone()
        if row is None:
            raise ApiError(404, "Application not found")
        if not row["deleted_at"]:
            raise ApiError(400, "Move the job to the trash before deleting it permanently")
        resume_ids = [
            row["id"]
            for row in conn.execute(
                "SELECT id FROM resumes WHERE application_id = ?", (app_id,)
            ).fetchall()
        ]
        for resume_id in resume_ids:
            conn.execute(
                "DELETE FROM resume_files WHERE resume_id = ?", (resume_id,)
            )
        conn.execute("DELETE FROM resumes WHERE application_id = ?", (app_id,))
        conn.execute("DELETE FROM applications WHERE id = ?", (app_id,))
        conn.commit()
    finally:
        conn.close()
    shutil.rmtree(os.path.join(uploads_root(db_path), str(app_id)), ignore_errors=True)
    for resume_id in resume_ids:
        shutil.rmtree(resume_file_folder(db_path, resume_id), ignore_errors=True)




# What other tools call the last day a posting takes applications.
DEADLINE_ALIASES = ("apply_by", "application_deadline", "closing_date", "valid_through", "validthrough", "expires")


def tolerant_date(value):
    """A date from a file as YYYY-MM-DD, or None when it cannot be read."""
    text = _flat_text(value)
    if not text:
        return None
    match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if match:
        year, month, day = match.groups()
    else:
        match = re.match(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$", text)
        if not match:
            return None
        day, month, year = match.groups()
    try:
        return datetime(int(year), int(month), int(day)).strftime("%Y-%m-%d")
    except ValueError:
        return None




# Analysis a file may carry next to a posting, by the column it is stored in.
# The first name is the column itself; the rest are what other tools call it.
IMPORT_FIT_FIELDS = (
    ("fit_reasons", ("fit_reasons", "why_it_matches", "why_it_fits", "match_reasons")),
    (
        "fit_gaps",
        ("fit_gaps", "important_missing_requirements", "missing_requirements", "gaps"),
    ),
)




def _flat_text(value):
    """A file's value as text: lists become bullet lines, numbers become digits."""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return "\n".join(
            "- " + _flat_text(item) for item in value if _flat_text(item)
        )
    if isinstance(value, dict):
        return "\n".join(
            "- %s: %s" % (key, _flat_text(item))
            for key, item in value.items()
            if _flat_text(item)
        )
    return str(value).strip()




def _has_text(row, key):
    return bool(_flat_text(row.get(key)))




def _clamp_import_text(row):
    """Shorten a field the app would reject instead of losing the whole posting."""
    for key, limit in TEXT_LIMITS.items():
        value = row.get(key)
        if not isinstance(value, str):
            continue
        value = value.strip()
        if len(value) > limit:
            row[key] = value[: limit - 1].rstrip() + "\u2026"
        else:
            row[key] = value
    return row




def prepare_import_row(item):
    """Fill in what an exported file leaves out.

    A row that names neither a phase nor a stage was never sent anywhere: it is
    a posting worth applying to, so it lands in *To apply* rather than appearing
    as an application you already made. Any analysis and match estimate the file
    carries is kept: why the job fits and what it asks for that is missing go
    into their own fields, whatever the file calls them.

    Long text is shortened rather than rejected: an aggregator listing often
    carries a source or URL past the app's limit, and dropping the posting
    because of it would silently lose a job the file did list.
    """
    if not isinstance(item, dict):
        return item
    row = _clamp_import_text(dict(item))
    # Files write "To apply" or "Rejected" where the API wants an exact value.
    for key in ("phase", "status", "work_mode"):
        if isinstance(row.get(key), str):
            row[key] = re.sub(r"[\s-]+", "_", row[key].strip().lower())
    if not _has_text(row, "phase") and not _has_text(row, "status"):
        row["phase"] = "to_apply"
    if not _has_text(row, "match_pct"):
        for key in ("estimated_match_pct", "match_percentage", "resume_match_pct", "match"):
            if _has_text(row, key):
                row["match_pct"] = row[key]
                break
    row["match_pct"] = tolerant_match_pct(row.get("match_pct"))
    if not _has_text(row, "deadline"):
        for key in DEADLINE_ALIASES:
            if _has_text(row, key):
                row["deadline"] = row[key]
                break
    # A deadline a file wrote some other way is dropped rather than failing the row.
    row["deadline"] = tolerant_date(row.get("deadline"))

    for key in ("notes", "personal_notes"):
        text = _flat_text(row.get(key))
        if text:
            row["notes"] = text
            break
    else:
        row["notes"] = ""
    for column, aliases in IMPORT_FIT_FIELDS:
        for key in aliases:
            text = _flat_text(row.get(key))
            if text:
                row[column] = text
                break
    # The fit text may have come from a list just now; shorten it like the rest.
    return _clamp_import_text(row)




def import_applications(db_path, profile_id, items, force=False, dry_run=False, actor=None):
    """Insert rows from a file, leaving out jobs the profile already has.

    A file lists postings, not applications, so importing the same one twice used
    to double every job. Rows matching an existing company and role are counted
    as duplicates and reported instead, unless force is set — the import dialog
    asks which of the two the user wants before it comes this far.
    """
    if not isinstance(items, list):
        raise ApiError(400, "Import expects a JSON array of applications")
    stamp = now_iso()
    imported = 0
    skipped = 0
    problems = []
    duplicates = []
    conn = connect(db_path)
    try:
        known = JobIndex()
        if not force:
            for row in conn.execute(
                "SELECT id, company, role, job_url FROM applications"
                " WHERE profile_id = ? AND deleted_at IS NULL",
                (profile_id,),
            ).fetchall():
                known.add(row["id"], row["company"], row["role"], row["job_url"])
        for index, item in enumerate(items):
            try:
                data = clean_create(prepare_import_row(item))
            except ApiError as error:
                skipped += 1
                company = item.get("company") if isinstance(item, dict) else None
                problems.append(
                    {
                        "row": index + 1,
                        "company": _flat_text(company)[:160],
                        "reason": error.message,
                    }
                )
                continue
            existing, reason = (
                known.find(data["company"], data["role"], data["job_url"])
                if not force
                else (None, "")
            )
            if existing is not None:
                skipped += 1
                duplicate = {
                    "row": index + 1,
                    "company": data["company"],
                    "role": data["role"],
                    "reason": reason,
                }
                # A dry run writes nothing, so a repeat within the file can only
                # name the row it repeats.
                if isinstance(existing, tuple):
                    duplicate["existing_id"] = None
                    duplicate["existing_row"] = existing[1]
                else:
                    duplicate["existing_id"] = existing
                duplicates.append(duplicate)
                continue
            if dry_run:
                if not force:
                    known.add(("row", index + 1), data["company"], data["role"], data["job_url"])
                imported += 1
                continue
            columns = list(data.keys()) + ["profile_id", "created_at", "updated_at"]
            values = list(data.values()) + [profile_id, stamp, stamp]
            cursor = conn.execute(
                "INSERT INTO applications (%s) VALUES (%s)"
                % (", ".join(columns), ", ".join("?" for _ in columns)),
                values,
            )
            conn.execute(
                "INSERT INTO status_events (application_id, from_status, to_status, created_at)"
                " VALUES (?, ?, ?, ?)",
                (cursor.lastrowid, None, data["status"], stamp),
            )
            if data.get("phase", "applied") != "to_apply":
                record_sent(
                    conn, profile_id, cursor.lastrowid, data.get("applied_on") or stamp
                )
            if not force:
                known.add(cursor.lastrowid, data["company"], data["role"], data["job_url"])
            if actor:
                conn.execute(
                    "INSERT INTO job_activity (application_id, actor, action, detail, created_at)"
                    " VALUES (?, ?, 'imported it', '', ?)",
                    (cursor.lastrowid, actor, stamp),
                )
            imported += 1
        if not dry_run:
            conn.commit()
    finally:
        conn.close()
    return imported, skipped, problems, duplicates
