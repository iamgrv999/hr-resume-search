"""Editable YAML taxonomy (data/taxonomy) and the matchers built on it.

Used at ingestion to tag jobs with a sector and function, and at search time to
expand a query term such as "consumer" into sub-sectors, keywords and companies.
"""

import re
from dataclasses import dataclass
from functools import lru_cache

import yaml

from backend import config


SUBSECTOR_SEPARATOR = " > "


@dataclass(frozen=True)
class Hit:
    target: str  # canonical name, e.g. "Consumer > FMCG / CPG" or "Human Resources"
    term: str  # the matched text, lower-cased
    kind: str  # alias | keyword | company | name


def normalize_text(text: str) -> str:
    text = text.replace("’", "'").replace("‘", "'").replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", text).strip()


def _term_regex(term: str) -> str:
    escaped = re.escape(normalize_text(term)).replace(r"\ ", r"\s+")
    return rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])"


class TermMatcher:
    """Leftmost-longest, non-overlapping phrase matcher over a fixed vocabulary."""

    def __init__(self, entries: list[tuple[str, str, str]], case_sensitive: list[tuple[str, str, str]] = ()):
        self._lookup: dict[tuple[bool, str], list[tuple[str, str]]] = {}
        patterns = {False: [], True: []}
        for sensitive, items in ((False, entries), (True, case_sensitive)):
            for term, target, kind in items:
                key = normalize_text(term) if sensitive else normalize_text(term).lower()
                if not key:
                    continue
                if (sensitive, key) not in self._lookup:
                    patterns[sensitive].append(key)
                self._lookup.setdefault((sensitive, key), [])
                if (target, kind) not in self._lookup[(sensitive, key)]:
                    self._lookup[(sensitive, key)].append((target, kind))
        self._regexes = {}
        for sensitive, terms in patterns.items():
            if terms:
                terms.sort(key=len, reverse=True)
                flags = 0 if sensitive else re.IGNORECASE
                self._regexes[sensitive] = re.compile("|".join(_term_regex(t) for t in terms), flags)

    def find(self, text: str) -> list[Hit]:
        text = normalize_text(text)
        spans: list[tuple[int, int, list[Hit]]] = []
        for sensitive, regex in self._regexes.items():
            for match in regex.finditer(text):
                matched = re.sub(r"\s+", " ", match.group(0))
                key = matched if sensitive else matched.lower()
                hits = [Hit(target, matched.lower(), kind) for target, kind in self._lookup.get((sensitive, key), [])]
                spans.append((match.start(), match.end(), hits))
        # Resolve overlaps between the two regexes: keep the longer span.
        spans.sort(key=lambda span: (span[0], -(span[1] - span[0])))
        result: list[Hit] = []
        last_end = -1
        for start, end, hits in spans:
            if start >= last_end:
                result.extend(hits)
                last_end = end
        return result


def _load(name: str):
    with open(config.TAXONOMY_PATH / name, encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


@lru_cache(maxsize=1)
def sectors() -> dict:
    return _load("sectors.yaml")


@lru_cache(maxsize=1)
def functions() -> dict:
    return _load("functions.yaml")


@lru_cache(maxsize=1)
def degrees() -> list[dict]:
    entries = _load("degrees.yaml")
    for entry in entries:
        entry["_regex"] = [re.compile(p, re.IGNORECASE) for p in entry.get("patterns", [])] + [
            re.compile(p) for p in entry.get("cs_patterns", [])
        ]
    return entries


@lru_cache(maxsize=1)
def locations() -> dict:
    return _load("locations.yaml")


@lru_cache(maxsize=1)
def skills() -> dict:
    return _load("skills.yaml")


def reload() -> None:
    for cached in (sectors, functions, degrees, locations, skills, _sector_matcher, _function_matcher,
                   _location_matcher, _skill_matcher, _city_states):
        cached.cache_clear()


def subsector_label(sector: str, subsector: str | None) -> str:
    return f"{sector}{SUBSECTOR_SEPARATOR}{subsector}" if subsector else sector


def split_label(label: str) -> tuple[str, str | None]:
    sector, _, subsector = label.partition(SUBSECTOR_SEPARATOR)
    return sector, (subsector or None)


def sector_labels(include_subsectors: bool = True) -> list[str]:
    labels = []
    for sector, data in sectors().items():
        labels.append(sector)
        if include_subsectors:
            labels.extend(subsector_label(sector, sub) for sub in (data.get("subsectors") or {}))
    return labels


def function_names() -> list[str]:
    return list(functions())


def skill_names() -> list[str]:
    return list(skills())


# ---------------------------------------------------------------- sectors

@lru_cache(maxsize=2)
def _sector_matcher(for_query: bool) -> TermMatcher:
    entries = []
    for sector, data in sectors().items():
        if for_query:
            entries.append((sector, sector, "name"))
            entries.extend((alias, sector, "alias") for alias in data.get("aliases", []))
        for sub, sub_data in (data.get("subsectors") or {}).items():
            label = subsector_label(sector, sub)
            if for_query:
                entries.extend((part.strip(), label, "name") for part in sub.split("/") if len(part.strip()) > 2)
            entries.extend((kw, label, "keyword") for kw in sub_data.get("keywords", []))
            entries.extend((co, label, "company") for co in sub_data.get("companies", []))
    return TermMatcher(entries)


def find_sectors(text: str, for_query: bool = False) -> list[Hit]:
    return _sector_matcher(for_query).find(text)


def classify_sector(company: str, context: str = "") -> tuple[str | None, str | None, str | None]:
    """Best (sector, subsector, evidence term) for one job, preferring a company-name match."""
    company_hits = [h for h in find_sectors(company) if h.kind == "company"] if company else []
    if company_hits:
        hit = company_hits[0]
        sector, sub = split_label(hit.target)
        return sector, sub, hit.term
    scores: dict[str, float] = {}
    evidence: dict[str, str] = {}
    for weight, text in ((3.0, company), (1.0, context)):
        for hit in find_sectors(text or ""):
            if hit.kind == "company" and weight < 3:
                continue  # a company named in a description (e.g. a client) is weak evidence
            scores[hit.target] = scores.get(hit.target, 0) + weight * (1 + hit.term.count(" "))
            evidence.setdefault(hit.target, hit.term)
    if not scores:
        return None, None, None
    best = max(scores, key=scores.get)
    sector, sub = split_label(best)
    return sector, sub, evidence[best]


def classify_domain(text: str) -> tuple[str | None, str | None]:
    """The client/programme domain a job worked in, from its title and description.

    Unlike classify_sector this counts organisations named in the description (e.g. "Ministry of Tribal
    Affairs" for an EY consultant), which is what HR means by "experience in tribal welfare".
    """
    scores: dict[str, float] = {}
    evidence: dict[str, str] = {}
    for hit in find_sectors(text or ""):
        scores[hit.target] = scores.get(hit.target, 0) + (2.0 if hit.kind == "company" else 1.0) * (1 + hit.term.count(" "))
        evidence.setdefault(hit.target, hit.term)
    if not scores:
        return None, None
    best = max(scores, key=scores.get)
    return best, evidence[best]


def sector_terms(label: str) -> tuple[list[str], list[str]]:
    """(keywords incl. aliases, companies) for a sector or "Sector > Subsector" label."""
    sector, sub = split_label(label)
    data = sectors().get(sector)
    if not data:
        return [label.lower()], []
    keywords: list[str] = [] if sub else list(data.get("aliases", []))
    companies: list[str] = []
    for name, sub_data in (data.get("subsectors") or {}).items():
        if sub and name != sub:
            continue
        keywords.extend(sub_data.get("keywords", []))
        companies.extend(sub_data.get("companies", []))
    return _dedupe(keywords), _dedupe(companies)


# -------------------------------------------------------------- functions

@lru_cache(maxsize=2)
def _function_matcher(for_query: bool) -> TermMatcher:
    entries, sensitive = [], []
    for function, data in functions().items():
        if for_query:
            entries.append((function, function, "name"))
            entries.extend((alias, function, "alias") for alias in data.get("aliases", []))
        entries.extend((kw, function, "keyword") for kw in data.get("keywords", []))
        sensitive.extend((alias, function, "alias") for alias in data.get("cs_aliases", []))
    return TermMatcher(entries, sensitive)


def find_functions(text: str, for_query: bool = False) -> list[Hit]:
    return _function_matcher(for_query).find(text)


def classify_function(title: str, context: str = "") -> str | None:
    scores: dict[str, float] = {}
    for weight, text in ((3.0, title), (1.0, context)):
        for hit in find_functions(text or ""):
            scores[hit.target] = scores.get(hit.target, 0) + weight * (1 + hit.term.count(" "))
    return max(scores, key=scores.get) if scores else None


def function_terms(function: str) -> list[str]:
    data = functions().get(function)
    if not data:
        return [function.lower()]
    return _dedupe(data.get("aliases", []) + data.get("keywords", []))


# ---------------------------------------------------------------- degrees

def find_degrees(text: str) -> list[tuple[str, str, int]]:
    """[(canonical name, level, position)] for every degree mentioned, in text order."""
    found: dict[str, tuple[str, str, int]] = {}
    for entry in degrees():
        for regex in entry["_regex"]:
            match = regex.search(text or "")
            if match:
                current = found.get(entry["name"])
                if current is None or match.start() < current[2]:
                    found[entry["name"]] = (entry["name"], entry["level"], match.start())
    # "Bachelor's (other)" is only a fallback when no specific bachelor degree was found.
    if any(level == "graduation" and name != "Bachelor's (other)" for name, level, _ in found.values()):
        found.pop("Bachelor's (other)", None)
    return sorted(found.values(), key=lambda item: item[2])


def normalize_degree(text: str) -> tuple[str, str] | None:
    matches = find_degrees(text)
    return (matches[0][0], matches[0][1]) if matches else None


def degree_names(level: str | None = None) -> list[str]:
    return [e["name"] for e in degrees() if level is None or e["level"] == level]


# -------------------------------------------------------------- locations

@lru_cache(maxsize=1)
def _city_states() -> dict[str, str]:
    """canonical city -> state."""
    return {city: state for state, cities in (locations().get("states") or {}).items() for city in cities or []}


def city_names() -> set[str]:
    return set(_city_states())


def city_state(city: str | None) -> str | None:
    return _city_states().get(city or "")


@lru_cache(maxsize=1)
def _location_matcher() -> TermMatcher:
    data = locations()
    entries = [(city, city, "name") for city in _city_states()]
    for city, aliases in (data.get("aliases") or {}).items():
        entries.extend((alias, city, "alias") for alias in aliases)
    for region, region_data in (data.get("regions") or {}).items():
        entries.append((region, region, "region"))
        entries.extend((alias, region, "region") for alias in region_data.get("aliases", []))
    return TermMatcher(entries)


def location_hits(text: str) -> list[Hit]:
    return _location_matcher().find(text or "")


def find_locations(text: str) -> list[str]:
    return _dedupe(hit.target for hit in location_hits(text))


def find_cities(text: str) -> list[str]:
    cities = city_names()
    return [loc for loc in find_locations(text) if loc in cities]


_LOCATION_PREFIX = re.compile(
    r"^\s*(?:placed\s+at|posted\s+at|based\s+(?:in|at|out\s+of)|current(?:ly)?\s+(?:location|based|residing)(?:\s+in|\s+at)?"
    r"|location|address|residing\s+(?:in|at)|resides\s+in|lives\s+in|city|permanent\s+address|present\s+address)"
    r"\s*[:\-–]?\s*",
    re.IGNORECASE,
)


def normalize_location(text: str | None) -> str | None:
    """Canonical city for strings like 'Placed at Jodhpur, Rajasthan' or 'Gurgaon, Haryana (NCR)'.

    Unknown places become the first comma-separated part (a short place name), never a whole phrase.
    """
    if not text:
        return None
    cities = find_cities(text)
    if cities:
        return cities[0]
    cleaned = _LOCATION_PREFIX.sub("", normalize_text(text))
    first = re.split(r"[,|(\-–/]", cleaned)[0].strip(" .")
    if first.lower() in {"india", "bharat", "na", "n/a"} or first in (locations().get("states") or {}):
        return None
    if first and len(first.split()) <= 3 and re.fullmatch(r"[A-Za-z .]+", first):
        return first.title()
    return None


def region_names() -> set[str]:
    """Lower-case region names and aliases ('delhi ncr', 'ncr', ...)."""
    names = set()
    for region, data in (locations().get("regions") or {}).items():
        names.add(region.lower())
        names.update(alias.lower() for alias in data.get("aliases") or [])
    return names


def location_names() -> list[str]:
    return list(locations().get("regions") or {}) + sorted(city_names())


def expand_location(name: str) -> set[str]:
    regions = locations().get("regions") or {}
    if name in regions:
        return set(regions[name].get("cities", [])) | {name}
    return {name}


# ----------------------------------------------------------------- skills

@lru_cache(maxsize=1)
def _skill_matcher() -> TermMatcher:
    entries = []
    for skill, aliases in skills().items():
        entries.append((skill, skill, "name"))
        entries.extend((alias, skill, "alias") for alias in aliases or [])
    return TermMatcher(entries)


def find_skills(text: str) -> list[str]:
    """Canonical skills mentioned in the text, in order of first mention."""
    return _dedupe(hit.target for hit in _skill_matcher().find(text or ""))


def skill_hits(text: str) -> list[Hit]:
    return _skill_matcher().find(text or "")


def skill_aliases(term: str) -> list[str]:
    """Spellings that satisfy a must-include term.

    The canonical skill name ("Java") accepts all its aliases (core java, j2ee...); a specific alias
    ("laravel", "kubernetes") only accepts itself, so it never widens to the whole group.
    """
    term = term.strip()
    for skill, aliases in skills().items():
        if term.lower() == skill.lower() or term.lower() == (aliases or [""])[0].lower():
            return _dedupe([skill] + list(aliases or []))
    return [term]


def _dedupe(items) -> list:
    seen, result = set(), []
    for item in items:
        key = item.lower() if isinstance(item, str) else item
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result
