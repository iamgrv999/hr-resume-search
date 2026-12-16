"""Post-extraction validation: check a profile against its resume text, auto-repair, then score it.

Checks (cheap, rule-based, no extra LLM call):
  grounding     extracted employer/title/name must actually appear in the resume
  placement     schools/colleges/universities are not employers; titles are not sentences
  coverage      the resume shows more job date ranges than jobs were extracted
  dates         no future start dates, no impossibly long roles
  experience    total vs the resume's own "N years", and vs years since graduation (a note only: CVs are often
                months or years out of date, so a gap in years alone never sends a profile to HR review)
  format        location is a known city, the name looks like a name
  completeness  the 9 screening criteria are filled

Repairs: misplaced/ungrounded jobs are dropped; missed jobs trigger one targeted LLM pass over the work
history only. The profile is rebuilt and validated again. What remains is shown to HR as issues.
"""

import json
import logging
import re
from datetime import date

from backend import llm, taxonomy
from backend.document_extraction import section_text

from backend.profile_extraction import (
    NOT_NAME_WORDS,
    build_profile,
    clean_name,
    count_job_ranges,
    experience_text,
    llm_extract_jobs,
    rule_experiences,
)


logger = logging.getLogger(__name__)

# fail: almost certainly wrong data | warn: probably wrong, HR should look | note: worth knowing, no review needed |
# minor: missing info | info: what was repaired. Only fail/warn put a profile in "Needs review".
POINTS = {"fail": 20, "warn": 8, "note": 2, "minor": 3, "info": 0}
# Bump when check() changes, so stored profiles are re-checked on the next start (see recheck_all).
CHECKS_VERSION = "2"
INSTITUTION_RE = re.compile(r"\b(?:school|college|university|vidyalaya|vidyapeeth|vishwavidyalaya)\b", re.IGNORECASE)


def _squash(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def grounded(value: str, squashed_text: str) -> bool:
    """Does the value appear in the resume? Whitespace/punctuation-insensitive, so squashed PDF text matches."""
    if not value or not value.strip():
        return True
    if _squash(value) in squashed_text:
        return True
    tokens = [t for t in re.findall(r"[a-z0-9]+", value.lower()) if len(t) >= 3]
    if not tokens:
        return True
    return sum(t in squashed_text for t in tokens) / len(tokens) >= 0.7


def job_problem(job: dict, text: str, squashed_text: str | None = None) -> str | None:
    """Why a job (raw or normalised) should not be kept, or None."""
    squashed_text = squashed_text or _squash(text)
    company, title = (job.get("company") or "").strip(), (job.get("title") or "").strip()
    if company and INSTITUTION_RE.search(company):
        education = section_text(text, "education")
        jobs = experience_text(text)
        in_education = _squash(company) in _squash(education)
        if in_education or _squash(company) not in _squash(jobs):
            return f"'{company}' is an educational institution, not an employer"
    if title and (len(title.split()) > 14 or re.search(r"[;]|\.\s+\w", title)):
        return f"title '{title[:60]}…' looks like a sentence, not a designation"
    if company and not grounded(company, squashed_text):
        return f"employer '{company}' does not appear in the resume"
    if title and not grounded(title, squashed_text):
        return f"designation '{title}' does not appear in the resume"
    return None


def _graduation_year(profile: dict) -> int | None:
    years = []
    for entry in profile.get("education") or []:
        if entry.get("level") == "graduation":
            found = [int(y) for y in re.findall(r"\b(?:19|20)\d{2}\b", entry.get("year") or "")]
            if found:
                years.append(max(found))
    return min(years) if years else None


def _job_ranges(text: str) -> int:
    """Job date ranges in the work-history section. Only the experience section is counted, because
    consultants also list dated projects that are not separate jobs."""
    return count_job_ranges(section_text(text, "experience") or experience_text(text) or text)


def _jobs_missing(ranges: int, jobs: int) -> bool:
    return ranges >= max(2, jobs + 2) or (jobs == 0 and ranges >= 1)


def check(profile: dict, experiences: list[dict], text: str, today: date | None = None) -> list[dict]:
    today = today or date.today()
    squashed_text = _squash(text)
    issues: list[dict] = []

    def add(check_name: str, level: str, field: str, message: str) -> None:
        issues.append({"check": check_name, "level": level, "field": field, "message": message})

    # Jobs: placement + grounding + dates
    for job in experiences:
        problem = job_problem(job, text, squashed_text)
        if problem:
            add("placement" if "institution" in problem or "sentence" in problem else "grounding", "fail",
                "experience", problem)
        if job.get("start_ym") and job["start_ym"] > f"{today.year:04d}-{today.month:02d}":
            add("dates", "fail", "experience", f"'{job.get('title')}' starts in the future ({job['start_ym']})")
        if job.get("months") and job["months"] > 40 * 12:
            add("dates", "fail", "experience", f"'{job.get('title')}' lasts {job['months'] // 12} years")

    ranges = _job_ranges(text)
    if _jobs_missing(ranges, len(experiences)):
        add("coverage", "fail" if ranges >= 2 * max(len(experiences), 1) else "warn", "experience",
            f"the resume shows {ranges} job date ranges but only {len(experiences)} jobs were extracted")

    # Experience plausibility
    if profile.get("exp_check"):
        add("experience", "note", "total_exp_years", profile["exp_check"])
    graduated = _graduation_year(profile)
    total = profile.get("total_exp_years")
    if graduated and total and total > (today.year - graduated) + 1.5:
        add("experience", "note", "total_exp_years",
            f"{total:g} yrs of experience but graduated in {graduated} ({today.year - graduated} yrs ago)")

    if profile.get("internship_exp_years"):
        add("experience", "minor", "total_exp_years",
            f"{profile['internship_exp_years']:g} yrs of internships/training not counted in total experience")

    # Field formats and grounding of single-value fields
    name = profile.get("name")
    if not name:
        add("format", "warn", "name", "name not found")
    elif (re.search(r"\d", name) or len(name.split()) > 4 or not grounded(name, squashed_text)
          or clean_name(name) != name or any(w.lower() in NOT_NAME_WORDS for w in name.split())):
        add("format", "warn", "name", f"name '{name}' looks wrong")
    elif len(name.split()) == 1:
        add("format", "minor", "name", f"only a first name was found ('{name}')")
    location = profile.get("location")
    if not location:
        add("format", "minor", "location", "location not found")
    elif location not in taxonomy.city_names() and location.lower() not in taxonomy.region_names():
        add("format", "warn", "location", f"location '{location}' is not a recognised city")
    elif location not in taxonomy.find_cities(text) and not grounded(location, squashed_text):
        add("grounding", "warn", "location", f"location '{location}' does not appear in the resume")
    if not profile.get("email") and not profile.get("phone"):
        add("format", "minor", "contact", "no email or phone found")

    # Completeness of the screening criteria
    missing = [label for label, value in (
        ("total experience", total), ("graduation", profile.get("graduation")),
        ("areas of expertise", profile.get("expertise")), ("sector", profile.get("sectors")),
    ) if not value]
    if missing:
        add("completeness", "minor", "profile", "missing: " + ", ".join(missing))
    if profile.get("needs_ai"):
        add("method", "warn", "profile", "extracted without AI (AI was unavailable); will retry")
    return issues


def score(issues: list[dict]) -> int:
    return max(0, 100 - sum(POINTS.get(issue["level"], 0) for issue in issues))


def is_verified(issues: list[dict]) -> bool:
    """Verified = nothing looks wrong (only missing-information notes, if any)."""
    return not any(issue["level"] in ("fail", "warn") for issue in issues)


def validate_and_repair(text: str, profile: dict, experiences: list[dict], fts: dict, use_llm: bool = True,
                        today: date | None = None, filename: str | None = None) -> tuple[dict, list[dict], dict]:
    """Validate; drop bad jobs / recover missed ones; rebuild and re-validate. Adds quality fields to profile."""
    issues = check(profile, experiences, text, today)
    notes: list[str] = []
    if any(issue["check"] in ("placement", "grounding", "coverage", "dates") and issue["field"] == "experience"
           for issue in issues):
        llm_data = json.loads(profile.get("raw_json") or "null") or {}
        raw_jobs = llm_data.get("experiences") or rule_experiences(text)
        squashed_text = _squash(text)
        kept = [job for job in raw_jobs if not job_problem(job, text, squashed_text)]
        if len(kept) < len(raw_jobs):
            notes.append(f"removed {len(raw_jobs) - len(kept)} entries that were not real jobs")
        # The targeted re-read costs a minute or more on a CPU: only when at least half the jobs look missed.
        ranges = _job_ranges(text)
        if _jobs_missing(ranges, len(kept)) and ranges >= 2 * max(len(kept), 1) and use_llm and llm.is_available():
            try:
                retry = [job for job in llm_extract_jobs(text) if not job_problem(job, text, squashed_text)]
                if len(retry) > len(kept):
                    notes.append(f"re-read the work history with AI: {len(kept)} → {len(retry)} jobs")
                    kept = retry
            except llm.LLMUnavailableError as error:
                logger.warning("Targeted job re-extraction failed: %s", error)
        if notes and kept:
            rebuilt_data = {**llm_data, "experiences": kept}
            rebuilt, experiences, fts = build_profile(text, rebuilt_data, profile.get("extraction_method") or "llm", today,
                                                     filename=filename)
            for key in ("raw_json", "needs_ai", "extraction_method"):
                rebuilt[key] = profile.get(key)
            profile = rebuilt
            issues = check(profile, experiences, text, today)
    issues += [{"check": "repair", "level": "info", "field": "experience", "message": note} for note in notes]
    profile["validation"] = issues
    profile["quality_score"] = score(issues)
    return profile, experiences, fts


def recheck_all() -> int:
    """Re-run check() on every stored profile (no AI, no re-indexing), keeping the notes of earlier repairs.

    Runs once after CHECKS_VERSION changes, so databases built with older rules get the current review flags."""
    from backend import database

    if database.get_metadata("checks_version") == CHECKS_VERSION:
        return 0
    count = 0
    for profile in database.all_indexed_profiles(with_hr_details=False):
        resume = database.get_resume(profile["resume_id"])
        issues = check(profile, profile["experiences"], (resume or {}).get("extracted_text") or "")
        issues += [i for i in profile.get("validation") or [] if i.get("check") == "repair"]
        database.update_validation(profile["resume_id"], issues, score(issues))
        count += 1
    database.set_metadata("checks_version", CHECKS_VERSION)
    logger.info("Re-checked %d profiles with checks version %s", count, CHECKS_VERSION)
    return count
