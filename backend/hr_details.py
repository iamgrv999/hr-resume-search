"""Details HR types in by hand, kept on the CV record (not on the extracted profile), so they survive "Read again"
and can be added before the CV has been read.

Two kinds:
- "pmc": the person's employment at PMC (designation, joining date, ...). CVs of PMC employees are usually out of
  date, so this becomes their current job and the top row of their employment record.
- "current": anything HR wants to state explicitly about the current job (title, company, joining date, role,
  location, total experience) plus notes for the CV.
- "cv": what goes on the PMC Form 5 CV (see form5_cv.py): the position, date of birth, languages, countries,
  brief profile and the project blocks.

apply() lays them over the profile read from the CV: what HR typed always wins.
"""

import re
from datetime import date

PMC_COMPANY = "Positive Mantra Consulting Pvt. Ltd."
PMC_FIELDS = ("designation", "department", "project_role", "joined_on", "location", "employee_id", "pmc_email",
              "work_summary", "notes", "left_on", "cv_up_to_date")
CURRENT_FIELDS = ("current_title", "current_company", "joined_current_on", "current_role", "location",
                  "total_exp_years", "notes")
CV_FIELDS = ("position", "date_of_birth", "languages", "countries", "brief_profile", "projects")
PROJECT_FIELDS = ("name", "year", "location", "client", "position", "features", "activities")
DATE_FIELDS = {"joined_on", "left_on", "joined_current_on"}
LABELS = {"designation": "Designation", "department": "Department", "project_role": "Role on current project",
          "joined_on": "Date of joining PMC", "location": "Location", "employee_id": "Employee ID",
          "pmc_email": "PMC email", "work_summary": "Summary of work at PMC", "cv_up_to_date": "CV up to date",
          "notes": "Notes", "left_on": "Last working day", "current_title": "Current title",
          "current_company": "Current company", "joined_current_on": "Joining date", "current_role": "Role",
          "total_exp_years": "Total experience", "position": "Position", "date_of_birth": "Date of birth",
          "languages": "Languages", "countries": "Countries", "brief_profile": "Brief profile", "projects": "Projects"}
_DATE = re.compile(r"^(\d{4})-(\d{2})(?:-(\d{2}))?$")
_PMC_NAMES = re.compile(r"positive\s*mantra|^\s*pmc\b", re.I)


def _date(field: str, value: str) -> str:
    match = _DATE.match(value)
    if not match or not 1 <= int(match.group(2)) <= 12:
        raise ValueError(f"{LABELS.get(field, field)}: use a date like 2024-07-15 or 2024-07.")
    if value > date.today().isoformat():
        raise ValueError(f"{LABELS.get(field, field)} cannot be in the future.")
    return value


def clean(kind: str, values: dict) -> dict:
    """Validated copy of one kind of details; empty values are dropped. Raises ValueError for bad input."""
    allowed = {"pmc": PMC_FIELDS, "current": CURRENT_FIELDS, "cv": CV_FIELDS}.get(kind)
    if allowed is None:
        raise ValueError(f"Unknown kind of details '{kind}'.")
    unknown = set(values) - set(allowed)
    if unknown:
        raise ValueError(f"Unknown fields: {', '.join(sorted(unknown))}")
    cleaned: dict = {}
    for field, value in values.items():
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if field == "projects":
            cleaned[field] = _projects(value)
            if not cleaned[field]:
                cleaned.pop(field)
        elif field == "total_exp_years":
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise ValueError("Total experience must be a number.") from None
            if not 0 <= number <= 60:
                raise ValueError("Total experience must be between 0 and 60 years.")
            cleaned[field] = round(number, 1)
        elif field == "cv_up_to_date":
            if value in (True, "true", "yes", 1, "1"):
                cleaned[field] = True
        elif field in DATE_FIELDS:
            cleaned[field] = _date(field, str(value).strip())
        else:
            cleaned[field] = str(value).strip()[:2000]
    if kind == "pmc" and cleaned.get("left_on") and cleaned.get("joined_on") and \
            cleaned["left_on"] < cleaned["joined_on"]:
        raise ValueError("The last working day cannot be before the date of joining.")
    return cleaned


def _projects(value) -> list[dict]:
    if not isinstance(value, list):
        raise ValueError("Projects must be a list.")
    projects = []
    for item in value[:20]:
        if not isinstance(item, dict):
            raise ValueError("Each project must have fields.")
        unknown = set(item) - set(PROJECT_FIELDS)
        if unknown:
            raise ValueError(f"Unknown project fields: {', '.join(sorted(unknown))}")
        project = {k: str(item.get(k) or "").strip()[:2000] for k in PROJECT_FIELDS}
        if any(project.values()):
            projects.append(project)
    return projects


def merge(details: dict | None, kind: str, values: dict, replace: bool = True) -> dict:
    """details with one kind set (replace=True) or updated field by field (replace=False)."""
    merged = dict(details or {})
    new = clean(kind, values)
    merged[kind] = new if replace else clean(kind, {**(merged.get(kind) or {}), **values})
    if not merged[kind]:
        merged.pop(kind)
    return merged


def joined_pmc(details: dict | None, values: dict) -> dict:
    """Details after "Joined PMC": designation and joining date are required; any earlier exit date is cleared."""
    pmc = clean("pmc", {k: v for k, v in values.items() if k not in ("left_on", "cv_up_to_date")})
    missing = [f for f in ("designation", "joined_on") if not pmc.get(f)]
    if missing:
        raise ValueError("Please fill in: " + ", ".join(LABELS[f] for f in missing) + ".")
    return {**(details or {}), "pmc": pmc}


def left_pmc(details: dict | None, left_on: str, notes: str | None = None) -> dict:
    """Details after "Left PMC": the PMC job ends on left_on."""
    pmc = dict((details or {}).get("pmc") or {})
    values = {**pmc, "left_on": left_on}
    if notes:
        values["notes"] = notes
    return {**(details or {}), "pmc": clean("pmc", values)}


def needs_pmc_details(category: str | None, details: dict | None) -> bool:
    """A PMC employee whose current PMC job has not been entered yet (and whose CV HR has not marked as already
    up to date)."""
    pmc = (details or {}).get("pmc") or {}
    if pmc.get("cv_up_to_date"):
        return False
    return category == "employee" and not (pmc.get("joined_on") and pmc.get("designation"))


def _months(start_ym: str, end_ym: str | None) -> int:
    end = end_ym or date.today().strftime("%Y-%m")
    months = (int(end[:4]) - int(start_ym[:4])) * 12 + int(end[5:7]) - int(start_ym[5:7]) + 1
    return max(1, months)


def pmc_experience(pmc: dict) -> dict | None:
    """The PMC job as an employment-record row (same keys as the experiences table)."""
    if not pmc.get("joined_on"):
        return None
    start = pmc["joined_on"][:7]
    end = pmc["left_on"][:7] if pmc.get("left_on") else None
    description = "; ".join(filter(None, [pmc.get("work_summary"), pmc.get("project_role"), pmc.get("department"),
                                          pmc.get("notes")]))
    return {"company": PMC_COMPANY, "title": pmc.get("designation"), "start_ym": start, "end_ym": end,
            "months": _months(start, end), "sector": None, "subsector": None, "sector_evidence": None,
            "function": None, "team_size": None, "description": description or None, "domain": None,
            "is_internship": 0, "added_by_hr": True}


def apply(profile: dict, details: dict | None, category: str | None) -> dict:
    """The profile with HR's details laid over it (HR wins). Adds "hr_details" and "needs_pmc_details"."""
    details = details or {}
    current = details.get("current") or {}
    pmc = details.get("pmc") or {}
    for field in ("current_title", "current_company", "location", "total_exp_years"):
        if current.get(field) not in (None, ""):
            profile[field] = current[field]
    job = pmc_experience(pmc)
    if job:
        others = [e for e in profile.get("experiences") or [] if not _PMC_NAMES.search(e.get("company") or "")]
        profile["experiences"] = [job] + others
        if category == "employee" and not pmc.get("left_on"):
            profile["current_title"] = pmc.get("designation") or profile.get("current_title")
            profile["current_company"] = PMC_COMPANY
            if pmc.get("location"):
                profile["location"] = pmc["location"]
    profile["hr_details"] = details
    profile["needs_pmc_details"] = needs_pmc_details(category, details)
    return profile
