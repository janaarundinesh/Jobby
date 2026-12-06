"""Jobby — The job scout: new postings in Germany, checked against your rules.

Two free sources, no account needed:

- **Bundesagentur für Arbeit** (the federal job board, the largest in Germany),
  searched once per role in your conditions.
- **Arbeitnow**, a Germany-focused board with many English-speaking jobs.

Everything here is plain code: the scout spends no AI. A posting is kept only
when it passes your conditions (role, place, work mode, level, words and
companies to skip) and is not already on your list; the best of those, by a
cheap keyword score, are saved to To apply for the fit checker.
"""

import base64
import json
import re
import urllib.parse
import urllib.request
from html.parser import HTMLParser

from jobby.config import TEXT_LIMITS


BA_SEARCH = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v4/app/jobs"
BA_DETAILS = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v4/jobdetails/"
BA_PUBLIC = "https://www.arbeitsagentur.de/jobsuche/jobdetail/"
BA_KEY = "jobboerse-jobsuche"  # the public client id the board's own site uses

ARBEITNOW = "https://www.arbeitnow.com/api/job-board-api"
ARBEITNOW_PAGES = 3

USER_AGENT = "Jobby/1.0 (personal job tracker)"
TIMEOUT = 20

# Place names that mean "anywhere": no city filter.
ANYWHERE = {"germany", "deutschland", "anywhere", "anywhere in germany", "bundesweit",
            "whole germany", "all of germany", "remote", "remote (germany)", "de"}

# Words that say nothing about which job it is.
GENERIC = {"junior", "entry", "level", "entry-level", "graduate", "the", "and", "or", "of",
           "für", "fuer", "m/w/d", "w/m/d", "m/f/d", "f/m/d", "all", "genders", "in", "a",
           "1st", "2nd", "first", "second", "1.", "2.", "/"}

SENIOR = re.compile(
    r"\b(senior|sr\.?|lead|leiter|leitung|principal|staff|head|architect|architekt|"
    r"manager|director|direktor|teamlead|teamleiter|expert|experte)\b",
    re.I,
)

# Common words that tell a German posting from an English one.
GERMAN_WORDS = {"und", "der", "die", "das", "mit", "für", "wir", "sie", "ihre", "eine",
                "bei", "auf", "zu", "von", "ist", "unser", "unsere", "kenntnisse", "aufgaben"}
ENGLISH_WORDS = {"and", "the", "with", "for", "we", "you", "your", "our", "are", "of",
                 "to", "experience", "skills", "team", "is", "will"}


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ("br", "p", "li", "div", "h1", "h2", "h3", "h4", "tr"):
            self.parts.append("\n")
        if tag == "li":
            self.parts.append("- ")

    def handle_data(self, data):
        self.parts.append(data)


def html_to_text(value):
    if not value:
        return ""
    parser = _Text()
    try:
        parser.feed(value)
        parser.close()
    except Exception:  # a broken page still gives what it had
        pass
    text = "".join(parser.parts)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n\s*", "\n\n", text)
    return text.strip()


def fetch_json(url, headers=None):
    request = urllib.request.Request(
        url, headers=dict({"User-Agent": USER_AGENT, "Accept": "application/json"}, **(headers or {}))
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


# -- language and matching -------------------------------------------------

def tokens(text):
    return re.findall(r"[a-zäöüß0-9+#.]+", (text or "").lower())


def language_of(text):
    """'en', 'de' or '' for a posting's text, by its most common short words."""
    words = tokens(text)[:600]
    if len(words) < 20:
        return ""
    german = sum(1 for word in words if word in GERMAN_WORDS)
    english = sum(1 for word in words if word in ENGLISH_WORDS)
    if english > german * 1.3:
        return "en"
    if german > english * 1.3:
        return "de"
    return ""


def role_terms(role):
    return [word for word in tokens(role) if word not in GENERIC and len(word) > 1 or word in ("c", "r")]


def matches_role(title, roles, extra=""):
    """True when every telling word of one of your roles is in the title (or tags)."""
    haystack = set(tokens(title + " " + extra))
    for role in roles:
        terms = role_terms(role)
        if terms and all(term in haystack for term in terms):
            return True
    return False


def keyword_score(posting, roles, facts):
    """A cheap ranking before any AI: role words, skills you have, English."""
    text = (posting["role"] + " " + posting.get("tags", "") + " " + posting["description"][:4000]).lower()
    have = set(tokens(text))
    role_words = {term for role in roles for term in role_terms(role)}
    fact_words = {word for word in tokens(facts) if len(word) > 2 and word not in GENERIC} - ENGLISH_WORDS - GERMAN_WORDS
    score = 3 * len(role_words & set(tokens(posting["role"])))
    score += min(15, len(fact_words & have))
    if posting.get("language") == "en":
        score += 5
    return score


# -- the rules ---------------------------------------------------------------

def specific_places(conditions):
    return [place for place in conditions.get("locations", []) if place.lower().strip() not in ANYWHERE]


def rule_check(posting, conditions):
    """Why a posting breaks your conditions, or "" when it passes."""
    title = posting["role"]
    blob = (title + " " + posting["company"] + " " + posting.get("tags", "")).lower()
    for word in conditions.get("exclude_keywords", []):
        if re.search(r"(?<![a-z0-9])" + re.escape(word.lower()) + r"(?![a-z0-9])", blob):
            return "mentions “%s”" % word
    for company in conditions.get("exclude_companies", []):
        if company.lower() in posting["company"].lower():
            return "company on your skip list"
    if conditions.get("level") == "entry" and SENIOR.search(title):
        return "not an entry-level title"
    modes = conditions.get("work_modes") or ["remote", "hybrid", "onsite"]
    if posting["work_mode"] not in modes:
        return "%s job" % posting["work_mode"]
    places = specific_places(conditions)
    if places and posting["work_mode"] != "remote":
        where = posting["location"].lower()
        if not any(place.lower() in where for place in places):
            return "outside your places"
    if conditions.get("english_only") and posting.get("language") == "de":
        return "posting is in German"
    return ""


# -- sources -----------------------------------------------------------------

def _clip(value, key):
    return (value or "").strip()[: TEXT_LIMITS[key]]


def from_arbeitsagentur(conditions, fetch=fetch_json, days=14, log=print):
    roles = conditions.get("roles", [])
    places = specific_places(conditions) or [""]
    seen = {}
    for role in roles:
        for place in places:
            query = {"was": role, "angebotsart": 1, "size": 50, "page": 1, "veroeffentlichtseit": days}
            if place:
                query.update({"wo": place, "umkreis": 50})
            url = BA_SEARCH + "?" + urllib.parse.urlencode(query)
            try:
                data = fetch(url, {"X-API-Key": BA_KEY})
            except Exception as error:
                log("Arbeitsagentur search for “%s” failed: %s" % (role, error))
                continue
            offers = data.get("stellenangebote") or []
            log("Arbeitsagentur “%s”%s: %d postings" % (role, " in " + place if place else "", len(offers)))
            for offer in offers:
                refnr = offer.get("refnr")
                if not refnr or refnr in seen:
                    continue
                where = offer.get("arbeitsort") or {}
                seen[refnr] = {
                    "company": _clip(offer.get("arbeitgeber"), "company"),
                    "role": _clip(offer.get("titel") or offer.get("beruf"), "role"),
                    "location": _clip(", ".join(part for part in (where.get("ort"), where.get("region")) if part), "location"),
                    "work_mode": "onsite",
                    "job_url": _clip(offer.get("externeUrl") or BA_PUBLIC + refnr, "job_url"),
                    "source": "Arbeitsagentur",
                    "description": "",
                    "tags": "",
                    "ref": refnr,
                }
    return [posting for posting in seen.values() if posting["company"] and posting["role"]]


def arbeitsagentur_details(posting, fetch=fetch_json):
    """The posting's text, which the search leaves out. One request, no AI."""
    code = base64.b64encode(posting["ref"].encode("utf-8")).decode("ascii")
    data = fetch(BA_DETAILS + code, {"X-API-Key": BA_KEY})
    text = data.get("stellenangebotsBeschreibung") or ""
    return html_to_text(text)[: TEXT_LIMITS["description"]]


def from_arbeitnow(conditions, fetch=fetch_json, pages=ARBEITNOW_PAGES, log=print):
    roles = conditions.get("roles", [])
    found = []
    url: object = ARBEITNOW
    for _ in range(pages):
        try:
            data = fetch(url)
        except Exception as error:
            log("Arbeitnow failed: %s" % error)
            break
        jobs = data.get("data") or []
        log("Arbeitnow page: %d postings" % len(jobs))
        for job in jobs:
            title = job.get("title") or ""
            tags = " ".join(job.get("tags") or [])
            if not matches_role(title, roles, tags):
                continue
            found.append({
                "company": _clip(job.get("company_name"), "company"),
                "role": _clip(title, "role"),
                "location": _clip(job.get("location"), "location"),
                "work_mode": "remote" if job.get("remote") else "onsite",
                "job_url": _clip(job.get("url"), "job_url"),
                "source": "Arbeitnow",
                "description": html_to_text(job.get("description"))[: TEXT_LIMITS["description"]],
                "tags": tags,
                "ref": job.get("slug") or "",
            })
        url = (data.get("links") or {}).get("next")
        if not url:
            break
    return [posting for posting in found if posting["company"] and posting["role"]]
