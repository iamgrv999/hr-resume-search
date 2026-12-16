"""Turn resume text into a structured candidate profile.

1. Rules (always): contact details, date ranges, degrees, locations, team-size phrases.
2. LLM (Gemini or local Ollama, when available): jobs, education, expertise, skills, summary as JSON.
3. Normalise through the taxonomy: every job gets a sector/sub-sector and a function, and
   total experience is computed from merged date ranges rather than trusted from the LLM.
"""

import json
import logging
import re
from datetime import date

from backend import config, llm, taxonomy
from backend.document_extraction import section_text, split_sections


logger = logging.getLogger(__name__)

# ------------------------------------------------------------------ dates

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}
_MONTH_WORD = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
               r"|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_PRESENT = (r"(?:presently(?:\s+working)?|present|current(?:ly)?(?:\s+working)?|still\s+working|till\s+(?:date|now|today)"
            r"|to\s+date|as\s+on\s+date|date|now|today|ongoing|continuing)")
_DATE = (rf"(?:\d{{1,2}}\s*[/.-]\s*\d{{1,2}}\s*[/.-]\s*\d{{2,4}}|{_MONTH_WORD}[\s.,'’-]*\d{{2,4}}|\d{{1,2}}\s*/*[/.-]\s*\d{{4}}"
         rf"|\d{{1,2}}\s*/\s*\d{{2}}|\d{{4}}\s*[/.-]\s*\d{{1,2}}(?!\d)|(?:19|20)\d{{2}})")
DATE_RANGE_RE = re.compile(
    rf"(?P<start>{_DATE})\s*(?:-|–|—|to|till|until|through)\s*:?\s*(?P<end>{_DATE}|{_PRESENT})",
    re.IGNORECASE,
)


def parse_month(text: str | None, today: date | None = None) -> tuple[int, int, bool] | None:
    """(year, month, has_month) for strings like 'Jan 2018', "Mar'19", '01/2018', '2018', 'Present'."""
    if not text:
        return None
    today = today or date.today()
    value = text.strip().lower().replace("’", "'")
    if re.fullmatch(rf"{_PRESENT}\.?", value, re.IGNORECASE):
        return today.year, today.month, True

    def year_of(raw: str) -> int:
        number = int(raw)
        if number < 100:
            number += 2000 if number <= today.year % 100 else 1900
        return number

    match = re.search(rf"({_MONTH_WORD})[\s.,'-]*(\d{{2,4}})", value)
    if match:
        return year_of(match.group(2)), _MONTHS[match.group(1)[:3]], True
    # DD/MM/YYYY (Indian resumes) must be tried before MM/YYYY, or "01/07/2025" reads as Jan 2007.
    match = re.search(r"\b(\d{1,2})\s*[/.-]\s*(\d{1,2})\s*[/.-]\s*(\d{4}|\d{2})\b", value)
    if match and 1 <= int(match.group(2)) <= 12:
        return year_of(match.group(3)), int(match.group(2)), True
    match = re.search(r"\b(\d{1,2})\s*/*[/.-]\s*(\d{4}|\d{2})\b", value)
    if match and 1 <= int(match.group(1)) <= 12:
        return year_of(match.group(2)), int(match.group(1)), True
    match = re.search(r"\b((?:19|20)\d{2})\s*[/.-]\s*(\d{1,2})\b", value)
    if match and 1 <= int(match.group(2)) <= 12:
        return int(match.group(1)), int(match.group(2)), True
    match = re.search(r"\b((?:19|20)\d{2})\b", value)
    if match:
        return int(match.group(1)), 1, False
    return None


def month_span(start: str | None, end: str | None, today: date | None = None) -> tuple[str | None, str | None, int | None]:
    """('YYYY-MM', 'YYYY-MM', months) for a job's start/end strings; months is None if unparseable."""
    today = today or date.today()
    parsed_start = parse_month(start, today)
    parsed_end = parse_month(end, today) if end and end.strip() else None
    if not parsed_start:
        return None, None, None
    if not parsed_end:
        return f"{parsed_start[0]:04d}-{parsed_start[1]:02d}", None, None
    start_index = parsed_start[0] * 12 + parsed_start[1] - 1
    end_index = parsed_end[0] * 12 + parsed_end[1] - 1
    if not parsed_end[2] and parsed_end[0] == parsed_start[0]:
        end_index = start_index + 11  # "2019 - 2019"
    if end_index < start_index or end_index - start_index > 50 * 12:
        return None, None, None
    months = end_index - start_index + (1 if parsed_start[2] and parsed_end[2] else 0)
    end_year, end_month = divmod(end_index, 12)
    return f"{parsed_start[0]:04d}-{parsed_start[1]:02d}", f"{end_year:04d}-{end_month + 1:02d}", max(months, 1)


def merged_months(experiences: list[dict]) -> int:
    """Total months covered by the jobs' date ranges, counting overlaps once."""
    intervals = []
    for experience in experiences:
        if experience.get("start_ym") and experience.get("end_ym"):
            sy, sm = map(int, experience["start_ym"].split("-"))
            ey, em = map(int, experience["end_ym"].split("-"))
            intervals.append((sy * 12 + sm - 1, ey * 12 + em - 1))
    total, current = 0, None
    for start, end in sorted(intervals):
        if current and start <= current[1] + 1:
            current = (current[0], max(current[1], end))
        else:
            if current:
                total += current[1] - current[0] + 1
            current = (start, end)
    if current:
        total += current[1] - current[0] + 1
    return total


# --------------------------------------------------------------- rule pass

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PHONE_RE = re.compile(r"(?:\+?\d{1,3}[\s-]?)?(?:\(?\d{2,5}\)?[\s-]?)?\d{3,5}[\s-]?\d{4,5}")
STATED_EXPERIENCE_RE = re.compile(
    r"(\d{1,2}(?:\.\d)?)\s*\+?\s*(?:years|yrs|year)(?:\s+and\s+\d+\s+months?)?\s+(?:of\s+)?"
    r"(?:[\w-]+\s+){0,4}?(?:experience|expertise|exp\b)",
    re.IGNORECASE,
)
TEAM_SIZE_RE = re.compile(
    r"(?:team|group)\s+of\s+(\d{1,4})|(\d{1,4})\s*(?:-|\s)?(?:member|people|person|strong|fte)s?\s+team"
    r"|(?:led|leading|managed|managing|heading|supervis\w*)\s+(?:a\s+)?(?:team\s+of\s+)?(\d{1,4})\s+"
    r"(?:people|members|executives|associates|recruiters|engineers|employees|reportees|direct reports|professionals|staff)"
    r"|(\d{1,4})\s+(?:direct\s+reports|reportees)",
    re.IGNORECASE,
)
LEAD_PHRASE_RE = re.compile(
    r"\b(?:led|leading|managed|managing|heading|mentored|supervised|built)\s+(?:a\s+|the\s+)?(?:\w+\s+){0,2}team\b"
    r"|\bteam\s+(?:lead|leader|management|handling)\b|\bpeople\s+manag\w+|\bdirect\s+reports\b|\breportees\b",
    re.IGNORECASE,
)
LEAD_TITLE_RE = re.compile(
    r"\b(?<!assistant )(?<!asst\. )(?<!asst )(?<!deputy )(?:head|lead|team\s*leader|manager|director|vp|vice\s+president|chief|supervisor|gm|general\s+manager|cxo|ceo|cfo|chro|cto|coo)\b",
    re.IGNORECASE,
)
_ROLE_WORDS = re.compile(
    r"\b(?:manager|executive|analyst|engineer|developer|head|lead|officer|associate|consultant|director|specialist|"
    r"intern|trainee|partner|coordinator|vp|president|assistant|administrator|accountant|recruiter|architect|"
    r"designer|advisor|supervisor|representative|generalist|business partner)\b",
    re.IGNORECASE,
)
_COMPANY_WORDS = re.compile(
    r"\b(?:ltd|limited|pvt|private|inc|llp|llc|corp|corporation|company|co\.|group|bank|technologies|solutions|"
    r"services|industries|enterprises|consulting|consultants|labs|systems|international|global|foods|motors)\b",
    re.IGNORECASE,
)


NOT_NAME_WORDS = {
    "contact", "phone", "mobile", "email", "e-mail", "linkedin", "address", "summary", "profile", "objective",
    "career", "experience", "education", "skills", "details", "personal", "information", "professional",
    "curriculum", "vitae", "resume", "references", "declaration", "work", "employment", "record", "key",
    "core", "competencies", "achievements", "certifications", "languages", "hobbies", "consultant", "manager",
    "engineer", "analyst", "expert", "officer", "assistant", "executive", "director", "india", "new", "delhi",
}


def _name_candidates(text: str, limit: int = 40) -> list[str]:
    candidates = []
    for line in text.splitlines()[:limit]:
        line = re.sub(r"(?i)\b(resume|curriculum vitae|cv|bio[- ]?data)\b", "", line).strip(" :-|•")
        words = line.split()
        if (1 < len(words) <= 4 and all(re.fullmatch(r"[A-Za-z.'-]+", w) for w in words)
                and not any(w.lower().strip(".") in NOT_NAME_WORDS for w in words)):
            candidates.append(line.title() if line.isupper() else line)
    return candidates


def _guess_name(text: str) -> str | None:
    """The name line: preferably one whose words appear in the email address (asharma@ -> '... Sharma'),
    otherwise the first name-like line near the top. PDFs in natural order may put the header block late."""
    candidates = _name_candidates(text, limit=150)  # the email match is a strong signal, so look further down
    email = EMAIL_RE.search(text)
    local = re.sub(r"[^a-z]", "", email.group(0).split("@")[0].lower()) if email else ""
    if local:
        for candidate in candidates:
            if any(len(word) >= 3 and word.lower().strip(".") in local for word in candidate.split()):
                return candidate
    top = _name_candidates(text, limit=6)
    return top[0] if top else None


def _guess_phone(text: str) -> str | None:
    for match in PHONE_RE.finditer(text[:3000]):
        digits = re.sub(r"\D", "", match.group(0))
        if 10 <= len(digits) <= 13 and not re.fullmatch(r"(19|20)\d{2}(19|20)\d{2}", digits[:8]):
            return match.group(0).strip()
    return None


def _team_size(text: str) -> int | None:
    sizes = [int(n) for match in TEAM_SIZE_RE.finditer(text or "") for n in match.groups() if n]
    sizes = [s for s in sizes if 1 < s < 5000]
    return max(sizes) if sizes else None


def _split_header(header_text: str) -> tuple[str, str]:
    """Best guess of (company, title) from the lines around a job's date range."""
    segments = [s.strip(" ,:-|•") for s in re.split(r"\s[|•,–-]\s|\||\n|,\s|\t", header_text) if s.strip(" ,:-|•")]
    company = next((s for s in segments if [h for h in taxonomy.find_sectors(s) if h.kind == "company"]), None)
    company = company or next((s for s in segments if _COMPANY_WORDS.search(s)), None)
    rest = [s for s in segments if s != company and not (taxonomy.find_locations(s) and len(s) < 30)]
    title_parts = [s for s in rest if _ROLE_WORDS.search(s) or taxonomy.find_functions(s)]
    if not company and rest:
        company = next((s for s in rest if s not in title_parts), rest[0])
    if not title_parts:
        title_parts = [s for s in rest if s != company][:1]
    return (company or "")[:120], " - ".join(title_parts)[:120]


def _looks_like_job_header(line: str) -> bool:
    line = line.strip()
    return 0 < len(line) <= 100 and not line.endswith(".") and not re.match(r"^[•\-*●▪◦➢>]", line)


def rule_experiences(text: str) -> list[dict]:
    """Jobs found by locating date ranges in the experience section."""
    experience_text = section_text(text, "experience", "summary", "header") or text
    if not section_text(text, "experience"):
        experience_text = "\n".join(
            body for name, body in split_sections(text) if name not in {"education", "certifications", "personal"}
        )
    lines = [line for line in experience_text.splitlines() if line.strip()]
    anchors = []
    for index, line in enumerate(lines):
        match = DATE_RANGE_RE.search(line.replace("–", "-").replace("—", "-"))
        if match and not taxonomy.find_degrees(line):
            anchors.append((index, match))
    # Each job's header is the (up to 2) short, non-bullet lines just above its date line.
    header_starts = []
    for position, (index, _) in enumerate(anchors):
        floor = anchors[position - 1][0] + 1 if position else 0
        start = index
        while start > max(floor, index - 2) and _looks_like_job_header(lines[start - 1]):
            start -= 1
        header_starts.append(start)
    jobs = []
    for position, (index, match) in enumerate(anchors):
        own_line = DATE_RANGE_RE.sub(" ", lines[index].replace("–", "-").replace("—", "-"))
        header = "\n".join(lines[header_starts[position]:index] + [own_line])
        body_end = header_starts[position + 1] if position + 1 < len(anchors) else len(lines)
        body = "\n".join(lines[index + 1:body_end])
        company, title = _split_header(header)
        jobs.append({
            "company": company,
            "title": title,
            "start": match.group("start"),
            "end": match.group("end"),
            "industry": "",
            "team_size_managed": _team_size(body) or 0,
            "key_work": body[:1500],
        })
    return jobs


# ---------------------------------------------------------------- LLM pass

INTERNSHIP_RE = re.compile(
    r"\b(?:intern|internship|summer\s+intern|trainee|apprentice|volunteer|ambassador|fieldwork|field\s+work|"
    r"article\s+assistant|articleship|articled\s+(?:assistant|clerk)|live\s+project)\b",
    re.IGNORECASE,
)
_BULLET_START = re.compile(r"^\s*[•●▪◦➢>o\-*]\s")


def count_job_ranges(text: str) -> int:
    """Number of distinct job-like date ranges (short lines, not degrees) - used to detect missed jobs."""
    text = re.sub(r"\n\s*(?=to\s*:)", " ", text, flags=re.IGNORECASE)  # "From: Jan 2021 \n To: Dec 2022"
    starts = set()
    for line in text.splitlines():
        if len(line) > 140 or _BULLET_START.match(line) or taxonomy.find_degrees(line):
            continue
        for match in DATE_RANGE_RE.finditer(line.replace("–", "-").replace("—", "-")):
            start = parse_month(match.group("start"))
            if start:
                starts.add((start[0], start[1], match.group("end").lower()[:8]))
    return len(starts)


def experience_text(text: str) -> str:
    """Every part of the resume that describes jobs: experience/projects sections, plus any other
    non-education section holding several job date ranges (e.g. jobs written under 'Projects')."""
    parts = []
    for name, body in split_sections(text):
        if name in {"experience", "projects"} or (
                name not in {"education", "personal", "certifications"} and count_job_ranges(body) >= 2):
            parts.append(body)
    return "\n".join(parts)


def _text(max_length: int) -> dict:
    """A string capped by the output grammar itself: the 3B model ignores length instructions, and every extra
    generated character costs time on a CPU (one job's 'key_work' once ran to 1,700 characters)."""
    return {"type": "string", "maxLength": max_length}


def _job_schema(function_names: list[str]) -> dict:
    return {
        "type": "array",
        "maxItems": 15,
        "items": {
            "type": "object",
            "properties": {
                "company": _text(120),
                "title": _text(100),
                "start": _text(25),
                "end": _text(25),
                "industry": _text(40),
                "function": {"type": "string", "enum": function_names + ["Other"]},
                "is_internship_or_volunteer": {"type": "boolean"},
                "team_size_managed": {"type": "integer"},
                "key_work": _text(160),
            },
            "required": ["company", "title", "start", "end", "industry", "function", "is_internship_or_volunteer",
                         "team_size_managed", "key_work"],
        },
    }


def extraction_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "name": _text(60),
            "current_city": _text(40),
            "total_experience_years": _text(6),
            "experiences": _job_schema(taxonomy.function_names()),
            "education": {
                "type": "array",
                "maxItems": 6,
                "items": {
                    "type": "object",
                    "properties": {
                        "degree": _text(80),
                        "field": _text(60),
                        "institute": _text(100),
                        "year": _text(20),
                    },
                    "required": ["degree", "field", "institute", "year"],
                },
            },
            "areas_of_expertise": {"type": "array", "maxItems": 6, "items": _text(50)},
            "skills": {"type": "array", "maxItems": 12, "items": _text(40)},
            "certifications": {"type": "array", "maxItems": 5, "items": _text(80)},
            "summary": _text(260),
        },
        "required": ["name", "current_city", "total_experience_years", "experiences", "education",
                     "areas_of_expertise", "skills", "certifications", "summary"],
    }


EXTRACTION_SYSTEM = (
    "You extract facts from a resume into JSON. Copy names, organisations, designations and dates exactly as "
    "written. Never invent information; use an empty string, 0, false or an empty list when something is not stated."
)

_JOB_RULES = """- experiences: every job, internship and consultancy assignment, most recent first.
  company = employer organisation only; title = designation only. start/end exactly as written ("Jan 2018", "Present").
  NEVER list schools, colleges, universities or degrees as jobs.
  industry = the employer's or client's sector in 1-3 words taken from the resume itself ("" if unclear).
  function = the closest role family from the list. is_internship_or_volunteer = true for internships, trainees,
  volunteering, fieldwork. team_size_managed = people managed in that job, 0 if not stated.
  key_work = at most 20 words on what the person did."""

EXTRACTION_INSTRUCTIONS = f"""Extract from the resume below:
- name; current_city = city from the contact/address line only ("" if none); total_experience_years only if stated.
{_JOB_RULES}
- education: each degree with field/specialisation, institute and year.
- areas_of_expertise: up to 6 short functional areas. skills: up to 12 short tools/skills (one item each).
- certifications: up to 5. summary: at most 35 words.

RESUME:
"""

_HEAD_LIMITS = {"header": 1200, "summary": 800}
_TAIL_LIMITS = {"education": 1200, "skills": 800, "certifications": 400}
EXPERIENCE_BUDGET = 9000


def trimmed_for_llm(text: str, budget: int = 12500) -> str:
    """Header + summary + ALL job text (up to EXPERIENCE_BUDGET) + education/skills; personal details dropped."""
    sections = split_sections(text)
    if len(sections) <= 2:
        return text[:budget]
    jobs = experience_text(text)
    parts = [f"[{name.upper()}]\n{body[:_HEAD_LIMITS[name]]}" for name, body in sections if name in _HEAD_LIMITS]
    if jobs:
        parts.append(f"[EXPERIENCE]\n{jobs[:EXPERIENCE_BUDGET]}")
    for name, body in sections:
        if name in _TAIL_LIMITS and body not in jobs:
            parts.append(f"[{name.upper()}]\n{body[:_TAIL_LIMITS[name]]}")
    trimmed = "\n\n".join(parts)
    return trimmed[:budget] if trimmed.strip() else text[:budget]


def for_cloud(text: str) -> str:
    """CV text as sent to the AI: contact and personal details hidden when it goes to a cloud provider."""
    if config.LLM_MASK_PERSONAL and llm.sends_data_off_server():
        from backend.masking import mask_text

        return mask_text(text)
    return text


def llm_extract(text: str) -> dict:
    return llm.generate_json(EXTRACTION_SYSTEM, EXTRACTION_INSTRUCTIONS + for_cloud(trimmed_for_llm(text)),
                             extraction_schema(),
                             max_output_tokens=1600)


def llm_extract_jobs(text: str) -> list[dict]:
    """Targeted second pass over just the job text - used when validation finds missed jobs."""
    schema = {"type": "object", "properties": {"experiences": _job_schema(taxonomy.function_names())},
              "required": ["experiences"]}
    jobs_text = experience_text(text) or text
    data = llm.generate_json(EXTRACTION_SYSTEM, f"Extract every job from this work history.\n{_JOB_RULES}\n\n"
                             f"WORK HISTORY:\n{for_cloud(jobs_text[:EXPERIENCE_BUDGET + 2000])}", schema, max_output_tokens=1400)
    return data.get("experiences") or []


# ------------------------------------------------------------- normalise

_HEADING_WORDS_RE = re.compile(
    r"\s*\b(?:professional\s+summary|curriculum\s+vitae|resume|résumé|bio[- ]?data|profile|summary|cv|"
    r"contact\s+information)\b.*$",
    re.IGNORECASE,
)


def _clean_list(values, limit: int = 30) -> list[str]:
    seen, result = set(), []
    for value in values or []:
        value = re.sub(r"\s+", " ", str(value)).strip(" ,;.-•")
        if value and len(value) <= 80 and value.lower() not in seen:
            seen.add(value.lower())
            result.append(value)
    return result[:limit]


def clean_skills(items: list[str], text: str = "", limit: int = 25) -> list[str]:
    """Split blobs like 'Programming & Tools: Python (Pandas, NumPy), SQL' into items; known skills first."""
    pieces: list[str] = []
    for item in items or []:
        item = str(item)
        known = taxonomy.find_skills(item)
        if ":" in item:
            item = item.split(":", 1)[1]
        item = re.sub(r"\([^)]*\)", " ", item)
        parts = [p.strip(" .-•") for p in re.split(r"[,;|/]|\s{2,}", item)]
        pieces.extend(known)
        pieces.extend(p for p in parts if p and len(p) <= 40 and len(p.split()) <= 5)
    pieces.extend(taxonomy.find_skills(text))  # tools mentioned anywhere in the resume
    return _clean_list(pieces, limit)


def _list_section_items(text: str) -> list[str]:
    return _clean_list(re.split(r"[,;|•\n]|\s{2,}", text), limit=25)


def _float_or_none(value) -> float | None:
    try:
        number = float(str(value).strip().rstrip("+"))
        return number if 0 < number < 60 else None
    except (TypeError, ValueError):
        return None


def pick_name(llm_name: str | None, text: str) -> str | None:
    """The LLM's name if it is a full name found in the resume; otherwise the best name line from the text."""
    name = clean_name(llm_name)
    if name and len(name.split()) >= 2 and not any(w.lower() in NOT_NAME_WORDS for w in name.split()):
        return name
    guessed = clean_name(_guess_name(text))
    if guessed and (not name or name.lower() in guessed.lower()):
        return guessed  # e.g. the LLM said "Amit"; the resume says "Amit Kumar Sharma"
    return name or guessed


def clean_name(value: str | None) -> str | None:
    if not value:
        return None
    name = _HEADING_WORDS_RE.sub("", value).strip(" :-|,")
    if not name or len(name.split()) > 5:
        return None
    return name.title() if name.isupper() else name


def _job_key(job: dict) -> tuple:
    return (re.sub(r"\W", "", (job.get("title") or "").lower()), re.sub(r"\W", "", (job.get("company") or "").lower()),
            job.get("start_ym"))


_NOT_A_TITLE = re.compile(r"^\s*(?:client\s*[:\-]|projects?\s*[:\-]|key\s+projects?\b|live\s+project\b|"
                          r"responsibilit|achievement|(?:built|developed|owned|supported|managed|led|handled|worked)\b)",
                          re.IGNORECASE)

def looks_like_job_title(title: str | None) -> bool:
    """A short line with a role word ('Tender Executive', 'Bid Manager'), not a project or a sentence."""
    title = (title or "").strip()
    if not title or len(title.split()) > 9 or _NOT_A_TITLE.search(title):
        return False
    # A role noun, not just a field: "Talent Acquisition Performance Dashboard" names a field but is a project.
    return bool(_ROLE_WORDS.search(title) or _MORE_ROLE_WORDS.search(title))


_MORE_ROLE_WORDS = re.compile(r"\b(?:expert|professional|scientist|programmer|writer|tester|young professional|"
                              r"secretary|clerk|technician|trainer|researcher|economist|surveyor)\b", re.IGNORECASE)


def normalize_experiences(raw_jobs: list[dict], today: date | None = None, text: str | None = None) -> list[dict]:
    experiences, seen = [], set()
    known_functions = set(taxonomy.function_names())
    for job in raw_jobs:
        company = (job.get("company") or "").strip()
        title = (job.get("title") or "").strip()
        if not company and not title:
            continue
        if not looks_like_job_title(title) and "|" in company:
            role, _, employer = (part.strip() for part in company.partition("|"))
            if looks_like_job_title(role) and employer:
                title, company = role, employer  # the model put "Title | Company" in the company field
        description = (job.get("key_work") or "").strip()
        start_ym, end_ym, months = month_span(job.get("start"), job.get("end"), today)
        industry = (job.get("industry") or "").strip()
        if text is not None and industry and industry.lower() not in text.lower():
            industry = ""  # the 3B model sometimes invents or copies an industry the resume never mentions
        context = " ".join([industry, title, description])
        sector, subsector, evidence = taxonomy.classify_sector(company, context)
        domain, _ = taxonomy.classify_domain(" ".join([title, description, industry]))
        # A clear title wins; otherwise trust the LLM's pick from the list; description keywords last.
        function = taxonomy.classify_function(title)
        if not function and job.get("function") in known_functions:
            function = job["function"]
        function = function or taxonomy.classify_function(title, description)
        team_size = job.get("team_size_managed") or _team_size(description)
        internship = bool(job.get("is_internship_or_volunteer")) or bool(INTERNSHIP_RE.search(title))
        experience = {
            "company": company,
            "title": title,
            "start_ym": start_ym,
            "end_ym": end_ym,
            "months": months,
            "sector": sector,
            "subsector": subsector,
            "sector_evidence": evidence,
            "domain": domain,
            "function": function,
            "is_internship": internship,
            "team_size": int(team_size) if team_size and int(team_size) > 1 else None,
            "description": description[:1500],
            "industry": industry,
        }
        key = _job_key(experience)
        if key in seen:
            continue  # the same job listed twice
        seen.add(key)
        experiences.append(experience)
    return experiences


def _aggregate(experiences: list[dict], keys) -> dict[str, dict]:
    totals: dict[str, dict] = {}
    for experience in experiences:
        for label in {k for k in keys(experience) if k}:
            entry = totals.setdefault(label, {"months": 0, "companies": []})
            entry["months"] += experience.get("months") or 0
            if experience.get("company") and experience["company"] not in entry["companies"]:
                entry["companies"].append(experience["company"])
    return totals


def stated_experience(text: str) -> float | None:
    """'over 9 years of experience' in the summary/top of the resume."""
    for scope in (section_text(text, "summary", "header"), text[:4000]):
        match = STATED_EXPERIENCE_RE.search(scope or "")
        if match:
            return _float_or_none(match.group(1))
    return None


NAUKRI_YEARS_RE = re.compile(r"\[(\d{1,2})y_(\d{1,2})m\]", re.IGNORECASE)


def filename_years(filename: str | None) -> float | None:
    """Naukri exports carry the candidate's own total experience in the name: 'Naukri_Name[4y_6m].pdf' -> 4.5."""
    match = NAUKRI_YEARS_RE.search(filename or "")
    return round(int(match.group(1)) + int(match.group(2)) / 12, 1) if match else None


def experience_years(experiences: list[dict], text: str, llm_total=None, profile_years: float | None = None,
                     graduated: int | None = None,
                     today: date | None = None) -> tuple[float | None, float | None, str | None]:
    """(total years, stated years, warning). Internships/volunteering are excluded from the total.

    The job dates are the default. They give way to the candidate's own figure (the resume's "N years", else the
    Naukri profile's) when they add up to clearly less (jobs missed or undated), or to more than the years since
    graduation (a misread date such as 2001 for 2021)."""
    work = [e for e in experiences if not e.get("is_internship")] or experiences
    covered = merged_months(work)
    computed = round(covered / 12, 1) if covered else None
    stated = stated_experience(text)  # what the resume itself says; the LLM's own figure is less reliable
    source = "the resume states"
    if stated is None and profile_years:
        stated, source = profile_years, "the Naukri profile says"
    if computed is None:
        fallback = stated or _float_or_none(llm_total)
        return fallback, fallback, None
    if stated is not None and abs(computed - stated) > 1.5:
        message = f"job dates add up to {computed:g} yrs but {source} {stated:g}"
        if computed < stated:  # jobs were probably missed or undated
            return stated, stated, message + f"; using {stated:g}"
        since_graduation = (today or date.today()).year - graduated if graduated else None
        if since_graduation is not None and computed > since_graduation + 1.5 and stated <= since_graduation + 1.5:
            return stated, stated, message + f" and graduation was {since_graduation} yrs ago; using {stated:g}"
        return computed, stated, message
    return computed, stated, None


_INSTITUTION_LINE = re.compile(r"\b(?:iim|iit|nit|university|college|school|institute|academy|campus|batch)\b",
                               re.IGNORECASE)
_ADDRESS_HINT = re.compile(r"\b(?:address|location|based|residing|lives|city|pin|pincode)\b|\b\d{6}\b", re.IGNORECASE)


def contact_lines(text: str) -> str:
    """The resume's contact/address lines: the first few lines plus lines near the email/phone, without lines
    naming an institution (a two-column sidebar often puts 'IIM Kozhikode' right next to the contact details)."""
    lines = text.splitlines()
    picked = set(range(min(4, len(lines))))
    for index, line in enumerate(lines[:60]):
        if EMAIL_RE.search(line) or PHONE_RE.search(line) or _ADDRESS_HINT.search(line):
            picked.update(range(max(0, index - 2), min(len(lines), index + 3)))
    return "\n".join(lines[i] for i in sorted(picked) if not _INSTITUTION_LINE.search(lines[i]))


def build_profile(text: str, llm_data: dict | None, method: str, today: date | None = None,
                  filename: str | None = None) -> tuple[dict, list[dict], dict]:
    """(profile row, experience rows, full-text-search row)."""
    llm_data = llm_data or {}
    header = section_text(text, "header", "personal") or text[:1500]

    raw_jobs = llm_data.get("experiences") or []
    if not raw_jobs:
        raw_jobs = rule_experiences(text)
    experiences = normalize_experiences(raw_jobs, today, text)

    # Education: LLM entries normalised to canonical degrees, plus any degree the rules find.
    education = []
    for entry in llm_data.get("education") or []:
        normalized = taxonomy.normalize_degree(f"{entry.get('degree', '')} {entry.get('field', '')}")
        education.append({
            "degree": normalized[0] if normalized else (entry.get("degree") or "").strip(),
            "level": normalized[1] if normalized else "unknown",
            "as_written": (entry.get("degree") or "").strip(),
            "field": (entry.get("field") or "").strip(),
            "institute": (entry.get("institute") or "").strip(),
            "year": (entry.get("year") or "").strip(),
        })
    known = {e["degree"] for e in education}
    education_text = section_text(text, "education", "certifications") or text
    for name, level, _ in taxonomy.find_degrees(education_text):
        if name not in known:
            education.append({"degree": name, "level": level, "as_written": "", "field": "", "institute": "", "year": ""})
            known.add(name)
    graduation = next((e for e in education if e["level"] == "graduation"), None)
    post_graduation = next((e for e in education if e["level"] in ("post_graduation", "doctorate")), None)
    professional = [e["degree"] for e in education if e["level"] == "professional"]
    grad_years = [int(y) for e in education if e["level"] == "graduation"
                  for y in re.findall(r"\b(?:19|20)\d{2}\b", e.get("year") or "")]
    total_years, stated_years, exp_check = experience_years(
        experiences, text, llm_data.get("total_experience_years"), filename_years(filename),
        min(grad_years) if grad_years else None, today)

    # Location: a city in the contact lines first, then the LLM's city, cleaned - never a raw phrase.
    # Order: contact/address lines, then where the current job is based ("Placed at Jodhpur"), then the LLM.
    cities = taxonomy.find_cities(contact_lines(text)) or taxonomy.find_cities(experience_text(text)[:400])
    location = cities[0] if cities else taxonomy.normalize_location(llm_data.get("current_city"))
    if location and location not in taxonomy.find_cities(text) and location.lower() not in text.lower():
        location = None  # the LLM guessed a place the resume never mentions

    # Sectors (employer sector + client domain of each job) and functions, with months in each.
    sector_totals = _aggregate(experiences, lambda e: (
        taxonomy.subsector_label(e["sector"], e["subsector"]) if e["sector"] else None, e.get("domain")))
    sectors = [
        {"label": label, "sector": taxonomy.split_label(label)[0], "subsector": taxonomy.split_label(label)[1],
         "months": data["months"], "companies": data["companies"]}
        for label, data in sorted(sector_totals.items(), key=lambda item: -item[1]["months"])
    ]
    if not sectors:  # no jobs could be tagged: fall back to sector terms anywhere in the resume
        for hit in taxonomy.find_sectors(experience_text(text) or section_text(text, "summary") or text):
            if hit.target not in {s["label"] for s in sectors}:
                sector, subsector = taxonomy.split_label(hit.target)
                sectors.append({"label": hit.target, "sector": sector, "subsector": subsector, "months": None,
                                "companies": [hit.term] if hit.kind == "company" else []})
    function_totals = _aggregate(experiences, lambda e: (e["function"],))
    functions = [{"function": name, "months": data["months"]}
                 for name, data in sorted(function_totals.items(), key=lambda item: -item[1]["months"])]
    if not functions:
        counts: dict[str, int] = {}
        for hit in taxonomy.find_functions(section_text(text, "summary", "experience", "skills") or text):
            counts[hit.target] = counts.get(hit.target, 0) + 1
        functions = [{"function": name, "months": None} for name, _ in sorted(counts.items(), key=lambda i: -i[1])[:3]]

    # Team leading: explicit team sizes or phrases are strong evidence; a senior title alone is weak.
    team_sizes = [e["team_size"] for e in experiences if e.get("team_size")]
    text_size = _team_size(text)
    max_team_size = max(team_sizes + ([text_size] if text_size else []), default=None)
    lead_phrase = LEAD_PHRASE_RE.search(text)
    lead_title = next((e["title"] for e in experiences if e.get("title") and LEAD_TITLE_RE.search(e["title"])), None)
    if max_team_size:
        team_lead, evidence = True, f"managed a team of {max_team_size}"
    elif lead_phrase:
        team_lead, evidence = True, '"' + re.sub(r"\s+", " ", lead_phrase.group(0)) + '"'
    elif lead_title:
        team_lead, evidence = True, f"title only (weak): {lead_title}"
    else:
        team_lead, evidence = False, None

    work = [e for e in experiences if not e.get("is_internship")] or experiences
    # The current role: a job still running, preferring entries whose title reads like a job title (the 3B
    # model sometimes returns a project or an achievement line such as "Built end to end, solo" as a title).
    titled = [e for e in work if looks_like_job_title(e.get("title"))] or work
    current = next((e for e in titled if e.get("end_ym") and e["end_ym"] >= _this_month(today)), None)
    current = current or (titled[0] if titled else None)

    expertise = _clean_list(llm_data.get("areas_of_expertise"), 8)
    skills = clean_skills(llm_data.get("skills") or _list_section_items(section_text(text, "skills")), text)
    if not expertise:
        expertise = _clean_list([hit.term.upper() if len(hit.term) <= 4 else hit.term.title()
                                 for hit in taxonomy.find_functions(section_text(text, "summary", "skills", "experience") or text)
                                 if hit.kind == "keyword" and len(hit.term) > 2], 8)
    summary = (llm_data.get("summary") or "").strip() or section_text(text, "summary")[:400]

    profile = {
        "name": pick_name(llm_data.get("name"), text),
        "email": (EMAIL_RE.search(text) or [None])[0],
        "phone": _guess_phone(text),
        "location": location,
        "total_exp_years": total_years,
        "internship_exp_years": round(merged_months([e for e in experiences if e.get("is_internship")]) / 12, 1) or None,
        "stated_exp_years": stated_years,
        "exp_check": exp_check,
        "current_title": current["title"] if current else None,
        "current_company": current["company"] if current else None,
        "graduation": graduation["degree"] if graduation else None,
        "graduation_field": graduation["field"] if graduation else None,
        "post_graduation": post_graduation["degree"] if post_graduation else None,
        "post_graduation_field": post_graduation["field"] if post_graduation else None,
        "education": education,
        "professional_qualifications": professional,
        "expertise": expertise,
        "skills": skills,
        "certifications": _clean_list(llm_data.get("certifications"), 10),
        "sectors": sectors,
        "functions": functions,
        "team_lead": team_lead,
        "max_team_size": max_team_size,
        "team_lead_evidence": evidence,
        "summary": summary,
        "extraction_method": method,
        "needs_ai": method == "rules (LLM unavailable)",
    }
    return profile, experiences, fts_row(profile, experiences, text)


def fts_row(profile: dict, experiences: list[dict], text: str) -> dict:
    return {
        "name": profile.get("name") or "",
        "titles": " ; ".join(e["title"] for e in experiences if e.get("title")),
        "companies": " ; ".join(e["company"] for e in experiences if e.get("company")),
        "skills": " ; ".join((profile.get("skills") or []) + (profile.get("expertise") or [])
                             + (profile.get("certifications") or [])),
        "body": text,
    }


def _this_month(today: date | None) -> str:
    today = today or date.today()
    return f"{today.year:04d}-{today.month:02d}"


def extract_profile(text: str, use_llm: bool = True, filename: str | None = None) -> tuple[dict, list[dict], dict]:
    llm_data, method = None, "rules"
    if use_llm:
        try:
            llm_data = llm_extract(text)
            method = "llm"
        except llm.LLMUnavailableError as error:
            logger.warning("LLM extraction unavailable, using rules for now: %s", error)
            method = "rules (LLM unavailable)"
    profile, experiences, fts = build_profile(text, llm_data, method, filename=filename)
    if llm_data is not None:
        profile["raw_json"] = json.dumps(llm_data, ensure_ascii=False)
    return profile, experiences, fts
