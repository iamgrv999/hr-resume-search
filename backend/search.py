"""Hybrid candidate search.

1. Compulsory / excluded terms and hard filters (experience, location, qualification, team lead).
2. Relevance: keyword search (BM25 over taxonomy-expanded terms) + semantic similarity, calibrated per
   query so the score means "how much better than a typical resume" rather than a rank.
3. Structured score: function, sector/client domain, relevant years, preferred skills.
4. Reasons built from evidence (matched lines, companies, years) - no LLM on the search path.
"""

import logging
import re
import statistics

from backend import database, indexing, llm, taxonomy
from backend.profile_extraction import merged_months
from backend.query_parser import ParsedQuery, expanded_terms, term_aliases
from backend.validation import is_verified


logger = logging.getLogger(__name__)

WEIGHTS = {
    "text_relevance": 30,  # keyword + semantic, calibrated
    "function": 20,
    "sector": 15,
    "relevant_years": 10,
    "skills": 25,  # preferred skills/terms found in the resume
    "filters": 30,  # only for filter-only queries ("Delhi", "MBA", "10 years"): passing the filters is the match
}
CATEGORY_WORDS = {"employee": "PMC employees", "candidate": "potential candidates"}
SEMANTIC_RESCUE = 0.8  # calibrated similarity that keeps a candidate despite a function mismatch
MIN_RELEVANCE = 0.3  # below this, with no keyword/skill/function/sector evidence, a candidate is a weak match
MIN_SCORE = 35  # results scoring below this are hidden unless "show weak matches" is on
# Experience totals are often a year off (missed or overlapping jobs), so a candidate just outside an experience
# limit is kept as a possible match, ranked lower, instead of disappearing.
EXP_TOLERANCE = 1.0
NEAR_LIMIT = "close to the experience limit:"
NEAR_LIMIT_FACTOR = 0.85


# ------------------------------------------------------------ matching

def _label_score(sector: str | None, subsector: str | None, label: str) -> float:
    """1.0 exact sector/sub-sector, 0.5 a sibling sub-sector of the same sector, else 0."""
    wanted_sector, wanted_sub = taxonomy.split_label(label)
    if not sector or sector != wanted_sector:
        return 0.0
    return 1.0 if wanted_sub in (None, subsector) else 0.5


def _job_sector_score(job: dict, label: str) -> float:
    """A job matches a sector through its employer (sector) or its client/programme domain."""
    domain_sector, domain_sub = taxonomy.split_label(job["domain"]) if job.get("domain") else (None, None)
    return max(_label_score(job.get("sector"), job.get("subsector"), label),
               _label_score(domain_sector, domain_sub, label))


def _sector_match(profile: dict, wanted: list[str]) -> tuple[float, list[dict]]:
    best, matched = 0.0, []
    for entry in profile.get("sectors") or []:
        for label in wanted:
            score = _label_score(entry.get("sector"), entry.get("subsector"), label)
            if score == 1.0 and entry not in matched:
                matched.append(entry)
            best = max(best, score)
    return best, matched


def _scope(parsed: ParsedQuery) -> tuple[list[str], list[str]]:
    """(sectors, functions) that define "relevant" experience: the query's, else the filter panel's."""
    return parsed.sectors or parsed.filter_sectors, parsed.functions or parsed.filter_functions


def _experience_matches(experience: dict, parsed: ParsedQuery) -> bool:
    if experience.get("is_internship"):
        return False
    sectors, functions = _scope(parsed)
    if sectors and not any(_job_sector_score(experience, label) == 1.0 for label in sectors):
        return False
    if functions and experience.get("function") not in functions:
        return False
    return True


def relevant_experience(profile: dict, parsed: ParsedQuery) -> tuple[float | None, list[dict]]:
    """Years in (non-internship) jobs matching the requested sector(s) AND function(s), overlaps counted once."""
    if not any(_scope(parsed)):
        return None, []
    jobs = [e for e in profile.get("experiences") or [] if _experience_matches(e, parsed)]
    return round(merged_months(jobs) / 12, 1), jobs


def _term_regex(alias: str) -> re.Pattern:
    return re.compile(rf"(?<![a-z0-9]){re.escape(alias.lower())}(?![a-z0-9])", re.IGNORECASE)


def find_evidence(term: str, text: str) -> str | None:
    """The resume line where a term (or one of its aliases) appears, trimmed - or None."""
    for alias in term_aliases(term):
        match = _term_regex(alias).search(text)
        if match:
            start = max(text.rfind("\n", 0, match.start()) + 1, match.start() - 70)
            end = text.find("\n", match.end())
            end = min(end if end != -1 else len(text), match.end() + 70)
            return re.sub(r"\s+", " ", text[start:end]).strip()
    return None


def _function_match(profile: dict, wanted: list[str]) -> tuple[float, str | None]:
    work = [e for e in profile.get("experiences") or [] if not e.get("is_internship")]
    if work and work[0].get("function") in wanted:
        return 1.0, f"current role {work[0].get('title') or ''}".strip()
    for experience in work:
        if experience.get("function") in wanted:
            return 0.8, f"earlier role {experience.get('title') or ''}".strip()
    if any(f["function"] in wanted for f in profile.get("functions") or []):
        return 0.6, None
    # Text evidence: the function's vocabulary in the summary/expertise/skills/titles.
    blob = " ".join([profile.get("summary") or "", " ".join(profile.get("expertise") or []),
                     " ".join(profile.get("skills") or []),
                     " ".join(e.get("title") or "" for e in profile.get("experiences") or [])]).lower()
    for function in wanted:
        hits = [t for t in taxonomy.function_terms(function) if len(t) > 3 and _term_regex(t).search(blob)]
        if hits:
            return 0.5, f"mentions {', '.join(hits[:3])}"
    return 0.0, None


def _degrees_of(profile: dict) -> set[str]:
    names = {e.get("degree") for e in profile.get("education") or []}
    names |= set(profile.get("professional_qualifications") or [])
    names |= {profile.get("graduation"), profile.get("post_graduation")}
    return {n for n in names if n}


# -------------------------------------------------------------- filters

def _filter(profile: dict, parsed: ParsedQuery, relevant_years: float | None, text: str,
            must_evidence: dict) -> tuple[str | None, list[str]]:
    """(reason it is excluded or None, warnings for unknown data). Fills must_evidence."""
    warnings = []
    if parsed.category and (profile.get("category") or "candidate") != parsed.category:
        return f"not in {CATEGORY_WORDS.get(parsed.category, parsed.category)}", warnings
    for term in parsed.exclude_terms:
        if find_evidence(term, text):
            return f"contains excluded term '{term}'", warnings
    for term in parsed.must_terms:
        evidence = find_evidence(term, text)
        if not evidence:
            return f"missing must-have '{term}'", warnings
        must_evidence[term] = evidence
    total = profile.get("total_exp_years")
    if parsed.min_total_exp is not None or parsed.max_total_exp is not None:
        if total is None:
            warnings.append("total experience not found in resume")
        elif parsed.min_total_exp is not None and total < parsed.min_total_exp:
            if parsed.min_total_exp - total > EXP_TOLERANCE:
                return "total experience below minimum", warnings
            warnings.append(f"{NEAR_LIMIT} {total:g} yrs total, asked at least {parsed.min_total_exp:g}")
        elif parsed.max_total_exp is not None and total > parsed.max_total_exp:
            if total - parsed.max_total_exp > EXP_TOLERANCE:
                return "total experience above maximum", warnings
            warnings.append(f"{NEAR_LIMIT} {total:g} yrs total, asked at most {parsed.max_total_exp:g}")
    if parsed.min_relevant_exp is not None and (relevant_years or 0) < parsed.min_relevant_exp:
        return "relevant experience below minimum", warnings
    if parsed.locations:
        allowed = set().union(*(taxonomy.expand_location(loc) for loc in parsed.locations))
        if not profile.get("location"):
            warnings.append("location not found in resume")
        elif profile["location"] not in allowed:
            return "different location", warnings
    if parsed.degrees:
        degrees = _degrees_of(profile)
        if not degrees:
            warnings.append("education not found in resume")
        elif not degrees & set(parsed.degrees):
            return "required qualification missing", warnings
    if parsed.team_lead_required and not profile.get("team_lead"):
        return "no team-leading evidence", warnings
    if parsed.filter_sectors and not has_sector(profile, parsed.filter_sectors):
        return "different sector", warnings
    if parsed.filter_functions and _function_match(profile, parsed.filter_functions)[0] < 0.6:
        return "different role", warnings
    if parsed.expertise and not has_expertise(profile, parsed.expertise, text):
        return "different expertise", warnings
    if parsed.titles and not has_title(profile, parsed.titles):
        return "different job title", warnings
    return None, warnings


def has_sector(profile: dict, labels: list[str]) -> bool:
    """Worked in one of these sectors / sub-sectors, as employer sector or client domain (exact, not a sibling)."""
    if _sector_match(profile, labels)[0] == 1.0:
        return True
    return any(_job_sector_score(job, label) == 1.0 for job in profile.get("experiences") or [] for label in labels)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9+#&]+", " ", (text or "").lower()).strip()


def has_expertise(profile: dict, wanted: list[str], text: str) -> bool:
    """One of the areas appears in the profile's expertise/skills, or (as a whole phrase) in the CV."""
    own = [_norm(x) for x in list(profile.get("expertise") or []) + list(profile.get("skills") or [])]
    for area in wanted:
        needle = _norm(area)
        if needle and any(needle in item or (len(item) > 3 and item in needle) for item in own):
            return True
        if needle and find_evidence(area, text):
            return True
    return False


def has_title(profile: dict, wanted: list[str]) -> bool:
    titles = [profile.get("current_title") or ""] + [e.get("title") or "" for e in profile.get("experiences") or []
                                                     if not e.get("is_internship")]
    titles = [_norm(t) for t in titles]
    return any(_norm(w) and re.search(rf"(?<![a-z0-9]){re.escape(_norm(w))}", t) for w in wanted for t in titles)


# ------------------------------------------------------------ retrieval

def _fts_expression(terms: dict[str, list[str]]) -> str:
    def phrase(term: str) -> str:
        cleaned = re.sub(r'["*^:()]', " ", term).strip()
        return f'"{cleaned}"' if cleaned else ""

    keyword_phrases = [p for p in (phrase(t) for t in terms["keywords"][:250]) if p]
    company_phrases = [p for p in (phrase(t) for t in terms["companies"][:250]) if p]
    parts = []
    if keyword_phrases:
        parts.append("(" + " OR ".join(keyword_phrases) + ")")
    if company_phrases:
        parts.append("({companies titles} : (" + " OR ".join(company_phrases) + "))")
    return " OR ".join(parts)


def _semantic_query(parsed: ParsedQuery) -> str:
    if len(parsed.text) > 300:
        return parsed.text  # a JD already describes the role in full
    extra = (parsed.functions + [taxonomy.split_label(s)[1] or s for s in parsed.sectors] + parsed.must_terms
             + parsed.skills + parsed.keywords)
    return " ".join([parsed.text] + extra[:20])


def _calibrated(similarities: dict[str, float]) -> dict[str, float]:
    """(sim - median) / (top - median), clipped to 0..1: 'how much better than a typical resume'."""
    if not similarities:
        return {}
    values = list(similarities.values())
    median, top = statistics.median(values), max(values)
    if top - median < 0.02:
        return {key: 0.5 for key in similarities}
    return {key: min(1.0, max(0.0, (value - median) / (top - median))) for key, value in similarities.items()}


# --------------------------------------------------------------- search

def search(parsed: ParsedQuery, top_k: int = 20, include_weak: bool = False) -> dict:
    """include_weak also lists candidates with a different function or low relevance (ranked low)."""
    profiles = database.all_indexed_profiles()

    terms = expanded_terms(parsed)
    expression = _fts_expression(terms)
    keyword_hits = {row["resume_id"]: row for row in database.fts_search(expression, 1000)} if expression else {}
    best_rank = min((row["rank"] for row in keyword_hits.values()), default=0) or -1
    try:
        semantic_hits = indexing.vector_search(_semantic_query(parsed)) if parsed.text.strip() else {}
    except Exception:
        logger.exception("Vector search failed")
        semantic_hits = {}
    semantic = _calibrated({rid: hit["similarity"] for rid, hit in semantic_hits.items()})
    # "Delhi", "MBA", "10+ years": the query is only filters, so every CV that passes them is a match.
    filter_only = not (parsed.functions or parsed.sectors or parsed.must_terms or parsed.skills or parsed.keywords) \
        and bool(parsed.locations or parsed.degrees or parsed.min_total_exp is not None
                 or parsed.max_total_exp is not None or parsed.min_relevant_exp is not None
                 or parsed.team_lead_required or parsed.filter_sectors or parsed.filter_functions
                 or parsed.expertise or parsed.titles)

    # No query at all, only the filter panel (or nothing): list everyone who passes the filters.
    listing = not parsed.text.strip() and not (parsed.functions or parsed.sectors or parsed.must_terms
                                                or parsed.skills or parsed.keywords)
    if listing:
        filter_only = True

    candidates, excluded = [], {}
    for profile in profiles:
        resume_id = profile["resume_id"]
        text = _resume_text(resume_id)
        relevant_years, relevant_jobs = relevant_experience(profile, parsed)
        must_evidence: dict[str, str] = {}
        reason, warnings = _filter(profile, parsed, relevant_years, text, must_evidence)
        keyword_score = (keyword_hits[resume_id]["rank"] / best_rank) if resume_id in keyword_hits else 0.0
        semantic_score = semantic.get(resume_id, 0.0)
        text_relevance = 0.65 * semantic_score + 0.35 * keyword_score
        function_score, function_note = _function_match(profile, parsed.functions) if parsed.functions else (0.0, None)
        sector_score, sector_entries = _sector_match(profile, parsed.sectors) if parsed.sectors else (0.0, [])

        if not reason and parsed.functions and function_score == 0:
            if parsed.function_required:
                reason = "different function"
            elif not include_weak and semantic_score < SEMANTIC_RESCUE and not parsed.must_terms:
                reason = "different function"
        if not reason and parsed.sectors and sector_score == 0:
            if parsed.sector_required:
                reason = "different sector"
            elif (not parsed.functions and not include_weak and semantic_score < SEMANTIC_RESCUE
                  and not parsed.must_terms):
                reason = "different sector"  # the sector is the only criterion: same safety net as function
        if not reason and not include_weak and not parsed.must_terms and not filter_only and not listing \
                and text_relevance < MIN_RELEVANCE \
                and keyword_score == 0 and function_score == 0 and sector_score == 0:
            reason = "low relevance"
        if reason:
            excluded[reason] = excluded.get(reason, 0) + 1
            continue

        components: dict[str, float] = {} if listing else {"text_relevance": text_relevance}
        if filter_only:  # a CV whose location/education/experience is unknown is only a weak match
            components["filters"] = 0.0 if any(w.endswith("not found in resume") for w in warnings) else 1.0
        if parsed.functions:
            components["function"] = function_score
        if parsed.sectors:
            components["sector"] = sector_score
        if relevant_years is not None:
            target = parsed.min_relevant_exp or 5.0
            components["relevant_years"] = min(1.0, relevant_years / target) if target else 1.0
        found_terms = [t for t in parsed.skills if find_evidence(t, text)]
        if parsed.skills:
            components["skills"] = len(found_terms) / len(parsed.skills)
        weight_total = sum(WEIGHTS[name] for name in components)
        score = round(100 * sum(WEIGHTS[name] * value for name, value in components.items()) / weight_total, 1)
        near_limit = any(w.startswith(NEAR_LIMIT) for w in warnings)
        if near_limit:
            score = round(score * NEAR_LIMIT_FACTOR, 1)

        snippet = None
        if resume_id in semantic_hits and semantic_score > 0.3:
            snippet = semantic_hits[resume_id]["chunk"]
        elif resume_id in keyword_hits:
            snippet = keyword_hits[resume_id]["snippet"]

        reasons = _reasons(profile, parsed, relevant_years, relevant_jobs, sector_entries, sector_score,
                           function_score, function_note, found_terms, must_evidence, warnings)
        candidates.append({
            "resume_id": resume_id,
            "score": score,
            "components": {k: round(v, 2) for k, v in components.items()},
            "candidate": _card(profile),
            "relevant_years": relevant_years,
            "reasons": reasons,
            "why": "; ".join(r["text"] for r in reasons if r["ok"])[:400],
            "snippet": (snippet or "")[:600],
            "cv_line": _cv_line(text, must_evidence, found_terms, terms["keywords"]),
            "near_limit": near_limit,
        })

    if listing:  # nothing to rank by relevance: most experienced first
        candidates.sort(key=lambda r: (-r["score"], -(r["candidate"].get("total_exp_years") or 0),
                                       r["candidate"].get("name") or ""))
    elif not include_weak:  # a low score without a real role match means only incidental overlap
        weak = [c for c in candidates if c["score"] < MIN_SCORE and c["components"].get("function", 0) < 0.6]
        if weak:
            excluded["low relevance"] = excluded.get("low relevance", 0) + len(weak)
            candidates = [c for c in candidates if c["score"] >= MIN_SCORE]
    if not listing:
        candidates.sort(key=lambda r: -r["score"])
    return {
        "listing": listing,
        "interpreted_query": parsed.model_dump(),
        "searched_terms": {"keywords": terms["keywords"][:60], "companies": terms["companies"][:60]},
        "total_profiles": len(profiles),
        "matched_filters": len(candidates),
        "excluded": excluded,
        "results": candidates[:top_k],
    }


def _cv_line(text: str, must_evidence: dict, found_terms: list[str], keywords: list[str]) -> str | None:
    """One line from the resume itself that shows why it matched: a must-have, then a skill, then a keyword."""
    if must_evidence:
        return next(iter(must_evidence.values()))
    for term in found_terms + [k for k in keywords[:30] if len(k) > 3]:
        line = find_evidence(term, text)
        if line:
            return line
    return None


_TEXT_CACHE: dict[str, str] = {}


def _resume_text(resume_id: str) -> str:
    if resume_id not in _TEXT_CACHE:
        resume = database.get_resume(resume_id)
        _TEXT_CACHE[resume_id] = (resume or {}).get("extracted_text") or ""
        if len(_TEXT_CACHE) > 1000:
            _TEXT_CACHE.pop(next(iter(_TEXT_CACHE)))
    return _TEXT_CACHE[resume_id]


def forget_text(resume_id: str) -> None:
    _TEXT_CACHE.pop(resume_id, None)


def _card(profile: dict) -> dict:
    card = {key: profile.get(key) for key in (
        "resume_id", "filename", "name", "email", "phone", "location", "total_exp_years", "internship_exp_years",
        "current_title",
        "current_company", "graduation", "graduation_field", "post_graduation", "post_graduation_field",
        "professional_qualifications", "expertise", "sectors", "team_lead", "max_team_size", "team_lead_evidence",
        "remarks", "quality_score", "exp_check", "needs_ai", "reviewed", "category", "needs_pmc_details",
    )}
    card["needs_pmc_details"] = bool(card["needs_pmc_details"])
    card["category"] = card["category"] or "candidate"
    card["verified"] = is_verified(profile.get("validation") or [])
    card["issues"] = [i["message"] for i in profile.get("validation") or [] if i["level"] in ("fail", "warn")]
    return card


def _short(name: str, limit: int = 45) -> str:
    return name if len(name) <= limit else name[:limit].rsplit(" ", 1)[0] + "…"


def _reasons(profile, parsed, relevant_years, relevant_jobs, sector_entries, sector_score, function_score,
             function_note, found_terms, must_evidence, warnings) -> list[dict]:
    reasons: list[dict] = []

    def add(kind: str, ok: bool | None, text: str):
        reasons.append({"type": kind, "ok": ok, "text": text})

    for term, evidence in must_evidence.items():
        add("must", True, f"Has {term}: “{evidence[:110]}”")

    total = profile.get("total_exp_years")
    if total is not None:
        bounds = []
        if parsed.min_total_exp is not None:
            bounds.append(f"min {parsed.min_total_exp:g}")
        if parsed.max_total_exp is not None:
            bounds.append(f"max {parsed.max_total_exp:g}")
        near = any(w.startswith(NEAR_LIMIT) for w in warnings)
        add("total_experience", None if near else True,
            f"{total:g} yrs total experience" + (f" (asked {', '.join(bounds)})" if bounds else ""))
        warnings = [w for w in warnings if not w.startswith(NEAR_LIMIT)]

    if relevant_years is not None:
        scope_sectors, scope_functions = _scope(parsed)
        scope = " in ".join(filter(None, [
            " / ".join(scope_functions) if scope_functions else None,
            " / ".join(taxonomy.split_label(s)[1] or s for s in scope_sectors) if scope_sectors else None,
        ]))
        companies = list(dict.fromkeys(_short(j["company"]) for j in relevant_jobs if j.get("company")))[:4]
        if relevant_years > 0:
            add("relevant_experience", True,
                f"{relevant_years:g} yrs relevant ({scope})" + (f" at {', '.join(companies)}" if companies else ""))
        elif relevant_jobs:
            add("relevant_experience", True, f"relevant roles ({scope}) at {', '.join(companies)}, dates unclear")
        else:
            add("relevant_experience", False, f"no dated roles found in {scope}")

    if parsed.sectors:
        if sector_entries:
            parts = [f"{e['label']} ({', '.join(_short(c) for c in e['companies'][:3])})" if e.get("companies") else e["label"]
                     for e in sector_entries[:3]]
            add("sector", True, "Sector: " + "; ".join(parts))
        elif sector_score:
            add("sector", None, "Related sub-sector: " + ", ".join(s["label"] for s in (profile.get("sectors") or [])[:2]))
        else:
            add("sector", False, "No experience found in " + ", ".join(parsed.sectors))

    if parsed.functions:
        if function_score:
            add("function", True if function_score >= 0.6 else None,
                f"Function: {', '.join(parsed.functions)}" + (f" ({function_note})" if function_note else ""))
        else:
            add("function", False, f"No {', '.join(parsed.functions)} roles found")

    if parsed.filter_sectors and not parsed.sectors:
        add("sector", True, "Sector: " + ", ".join(taxonomy.split_label(x)[1] or x for x in parsed.filter_sectors))
    if parsed.filter_functions and not parsed.functions:
        add("function", True, "Role: " + ", ".join(parsed.filter_functions))
    if parsed.expertise:
        own = list(profile.get("expertise") or [])
        hits = [x for x in own if any(_norm(w) in _norm(x) or _norm(x) in _norm(w) for w in parsed.expertise)]
        add("expertise", True, "Expertise: " + ", ".join(hits[:4] or parsed.expertise))
    if parsed.titles:
        add("title", True, "Job title has: " + ", ".join(parsed.titles))

    if found_terms:
        add("skills", True, "Mentions: " + ", ".join(found_terms[:8]))
    missing_terms = [t for t in parsed.skills if t not in found_terms]
    if missing_terms and found_terms:
        add("skills", None, "Not found: " + ", ".join(missing_terms[:6]))

    degrees = [d for d in (profile.get("post_graduation"), profile.get("graduation")) if d]
    degrees += profile.get("professional_qualifications") or []
    if degrees:
        field = profile.get("post_graduation_field") or profile.get("graduation_field")
        text = "Education: " + ", ".join(dict.fromkeys(degrees)) + (f" ({field})" if field else "")
        add("education", True if not parsed.degrees else bool(set(degrees) & set(parsed.degrees)) or None, text)

    evidence = profile.get("team_lead_evidence") or ""
    if profile.get("team_lead"):
        add("team_lead", None if evidence.startswith("title only") else True, f"Team leading: {evidence or 'yes'}")
    elif parsed.team_lead_required:
        add("team_lead", False, "No team-leading evidence")

    if profile.get("location"):
        add("location", True if parsed.locations else None, f"Location: {profile['location']}")

    for warning in warnings:
        add("warning", None, warning.capitalize())
    if profile.get("needs_ai"):
        add("quality", None, "Extracted without AI - details may be incomplete")
    issues = [i for i in profile.get("validation") or [] if i["level"] in ("fail", "warn")]
    if issues and not profile.get("reviewed"):
        add("quality", None, f"Profile has {len(issues)} unreviewed extraction issue(s)")
    return reasons


# ---------------------------------------------------------- AI explain

EXPLAIN_SCHEMA = {
    "type": "object",
    "properties": {
        "fit_summary": {"type": "string"},
        "strengths": {"type": "array", "maxItems": 4, "items": {"type": "string"}},
        "gaps": {"type": "array", "maxItems": 3, "items": {"type": "string"}},
    },
    "required": ["fit_summary", "strengths", "gaps"],
}


def explain(resume_id: str, query_text: str) -> dict:
    profile = database.get_profile(resume_id)
    if not profile:
        raise KeyError(resume_id)
    jobs = "\n".join(
        f"- {e.get('title')} at {e.get('company')} ({e.get('start_ym') or '?'} to {e.get('end_ym') or '?'}; "
        f"sector {e.get('subsector') or e.get('sector') or 'unknown'}): {(e.get('description') or '')[:200]}"
        for e in profile["experiences"][:8]
    )
    candidate = (
        f"Total experience: {profile.get('total_exp_years')} years. Location: {profile.get('location')}.\n"
        f"Education: {profile.get('post_graduation')} / {profile.get('graduation')} "
        f"{profile.get('professional_qualifications')}.\nExpertise: {', '.join(profile.get('expertise') or [])}.\n"
        f"Team lead: {profile.get('team_lead_evidence') or 'not stated'}.\nJobs:\n{jobs}"
    )
    return llm.generate_json(
        "You are a recruiter assessing a candidate against a requirement. Be concise, factual and only use the "
        "candidate data given.",
        f"REQUIREMENT:\n{query_text[:3000]}\n\nCANDIDATE:\n{candidate}\n\n"
        "Give a one-sentence fit_summary, up to 4 strengths and up to 3 gaps relative to the requirement.",
        EXPLAIN_SCHEMA,
        max_output_tokens=400,
    )


# ------------------------------------------------------- filter options

def filter_options(category: str | None = None) -> dict:
    """Values for the filter panel, taken from the CVs in the pool (so every option finds someone), each with how
    many people have it. category limits the counts to internal ("employee") or external ("candidate") CVs."""
    profiles = [p for p in database.all_indexed_profiles()
                if not category or (p.get("category") or "candidate") == category]
    counts: dict[str, dict[str, int]] = {k: {} for k in ("sectors", "functions", "locations", "degrees", "expertise")}

    def bump(kind: str, values) -> None:
        for value in set(v for v in values if v):
            counts[kind][value] = counts[kind].get(value, 0) + 1

    expertise_names: dict[str, str] = {}
    for profile in profiles:
        labels = set()
        for entry in profile.get("sectors") or []:
            labels.update({entry.get("sector"), entry.get("label")})
        for job in profile.get("experiences") or []:
            if job.get("domain"):
                labels.update({taxonomy.split_label(job["domain"])[0], job["domain"]})
        bump("sectors", labels)
        bump("functions", [f["function"] for f in profile.get("functions") or []]
             + [e.get("function") for e in profile.get("experiences") or [] if not e.get("is_internship")])
        location = profile.get("location")
        bump("locations", [location, taxonomy.city_state(location)] if location else [])
        bump("degrees", _degrees_of(profile))
        keys = []
        for item in profile.get("expertise") or []:
            key = _norm(item)
            if 2 < len(key) <= 60:
                expertise_names.setdefault(key, item.strip())
                keys.append(key)
        bump("expertise", keys)

    def ordered(kind: str, limit: int | None = None) -> list[dict]:
        items = sorted(counts[kind].items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
        label = (lambda k: expertise_names[k]) if kind == "expertise" else (lambda k: k)
        return [{"value": label(k), "count": n} for k, n in items]

    years = [p.get("total_exp_years") or 0 for p in profiles]
    return {
        "profiles": len(profiles),
        "sectors": sorted(ordered("sectors"), key=lambda o: o["value"]),
        "functions": ordered("functions"),
        "locations": ordered("locations"),
        "degrees": ordered("degrees"),
        "expertise": ordered("expertise", 300),
        "max_experience": max(years, default=0),
    }
