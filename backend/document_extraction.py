import logging
import re
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pymupdf
from docx import Document
from docx.oxml.ns import qn


logger = logging.getLogger(__name__)

# A PDF page with less embedded text than this is treated as scanned and OCR'd.
MIN_PAGE_TEXT_CHARS = 50
OCR_DPI = 200


class InvalidResumeError(ValueError):
    pass


@dataclass
class ExtractedDocument:
    text: str
    ocr_used: bool = False


def safe_filename(filename: str | None) -> str:
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    if not name or name in {".", ".."}:
        raise InvalidResumeError("A filename is required.")
    if Path(name).suffix.lower() not in {".pdf", ".docx"}:
        raise InvalidResumeError("Only PDF and DOCX files are supported.")
    return name


def extract_text(filename: str, content: bytes) -> str:
    return extract_document(filename, content).text


def extract_document(filename: str, content: bytes) -> ExtractedDocument:
    if not content:
        raise InvalidResumeError("The uploaded file is empty.")

    extension = Path(filename).suffix.lower()
    ocr_used = False
    try:
        if extension == ".pdf":
            if b"%PDF-" not in content[:1024]:
                raise InvalidResumeError("The uploaded file is not a valid PDF.")
            text, ocr_used = _pdf_text(content)
        elif extension == ".docx":
            with ZipFile(BytesIO(content)) as archive:
                if "word/document.xml" not in archive.namelist():
                    raise InvalidResumeError("The uploaded file is not a valid DOCX document.")
            text = _docx_text(Document(BytesIO(content)))
        else:
            raise InvalidResumeError("Only PDF and DOCX files are supported.")
    except InvalidResumeError:
        raise
    except Exception as error:
        raise InvalidResumeError("The uploaded document is invalid or unreadable.") from error

    text = _clean(text)
    if not text:
        raise InvalidResumeError("No text could be extracted from the uploaded file.")
    return ExtractedDocument(text=text, ocr_used=ocr_used)


def _pdf_text(content: bytes) -> tuple[str, bool]:
    pages: list[str] = []
    ocr_used = False
    with pymupdf.open(stream=content, filetype="pdf") as document:
        if document.needs_pass:
            raise InvalidResumeError("Password-protected PDFs are not supported.")
        for page in document:
            # Natural (content-stream) order keeps two-column layouts readable; sort=True interleaves the columns.
            text = page.get_text("text")
            if len(text.strip()) < MIN_PAGE_TEXT_CHARS:
                ocr_text = _ocr_page(page)
                if len(ocr_text.strip()) > len(text.strip()):
                    text, ocr_used = ocr_text, True
            pages.append(text)
    return "\n".join(pages), ocr_used


@lru_cache(maxsize=1)
def _ocr_engine():
    from rapidocr import RapidOCR

    engine = RapidOCR()
    logging.getLogger("RapidOCR").setLevel(logging.ERROR)
    return engine


def _ocr_page(page) -> str:
    try:
        png = page.get_pixmap(dpi=OCR_DPI).tobytes("png")
        result = _ocr_engine()(png)
    except Exception:
        logger.exception("OCR failed for page %s", page.number)
        return ""
    if result is None or result.boxes is None or not result.txts:
        return ""
    # Rebuild reading order: group boxes into lines by vertical centre, then sort left to right.
    items = []
    for box, text in zip(result.boxes, result.txts):
        ys = [point[1] for point in box]
        xs = [point[0] for point in box]
        items.append(((min(ys) + max(ys)) / 2, min(xs), max(ys) - min(ys), text))
    items.sort()
    lines: list[list[tuple]] = []
    for item in items:
        if lines and abs(item[0] - lines[-1][0][0]) < item[2] * 0.5:
            lines[-1].append(item)
        else:
            lines.append([item])
    return "\n".join("   ".join(i[3] for i in sorted(line, key=lambda i: i[1])) for line in lines)


def _docx_text(document) -> str:
    parts: list[str] = []
    seen_headers: set[str] = set()
    for section in document.sections:
        for part in (section.header, section.first_page_header):
            try:
                header_text = _docx_blocks(part._element)
            except Exception:
                continue
            if header_text and header_text not in seen_headers:
                seen_headers.add(header_text)
                parts.append(header_text)
    parts.append(_docx_blocks(document.element.body))
    for section in document.sections:
        try:
            footer_text = _docx_blocks(section.footer._element)
        except Exception:
            continue
        if footer_text and footer_text not in seen_headers:
            seen_headers.add(footer_text)
            parts.append(footer_text)
    return "\n".join(part for part in parts if part)


def _docx_blocks(element) -> str:
    """Paragraphs, tables and text boxes in document order."""
    lines: list[str] = []
    for child in element.iterchildren():
        if child.tag == qn("w:p"):
            lines.append(_paragraph_text(child))
            for box in child.iter(qn("w:txbxContent")):
                lines.extend(_paragraph_text(p) for p in box.iter(qn("w:p")))
        elif child.tag == qn("w:tbl"):
            for row in child.iter(qn("w:tr")):
                cells: list[str] = []
                for cell in row.iter(qn("w:tc")):
                    cell_text = " ".join(_paragraph_text(p) for p in cell.iter(qn("w:p"))).strip()
                    if cell_text and (not cells or cells[-1] != cell_text):
                        cells.append(cell_text)
                lines.append(" | ".join(cells))
        elif child.tag == qn("w:sdt"):
            lines.append(_docx_blocks(child.find(qn("w:sdtContent"))) if child.find(qn("w:sdtContent")) is not None else "")
    return "\n".join(line for line in lines if line and line.strip())


def _paragraph_text(paragraph) -> str:
    pieces = []
    for node in paragraph.iter(qn("w:t"), qn("w:tab"), qn("w:br")):
        if _inside_text_box(node, paragraph):
            continue  # text boxes are emitted as their own lines by _docx_blocks
        if node.tag == qn("w:t"):
            pieces.append(node.text or "")
        else:
            pieces.append(" " if node.tag == qn("w:tab") else "\n")
    return "".join(pieces)


def _inside_text_box(node, paragraph) -> bool:
    for ancestor in node.iterancestors():
        if ancestor is paragraph:
            return False
        if ancestor.tag == qn("w:txbxContent"):
            return True
    return False


def _clean(text: str) -> str:
    text = text.replace("\x00", "").replace(" ", " ").replace("", "•")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    cleaned: list[str] = []
    for line in lines:
        if line or (cleaned and cleaned[-1]):
            cleaned.append(line)
    return "\n".join(cleaned).strip()


# -------------------------------------------------------------- sections

SECTION_HEADINGS = {
    "summary": [
        "summary", "professional summary", "profile", "profile summary", "career summary", "objective",
        "career objective", "about me", "executive summary", "career profile", "professional profile",
        "career overview", "synopsis",
    ],
    "experience": [
        "experience", "work experience", "professional experience", "employment history", "career history",
        "work history", "employment", "professional background", "career highlights", "organizational experience",
        "organisational experience", "experience summary", "relevant experience", "work profile",
        "employment record", "employment details", "professional experience details", "work experience details",
        "experience details", "professional details", "career details", "assignments handled", "positions held",
        "internships", "internship", "internship experience",
    ],
    "education": [
        "education", "educational qualification", "educational qualifications", "academic qualification",
        "academic qualifications", "academics", "qualifications", "education and training", "academic background",
        "educational background", "scholastics", "academic details", "education details",
    ],
    "skills": [
        "skills", "key skills", "technical skills", "core competencies", "competencies", "areas of expertise",
        "area of expertise", "expertise", "skill set", "skillset", "functional skills", "it skills",
        "core skills", "key strengths", "strengths",
    ],
    "certifications": ["certifications", "certification", "certificates", "trainings", "training", "courses",
                       "professional development", "licenses"],
    "projects": ["projects", "key projects", "project details", "assignments"],
    "achievements": ["achievements", "awards", "accomplishments", "honours", "honors", "key achievements",
                     "awards and recognition"],
    "personal": ["personal details", "personal information", "personal profile", "declaration", "languages",
                 "hobbies", "interests", "references", "contact", "contact details"],
}
_HEADING_LOOKUP = {heading: section for section, headings in SECTION_HEADINGS.items() for heading in headings}


# Keyword rules for heading-like lines that are not in the exact list ("EMPLOYMENT RECORD:", "Key Skills & Tools").
_HEADING_KEYWORDS = [
    (re.compile(r"\b(experience|employment|career history|work history|professional background|positions? held"
                r"|assignments? handled|internships?)\b"), "experience"),
    (re.compile(r"\b(education|educational|academics?|qualifications?|scholastics?)\b"), "education"),
    (re.compile(r"\b(skills?|competenc\w*|proficienc\w*|tools and technologies)\b"), "skills"),
    (re.compile(r"\b(certifications?|certificates?|trainings?|courses)\b"), "certifications"),
    (re.compile(r"\bprojects?\b"), "projects"),
    (re.compile(r"\b(summary|objective|profile|about me|synopsis)\b"), "summary"),
    (re.compile(r"\b(achievements?|awards?|accomplishments?|honou?rs)\b"), "achievements"),
    (re.compile(r"\b(personal|declaration|hobbies|interests|languages known|references)\b"), "personal"),
]


def _heading_of(line: str) -> str | None:
    candidate = re.sub(r"[^a-z& ]", " ", line.lower())
    candidate = re.sub(r"\s+", " ", candidate).strip()
    if not candidate or len(line) > 45:
        return None
    exact = _HEADING_LOOKUP.get(candidate) or _HEADING_LOOKUP.get(candidate.replace("&", "and"))
    if exact:
        return exact
    stripped = line.strip().strip("•●▪-–:|").strip()
    heading_like = (
        len(candidate.split()) <= 5
        and not re.search(r"\d", stripped)
        and (stripped.isupper() or line.rstrip().endswith(":"))
    )
    if not heading_like:
        return None
    return next((section for regex, section in _HEADING_KEYWORDS if regex.search(candidate)), None)


def split_sections(text: str) -> list[tuple[str, str]]:
    """[(section, text)] in document order. Text before the first heading is 'header'."""
    sections: list[tuple[str, list[str]]] = [("header", [])]
    for line in text.splitlines():
        heading = _heading_of(line)
        if heading:
            sections.append((heading, []))
        else:
            sections[-1][1].append(line)
    return [(name, "\n".join(lines).strip()) for name, lines in sections if "\n".join(lines).strip()]


def section_text(text: str, *names: str) -> str:
    return "\n".join(body for name, body in split_sections(text) if name in names)
