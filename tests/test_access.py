"""Sign-in, roles, masking and the filter panel."""

import os
from unittest.mock import patch

import pymupdf
from fastapi.testclient import TestClient

from backend import auth, masking, search
from backend.main import app
from backend.query_parser import ParsedQuery
from backend.jobs import process_pending
from backend.resume_service import ingest_content
from tests.support import ANITA, PRIYA, RAHUL, IsolatedDataTestCase, make_docx, make_pdf


PDF = "application/pdf"


class MaskingTests(IsolatedDataTestCase):
    def test_text_hides_contact_and_personal_details(self):
        text = ("Priya Menon\nMumbai | priya.menon@example.com | +91 90000 00001 | linkedin.com/in/priya\n"
                "Address: 12, MG Road,\nAndheri East\nMaharashtra 400069\nEXPERIENCE\n"
                "Apr 2015 - 2019 2020, Aadhaar-linked payments\nDate of Birth\n12/03/1990\nPAN: ABCDE1234F\n"
                "Senior Manager since 2019")
        masked = masking.mask_text(text)
        for secret in ("priya.menon", "90000", "linkedin", "MG Road", "Andheri", "400069", "12/03/1990", "ABCDE1234F"):
            self.assertNotIn(secret, masked)
        for kept in ("Priya Menon", "Mumbai", "EXPERIENCE", "Apr 2015 - 2019 2020, Aadhaar-linked payments",
                     "Senior Manager since 2019", "Date of Birth"):
            self.assertIn(kept, masked)

    def test_known_phone_written_differently(self):
        self.assertNotIn("90000", masking.mask_text("Call 90000-00001 now", ["+91 9000000001"]))

    def test_pdf_redaction_removes_the_text(self):
        content = make_pdf(PRIYA)
        masked = masking.masked_pdf(content, ["priya.menon@example.com"])
        self.assertIsNotNone(masked)
        with pymupdf.open(stream=masked, filetype="pdf") as document:
            text = document[0].get_text()
        self.assertNotIn("priya.menon@example.com", text)
        self.assertNotIn("90000", text)
        self.assertIn("Hindustan Unilever", text)

    def test_scanned_pdf_cannot_be_redacted(self):
        self.assertIsNone(masking.masked_pdf(make_pdf(PRIYA, scanned=True)))

    def test_docx(self):
        from io import BytesIO

        from docx import Document

        masked = masking.masked_docx(make_docx(PRIYA))
        text = "\n".join(p.text for p in Document(BytesIO(masked)).paragraphs)
        self.assertNotIn("priya.menon@example.com", text)
        self.assertIn("Hindustan Unilever", text)

    def test_profile(self):
        masked = masking.mask_profile({"email": "a@example.com", "phone": "9000000002", "summary": "Reach me at a@example.com",
                                       "name": "A"})
        self.assertEqual(masking.HIDDEN, masked["email"])
        self.assertNotIn("a@example.com", masked["summary"])
        self.assertEqual("A", masked["name"])


class AccessTests(IsolatedDataTestCase):
    def setUp(self):
        super().setUp()
        app.dependency_overrides.clear()  # real sign-in for these tests
        self.client = TestClient(app)
        self.client.__enter__()
        auth.create_user("hr1", "HR One", "hr", "hr-password")
        auth.create_user("view1", "Viewer One", "viewer", "view-password")
        self.resume_id = ingest_content("priya.pdf", make_pdf(PRIYA), "candidate")["id"]
        process_pending(use_llm=False)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        super().tearDown()

    def headers(self, username: str, password: str) -> dict:
        response = self.client.post("/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(200, response.status_code, response.text)
        return {"Authorization": f"Bearer {response.json()['token']}"}

    def test_everything_needs_sign_in(self):
        for method, path in (("get", "/api/resumes"), ("get", f"/api/candidates/{self.resume_id}"),
                             ("post", "/api/search"), ("get", f"/api/resumes/{self.resume_id}/view"),
                             ("get", f"/api/resumes/{self.resume_id}/file"), ("get", "/api/users")):
            self.assertEqual(401, getattr(self.client, method)(path).status_code, path)

    def test_wrong_password(self):
        with patch("backend.main.time.sleep"):
            response = self.client.post("/api/auth/login", json={"username": "hr1", "password": "nope"})
        self.assertEqual(401, response.status_code)

    def test_first_admin_password_file(self):
        note = self.database_path.parent / "initial-admin-password.txt"
        text = note.read_text()
        for username in ("gourav", "admin"):
            password = text.split(f"username: {username}\npassword: ")[1].split()[0]
            self.assertEqual(200, self.client.get("/api/users", headers=self.headers(username, password)).status_code)

    def test_env_passwords_applied_on_every_start(self):
        with patch.dict(os.environ, {"GOURAV_PASSWORD": "gourav-from-env", "ADMIN_PASSWORD": "admin-from-env"}):
            auth.initialize()
        self.headers("gourav", "gourav-from-env")
        self.headers("admin", "admin-from-env")
        auth.update_user("gourav", password="changed-in-ui", active=False)
        with patch.dict(os.environ, {"GOURAV_PASSWORD": "new-env-password"}):
            auth.initialize()  # a restart after editing .env fixes the login, even for a deactivated user
        self.headers("gourav", "new-env-password")
        auth.update_user("admin", password="changed-in-ui")
        auth.initialize()  # no password in .env: what was set in the UI stays
        self.headers("admin", "changed-in-ui")

    def test_default_users_from_env(self):
        with patch.dict(os.environ, {"DEFAULT_USERS": "neha:hr:Neha Sharma, bad name:admin, x1y:boss",
                                     "NEHA_PASSWORD": "neha-password"}):
            self.assertEqual([("neha", "hr", "Neha Sharma")], auth.default_users())
            auth.initialize()
        self.headers("neha", "neha-password")
        with patch.dict(os.environ, {"ADMIN_USERNAME": "boss", "ADMIN_PASSWORD": "boss-password"}):
            auth.initialize()  # the older ADMIN_USERNAME setting still adds an admin
        self.assertEqual("admin", next(u for u in auth.list_users() if u["username"] == "boss")["role"])
        self.headers("boss", "boss-password")

    def test_short_env_password_ignored(self):
        with patch.dict(os.environ, {"GOURAV_PASSWORD": "short"}):
            auth.initialize()
        with patch("backend.main.time.sleep"):
            self.assertEqual(401, self.client.post("/api/auth/login", json={"username": "gourav", "password": "short"})
                             .status_code)

    def test_roles(self):
        viewer = self.headers("view1", "view-password")
        hr = self.headers("hr1", "hr-password")
        self.assertEqual(403, self.client.get("/api/users", headers=hr).status_code)
        self.assertEqual(403, self.client.patch(f"/api/candidates/{self.resume_id}", json={"remarks": "x"},
                                                headers=viewer).status_code)
        self.assertEqual(200, self.client.patch(f"/api/candidates/{self.resume_id}", json={"remarks": "x"},
                                                headers=hr).status_code)
        self.assertEqual(403, self.client.post("/api/resumes/delete", json={"all": True}, headers=hr).status_code)

    def test_profile_masked_by_default_and_never_for_viewer(self):
        hr = self.headers("hr1", "hr-password")
        viewer = self.headers("view1", "view-password")
        path = f"/api/candidates/{self.resume_id}"
        self.assertEqual(masking.HIDDEN, self.client.get(path, headers=hr).json()["email"])
        self.assertEqual("priya.menon@example.com", self.client.get(path + "?masked=false", headers=hr).json()["email"])
        self.assertEqual(masking.HIDDEN, self.client.get(path + "?masked=false", headers=viewer).json()["email"])
        results = self.client.post("/api/search", json={"query": "HR business partner", "masked": False,
                                                        "use_llm": False}, headers=viewer).json()["results"]
        self.assertTrue(results)
        self.assertEqual(masking.HIDDEN, results[0]["candidate"]["email"])

    def test_signed_links(self):
        hr = self.headers("hr1", "hr-password")
        viewer = self.headers("view1", "view-password")
        links = self.client.post(f"/api/resumes/{self.resume_id}/links?masked=false", headers=hr).json()
        original = self.client.get(links["download"])
        self.assertEqual(200, original.status_code)
        self.assertIn(b"%PDF", original.content[:10])
        with pymupdf.open(stream=original.content, filetype="pdf") as document:
            self.assertIn("priya.menon@example.com", document[0].get_text())

        links = self.client.post(f"/api/resumes/{self.resume_id}/links?masked=false", headers=viewer).json()
        self.assertTrue(links["masked"])
        shown = self.client.get(links["view"])
        with pymupdf.open(stream=shown.content, filetype="pdf") as document:
            self.assertNotIn("priya.menon@example.com", document[0].get_text())
        self.assertEqual(200, self.client.get(links["standard_cv"]).status_code)
        # a link is bound to its CV
        other = links["view"].replace(self.resume_id, "someone-else")
        self.assertIn(self.client.get(other).status_code, (401, 404))
        self.assertEqual(401, self.client.get(links["view"][:-3] + "abc").status_code)

    def test_cannot_remove_last_admin(self):
        auth.update_user("gourav", role="hr")
        with self.assertRaises(ValueError):
            auth.update_user("admin", role="hr")


class FilterPanelTests(IsolatedDataTestCase):
    def setUp(self):
        super().setUp()
        self.ids = {}
        for name, text, category in (("priya", PRIYA, "employee"), ("rahul", RAHUL, "candidate"),
                                     ("anita", ANITA, "candidate")):
            self.ids[name] = ingest_content(f"{name}.docx", make_docx(text), category)["id"]
        process_pending(use_llm=False)

    def names(self, **filters) -> list[str]:
        result = search.search(ParsedQuery(**filters), top_k=50)
        found = {r["resume_id"] for r in result["results"]}
        return sorted(n for n, rid in self.ids.items() if rid in found)

    def test_no_query_lists_everyone_in_the_section(self):
        self.assertEqual(["anita", "priya", "rahul"], self.names())
        self.assertEqual(["priya"], self.names(category="employee"))
        self.assertEqual(["anita", "rahul"], self.names(category="candidate"))

    def test_filters(self):
        self.assertEqual(["anita"], self.names(locations=["Pune"]))
        self.assertEqual(["anita"], self.names(titles=["sales manager"]))
        self.assertEqual(["priya", "rahul"], self.names(expertise=["talent acquisition"]))
        self.assertEqual(["priya", "rahul"], self.names(filter_functions=["Human Resources"]))

    def test_options_come_from_the_pool(self):
        options = search.filter_options("candidate")
        self.assertEqual(2, options["profiles"])
        self.assertIn("Pune", [o["value"] for o in options["locations"]])
        self.assertNotIn("Mumbai", [o["value"] for o in options["locations"]])


os.environ.pop("ADMIN_PASSWORD", None)
