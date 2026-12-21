"""Jobby — The fit checker: one AI call per posting, checked again by rules.

Claude reads your facts bank, your conditions and the posting, and answers in a
fixed JSON shape: a match from 0 to 100, what fits, what is missing (most
important first), the years of experience and German level the posting asks
for, and whether it is entry level. Plain rules then cap the match where the
posting asks for more than your conditions allow, so a persuasive answer cannot
talk past a hard requirement.
"""

from jobby.llm import ask_json


SYSTEM = (
    "You screen job postings for one candidate in Germany. Judge only from the "
    "candidate's facts and the posting text; never assume experience the facts do "
    "not show. Answer with one JSON object and nothing else."
)

PROMPT = """CANDIDATE FACTS (the only true source about the candidate):
{facts}

CANDIDATE CONDITIONS:
- Roles wanted: {roles}
- Career level wanted: {level}
- German level: {german}; English level: {english}
- Work permit: {visa}
- Other notes: {notes}

POSTING
Company: {company}
Title: {role}
Location: {location} ({work_mode})
Text:
{description}

Return exactly this JSON:
{{
  "match_pct": <0-100, how well the candidate's real facts meet this posting>,
  "verdict": "apply" | "maybe" | "skip",
  "years_required": <minimum years of experience the posting asks for, 0 if none stated>,
  "entry_level": <true if a graduate / junior / 0-1 year candidate can apply>,
  "german_required": "none" | "A1" | "A2" | "B1" | "B2" | "C1" | "C2" | "native",
  "posting_language": "en" | "de",
  "reasons": [<up to 4 short lines: concrete matches between the facts and the posting>],
  "gaps": [<up to 4 short lines: requirements the facts do not show, most important first>]
}}"""

LEVEL_ORDER = ["none", "A1", "A2", "B1", "B2", "C1", "C2", "native"]

DESCRIPTION_LIMIT = 7000


def build_prompt(candidate, posting):
    c = candidate["conditions"]
    facts = candidate["facts"].strip() or "(no facts given)"
    # Already the facts when the facts bank is empty: no need to send it twice.
    if candidate.get("resume", "").strip() and candidate.get("facts_source") != "pasted":
        facts += "\n\nMASTER RESUME:\n" + candidate["resume"].strip()[:8000]
    return PROMPT.format(
        facts=facts,
        roles=", ".join(c.get("roles") or []) or "any",
        level=c.get("level") or "any",
        german=c.get("german_level") or "unknown",
        english=c.get("english_level") or "unknown",
        visa=c.get("visa") or "not stated",
        notes=c.get("notes") or "none",
        company=posting["company"],
        role=posting["role"],
        location=posting.get("location") or "not stated",
        work_mode=posting.get("work_mode") or "onsite",
        description=(posting.get("description") or "(no text, judge from the title)")[:DESCRIPTION_LIMIT],
    )


def _level(value):
    return LEVEL_ORDER.index(value) if value in LEVEL_ORDER else -1


def apply_rules(answer, conditions):
    """Cap the AI's match where the posting asks more than your conditions allow.

    Returns (match_pct, verdict, extra_gaps).
    """
    try:
        match = int(round(float(answer.get("match_pct", 0))))
    except (TypeError, ValueError):
        match = 0
    match = max(0, min(100, match))
    verdict = answer.get("verdict") if answer.get("verdict") in ("apply", "maybe", "skip") else "maybe"
    extra = []

    if conditions.get("level") == "entry":
        try:
            years = float(answer.get("years_required") or 0)
        except (TypeError, ValueError):
            years = 0
        if years > 2 or answer.get("entry_level") is False:
            match = min(match, 40)
            verdict = "skip"
            extra.append("Asks for %s years of experience; you want entry level" % (int(years) if years else "several"))

    have = _level(conditions.get("german_level", ""))
    need = _level(answer.get("german_required", "none"))
    if have >= 0 and need > have + 1:
        match = min(match, 45)
        verdict = "skip"
        extra.append("Needs German %s; yours is %s" % (answer.get("german_required"), conditions.get("german_level")))
    if conditions.get("english_only") and answer.get("posting_language") == "de" and need >= _level("B2"):
        verdict = "skip"
    return match, verdict, extra


def as_lines(items, limit=4):
    lines = []
    for item in (items or [])[:limit]:
        text = " ".join(str(item).split())
        if text:
            lines.append("- " + text[:300])
    return "\n".join(lines)


def check_fit(candidate, posting, model="sonnet", ask=ask_json):
    """One posting through Claude and the rules. Returns what to write on the job."""
    answer = ask(build_prompt(candidate, posting), system=SYSTEM, model=model)
    if not isinstance(answer, dict):
        answer = {}
    match, verdict, extra = apply_rules(answer, candidate["conditions"])
    gaps = extra + [str(gap) for gap in (answer.get("gaps") or []) if gap]
    return {
        "match_pct": match,
        "verdict": verdict,
        "fit_reasons": as_lines(answer.get("reasons")),
        "fit_gaps": as_lines(gaps, limit=5),
    }
