import unittest
from datetime import date
from unittest.mock import patch

from backend import llm
from backend.profile_extraction import build_profile
from backend.validation import check, is_verified, score, validate_and_repair
from support import PRIYA

TODAY = date(2026, 10, 15)

RESUME = """KUMAR SINGH
Jodhpur, Rajasthan | kumar@example.com | 9000000003
SUMMARY
Civil engineer with over 9 years of experience in highway projects.
EMPLOYMENT RECORD
Assistant Engineer
SA Infrastructure Consultant Pvt Ltd
Aug 2024 - Present
Project Engineer
Shriram Institute for Industrial Research
May 2020 - Jul 2024
Site Engineer
ABC Constructions Ltd
Jan 2017 - Apr 2020
EDUCATION
B.Tech Civil, Rajasthan Technical University, 2016
Senior Secondary, St. John's School, 2012
"""

GOOD_JOBS = [
    {"company": "SA Infrastructure Consultant Pvt Ltd", "title": "Assistant Engineer", "start": "Aug 2024", "end": "Present"},
    {"company": "Shriram Institute for Industrial Research", "title": "Project Engineer", "start": "May 2020", "end": "Jul 2024"},
    {"company": "ABC Constructions Ltd", "title": "Site Engineer", "start": "Jan 2017", "end": "Apr 2020"},
]
EDUCATION = [{"degree": "B.Tech", "field": "Civil", "institute": "Rajasthan Technical University", "year": "2016"}]


def profile_for(jobs, **extra):
    data = {"name": "Kumar Singh", "current_city": "Jodhpur", "experiences": jobs, "education": EDUCATION,
            "areas_of_expertise": ["Highways"], **extra}
    profile, experiences, fts = build_profile(RESUME, data, "llm", today=TODAY)
    profile["raw_json"] = __import__("json").dumps(data)
    return profile, experiences, fts


def checks(profile, experiences):
    return {(i["check"], i["level"]) for i in check(profile, experiences, RESUME, TODAY)}


class ValidationTests(unittest.TestCase):
    def test_clean_profile_is_verified(self):
        profile, experiences, _ = profile_for(GOOD_JOBS)
        issues = check(profile, experiences, RESUME, TODAY)
        self.assertTrue(is_verified(issues), issues)
        self.assertGreaterEqual(score(issues), 90)

    def test_school_as_employer_is_flagged(self):
        profile, experiences, _ = profile_for(GOOD_JOBS + [
            {"company": "St. John's School", "title": "Student", "start": "2010", "end": "2012"}])
        self.assertIn(("placement", "fail"), checks(profile, experiences))

    def test_hallucinated_employer_is_flagged(self):
        profile, experiences, _ = profile_for(GOOD_JOBS[:2] + [
            {"company": "Larsen & Toubro", "title": "Site Engineer", "start": "Jan 2017", "end": "Apr 2020"}])
        self.assertIn(("grounding", "fail"), checks(profile, experiences))

    def test_missed_jobs_are_flagged(self):
        profile, experiences, _ = profile_for(GOOD_JOBS[:1])
        self.assertIn(("coverage", "fail"), checks(profile, experiences))

    def test_experience_beyond_graduation_is_noted(self):
        jobs = [{"company": "SA Infrastructure Consultant Pvt Ltd", "title": "Assistant Engineer",
                 "start": "Jan 2001", "end": "Present"}]
        profile, experiences, _ = profile_for(jobs)
        # A misread start date: the total falls back to the resume's own figure, or is shown as implausible -
        # as a note only, because experience gaps alone do not need HR review.
        found = checks(profile, experiences)
        self.assertIn(("experience", "note"), found)
        self.assertNotIn(("experience", "warn"), found)
        self.assertNotIn(("experience", "fail"), found)

    def test_experience_gap_alone_does_not_need_review(self):
        issues = [{"check": "experience", "level": "note", "field": "total_exp_years",
                   "message": "job dates add up to 4 yrs but the resume states 5"}]
        self.assertTrue(is_verified(issues))

    def test_single_first_name_and_region_location_are_not_review_issues(self):
        profile, experiences, _ = profile_for(GOOD_JOBS)
        profile["name"] = RESUME.split()[0].title()
        profile["location"] = "Delhi Ncr"
        found = {(i["field"], i["level"]) for i in check(profile, experiences, RESUME + "\nDelhi NCR", TODAY)}
        self.assertNotIn(("name", "warn"), found)
        self.assertNotIn(("location", "warn"), found)

    def test_bad_name_and_unknown_location_are_flagged(self):
        profile, experiences, _ = profile_for(GOOD_JOBS)
        profile["name"] = "Kumar Singh Professional Summary"
        profile["location"] = "Placed At Jodhpur"
        found = {(i["field"], i["level"]) for i in check(profile, experiences, RESUME, TODAY)}
        self.assertIn(("name", "warn"), found)
        self.assertIn(("location", "warn"), found)

    def test_repair_drops_bad_jobs_and_recovers_missed_ones(self):
        profile, experiences, fts = profile_for(GOOD_JOBS[:1] + [
            {"company": "St. John's School", "title": "Student", "start": "2010", "end": "2012"}])
        with patch.object(llm, "is_available", lambda: True), \
                patch("backend.validation.llm_extract_jobs", return_value=GOOD_JOBS):
            repaired, jobs, _ = validate_and_repair(RESUME, profile, experiences, fts, use_llm=True, today=TODAY)
        self.assertEqual(3, len(jobs))
        self.assertTrue(is_verified(repaired["validation"]), repaired["validation"])
        notes = [i["message"] for i in repaired["validation"] if i["level"] == "info"]
        self.assertTrue(any("re-read the work history" in n for n in notes))
        self.assertTrue(any("removed 1" in n for n in notes))

    def test_rules_only_profile_marked_for_ai_retry(self):
        profile, experiences, _ = build_profile(PRIYA, None, "rules (LLM unavailable)", today=TODAY)
        self.assertTrue(profile["needs_ai"])
        self.assertIn(("method", "warn"), {(i["check"], i["level"]) for i in check(profile, experiences, PRIYA, TODAY)})


if __name__ == "__main__":
    unittest.main()
