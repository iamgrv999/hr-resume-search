"""Details typed in by HR: joined / left PMC, explicit corrections, and how they lay over the extracted profile."""

from datetime import date

from fastapi.testclient import TestClient

from backend import auth, database, hr_details, masking
from backend.jobs import process_pending
from backend.main import app
from backend.resume_service import ingest_content
from tests.support import PRIYA, IsolatedDataTestCase, make_pdf


class CleanTests(IsolatedDataTestCase):
    def test_dates_and_numbers(self):
        cleaned = hr_details.clean("current", {"joined_current_on": "2024-07", "total_exp_years": "12.34",
                                               "current_title": "  Lead  ", "location": ""})
        self.assertEqual({"joined_current_on": "2024-07", "total_exp_years": 12.3, "current_title": "Lead"}, cleaned)
        for bad in ({"joined_current_on": "July 2024"}, {"joined_current_on": "2024-13"},
                    {"joined_current_on": f"{date.today().year + 1}-01"}, {"total_exp_years": "lots"},
                    {"total_exp_years": 80}, {"salary": "1"}):
            with self.assertRaises(ValueError, msg=bad):
                hr_details.clean("current", bad)

    def test_joined_needs_designation_and_date(self):
        with self.assertRaises(ValueError):
            hr_details.joined_pmc({}, {"designation": "Consultant"})
        details = hr_details.joined_pmc({"pmc": {"left_on": "2020-01"}}, {"designation": "Consultant",
                                                                           "joined_on": "2023-04-01"})
        self.assertNotIn("left_on", details["pmc"])

    def test_left_before_joined_is_refused(self):
        with self.assertRaises(ValueError):
            hr_details.left_pmc({"pmc": {"designation": "X", "joined_on": "2023-04-01"}}, "2022-01-01")


class ApplyTests(IsolatedDataTestCase):
    def profile(self):
        return {"current_title": "Manager", "current_company": "EY", "location": "Delhi", "total_exp_years": 8.0,
                "experiences": [{"company": "EY", "title": "Manager", "start_ym": "2019-01", "end_ym": None},
                                {"company": "Positive Mantra Consulting", "title": "Analyst", "start_ym": "2016-01",
                                 "end_ym": "2018-12"}]}

    def test_employee_without_pmc_details_is_flagged(self):
        self.assertTrue(hr_details.apply(self.profile(), {}, "employee")["needs_pmc_details"])
        self.assertFalse(hr_details.apply(self.profile(), {}, "candidate")["needs_pmc_details"])

    def test_pmc_job_becomes_the_current_job(self):
        details = {"pmc": {"designation": "Senior Consultant", "joined_on": "2024-02-01", "location": "Jaipur",
                           "project_role": "PMU lead"}}
        profile = hr_details.apply(self.profile(), details, "employee")
        self.assertFalse(profile["needs_pmc_details"])
        self.assertEqual(("Senior Consultant", hr_details.PMC_COMPANY, "Jaipur"),
                         (profile["current_title"], profile["current_company"], profile["location"]))
        first = profile["experiences"][0]
        self.assertEqual((hr_details.PMC_COMPANY, "2024-02", None, "PMU lead"),
                         (first["company"], first["start_ym"], first["end_ym"], first["description"]))
        # the old PMC row from the CV is replaced, not duplicated
        self.assertEqual(1, sum("Positive Mantra" in (e["company"] or "") for e in profile["experiences"]))

    def test_cv_marked_up_to_date_needs_no_pmc_details(self):
        details = hr_details.merge({}, "pmc", {"cv_up_to_date": True})
        profile = hr_details.apply(self.profile(), details, "employee")
        self.assertFalse(profile["needs_pmc_details"])
        self.assertEqual("EY", profile["current_company"])  # the CV stays as it is

    def test_summary_of_work_describes_the_pmc_job(self):
        details = hr_details.joined_pmc({}, {"designation": "Consultant", "joined_on": "2024-01-15",
                                             "location": "Srinagar", "work_summary": "Runs the PMU for JK RAMP",
                                             "cv_up_to_date": True})
        self.assertNotIn("cv_up_to_date", details["pmc"])
        job = hr_details.apply(self.profile(), details, "employee")["experiences"][0]
        self.assertTrue(job["description"].startswith("Runs the PMU for JK RAMP"))

    def test_after_leaving_the_pmc_job_ends(self):
        details = {"pmc": {"designation": "Consultant", "joined_on": "2022-01-01", "left_on": "2024-06-30"}}
        profile = hr_details.apply(self.profile(), details, "candidate")
        self.assertEqual("2024-06", profile["experiences"][0]["end_ym"])
        self.assertEqual("EY", profile["current_company"])  # not shown as working at PMC any more

    def test_hr_corrections_win(self):
        profile = hr_details.apply(self.profile(), {"current": {"current_title": "Director", "total_exp_years": 11}},
                                   "candidate")
        self.assertEqual(("Director", 11), (profile["current_title"], profile["total_exp_years"]))


class DetailsApiTests(IsolatedDataTestCase):
    def setUp(self):
        super().setUp()
        app.dependency_overrides.clear()  # real sign-in
        self.client = TestClient(app)
        self.client.__enter__()
        auth.create_user("hr1", "HR One", "hr", "hr-password")
        auth.create_user("view1", "Viewer One", "viewer", "view-password")
        self.resume_id = ingest_content("priya.pdf", make_pdf(PRIYA), "candidate")["id"]
        process_pending(use_llm=False)
        self.hr = self.headers("hr1", "hr-password")
        self.viewer = self.headers("view1", "view-password")

    def tearDown(self):
        self.client.__exit__(None, None, None)
        super().tearDown()

    def headers(self, username, password):
        token = self.client.post("/api/auth/login", json={"username": username, "password": password}).json()["token"]
        return {"Authorization": f"Bearer {token}"}

    def test_joined_then_left_pmc(self):
        base = f"/api/resumes/{self.resume_id}"
        self.assertEqual(400, self.client.post(f"{base}/joined-pmc", json={"designation": "Consultant"},
                                               headers=self.hr).status_code)
        self.assertEqual(403, self.client.post(f"{base}/joined-pmc", json={"designation": "C", "joined_on": "2024-01"},
                                               headers=self.viewer).status_code)
        response = self.client.post(f"{base}/joined-pmc", headers=self.hr, json={
            "designation": "Senior Consultant", "joined_on": "2024-03-01", "pmc_email": "priya@example.com"})
        self.assertEqual(200, response.status_code, response.text)
        profile = self.client.get(f"/api/candidates/{self.resume_id}", headers=self.hr).json()
        self.assertEqual(("employee", "Senior Consultant", hr_details.PMC_COMPANY),
                         (profile["category"], profile["current_title"], profile["current_company"]))
        self.assertEqual(masking.HIDDEN, profile["hr_details"]["pmc"]["pmc_email"])
        self.assertEqual("priya@example.com", self.client.get(f"/api/candidates/{self.resume_id}?masked=false",
                                                              headers=self.hr).json()["hr_details"]["pmc"]["pmc_email"])
        rows = {r["id"]: r for r in self.client.get("/api/resumes", headers=self.hr).json()["resumes"]}
        self.assertFalse(rows[self.resume_id]["needs_pmc_details"])
        self.assertNotIn("pmc_email", rows[self.resume_id]["hr_details"]["pmc"])

        response = self.client.post(f"{base}/left-pmc", json={"left_on": "2025-01-31"}, headers=self.hr)
        self.assertEqual(200, response.status_code, response.text)
        profile = self.client.get(f"/api/candidates/{self.resume_id}", headers=self.hr).json()
        self.assertEqual("candidate", profile["category"])
        self.assertEqual("2025-01", profile["experiences"][0]["end_ym"])
        # the stored email survived the masked round trip
        self.assertEqual("priya@example.com", database.get_hr_details(self.resume_id)["pmc"]["pmc_email"])

    def test_internal_upload_needs_pmc_details_and_survives_reading_again(self):
        other = ingest_content("priya2.pdf", make_pdf(PRIYA + "\nExtra line"), "employee")["id"]
        # details can be added before the CV has been read
        response = self.client.put(f"/api/resumes/{other}/details", headers=self.hr,
                                   json={"current": {"current_title": "Programme Lead", "notes": "Joined PMU"}})
        self.assertEqual(200, response.status_code, response.text)
        process_pending(use_llm=False)
        card = next(i["candidate"] for i in self.client.post("/api/search", headers=self.hr, json={
            "parsed": {"text": "", "category": "employee"}, "top_k": 50}).json()["results"] if i["resume_id"] == other)
        self.assertTrue(card["needs_pmc_details"])
        self.assertEqual("Programme Lead", card["current_title"])
        self.client.post(f"/api/resumes/{other}/reprocess", headers=self.hr)
        process_pending(use_llm=False)
        profile = self.client.get(f"/api/candidates/{other}", headers=self.hr).json()
        self.assertEqual("Programme Lead", profile["current_title"])
        self.assertEqual(400, self.client.put(f"/api/resumes/{other}/details", headers=self.hr,
                                              json={"current": {"joined_current_on": "soon"}}).status_code)
