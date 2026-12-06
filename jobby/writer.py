"""Jobby — The writer and the reviewer: tailored documents that stay true.

For a job you approved, the writer drafts a tailored LaTeX resume (from your
master resume) and a cover letter, using only your facts bank. The reviewer
then checks the draft three ways:

1. **Keywords**, counted by code: the posting's terms that your facts also
   contain are the ones you can honestly claim, and the draft should use them.
2. **Numbers and terms**, checked by code: every number in the draft must be
   in your facts or master resume, and a posting's term that your facts do not
   contain must not appear as something you have done.
3. **Facts and tone**, judged by Claude: each claim must trace back to the
   facts bank, with no inflated titles, scope or skills.

A draft that fails goes back to the writer with the reviewer's notes, for at
most three rounds. Whatever the outcome, the draft waits for your approval.
"""

import re

from jobby.llm import ask_json


MAX_ROUNDS = 3

STOP = set("""
a an and are as at be been being but by can could do does for from had has have he her his i if in into is it
its may might more most must no not of on or our ours out over per she should so some such than that the their
them then there these they this those to under up us very was we were what when where which while who will
with would you your yours also other any each all both few own same only just about above after again against
because before below between during further here how once through until why well new work working team teams
role roles job jobs position company candidate candidates experience years year strong good great excellent
ability able skills skill knowledge including include includes etc e.g i.e plus nice preferred required
requirements responsibilities tasks offer offers benefits looking join opportunity environment based within
across using use used make making help support supporting part full time
und der die das den dem des ein eine einer eines mit für fuer von zu zur zum im in ist sind sie wir ihr ihre
ihren unser unsere auf als auch bei oder nicht wie was wird werden hast haben kenntnisse erfahrung aufgaben
profil bieten sowie gute sehr m w d
""".split())

TERM = re.compile(r"[A-Za-zÄÖÜäöüß][A-Za-z0-9ÄÖÜäöüß+#./-]*[A-Za-z0-9+#]|[A-Za-z]\+\+|[A-Za-z]")
NUMBER = re.compile(r"(?<![A-Za-z])(\d+(?:[.,]\d+)?)\s*(%|x|k|\+)?")


def terms(text):
    found = set()
    for match in TERM.finditer(text or ""):
        word = match.group(0).strip("./-").lower()
        if len(word) < 2 and word not in ("c", "r"):
            continue
        if word in STOP or word.isdigit():
            continue
        found.add(word)
    return found


def keyword_report(posting_text, facts_text, draft_text):
    """Which of the posting's terms you can claim, and how many the draft uses."""
    posting = terms(posting_text)
    facts = terms(facts_text)
    draft = terms(draft_text)
    claimable = sorted(posting & facts)
    used = [word for word in claimable if word in draft]
    missing = [word for word in claimable if word not in draft]
    # Terms the posting asks for that your facts never mention: if the draft
    # has them, it may be claiming something you have not done.
    risky = sorted(word for word in (posting - facts) & draft if len(word) > 2)
    return {"claimable": claimable, "used": used, "missing": missing, "risky": risky}


def numbers(text):
    return {match.group(1).replace(",", ".") for match in NUMBER.finditer(text or "")}


def unsupported_numbers(draft_text, facts_text, posting_text=""):
    """Numbers in the draft that appear in neither your facts nor the posting."""
    allowed = numbers(facts_text) | numbers(posting_text)
    # LaTeX lengths, dates and page furniture are not claims.
    body = re.sub(r"\\[a-zA-Z]+\*?(\[[^\]]*\])?", " ", draft_text or "")
    body = re.sub(r"\d+(\.\d+)?\s*(pt|em|ex|cm|mm|in)\b", " ", body)
    found = numbers(body)
    return sorted(number for number in found - allowed if not re.fullmatch(r"(19|20)\d\d", number) and number not in ("0", "1", "2"))


WRITER_SYSTEM = (
    "You write job application documents for one candidate. You may only state "
    "what the candidate's FACTS support: never invent employers, titles, dates, "
    "numbers, tools or results, and never upgrade them (no 'led' for 'helped', "
    "no 'expert' for 'used'). Tailoring means choosing, ordering and wording true "
    "facts for this posting. Answer with one JSON object and nothing else."
)

WRITER_PROMPT = """FACTS (the only true source):
{facts}

MASTER RESUME ({resume_kind}):
{resume}

POSTING
Company: {company}
Title: {role}
Location: {location}
Text:
{description}

Terms from the posting that the facts support (use them where true): {claimable}
{feedback}
Return exactly this JSON:
{{
  "resume_latex": "<a complete, compilable LaTeX document: the master resume tailored to this posting; keep the master's layout and packages when it is LaTeX>",
  "cover_letter": "<a cover letter in English, under 300 words, plain text with paragraphs, addressed to the hiring team at {company}, signed with the candidate's name from the facts>",
  "changes": ["<short lines: what you tailored>"]
}}"""

REVIEW_SYSTEM = (
    "You are a strict reviewer of job application documents. Compare every "
    "claim in the DRAFT with the FACTS. A claim is unsupported when the facts do "
    "not state it; it is exaggerated when the facts state something smaller "
    "(a role, a number, a level of skill, a scope). Wanting to learn something is "
    "fine. Answer with one JSON object and nothing else."
)

REVIEW_PROMPT = """FACTS:
{facts}

POSTING TITLE: {role} at {company}

DRAFT RESUME:
{resume}

DRAFT COVER LETTER:
{letter}

Code checks already found:
- Numbers not in the facts: {numbers}
- Posting terms the facts never mention but the draft uses: {risky}

Return exactly this JSON:
{{
  "unsupported": [{{"claim": "<quote>", "why": "<what the facts say instead>"}}],
  "exaggerated": [{{"claim": "<quote>", "why": "<what the facts say instead>"}}],
  "other": ["<anything else that must change: wrong company name, wrong language, broken LaTeX>"],
  "verdict": "pass" | "rewrite"
}}"""


def resume_kind(text):
    return "LaTeX" if "\\documentclass" in (text or "") else "plain text"


def write(candidate, master, posting, claimable, feedback, model, ask=ask_json):
    note = ""
    if feedback:
        note = "\nTHE REVIEWER REJECTED YOUR LAST DRAFT. Fix every point:\n" + "\n".join("- " + line for line in feedback) + "\n"
    prompt = WRITER_PROMPT.format(
        facts=candidate["facts"].strip() or "(none)",
        resume_kind=resume_kind(master),
        resume=(master or "(none: write a clean one-page LaTeX resume from the facts)")[:20000],
        company=posting["company"],
        role=posting["role"],
        location=posting.get("location") or "",
        description=(posting.get("description") or "")[:7000],
        claimable=", ".join(claimable) or "none",
        feedback=note,
    )
    answer = ask(prompt, system=WRITER_SYSTEM, model=model)
    resume = answer.get("resume_latex") if isinstance(answer, dict) else None
    letter = answer.get("cover_letter") if isinstance(answer, dict) else None
    if not isinstance(resume, str) or "\\documentclass" not in resume or not isinstance(letter, str) or not letter.strip():
        return None
    return {"resume": resume, "letter": letter.strip(), "changes": answer.get("changes") or []}


def review(candidate, master, posting, draft, model, ask=ask_json):
    """Code checks, then Claude's. Returns the report and the notes for a rewrite."""
    truth = candidate["facts"] + "\n" + (master or "")
    text = draft["resume"] + "\n" + draft["letter"]
    keywords = keyword_report(posting.get("description", "") + " " + posting["role"], truth, text)
    loose_numbers = unsupported_numbers(text, truth, posting.get("description", ""))
    answer = ask(REVIEW_PROMPT.format(
        facts=candidate["facts"].strip() or "(none)",
        role=posting["role"],
        company=posting["company"],
        resume=draft["resume"][:20000],
        letter=draft["letter"][:5000],
        numbers=", ".join(loose_numbers) or "none",
        risky=", ".join(keywords["risky"]) or "none",
    ), system=REVIEW_SYSTEM, model=model)
    if not isinstance(answer, dict):
        answer = {}

    notes = []
    for key, label in (("unsupported", "Not in your facts"), ("exaggerated", "Overstated")):
        for item in answer.get(key) or []:
            if isinstance(item, dict) and item.get("claim"):
                notes.append("%s: “%s” (%s)" % (label, item["claim"], item.get("why", "")))
    for item in answer.get("other") or []:
        if item:
            notes.append(str(item))
    for number in loose_numbers:
        notes.append("The number %s is not in your facts: remove it or use the real figure" % number)
    claimable = keywords["claimable"]
    if claimable and len(keywords["used"]) < len(claimable) * 0.6:
        notes.append("Use more of the posting's terms you really have: " + ", ".join(keywords["missing"][:12]))

    passed = answer.get("verdict") == "pass" and not loose_numbers and not any(
        answer.get(key) for key in ("unsupported", "exaggerated")
    )
    report = {
        "passed": passed,
        "keywords_used": len(keywords["used"]),
        "keywords_claimable": len(claimable),
        "missing": keywords["missing"],
        "risky": keywords["risky"],
        "notes": notes,
    }
    return report


def report_text(posting, report, rounds, changes):
    lines = [
        "Review of the drafts for %s, %s" % (posting["company"], posting["role"]),
        "",
        "Result: %s after %d round%s" % ("passed" if report["passed"] else "NOT passed, check before using",
                                          rounds, "" if rounds == 1 else "s"),
        "Keywords you can claim, used: %d of %d" % (report["keywords_used"], report["keywords_claimable"]),
    ]
    if report["missing"]:
        lines.append("Not used: " + ", ".join(report["missing"]))
    if report["risky"]:
        lines.append("Posting terms not in your facts (check they are not claimed): " + ", ".join(report["risky"]))
    if report["notes"]:
        lines += ["", "Reviewer notes:"] + ["- " + note for note in report["notes"]]
    if changes:
        lines += ["", "What the writer tailored:"] + ["- " + str(change) for change in changes[:8]]
    return "\n".join(lines)
