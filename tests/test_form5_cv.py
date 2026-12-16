"""CVs in PMC's Form 5: fields from the CV, HR's CV details, masking, Word output and the API."""

import unittest
from io import BytesIO

from docx import Document
from fastapi.testclient import TestClient

from backend import auth, database, form5_cv, masking
from backend.jobs import process_pending
from backend.main import app
from backend.resume_service import ingest_content
from tests.support import PRIYA, IsolatedDataTestCase, make_docx

PRIYA_FULL = PRIYA + """
PERSONAL DETAILS
Date of Birth: 12/03/1990
Languages Known: English, Hindi and Malayalam"""


def text_of(content: bytes) -> str:
    document = Document(BytesIO(content))
    parts = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts += [cell.text for cell in row.cells]
    return "\n".join(parts)


class FromTheCvTests(unittest.TestCase):
    def test_date_of_birth(self):
        for text, expected in (("Date of Birth: 12/03/1990", "12/03/1990"), ("DOB - 5th June, 1988", "5th June, 1988"),
                               ("D.O.B.: 01-01-1985", "01-01-1985"), ("born on March 4, 1979", "March 4, 1979"),
                               ("No date here", "")):
            self.assertEqual(expected, form5_cv.date_of_birth(text), text)

    def test_languages(self):
        self.assertEqual("English, Hindi, Malayalam",
                         form5_cv.languages("SKILLS\nExcel\nLanguages Known: English, Hindi and Malayalam"))
        self.assertEqual("English, Bengali", form5_cv.languages("LANGUAGES\nEnglish (fluent)\nBangla (native)"))
        self.assertEqual("", form5_cv.languages("Worked on language policy"))

    def test_countries(self):
        profile = {"experiences": [{"company": "UNDP Nepal", "description": "Programme in Kenya"}]}
        self.assertEqual("India, Nepal, Kenya", form5_cv.countries("", profile))


class Form5Tests(IsolatedDataTestCase):
    def setUp(self):
        super().setUp()
        self.resume_id = ingest_content("priya.docx", make_docx(PRIYA_FULL))["id"]
        process_pending(use_llm=False)
        self.profile = database.get_profile(self.resume_id)

    def fields(self, **kwargs):
        resume = database.get_resume(self.resume_id)
        return form5_cv.cv_fields(self.profile, resume["extracted_text"], None, **kwargs)

    def test_unmasked(self):
        fields = self.fields(masked=False, authorised_by="Head HR", position="HR Expert")
        text = text_of(form5_cv.build_docx(fields))
        for expected in ("CV - HR Expert - ", "1. Name", "12/03/1990", "Hindustan Unilever", "Dabur India",
                         "5. Employment Record", "English, Hindi, Malayalam", "India", "Project 1",
                         "Signature of Authorized Representative", "Head HR", "MBA"):
            self.assertIn(expected, text)
        self.assertNotIn("priya.menon@example.com", text)

    def test_masked_withholds_date_of_birth(self):
        text = text_of(form5_cv.build_docx(self.fields(masked=True)))
        self.assertNotIn("12/03/1990", text)
        self.assertIn(form5_cv.WITHHELD, text)
        self.assertIn("Hindustan Unilever", text)

    def test_position_defaults_to_current_title(self):
        self.assertEqual(self.profile["current_title"], self.fields()["position"])

    def test_hr_cv_details_win(self):
        database.set_hr_details(self.resume_id, {"cv": {
            "position": "Team Leader", "languages": "English", "projects": [{"name": "JK RAMP", "client": "GoJK"}]}})
        self.profile = database.get_profile(self.resume_id)
        fields = self.fields(masked=False)
        self.assertEqual(("Team Leader", "English"), (fields["position"], fields["languages"]))
        self.assertEqual("JK RAMP", fields["projects"][0]["name"])
        self.assertEqual("Bid Lead", self.fields(position="Bid Lead")["position"])  # typed when opening wins


class Form5ApiTests(IsolatedDataTestCase):
    def setUp(self):
        super().setUp()
        app.dependency_overrides.clear()
        self.client = TestClient(app)
        self.client.__enter__()
        auth.create_user("hr1", "HR One", "hr", "hr-password")
        auth.create_user("headhr", "Neha Head", "admin", "head-password")
        auth.create_user("view1", "Viewer One", "viewer", "view-password")
        self.resume_id = ingest_content("priya.docx", make_docx(PRIYA_FULL))["id"]
        process_pending(use_llm=False)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        super().tearDown()

    def headers(self, username, password):
        token = self.client.post("/api/auth/login", json={"username": username, "password": password}).json()["token"]
        return {"Authorization": f"Bearer {token}"}

    def test_word_and_settings(self):
        hr = self.headers("hr1", "hr-password")
        links = self.client.post(f"/api/resumes/{self.resume_id}/links?masked=false", headers=hr).json()
        response = self.client.get(links["cv_docx"] + "&position=Expert")
        self.assertEqual(200, response.status_code)
        self.assertIn("attachment", response.headers["content-disposition"])
        text = text_of(response.content)
        self.assertIn("CV - Expert - ", text)
        self.assertIn("Neha Head", text)  # the headhr user signs by default
        self.assertEqual(403, self.client.put("/api/settings", json={"cv_authorised_by": "X"}, headers=hr).status_code)
        admin = self.headers("headhr", "head-password")
        self.assertEqual(200, self.client.put("/api/settings", json={"cv_authorised_by": "R. Sharma, Head HR"},
                                              headers=admin).status_code)
        self.assertIn("R. Sharma, Head HR", text_of(self.client.get(links["cv_docx"]).content))

    def test_viewer_gets_masked_cv_and_cannot_edit(self):
        viewer = self.headers("view1", "view-password")
        links = self.client.post(f"/api/resumes/{self.resume_id}/links?masked=false", headers=viewer).json()
        self.assertNotIn("12/03/1990", text_of(self.client.get(links["cv_docx"]).content))
        self.assertEqual(403, self.client.put(f"/api/resumes/{self.resume_id}/details", headers=viewer,
                                              json={"cv": {"position": "X"}}).status_code)

    def test_cv_details_round_trip_keeps_masked_date_of_birth(self):
        hr = self.headers("hr1", "hr-password")
        base = f"/api/resumes/{self.resume_id}"
        self.assertEqual(200, self.client.put(f"{base}/details", headers=hr, json={"cv": {
            "date_of_birth": "12 March 1990", "projects": [{"name": "HRMS rollout", "year": "2021"}]}}).status_code)
        shown = self.client.get(f"{base}/cv-fields", headers=hr).json()
        self.assertEqual(masking.HIDDEN, shown["saved"]["date_of_birth"])
        self.assertEqual("HRMS rollout", shown["fields"]["projects"][0]["name"])
        # saving the form as shown (date of birth masked) keeps the stored date
        self.client.put(f"{base}/details", headers=hr, json={"cv": {**shown["saved"], "position": "HR Lead"}})
        self.assertEqual("12 March 1990", database.get_hr_details(self.resume_id)["cv"]["date_of_birth"])
        self.assertEqual(400, self.client.put(f"{base}/details", headers=hr,
                                              json={"cv": {"projects": [{"budget": "1"}]}}).status_code)

    def test_pdf_view_opens_inline(self):
        if not form5_cv.soffice_path():
            self.skipTest("LibreOffice is not installed")
        hr = self.headers("hr1", "hr-password")
        links = self.client.post(f"/api/resumes/{self.resume_id}/links", headers=hr).json()
        shown = self.client.get(links["cv"])
        self.assertEqual(200, shown.status_code, shown.text)
        self.assertTrue(shown.content.startswith(b"%PDF"))
        self.assertIn("inline", shown.headers["content-disposition"])
        self.assertIn("attachment", self.client.get(links["cv_pdf"]).headers["content-disposition"])
