import unittest
from datetime import date

from backend import taxonomy
from backend.profile_extraction import build_profile, merged_months, month_span, parse_month
from support import PRIYA, RAHUL

TODAY = date(2026, 10, 15)


class DateTests(unittest.TestCase):
    def test_parse_month_variants(self):
        cases = {
            "Jan 2018": (2018, 1, True),
            "Sept 2019": (2019, 9, True),
            "Mar'19": (2019, 3, True),
            "03/2017": (2017, 3, True),
            "2016": (2016, 1, False),
            "Present": (2026, 10, True),
            "till date": (2026, 10, True),
            "Presently Working": (2026, 10, True),
            "01/07/2025": (2025, 7, True),  # DD/MM/YYYY, not January 2007
            "10//2025": (2025, 10, True),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(expected, parse_month(text, TODAY))

    def test_month_span(self):
        self.assertEqual(("2018-01", "2018-12", 12), month_span("Jan 2018", "Dec 2018", TODAY))
        self.assertEqual(("2016-01", "2019-01", 36), month_span("2016", "2019", TODAY))
        self.assertEqual((None, None, None), month_span("unknown", "Present", TODAY))

    def test_overlapping_jobs_count_once(self):
        jobs = [
            {"start_ym": "2015-01", "end_ym": "2018-12"},
            {"start_ym": "2018-06", "end_ym": "2020-12"},  # overlaps the first
            {"start_ym": "2022-01", "end_ym": "2022-12"},
        ]
        self.assertEqual(72 + 12, merged_months(jobs))


class ExtractionFixTests(unittest.TestCase):
    """Regressions found on real resumes."""

    def test_employment_record_heading_and_jobs_under_projects_reach_the_llm(self):
        from backend.document_extraction import split_sections
        from backend.profile_extraction import experience_text, trimmed_for_llm

        text = ("A Kumar\nEducation:\nB.Tech Civil, RTU (2009 - 2013)\nEMPLOYMENT RECORD:\n"
                "Assistant Engineer\nSA Infra Pvt Ltd\nAug 2024 - Till Date\n"
                "KEY PROJECTS:\nProject Engineer, Shriram Institute\nMay 2020 - May 2024\n"
                "Site Engineer, ABC Constructions\nJan 2016 - Apr 2020\n" + "Highway works. " * 300)
        names = [name for name, _ in split_sections(text)]
        self.assertIn("experience", names)
        jobs_text = experience_text(text)
        self.assertIn("Site Engineer", jobs_text)
        self.assertIn("Site Engineer", trimmed_for_llm(text))

    def test_location_cleanup(self):
        self.assertEqual("Jodhpur", taxonomy.normalize_location("Placed at Jodhpur, Rajasthan"))
        self.assertEqual("Gurugram", taxonomy.normalize_location("Gurgaon, Haryana"))
        self.assertEqual("Bhiwadi", taxonomy.normalize_location("Lives in Bhiwadi, Rajasthan"))
        self.assertIsNone(taxonomy.normalize_location("India"))
        self.assertEqual("Rajasthan", taxonomy.city_state("Jodhpur"))

    def test_internships_excluded_from_total_and_duplicates_removed(self):
        llm_data = {"name": "Priya Sharma", "experiences": [
            {"company": "Quality Council of India", "title": "Analyst", "start": "07/2025", "end": "Present",
             "is_internship_or_volunteer": False},
            {"company": "Project CACA", "title": "Advocacy Ambassador", "start": "01/07/2025", "end": "22/07/2025",
             "is_internship_or_volunteer": True},
            {"company": "KPMG", "title": "Intern", "start": "01/2025", "end": "02/2025"},
            {"company": "Quality Council of India", "title": "Analyst", "start": "07/2025", "end": "Present"},
        ]}
        text = "Priya Sharma\nQuality Council of India Analyst Project CACA Advocacy Ambassador KPMG Intern"
        profile, experiences, _ = build_profile(text, llm_data, "llm", today=TODAY)
        self.assertEqual(3, len(experiences))  # the repeated QCI job is dropped
        self.assertTrue(experiences[1]["is_internship"] and experiences[2]["is_internship"])
        self.assertAlmostEqual(1.3, profile["total_exp_years"], places=1)
        self.assertEqual("Analyst", profile["current_title"])

    def test_stated_experience_cross_check(self):
        llm_data = {"experiences": [{"company": "SA Infra", "title": "Assistant Engineer", "start": "Aug 2026",
                                     "end": "Present"}]}
        text = "Summary: Civil Engineer with over 9 years of experience in highways.\nSA Infra Assistant Engineer"
        profile, _, _ = build_profile(text, llm_data, "llm", today=TODAY)
        self.assertEqual(9, profile["total_exp_years"])
        self.assertIn("states 9", profile["exp_check"])

    def test_skill_blobs_are_split(self):
        from backend.profile_extraction import clean_skills

        skills = clean_skills(["Programming & Tools: Python (Pandas, NumPy), SQL, Machine Learning",
                               "Microsoft Office (Word, Excel)"])
        self.assertIn("Python", skills)
        self.assertIn("SQL", skills)
        self.assertIn("Microsoft Office", skills)
        self.assertFalse(any(":" in s or "(" in s for s in skills))

    def test_name_heading_words_removed(self):
        from backend.profile_extraction import clean_name

        self.assertEqual("Kavya Mehta", clean_name("Kavya Mehta Professional Summary"))
        self.assertEqual("Rahul Verma", clean_name("RAHUL VERMA"))

    def test_function_from_title_then_llm_choice(self):
        from backend.profile_extraction import normalize_experiences

        jobs = normalize_experiences([
            {"company": "Directorate of Film Festivals", "title": "Assistant Film Programmer", "start": "2018",
             "end": "2022", "function": "IEC & Communications"},
            {"company": "NCGG", "title": "Young Professional", "start": "2023", "end": "Present",
             "function": "Public Policy & Governance", "key_work": "policy research and capacity building"},
        ], TODAY)
        self.assertEqual("IEC & Communications", jobs[0]["function"])  # not IT
        self.assertEqual("Project Management & PMU", jobs[1]["function"])  # title keyword wins


class ProfileTests(unittest.TestCase):
    def test_rule_based_profile(self):
        profile, experiences, fts = build_profile(PRIYA, None, "rules", today=TODAY)
        self.assertEqual("Priya Menon", profile["name"])
        self.assertEqual("priya.menon@example.com", profile["email"])
        self.assertEqual("Mumbai", profile["location"])
        self.assertAlmostEqual(11.4, profile["total_exp_years"], places=1)
        self.assertEqual(("B.Com", "MBA/PGDM"), (profile["graduation"], profile["post_graduation"]))
        self.assertEqual("Consumer > FMCG / CPG", profile["sectors"][0]["label"])
        self.assertEqual("Human Resources", profile["functions"][0]["function"])
        self.assertTrue(profile["team_lead"])
        self.assertEqual(6, profile["max_team_size"])
        self.assertEqual("Senior Manager - HR Business Partner", profile["current_title"])
        self.assertEqual(2, len(experiences))
        self.assertIn("Hindustan Unilever", fts["companies"])

    def test_assistant_manager_title_is_not_team_lead_evidence(self):
        profile, _, _ = build_profile(RAHUL, None, "rules", today=TODAY)
        self.assertFalse(profile["team_lead"])
        self.assertEqual("Gurugram", profile["location"])

    def test_llm_output_is_normalised(self):
        llm_data = {
            "name": "A. Kumar",
            "current_city": "Bangalore, Karnataka",
            "total_experience_years": "20",  # ignored: dates give the real figure
            "experiences": [
                {"company": "ITC Ltd", "title": "Area Sales Manager", "start": "Jan 2020", "end": "Present",
                 "industry": "FMCG", "team_size_managed": 12, "key_work": "Distributor management"},
                {"company": "Acme Analytics", "title": "Data Analyst", "start": "Jan 2018", "end": "Dec 2019",
                 "industry": "Banking", "team_size_managed": 0, "key_work": "Credit risk dashboards"},
            ],
            "education": [{"degree": "PGDM", "field": "Marketing", "institute": "IIM", "year": "2017"}],
            "areas_of_expertise": ["Sales"], "skills": ["Excel"], "certifications": [], "summary": "Sales leader.",
        }
        profile, experiences, _ = build_profile("A. Kumar, Bangalore, Karnataka. ITC Ltd (FMCG). Acme Analytics (Banking).", llm_data, "llm", today=TODAY)
        self.assertEqual("Bengaluru", profile["location"])
        self.assertAlmostEqual(8.8, profile["total_exp_years"], places=1)
        self.assertEqual(("MBA/PGDM", "Marketing"), (profile["post_graduation"], profile["post_graduation_field"]))
        self.assertEqual(("Consumer", "FMCG / CPG"), (experiences[0]["sector"], experiences[0]["subsector"]))
        self.assertEqual("Financial Services", experiences[1]["sector"])
        self.assertEqual("Sales & Business Development", experiences[0]["function"])
        self.assertEqual(12, profile["max_team_size"])


class TaxonomyTests(unittest.TestCase):
    def test_consumer_expands_to_subsectors_and_companies(self):
        keywords, companies = taxonomy.sector_terms("Consumer")
        self.assertIn("fmcg", keywords)
        self.assertIn("hindustan unilever", companies)
        self.assertIn("dmart", companies)

    def test_query_sector_matching_prefers_longest_phrase(self):
        hits = taxonomy.find_sectors("consumer banking roles", for_query=True)
        self.assertEqual(["Financial Services > Banking"], [h.target for h in hits])

    def test_degree_normalisation(self):
        found = [name for name, _, _ in taxonomy.find_degrees("MBA (HR), B.E. Mechanical, CA Inter")]
        self.assertEqual(["MBA/PGDM", "B.Tech/B.E."], found)



class CheckedFieldsTests(unittest.TestCase):
    """Fixes from the 27 Oct 2026 review of 31 Naukri CVs."""

    def test_naukri_file_name_gives_the_profile_experience(self):
        from backend.profile_extraction import filename_years
        self.assertEqual(4.5, filename_years("Naukri_RohanKapoor[4y_6m].pdf"))
        self.assertIsNone(filename_years("Sakshi_Gaur CV.pdf"))

    def test_articleship_is_training_not_work(self):
        from backend.profile_extraction import INTERNSHIP_RE
        self.assertTrue(INTERNSHIP_RE.search("Article Assistant"))
        self.assertFalse(INTERNSHIP_RE.search("International Sales Manager"))

    def test_project_lines_are_not_job_titles(self):
        from backend.profile_extraction import looks_like_job_title
        for title in ("Built end to end, solo", "Live Project", "CLIENT: - Principal Accountant General"):
            self.assertFalse(looks_like_job_title(title), title)
        for title in ("Project Manager", "Tender Executive", "Senior Talent Acquisition Specialist"):
            self.assertTrue(looks_like_job_title(title), title)

    def test_bid_roles_are_not_buyer_side_procurement(self):
        taxonomy.reload()
        self.assertEqual("Bid & Tender Management", taxonomy.classify_function("Tender Executive"))
        self.assertEqual("Bid & Tender Management", taxonomy.classify_function("Bid Manager"))
        self.assertEqual("Procurement & Contracts", taxonomy.classify_function("Procurement Expert"))

    def test_missed_jobs_fall_back_to_the_naukri_figure(self):
        from backend.profile_extraction import experience_years
        jobs = [{"start_ym": "2024-11", "end_ym": "2026-10", "months": 24, "is_internship": False}]
        total, _, warning = experience_years(jobs, "No stated experience here.", profile_years=8.0)
        self.assertEqual(8.0, total)
        self.assertIn("Naukri", warning)


if __name__ == "__main__":
    unittest.main()
