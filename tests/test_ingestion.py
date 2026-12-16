import sqlite3
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend import indexing
from backend.document_extraction import InvalidResumeError, extract_document, extract_text, split_sections
from backend.jobs import process_pending
from backend.main import app
from support import PRIYA, IsolatedDataTestCase, make_docx, make_pdf

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class DocumentExtractionTests(unittest.TestCase):
    def test_extracts_pdf_and_docx_text(self):
        self.assertIn("software engineer", extract_text("resume.pdf", make_pdf("software engineer")))
        self.assertEqual("product designer", extract_text("resume.docx", make_docx("product designer")))

    def test_rejects_empty_unsupported_corrupt_and_textless_files(self):
        for filename, content in (
            ("empty.pdf", b""),
            ("resume.txt", b"some text"),
            ("broken.docx", b"not a document"),
            ("blank.pdf", make_pdf("")),
        ):
            with self.subTest(filename=filename), self.assertRaises(InvalidResumeError):
                extract_text(filename, content)

    def test_scanned_pdf_falls_back_to_ocr(self):
        document = extract_document("scan.pdf", make_pdf("Hindustan Unilever Limited\nSenior HR Manager", scanned=True))
        self.assertTrue(document.ocr_used)
        self.assertIn("unilever", document.text.lower())

    def test_docx_header_text_is_extracted(self):
        from io import BytesIO

        from docx import Document

        document = Document()
        document.sections[0].header.paragraphs[0].text = "Jane Doe | jane@example.com"
        document.add_paragraph("Experience")
        buffer = BytesIO()
        document.save(buffer)
        self.assertIn("jane@example.com", extract_text("cv.docx", buffer.getvalue()))

    def test_split_sections(self):
        names = [name for name, _ in split_sections(PRIYA)]
        self.assertEqual(["header", "summary", "experience", "education", "skills"], names)


class ResumeApiTests(IsolatedDataTestCase):
    def setUp(self):
        super().setUp()
        self.client = TestClient(app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        super().tearDown()

    def upload(self, name: str, content: bytes):
        return self.client.post("/api/resumes/ingest", files={"file": (name, content, DOCX)})

    def test_ingests_queues_processes_and_rejects_duplicate(self):
        content = make_docx(PRIYA)
        response = self.upload("resume.docx", content)
        self.assertEqual(201, response.status_code)
        result = response.json()
        self.assertEqual("queued", result["status"])
        self.assertTrue((self.resumes_path / f"{result['id']}.docx").is_file())
        connection = sqlite3.connect(self.database_path)
        try:
            saved_text = connection.execute(
                "SELECT extracted_text FROM resumes WHERE id = ?", (result["id"],)
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertIn("Hindustan Unilever", saved_text)

        self.assertEqual(1, process_pending(use_llm=False))
        self.assertEqual([result["id"]], self.indexed)
        listed = self.client.get("/api/resumes").json()["resumes"]
        self.assertEqual(("indexed", "Priya Menon"), (listed[0]["status"], listed[0]["name"]))

        candidate = self.client.get(f"/api/candidates/{result['id']}").json()
        self.assertEqual("Mumbai", candidate["location"])
        self.assertEqual("Consumer", candidate["sectors"][0]["sector"])

        self.assertEqual(409, self.upload("copy.docx", content).status_code)

    def test_remarks_and_corrections_survive_reprocessing(self):
        resume_id = self.upload("resume.docx", make_docx(PRIYA)).json()["id"]
        process_pending(use_llm=False)
        response = self.client.patch(f"/api/candidates/{resume_id}", json={"remarks": "Strong fit", "location": "Pune"})
        self.assertEqual(200, response.status_code)
        self.client.post(f"/api/resumes/{resume_id}/reprocess")
        process_pending(use_llm=False)
        candidate = self.client.get(f"/api/candidates/{resume_id}").json()
        self.assertEqual(("Strong fit", "Pune"), (candidate["remarks"], candidate["location"]))
        self.assertEqual(400, self.client.patch(f"/api/candidates/{resume_id}", json={"sha256": "x"}).status_code)

    def test_failed_resume_can_be_uploaded_again(self):
        content = make_docx(PRIYA)
        self.upload("resume.docx", content)
        with patch.object(indexing, "index_resume", side_effect=RuntimeError("embedding failed")):
            process_pending(use_llm=False)
        failed = self.client.get("/api/resumes").json()["resumes"][0]
        self.assertEqual("failed", failed["status"])
        self.assertIn("embedding failed", failed["error"])

        retry = self.upload("resume.docx", content)
        self.assertEqual(201, retry.status_code)
        self.assertEqual(1, len(self.client.get("/api/resumes").json()["resumes"]))

    def test_delete_selected_and_all(self):
        first = self.upload("a.docx", make_docx(PRIYA)).json()["id"]
        self.upload("b.docx", make_docx("Second resume\nSales manager"))
        self.assertEqual({"deleted": 1}, self.client.post("/api/resumes/delete", json={"ids": [first]}).json())
        self.assertFalse((self.resumes_path / f"{first}.docx").exists())
        self.assertEqual({"deleted": 1}, self.client.post("/api/resumes/delete", json={"all": True}).json())
        self.assertEqual([], self.client.get("/api/resumes").json()["resumes"])
        # the same file can be uploaded again after deletion
        self.assertEqual(201, self.upload("a.docx", make_docx(PRIYA)).status_code)

    def test_resume_deleted_while_processing_leaves_nothing_behind(self):
        import backend.resume_service as resume_service

        resume_id = self.upload("a.docx", make_docx(PRIYA)).json()["id"]
        original = resume_service.extract_profile

        def delete_mid_extraction(text, use_llm=True, filename=None):
            self.client.post("/api/resumes/delete", json={"ids": [resume_id]})
            return original(text, use_llm=use_llm, filename=filename)

        with patch.object(resume_service, "extract_profile", delete_mid_extraction):
            process_pending(use_llm=False)
        self.assertEqual([], self.client.get("/api/resumes").json()["resumes"])
        self.assertEqual(404, self.client.get(f"/api/candidates/{resume_id}").status_code)
        self.assertEqual([], self.indexed)

    def test_resume_extracted_without_ai_is_retried_once_when_ai_returns(self):
        import backend.profile_extraction as profile_extraction
        from backend import llm

        resume_id = self.upload("a.docx", make_docx(PRIYA)).json()["id"]
        process_pending(use_llm=True)  # AI unavailable in tests -> rules + needs_ai
        self.assertTrue(self.client.get(f"/api/candidates/{resume_id}").json()["needs_ai"])

        llm_data = {"name": "Priya Menon", "current_city": "Mumbai", "experiences": [
            {"company": "Hindustan Unilever Ltd", "title": "Senior Manager - HR Business Partner",
             "start": "Apr 2019", "end": "Present", "function": "Human Resources"}]}
        with patch.object(llm, "is_available", lambda: True), \
                patch.object(profile_extraction, "llm_extract", return_value=llm_data):
            self.assertEqual(1, process_pending(use_llm=True))  # the queue was empty: this is the retry
            candidate = self.client.get(f"/api/candidates/{resume_id}").json()
            self.assertFalse(candidate["needs_ai"])
            self.assertEqual("llm", candidate["extraction_method"])
            self.assertEqual(0, process_pending(use_llm=True))  # nothing left to retry

    def test_renormalize_applies_rules_without_ai_and_keeps_hr_edits(self):
        resume_id = self.upload("a.docx", make_docx(PRIYA)).json()["id"]
        process_pending(use_llm=False)
        self.client.patch(f"/api/candidates/{resume_id}", json={"remarks": "call back", "location": "Pune"})
        self.assertEqual({"renormalized": 1}, self.client.post("/api/resumes/renormalize-all").json())
        candidate = self.client.get(f"/api/candidates/{resume_id}").json()
        self.assertEqual(("call back", "Pune"), (candidate["remarks"], candidate["location"]))
        self.assertIsNotNone(candidate["quality_score"])

    def test_processing_records_time(self):
        self.upload("a.docx", make_docx(PRIYA))
        process_pending(use_llm=False)
        row = self.client.get("/api/resumes").json()["resumes"][0]
        self.assertIsNotNone(row["processing_seconds"])
        self.assertIsNone(row["stage"])

    def test_batch_returns_per_file_results(self):
        response = self.client.post(
            "/api/resumes/ingest-batch",
            files=[
                ("files", ("resume.pdf", make_pdf("QA analyst"), "application/pdf")),
                ("files", ("empty.docx", b"", DOCX)),
            ],
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual(["queued", "rejected"], [result["status"] for result in response.json()["results"]])




class CategoryAndFileTests(IsolatedDataTestCase):
    def setUp(self):
        super().setUp()
        self.client = TestClient(app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        super().tearDown()

    def test_upload_as_pmc_employee_and_change_later(self):
        response = self.client.post("/api/resumes/ingest-batch", data={"category": "employee"},
                                    files=[("files", ("priya.docx", make_docx(PRIYA), DOCX))])
        resume_id = response.json()["results"][0]["id"]
        self.assertEqual("employee", response.json()["results"][0]["category"])
        process_pending(use_llm=False)
        self.assertEqual("employee", self.client.get(f"/api/candidates/{resume_id}").json()["category"])
        self.client.post(f"/api/resumes/{resume_id}/reprocess")
        process_pending(use_llm=False)  # kept when the CV is read again
        listed = self.client.get("/api/resumes").json()["resumes"][0]
        self.assertEqual("employee", listed["category"])
        patched = self.client.patch(f"/api/candidates/{resume_id}", json={"category": "candidate"}).json()
        self.assertEqual("candidate", patched["category"])
        self.assertEqual(400, self.client.patch(f"/api/candidates/{resume_id}", json={"category": "x"}).status_code)
        self.assertEqual(400, self.client.post("/api/resumes/ingest-batch", data={"category": "x"},
                                               files=[("files", ("a.docx", make_docx(PRIYA), DOCX))]).status_code)

    def test_default_category_is_candidate(self):
        resume_id = self.client.post("/api/resumes/ingest", files={"file": ("p.pdf", make_pdf(PRIYA), "application/pdf")}).json()["id"]
        self.assertEqual("candidate", self.client.get("/api/resumes").json()["resumes"][0]["category"])
        self.assertTrue(resume_id)

    def test_cv_opens_in_browser_and_downloads_separately(self):
        pdf_id = self.client.post("/api/resumes/ingest", files={"file": ("p.pdf", make_pdf(PRIYA), "application/pdf")}).json()["id"]
        docx_id = self.client.post("/api/resumes/ingest", files={"file": ("r.docx", make_docx(PRIYA.replace("PRIYA", "RIYA")), DOCX)}).json()["id"]
        view = self.client.get(f"/api/resumes/{pdf_id}/view")
        self.assertEqual("application/pdf", view.headers["content-type"])
        self.assertTrue(view.headers["content-disposition"].startswith("inline"))
        self.assertTrue(self.client.get(f"/api/resumes/{pdf_id}/file").headers["content-disposition"].startswith("inline"))
        download = self.client.get(f"/api/resumes/{pdf_id}/file?download=1")
        self.assertTrue(download.headers["content-disposition"].startswith("attachment"))
        page = self.client.get(f"/api/resumes/{docx_id}/view")
        if "application/pdf" in page.headers["content-type"]:  # with LibreOffice the Word file is shown as PDF
            self.assertTrue(page.content.startswith(b"%PDF"))
            self.assertTrue(page.headers["content-disposition"].startswith("inline"))
        else:  # without it, as its text
            self.assertIn("Hindustan Unilever", page.text)
            self.assertIn('href="file?download=1"', page.text)


if __name__ == "__main__":
    unittest.main()
