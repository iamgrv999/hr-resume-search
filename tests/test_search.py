import unittest

from backend import database
from backend.jobs import process_pending
from backend.query_parser import ParsedQuery, expanded_terms, merge_llm, rule_parse
from backend.resume_service import ingest_content
from backend.search import search
from support import ANITA, PRIYA, RAHUL, IsolatedDataTestCase, make_docx


class QueryParserTests(unittest.TestCase):
    def test_domain_terms_become_filters(self):
        parsed = rule_parse("find candidates with hr experience in consumer sector")
        self.assertEqual(["Human Resources"], parsed.functions)
        self.assertEqual(["Consumer"], parsed.sectors)

    def test_experience_bounds_location_degree_team(self):
        parsed = rule_parse("HRBP with 5 years relevant experience in FMCG, 10-15 years total, team lead, NCR, MBA")
        self.assertEqual((10, 15, 5), (parsed.min_total_exp, parsed.max_total_exp, parsed.min_relevant_exp))
        self.assertEqual(["Consumer > FMCG / CPG"], parsed.sectors)
        self.assertEqual(["Delhi NCR"], parsed.locations)
        self.assertEqual(["MBA/PGDM"], parsed.degrees)
        self.assertTrue(parsed.team_lead_required)
        self.assertIn("hrbp", parsed.skills)

    def test_llm_ideas_are_suggestions_never_filters(self):
        parsed = rule_parse("IEC communication specialist")
        merged = merge_llm(parsed, {
            "functions": ["Marketing & Brand"], "sectors": ["Consumer Durables & Electronics"],
            "skills": ["IEC communication specialist"], "related_keywords": ["SBCC", "Mumbai", "media campaigns"],
        })
        self.assertEqual(parsed.functions, merged.functions)  # filters untouched
        self.assertEqual(parsed.sectors, merged.sectors)
        self.assertEqual(["Marketing & Brand"], merged.suggested_functions)
        self.assertEqual(["Consumer > Consumer Durables & Electronics"], merged.suggested_sectors)
        self.assertIn("SBCC", merged.keywords)  # widens keyword search only
        self.assertNotIn("Mumbai", merged.keywords)  # locations are filters, not keywords

    def test_named_skills_are_compulsory_and_generic_words_ignored(self):
        parsed = rule_parse("java developer")
        self.assertEqual(["Java"], parsed.must_terms)
        self.assertEqual(["Information Technology"], parsed.functions)
        self.assertEqual([], parsed.keywords)  # "developer" is not a search term
        parsed = rule_parse("finance executive without CA, Delhi NCR")
        self.assertEqual(["CA"], parsed.exclude_terms)
        self.assertEqual([], parsed.degrees)  # excluded, not required

    def test_jd_skills_are_preferred_not_compulsory(self):
        jd = ("We are hiring a Software Engineer to build e-governance web applications. " * 8
              + "Skills: Java, Spring Boot, SQL, REST APIs. Experience with Angular is a plus.")
        parsed = rule_parse(jd)
        self.assertEqual([], parsed.must_terms)
        self.assertIn("Java", parsed.skills)

    def test_expanded_terms(self):
        terms = expanded_terms(ParsedQuery(functions=["Human Resources"], sectors=["Consumer"]))
        self.assertIn("talent acquisition", terms["keywords"])
        self.assertIn("hindustan unilever", terms["companies"])


class SearchTests(IsolatedDataTestCase):
    def setUp(self):
        super().setUp()
        for name, text in (("priya.docx", PRIYA), ("rahul.docx", RAHUL), ("anita.docx", ANITA)):
            ingest_content(name, make_docx(text))
        process_pending(use_llm=False)
        self.ids = {row["name"]: row["id"] for row in database.list_resumes()}

    def names(self, result):
        return [item["candidate"]["name"] for item in result["results"]]

    def test_consumer_hr_query_ranks_fmcg_hr_first_with_reasons(self):
        result = search(rule_parse("find candidates with hr experience in consumer sector"))
        self.assertEqual("Priya Menon", self.names(result)[0])
        top = result["results"][0]
        self.assertIn("Hindustan Unilever", top["why"])
        self.assertTrue(any(r["type"] == "relevant_experience" and r["ok"] for r in top["reasons"]))
        rahul = next(item for item in result["results"] if item["candidate"]["name"] == "Rahul Verma")
        self.assertTrue(any(r["type"] == "sector" and r["ok"] is False for r in rahul["reasons"]))

    def test_hard_filters_exclude_with_counts(self):
        result = search(rule_parse("talent acquisition, NCR"))
        self.assertEqual(["Rahul Verma"], self.names(result))
        self.assertEqual({"different location": 2}, result["excluded"])

        result = search(rule_parse("sales, 5 years relevant experience, team handling"))
        self.assertEqual(["Anita Desai"], self.names(result))

    def test_hr_edited_filters_are_respected(self):
        parsed = rule_parse("hr in consumer sector")
        parsed.locations = ["Pune"]
        self.assertEqual([], self.names(search(parsed)))
        self.assertEqual(["Anita Desai"], self.names(search(parsed, include_weak=True)))

    def test_function_is_required_and_sector_only_ranks(self):
        result = search(rule_parse("hr in consumer sector"))
        self.assertEqual(["Priya Menon", "Rahul Verma"], self.names(result))  # Rahul: HR, but banking
        self.assertEqual({"different function": 1}, result["excluded"])
        result = search(rule_parse("consumer sector candidates"))
        self.assertEqual({"Priya Menon", "Anita Desai"}, set(self.names(result)))

    def test_must_and_exclude_terms_with_evidence(self):
        result = search(rule_parse("candidates with SuccessFactors"))
        self.assertEqual(["Priya Menon"], self.names(result))
        must = next(r for r in result["results"][0]["reasons"] if r["type"] == "must")
        self.assertIn("SuccessFactors", must["text"])
        parsed = rule_parse("hr in consumer sector")
        parsed.exclude_terms = ["Dabur"]
        self.assertNotIn("Priya Menon", self.names(search(parsed)))
        parsed.must_terms = ["oracle | successfactors"]
        parsed.exclude_terms = []
        self.assertEqual(["Priya Menon"], self.names(search(parsed)))

    def test_filter_only_queries_list_everyone_who_passes(self):
        result = search(rule_parse("MBA"))
        self.assertEqual({"Priya Menon", "Rahul Verma"}, set(self.names(result)))
        self.assertEqual({"required qualification missing": 1}, result["excluded"])
        result = search(rule_parse("Pune"))
        self.assertEqual(["Anita Desai"], self.names(result))
        self.assertGreaterEqual(result["results"][0]["score"], 50)
        result = search(rule_parse("10 years"))
        self.assertEqual({"Priya Menon", "Anita Desai", "Rahul Verma"}, set(self.names(result)))
        near = {item["candidate"]["name"]: item["near_limit"] for item in result["results"]}
        self.assertEqual({"Priya Menon": False, "Anita Desai": False, "Rahul Verma": True}, near)  # ~9.8 yrs

    def test_degree_words_are_not_sectors(self):
        parsed = rule_parse("B.Tech")
        self.assertEqual([], parsed.sectors)
        self.assertEqual(["Anita Desai"], self.names(search(parsed)))

    def test_short_queries_find_candidates(self):
        for query, expected in (("talent acquisition", "Rahul Verma"), ("hr", "Priya Menon"),
                                ("sales", "Anita Desai"), ("payroll", "Priya Menon")):
            with self.subTest(query=query):
                self.assertIn(expected, self.names(search(rule_parse(query))))

    def test_search_in_pmc_employees_or_candidates(self):
        database.set_category(self.ids["Rahul Verma"], "employee")
        parsed = rule_parse("hr")
        parsed.category = "employee"
        result = search(parsed)
        self.assertEqual(["Rahul Verma"], self.names(result))
        self.assertEqual("employee", result["results"][0]["candidate"]["category"])
        parsed.category = "candidate"
        self.assertNotIn("Rahul Verma", self.names(search(parsed)))
        parsed.category = None
        self.assertIn("Rahul Verma", self.names(search(parsed)))

    def test_required_function_is_strict_even_with_weak_matches(self):
        parsed = rule_parse("hr in consumer sector")
        parsed.function_required = True
        self.assertNotIn("Anita Desai", self.names(search(parsed, include_weak=True)))


class TermMatchingTests(unittest.TestCase):
    def test_java_matches_core_java_but_not_javascript(self):
        from backend.search import find_evidence

        self.assertIsNotNone(find_evidence("Java", "Skills: Core Java, Spring Boot"))
        self.assertIsNone(find_evidence("Java", "Skills: JavaScript, React"))
        self.assertIsNone(find_evidence("laravel", "Skills: PHP"))  # an alias does not widen to the group

    def test_calibrated_similarity(self):
        from backend.search import _calibrated

        scores = _calibrated({"a": 0.81, "b": 0.60, "c": 0.58, "d": 0.57, "e": 0.58})
        self.assertEqual(1.0, scores["a"])
        self.assertLess(scores["b"], 0.2)
        self.assertEqual(0.0, scores["d"])


if __name__ == "__main__":
    unittest.main()
