"""Turn an HR query or a JD into structured, editable search filters.

Rules (instant, always) decide the filters. The optional local LLM only contributes extra search
keywords and *suggested* functions/sectors that HR can add with one click - it never changes a
filter on its own, because small models hallucinate (e.g. "IEC" -> consumer electronics).
Skills named in a short query (from skills.yaml) become compulsory "must include" terms.
"""

import logging
import re
from functools import lru_cache

from pydantic import BaseModel, Field

from backend import config, llm, taxonomy


logger = logging.getLogger(__name__)

LONG_TEXT_CHARS = 400  # longer inputs are treated as a JD


class ParsedQuery(BaseModel):
    text: str = ""
    functions: list[str] = Field(default_factory=list)
    sectors: list[str] = Field(default_factory=list)  # "Consumer" or "Consumer > FMCG / CPG"
    function_required: bool = False  # otherwise a preference that boosts ranking
    sector_required: bool = False
    min_total_exp: float | None = None
    max_total_exp: float | None = None
    min_relevant_exp: float | None = None
    locations: list[str] = Field(default_factory=list)
    degrees: list[str] = Field(default_factory=list)  # any-of, canonical names
    team_lead_required: bool = False
    category: str | None = None  # "employee" (PMC in-house) / "candidate" (potential); None = everyone
    # Hard filters from the filter panel (any-of within each; all must pass)
    filter_sectors: list[str] = Field(default_factory=list)  # worked in this sector / client domain
    filter_functions: list[str] = Field(default_factory=list)  # role family
    expertise: list[str] = Field(default_factory=list)  # area of expertise / skill, matched in the profile or CV
    titles: list[str] = Field(default_factory=list)  # words in a job title, e.g. "team leader", "manager"
    must_terms: list[str] = Field(default_factory=list)  # all required; "java | j2ee" = either
    exclude_terms: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)  # preferred terms, boost ranking
    keywords: list[str] = Field(default_factory=list)  # extra search vocabulary (keyword search only)
    suggested_functions: list[str] = Field(default_factory=list)  # from the AI, applied only if HR adds them
    suggested_sectors: list[str] = Field(default_factory=list)
    suggested_keywords: list[str] = Field(default_factory=list)
    parser: str = "rules"
    notes: list[str] = Field(default_factory=list)


_YEARS = r"(?:years?|yrs?)"
_NUM = r"(\d{1,2}(?:\.\d)?)"
RANGE_RE = re.compile(rf"{_NUM}\s*(?:-|–|to)\s*{_NUM}\s*\+?\s*{_YEARS}", re.IGNORECASE)
MIN_RE = re.compile(
    rf"(?:at\s*least|minimum(?:\s+of)?|min\.?|over|more\s+than|above|>=?)\s*{_NUM}\s*\+?\s*{_YEARS}"
    rf"|{_NUM}\s*\+\s*{_YEARS}|{_NUM}\s*{_YEARS}\s*(?:\+|or\s+more|and\s+above|plus)"
    rf"|{_NUM}\s*{_YEARS}",
    re.IGNORECASE,
)
MAX_RE = re.compile(rf"(?:up\s*to|upto|less\s+than|under|below|max(?:imum)?\.?|not\s+more\s+than)\s*{_NUM}\s*{_YEARS}",
                    re.IGNORECASE)
TEAM_LEAD_RE = re.compile(
    r"\bteam\s*(?:leaders?|leads?|leading|handling|management)\b|\blead(?:ing)?\s+(?:a\s+)?teams?\b|\bpeople\s+manag\w*"
    r"|\bmanag(?:e|ed|ing)\s+(?:a\s+)?teams?\b|\bmanagerial\b|\bteam\s+size\b|\breportees\b",
    re.IGNORECASE,
)
_STOPWORDS = set("""a an and any are as at be by can candidate candidates cv cvs experience experienced exp find for from
get give has have in into is it looking me need needed of on or person people profile profiles resume resumes role
roles search show someone some the their them they this those to want who with within work worked working years year
yrs yr total overall relevant least minimum maximum more than plus sector sectors industry industries domain background
good strong having should must preferably preferred like based location located lead leader head manager
senior junior executive team company companies firm firms organisation organization organisations organizations
employer employers background developer developers expert experts specialist specialists consultant consultants
project projects engineer engineers professional professionals officer officers associate associates skilled
knowledge hands-on handson proficient proficiency""".split())
EXCLUDE_RE = re.compile(r"\b(?:without|excluding|exclude|except|not\s+from)\s+([a-z0-9.+#&/ -]{2,40}?)(?=[,;.]|\band\b|$)",
                        re.IGNORECASE)


def _is_relevant(following: str, has_domain: bool) -> bool:
    """Do the words right after 'N years' tie them to a function/sector ('in HR', 'relevant')?"""
    following = re.split(r"[,;.\n]|\band\b", following.lower(), maxsplit=1)[0]
    if "relevant" in following:
        return True
    if re.search(r"\b(total|overall)\b", following):
        return False
    return has_domain and bool(taxonomy.find_functions(following, True) or taxonomy.find_sectors(following, True))


def _experience_bounds(text: str) -> dict:
    result: dict = {}
    for match in RANGE_RE.finditer(text):
        following = text[match.end():match.end() + 50]
        relevant = _is_relevant(following, True)
        low, high = float(match.group(1)), float(match.group(2))
        if relevant:
            result.setdefault("min_relevant_exp", low)
        else:
            result.setdefault("min_total_exp", low)
            result.setdefault("max_total_exp", high)
    stripped = RANGE_RE.sub(" ", text)
    for match in MAX_RE.finditer(stripped):
        result.setdefault("max_total_exp", float(match.group(1)))
    stripped = MAX_RE.sub(" ", stripped)
    for match in MIN_RE.finditer(stripped):
        value = float(next(g for g in match.groups() if g))
        following = stripped[match.end():match.end() + 50]
        preceding = stripped[max(0, match.start() - 12):match.start()]
        if "relevant" in preceding.lower() or _is_relevant(following, True):
            result.setdefault("min_relevant_exp", value)
        else:
            result.setdefault("min_total_exp", value)
    return result


def _targets(hits, long_text: bool) -> list[str]:
    """All targets for a short query; for a JD only those mentioned at least twice, most frequent first."""
    counts: dict[str, int] = {}
    for hit in hits:
        counts[hit.target] = counts.get(hit.target, 0) + 1
    if not long_text:
        return list(counts)
    return [t for t, n in sorted(counts.items(), key=lambda i: -i[1]) if n >= 2]


def _collapse_sectors(labels: list[str]) -> list[str]:
    """Drop a sector when one of its sub-sectors was named explicitly ('consumer FMCG' -> FMCG)."""
    chosen = set(labels)
    return [label for label in labels
            if not (taxonomy.SUBSECTOR_SEPARATOR not in label
                    and any(other.startswith(label + taxonomy.SUBSECTOR_SEPARATOR) for other in chosen))]


def rule_parse(text: str) -> ParsedQuery:
    clean = taxonomy.normalize_text(text)
    long_text = len(clean) > LONG_TEXT_CHARS
    exclude_terms = [m.group(1).strip() for m in EXCLUDE_RE.finditer(clean)] if not long_text else []
    clean_for_terms = EXCLUDE_RE.sub(" ", clean) if exclude_terms else clean
    degrees = [name for name, level, _ in taxonomy.find_degrees(clean_for_terms) if name != "Bachelor's (other)"]
    # A degree is a filter, not a role or sector: 'B.Tech' must not also mean the Technology sector.
    role_text = clean_for_terms
    for regex in (r for entry in taxonomy.degrees() for r in entry["_regex"]):
        role_text = regex.sub(" ", role_text)
    function_hits = taxonomy.find_functions(role_text, True)
    sector_hits = taxonomy.find_sectors(role_text, True)
    skills_named = taxonomy.find_skills(clean_for_terms)
    functions = _targets(function_hits, long_text)
    sectors = _targets(sector_hits, long_text)
    if long_text:  # a JD's title/opening lines say most about the role
        head = clean[:300]
        functions = list(dict.fromkeys([h.target for h in taxonomy.find_functions(head, True)] + functions))[:3]
        sectors = list(dict.fromkeys([h.target for h in taxonomy.find_sectors(head, True)] + sectors))[:4]

    parsed = ParsedQuery(
        text=text.strip(),
        functions=functions,
        sectors=_collapse_sectors(sectors),
        locations=taxonomy.find_locations(clean_for_terms),
        degrees=degrees,
        team_lead_required=bool(TEAM_LEAD_RE.search(clean_for_terms)),
        exclude_terms=exclude_terms,
        **_experience_bounds(clean),
    )
    if long_text:
        # A JD lists many tools; treat them as preferred so one missing tool does not hide a good candidate.
        parsed.skills = skills_named[:15]
        if skills_named:
            parsed.notes.append("Skills from the JD were added as preferred; move any to 'Must include' if essential.")
        return parsed

    # Skills named in a short query are compulsory (HR can untick them in the UI).
    parsed.must_terms = skills_named
    # Words not already captured by a filter become free keywords for keyword search.
    residual = clean_for_terms
    for regex in (RANGE_RE, MAX_RE, MIN_RE, TEAM_LEAD_RE,
                  *(r for entry in taxonomy.degrees() for r in entry["_regex"])):
        residual = regex.sub(" ", residual)
    residual = residual.lower()
    matched = {h.term for h in function_hits + sector_hits + taxonomy.skill_hits(clean_for_terms)} | {
        h.term for h in taxonomy.location_hits(clean)}
    for term in sorted(matched, key=len, reverse=True):
        residual = re.sub(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", " ", residual)
    words = [w for w in re.findall(r"[a-z][a-z0-9+#.&/-]*[a-z0-9+#]|[a-z]", residual)
             if w not in _STOPWORDS and len(w) > 2 and not re.fullmatch(r"\d+", w)]
    parsed.keywords = list(dict.fromkeys(words))[:10]
    # Specific sub-function terms ("payroll", "talent acquisition") are preferred skills, not just the function.
    parsed.skills = list(dict.fromkeys(h.term for h in function_hits if h.kind == "keyword"
                                       and not any(o.kind == "alias" and o.term == h.term for o in function_hits)))
    return parsed


QUERY_SCHEMA = {
    "type": "object",
    "properties": {
        "functions": {"type": "array", "maxItems": 2, "items": {"type": "string"}},
        "sectors": {"type": "array", "maxItems": 3, "items": {"type": "string"}},
        "skills": {"type": "array", "maxItems": 10, "items": {"type": "string"}},
        "related_keywords": {"type": "array", "maxItems": 12, "items": {"type": "string"}},
    },
    "required": ["functions", "sectors", "skills", "related_keywords"],
}

QUERY_SYSTEM = (
    "You are an expert recruiter for government, development-sector and corporate roles. Given a hiring request, "
    "suggest how to search a resume database. Be conservative: suggest a function or sector only when the request "
    "clearly implies it."
)


def _query_prompt(text: str) -> str:
    return f"""Allowed functions: {", ".join(taxonomy.function_names())}
Allowed sectors: {", ".join(taxonomy.sector_labels())}

Fill:
- functions / sectors: at most 2 / 3, only from the allowed lists, only if clearly implied (else empty).
- skills: specific tools or skills explicitly asked for.
- related_keywords: up to 12 words or phrases a matching resume is likely to contain that are NOT literally in the
  request: alternative job titles, sub-specialisations, schemes/programmes, tools, typical employers or clients.

REQUEST:
{text[:6000]}"""


def _canonical(values: list[str], allowed: list[str], finder) -> list[str]:
    lookup = {a.lower(): a for a in allowed}
    result = []
    for value in values or []:
        hits = [lookup[value.strip().lower()]] if value.strip().lower() in lookup else [h.target for h in finder(value)]
        for hit in hits[:1]:
            if hit not in result:
                result.append(hit)
    return result


def merge_llm(parsed: ParsedQuery, data: dict) -> ParsedQuery:
    """Add the AI's ideas without letting it change filters: keywords for search, the rest as suggestions."""
    functions = _canonical(data.get("functions"), taxonomy.function_names(), lambda v: taxonomy.find_functions(v, True))
    sectors = _canonical(data.get("sectors"), taxonomy.sector_labels(), lambda v: taxonomy.find_sectors(v, True))
    merged = parsed.model_copy(deep=True)
    merged.suggested_functions = [f for f in functions if f not in parsed.functions]
    merged.suggested_sectors = [s for s in sectors if s not in parsed.sectors]
    ideas = [k.strip() for k in (data.get("skills") or []) + (data.get("related_keywords") or [])
             if 1 < len(k.strip()) <= 60 and not taxonomy.find_locations(k)]
    known = {t.lower() for t in parsed.must_terms + parsed.skills + parsed.keywords}
    ideas = [k for k in dict.fromkeys(ideas) if k.lower() not in known]
    merged.keywords = list(dict.fromkeys(parsed.keywords + ideas))[:25]  # widen keyword search only
    merged.suggested_keywords = ideas[:12]
    merged.parser = "llm+rules"
    return merged


@lru_cache(maxsize=256)
def _llm_parse_cached(text: str, model: str) -> dict:
    return llm.generate_json(QUERY_SYSTEM, _query_prompt(text), QUERY_SCHEMA,
                             timeout=config.QUERY_LLM_TIMEOUT, max_output_tokens=350)


def parse_query(text: str, use_llm: bool = True) -> ParsedQuery:
    parsed = rule_parse(text)
    if use_llm:
        try:
            parsed = merge_llm(parsed, _llm_parse_cached(text.strip(), llm.active_model()))
        except llm.LLMUnavailableError as error:
            parsed.notes.append(f"AI query understanding unavailable ({error}); used rules only.")
    if not (parsed.functions or parsed.sectors or parsed.keywords or parsed.skills or parsed.must_terms):
        parsed.notes.append("No known function or sector recognised; ranking by text similarity only.")
    return parsed


def term_aliases(term: str) -> list[str]:
    """A must/exclude term may be an OR-group ("java | j2ee"); known skills expand to their aliases."""
    aliases: list[str] = []
    for part in term.split("|"):
        if part.strip():
            aliases.extend(taxonomy.skill_aliases(part.strip()))
    return list(dict.fromkeys(a.lower() for a in aliases))


def expanded_terms(parsed: ParsedQuery) -> dict[str, list[str]]:
    """Search vocabulary implied by the filters: {'keywords': [...], 'companies': [...]}."""
    keywords: list[str] = []
    companies: list[str] = []
    for function in parsed.functions:
        keywords.extend(taxonomy.function_terms(function))
    for label in parsed.sectors:
        sector_keywords, sector_companies = taxonomy.sector_terms(label)
        keywords.extend(sector_keywords)
        companies.extend(sector_companies)
    keywords.extend(parsed.skills)
    keywords.extend(parsed.keywords)
    for term in parsed.must_terms:
        keywords.extend(term_aliases(term))
    return {"keywords": list(dict.fromkeys(k.lower() for k in keywords if k.strip())),
            "companies": list(dict.fromkeys(c.lower() for c in companies if c.strip()))}
