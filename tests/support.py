import os
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pymupdf
from docx import Document

import backend.config as config
import backend.database as database
from backend import indexing, llm


def make_docx(text: str) -> bytes:
    document = Document()
    for line in text.splitlines() or [text]:
        document.add_paragraph(line)
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def make_pdf(text: str, scanned: bool = False) -> bytes:
    document = pymupdf.open()
    page = document.new_page()
    if text:
        page.insert_textbox(pymupdf.Rect(50, 50, 560, 800), text, fontsize=11)
    if scanned:
        pixmap = page.get_pixmap(dpi=150)
        document = pymupdf.open()
        image_page = document.new_page(width=page.rect.width, height=page.rect.height)
        image_page.insert_image(image_page.rect, pixmap=pixmap)
    content = document.tobytes()
    document.close()
    return content


PRIYA = """PRIYA MENON
Mumbai | priya.menon@example.com | +91 90000 00001
PROFESSIONAL SUMMARY
HR business partner with 11 years of experience.
WORK EXPERIENCE
Senior Manager - HR Business Partner | Hindustan Unilever Ltd
Apr 2019 - Present
Led a team of 6 HRBPs supporting the sales function.
HR Manager, Dabur India Limited
June 2015 - Mar 2019
Managed talent acquisition and campus hiring.
EDUCATION
MBA (HR), XLRI Jamshedpur, 2013
B.Com, University of Mumbai, 2011
SKILLS
Talent Acquisition, HRBP, SuccessFactors, Payroll"""

RAHUL = """RAHUL VERMA
Gurgaon | rahul.v@example.com | 9000000002
EXPERIENCE
Assistant Manager - Talent Acquisition, HDFC Bank
Jan 2017 - Present
Hiring for retail banking branches.
EDUCATION
MBA HR, Symbiosis 2014
BBA, Delhi University 2012"""

ANITA = """ANITA DESAI
Pune
WORK EXPERIENCE
Regional Sales Manager - Whirlpool of India Ltd
2016 - Present
Heading a team of 25 sales executives.
EDUCATION
B.Tech Mechanical, COEP 2009"""


class IsolatedDataTestCase(unittest.TestCase):
    """Points the database, file store and Chroma at a temp dir; disables the LLM, worker and embeddings."""

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        root = Path(self.temporary_directory.name)
        self.resumes_path = root / "resumes"
        self.database_path = root / "resumes.db"
        self.indexed: list[str] = []
        self.patches = [
            patch.object(database, "DATABASE_PATH", self.database_path),
            patch.object(database, "RESUMES_PATH", self.resumes_path),
            patch.object(database, "CHROMA_PATH", root / "chroma"),
            patch.object(config, "START_WORKER", False),
            patch.object(llm, "is_available", lambda: False),
            patch.object(indexing, "index_resume", lambda resume_id, *a, **k: self.indexed.append(resume_id)),
            patch.object(indexing, "delete_resume_vectors", lambda resume_id: None),
            patch.object(indexing, "vector_search", lambda query, n_chunks=300: {}),
            # default users come from the built-in list, not from the developer's .env
            patch.dict(os.environ, {k: "" for k in os.environ if k == "DEFAULT_USERS" or k == "ADMIN_USERNAME"
                                    or k.endswith("_PASSWORD")}),
        ]
        for patcher in self.patches:
            patcher.start()
        database.initialize_database()
        self._sign_in_as_admin()

    def _sign_in_as_admin(self):
        """API tests act as a signed-in admin who asked for unmasked files (auth has its own tests)."""
        from backend import auth
        from backend.main import app

        admin = auth.User("admin", "Admin", "admin")
        app.dependency_overrides.update({auth.current_user: lambda: admin, auth.editor: lambda: admin,
                                         auth.admin: lambda: admin, auth.link_access: lambda: False})
        self.addCleanup(app.dependency_overrides.clear)

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        self.temporary_directory.cleanup()
