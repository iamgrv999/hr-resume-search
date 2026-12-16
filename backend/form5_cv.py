"""CVs in PMC's Form 5 format (the CV form used in bids), as Word and as PDF.

Layout (from HR's template "Form 5 CV"): title "CV - <Position> - <Name>"; a table with Photo, 1. Name, 2. Position,
3. Date of Birth, 4. Education, 5. Employment Record (From / To / Company / Position Held), 6. Brief Profile,
7. Countries of Work Experience, 7. Languages Known, 8. Work Undertaken that Best Illustrates Capability to Handle
the Task Assigned (project blocks); the certification; signatures of the expert and the authorised representative.

Where the data comes from, in order of preference:
1. what HR typed in the "CV details" form (hr_details "cv"), e.g. the position being bid for;
2. the profile (with HR's PMC / current-job details already applied, see hr_details.apply);
3. the CV text and file, read when the CV is generated: date of birth, languages, countries, photo.
So existing CVs need no re-reading. Masked: date of birth and photo are withheld (contact details are not on the
form at all).

If data/templates/form5_cv.docx exists it is used for page set-up and styles; the content is always written by
build_docx() below, so the output does not depend on placeholder text in the template.
"""

import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT, WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

from backend.config import DATA_DIR

logger = logging.getLogger(__name__)

TEMPLATE = DATA_DIR / "templates" / "form5_cv.docx"
PDF_CACHE = DATA_DIR / "cv_pdf"
ORANGE = RGBColor(0xC5, 0x5A, 0x11)
BORDER = "ED7D31"
WITHHELD = "Withheld"
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
CERTIFICATION = ("I, the undersigned, certify that to the best of my knowledge and belief, this CV correctly describes "
                 "myself, my qualifications, and my experience.")
AVAILABILITY = "I am willing to work on the Project and I will be available to undertake the assignment in case of an award."
CV_VERSION = "1"  # change when the layout changes, so cached PDFs are rebuilt

LANGUAGES = ["English", "Hindi", "Marathi", "Bengali", "Bangla", "Tamil", "Telugu", "Kannada", "Malayalam", "Gujarati",
             "Punjabi", "Urdu", "Odia", "Oriya", "Assamese", "Kashmiri", "Dogri", "Sanskrit", "Konkani", "Sindhi",
             "Maithili", "Bhojpuri", "Nepali", "Rajasthani", "Haryanvi", "French", "German", "Spanish", "Arabic",
             "Japanese", "Chinese", "Mandarin", "Russian", "Portuguese", "Italian"]
COUNTRIES = ["India", "Nepal", "Bangladesh", "Sri Lanka", "Bhutan", "Maldives", "Afghanistan", "Myanmar",
             "United Arab Emirates", "UAE", "Saudi Arabia", "Qatar", "Oman", "Kuwait", "Bahrain", "Singapore",
             "Malaysia", "Indonesia", "Philippines", "Vietnam", "Thailand", "Japan", "China", "United States", "USA",
             "United Kingdom", "UK", "Australia", "Canada", "Germany", "France", "Netherlands", "Kenya", "Nigeria",
             "South Africa", "Ethiopia", "Uganda", "Tanzania", "Rwanda", "Ghana", "Egypt", "Togo", "Benin",
             "Senegal", "Mozambique", "Zambia", "Malawi", "Sierra Leone", "Liberia", "Zimbabwe", "Cambodia", "Laos",
             "Mongolia", "Pakistan", "Mauritius", "Fiji"]
COUNTRY_NAMES = {"UAE": "United Arab Emirates", "USA": "United States", "UK": "United Kingdom"}

_DOB = re.compile(r"(?:date\s+of\s+birth|d\.?\s?o\.?\s?b\.?|born\s+on)\s*[:\-–]?\s*"
                  r"(\d{1,2}(?:st|nd|rd|th)?[\s./-]+(?:\d{1,2}|[A-Za-z]{3,9})[\s./,-]+(?:19|20)\d{2}"
                  r"|(?:[A-Za-z]{3,9})\s+\d{1,2},?\s+(?:19|20)\d{2})", re.I)
_LANG_HEAD = re.compile(r"^\s*(?:languages?(?:\s+known)?|linguistic\s+(?:skills|proficiency))\s*[:\-–]?\s*(.*)$",
                        re.I | re.M)


# ------------------------------------------------------------ from the CV

def date_of_birth(text: str) -> str:
    match = _DOB.search(text or "")
    return re.sub(r"\s+", " ", match.group(1)).strip(" ,") if match else ""


def languages(text: str) -> str:
    """Languages from a 'Languages (known)' line or heading (the line and the next three)."""
    for match in _LANG_HEAD.finditer(text or ""):
        start = match.start(1)
        window = "\n".join(text[start:].splitlines()[:4])
        found = [name for name in LANGUAGES if re.search(rf"\b{name}\b", window, re.I)]
        if found:
            return ", ".join(dict.fromkeys("Bengali" if f == "Bangla" else "Odia" if f == "Oriya" else f
                                           for f in found))
    return ""


def countries(text: str, profile: dict) -> str:
    """India (where PMC works) plus any other country named in the work history."""
    jobs = " ".join(" ".join(filter(None, [e.get("company"), e.get("title"), e.get("description")]))
                    for e in profile.get("experiences") or [])
    found = ["India"]
    for name in COUNTRIES:
        if re.search(rf"\b{re.escape(name)}\b", jobs):
            found.append(COUNTRY_NAMES.get(name, name))
    return ", ".join(dict.fromkeys(found))


def photo(path: Path | None) -> bytes | None:
    """The passport-style photo from the first page of a PDF, or the first picture in a Word file."""
    if not path or not path.is_file():
        return None
    try:
        if path.suffix.lower() == ".pdf":
            import pymupdf

            with pymupdf.open(path) as document:
                if not len(document):
                    return None
                page = document[0]
                best = None
                for image in page.get_images(full=True):
                    for rect in page.get_image_rects(image[0]):
                        ratio = rect.height / max(rect.width, 1)
                        if rect.width >= 50 and 0.9 <= ratio <= 1.7 and rect.y0 < page.rect.height / 2 \
                                and rect.width < page.rect.width * 0.5:
                            if not best or rect.width * rect.height > best[1]:
                                best = (image[0], rect.width * rect.height)
                if not best:
                    return None
                pixmap = pymupdf.Pixmap(document, best[0])
                if pixmap.n - pixmap.alpha > 3:
                    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)
                return pixmap.tobytes("png")
        if path.suffix.lower() == ".docx":
            with zipfile.ZipFile(path) as archive:
                media = [n for n in archive.namelist() if n.startswith("word/media/")
                         and n.lower().rsplit(".", 1)[-1] in ("png", "jpg", "jpeg")]
                for name in media:
                    data = archive.read(name)
                    if len(data) > 3000:
                        return data
    except Exception:
        logger.exception("Could not read the photo from %s", path.name)
    return None


# ------------------------------------------------------------ the fields

def _ym(value: str | None) -> str:
    if not value:
        return "Present"
    try:
        year, month = value.split("-")[:2]
        return f"{MONTHS[int(month) - 1]} {year}"
    except (ValueError, IndexError):
        return value


def _to(end_ym: str | None) -> str:
    """End of a job; "Present" for an open job, or one 'ending' within the last two months (CVs saying "till date"
    are read as the month they were processed)."""
    if end_ym:
        from datetime import date

        today = date.today()
        recent = f"{today.year if today.month > 2 else today.year - 1}-{(today.month - 3) % 12 + 1:02d}"
        if end_ym[:7] >= recent:
            return "Present"
    return _ym(end_ym)


def _education(profile: dict) -> str:
    parts = []
    for item in profile.get("education") or []:
        degree = item.get("as_written") or item.get("degree")
        if degree:
            parts.append(", ".join(filter(None, [degree, item.get("institute"), str(item.get("year") or "")])))
    if not parts:
        for degree, field in ((profile.get("post_graduation"), profile.get("post_graduation_field")),
                              (profile.get("graduation"), profile.get("graduation_field"))):
            if degree:
                parts.append(f"{degree} ({field})" if field else degree)
    return "; ".join(dict.fromkeys(parts))


def _brief(profile: dict) -> str:
    if profile.get("summary"):
        return profile["summary"]
    bits = [f"{profile['total_exp_years']:g} years of experience" if profile.get("total_exp_years") else ""]
    if profile.get("expertise"):
        bits.append("expertise in " + ", ".join(profile["expertise"][:5]))
    text = "; ".join(b for b in bits if b)
    return (profile.get("name") or "The expert") + (f" has {text}." if text else ".")


def default_projects(profile: dict, limit: int = 6) -> list[dict]:
    """One block per job (most recent first) until HR writes the real project list."""
    blocks = []
    for job in profile.get("experiences") or []:
        if job.get("is_internship"):
            continue
        blocks.append({"name": job.get("title") or job.get("company") or "",
                       "year": f"{_ym(job.get('start_ym'))} – {_to(job.get('end_ym'))}",
                       "location": "", "client": job.get("company") or "", "position": job.get("title") or "",
                       "features": "", "activities": job.get("description") or ""})
        if len(blocks) >= limit:
            break
    return blocks


def cv_fields(profile: dict, text: str = "", original: Path | None = None, position: str | None = None,
              masked: bool = True, authorised_by: str = "Head HR", with_photo: bool = True) -> dict:
    """Everything that goes on the form. HR's "cv" details win; then the profile; then the CV text/file."""
    cv = (profile.get("hr_details") or {}).get("cv") or {}
    name = profile.get("name") or Path(profile.get("filename") or "Expert").stem
    dob = cv.get("date_of_birth") or date_of_birth(text)
    picture = photo(original) if with_photo and not masked else None
    return {
        "name": name,
        "position": (position or "").strip() or cv.get("position") or profile.get("current_title") or "",
        "date_of_birth": (WITHHELD if dob else "") if masked else dob,
        "education": _education(profile),
        "employment": [{"from": _ym(e.get("start_ym")) if e.get("start_ym") else "", "to": _to(e.get("end_ym")),
                        "company": e.get("company") or "", "position": e.get("title") or ""}
                       for e in profile.get("experiences") or [] if not e.get("is_internship")],
        "brief_profile": cv.get("brief_profile") or _brief(profile),
        "countries": cv.get("countries") or countries(text, profile),
        "languages": cv.get("languages") or languages(text),
        "projects": cv.get("projects") or default_projects(profile),
        "photo": picture,
        "photo_withheld": masked,
        "authorised_by": authorised_by,
        "masked": masked,
    }


def fields_key(fields: dict) -> str:
    """Stable fingerprint of the content (for the PDF cache)."""
    content = {k: v for k, v in fields.items() if k != "photo"}
    content["photo"] = hashlib.sha1(fields["photo"]).hexdigest() if fields.get("photo") else None
    return hashlib.sha1((CV_VERSION + json.dumps(content, sort_keys=True, default=str)).encode()).hexdigest()[:16]


# ------------------------------------------------------------ Word

def _borders(table, color: str = BORDER) -> None:
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        element = OxmlElement(f"w:{edge}")
        element.set(qn("w:val"), "single")
        element.set(qn("w:sz"), "6")
        element.set(qn("w:color"), color)
        borders.append(element)
    table._tbl.tblPr.append(borders)


def _no_borders(table) -> None:
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        element = OxmlElement(f"w:{edge}")
        element.set(qn("w:val"), "nil")
        borders.append(element)
    table._tbl.tblPr.append(borders)


def _write(cell, text: str, bold: bool = False, color: RGBColor | None = None, size: float = 10,
           align=None, italic: bool = False) -> None:
    paragraph = cell.paragraphs[0] if not cell.paragraphs[0].text else cell.add_paragraph()
    paragraph.paragraph_format.space_after = Pt(2)
    if align is not None:
        paragraph.alignment = align
    run = paragraph.add_run(text)
    run.font.size = Pt(size)
    run.bold = bold
    run.italic = italic
    if color is not None:
        run.font.color.rgb = color


def _labelled(cell, label: str, value: str) -> None:
    paragraph = cell.add_paragraph() if cell.paragraphs[0].text else cell.paragraphs[0]
    paragraph.paragraph_format.space_after = Pt(2)
    run = paragraph.add_run(f"{label}: ")
    run.bold, run.font.size, run.font.color.rgb = True, Pt(10), ORANGE
    value_run = paragraph.add_run(value or "")
    value_run.font.size = Pt(10)


def _widths(table, widths_cm: list[float]) -> None:
    table.autofit = False
    for index, width in enumerate(widths_cm):
        table.columns[index].width = Cm(width)
    for row in table.rows:
        for index, width in enumerate(widths_cm):
            if index < len(row.cells):
                row.cells[index].width = Cm(width)


def _new_document() -> Document:
    if TEMPLATE.is_file():
        document = Document(str(TEMPLATE))
        body = document.element.body
        for element in list(body):
            if element.tag != qn("w:sectPr"):
                body.remove(element)  # keep page set-up, styles, header and footer; write the content below
        return document
    document = Document()
    section = document.sections[0]
    section.page_width, section.page_height = Cm(21), Cm(29.7)
    section.left_margin = section.right_margin = Cm(2)
    section.top_margin = section.bottom_margin = Cm(2)
    style = document.styles["Normal"]
    style.font.name = "Calibri"
    style.element.rPr.rFonts.set(qn("w:eastAsia"), "Calibri")
    style.font.size = Pt(10)
    return document


def build_docx(fields: dict) -> bytes:
    document = _new_document()
    title = document.add_paragraph()
    run = title.add_run(f"CV - {fields['position'] or 'Position'} - {fields['name']}")
    run.bold, run.italic, run.font.size = True, True, Pt(13)

    widths = [3.4, 3.3, 2.5, 4.3, 3.5]
    jobs = fields["employment"] or [{"from": "", "to": "", "company": "", "position": ""}]
    rows = 4 + 1 + len(jobs) + 3 + 1 + max(1, len(fields["projects"]))
    table = document.add_table(rows=rows, cols=5)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    _borders(table)

    # photo + 1-4
    photo_cell = table.cell(0, 0).merge(table.cell(3, 0))
    _write(photo_cell, "PHOTO", bold=True, size=9)
    if fields.get("photo"):
        try:
            paragraph = photo_cell.add_paragraph()
            paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
            paragraph.add_run().add_picture(io.BytesIO(fields["photo"]), width=Cm(2.6))
        except Exception:
            logger.warning("Photo could not be placed in the CV of %s", fields["name"])
    elif fields.get("photo_withheld"):
        _write(photo_cell, WITHHELD, italic=True, size=9, color=RGBColor(0x7F, 0x7F, 0x7F))
    for row, (label, value) in enumerate((("1. Name", fields["name"]), ("2. Position", fields["position"]),
                                          ("3. Date of Birth", fields["date_of_birth"]),
                                          ("4. Education", fields["education"]))):
        _write(table.cell(row, 1), label, bold=True, color=ORANGE)
        _write(table.cell(row, 2).merge(table.cell(row, 4)), value)

    # 5. employment record
    first, last = 4, 4 + len(jobs)
    _write(table.cell(first, 0).merge(table.cell(last, 0)), "5. Employment Record", bold=True, color=ORANGE)
    for column, word in enumerate(("From", "To", "Company", "Position Held"), start=1):
        _write(table.cell(first, column), word, bold=True, color=ORANGE, align=WD_ALIGN_PARAGRAPH.CENTER)
    for offset, job in enumerate(jobs, start=1):
        for column, key in enumerate(("from", "to", "company", "position"), start=1):
            _write(table.cell(first + offset, column), job[key])

    # 6-7
    row = last + 1
    for label, value in (("6. Brief Profile", fields["brief_profile"]),
                         ("7. Countries of Work Experience", fields["countries"]),
                         ("7. Languages Known", fields["languages"])):
        _write(table.cell(row, 0), label, bold=True, color=ORANGE)
        _write(table.cell(row, 1).merge(table.cell(row, 4)), value)
        row += 1

    # 8. projects
    _write(table.cell(row, 0).merge(table.cell(row, 4)),
           "8. Work Undertaken that Best Illustrates Capability to Handle the Task Assigned", bold=True, color=ORANGE)
    row += 1
    projects = fields["projects"] or [{}]
    for number, project in enumerate(projects, start=1):
        cell = table.cell(row, 0).merge(table.cell(row, 4))
        _labelled(cell, f"Project {number}", project.get("name", ""))
        for label, key in (("Year", "year"), ("Location", "location"), ("Client", "client"),
                           ("Position Held", "position"), ("Main features", "features"),
                           ("Activities Performed", "activities")):
            _labelled(cell, label, project.get(key, ""))
        row += 1
    for row_cells in table.rows:
        for cell in row_cells.cells:
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
    _widths(table, widths)

    document.add_paragraph()
    for line in (CERTIFICATION, AVAILABILITY):
        paragraph = document.add_paragraph(line)
        paragraph.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        paragraph.paragraph_format.space_after = Pt(6)
    document.add_paragraph()
    signatures = document.add_table(rows=1, cols=2)
    _borders(signatures)
    left, right = signatures.cell(0, 0), signatures.cell(0, 1)
    for _ in range(2):
        left.add_paragraph()
        right.add_paragraph()
    _write(left, "(Signature of Key Expert)", size=9)
    _write(left, fields["name"], bold=True, size=9)
    _write(right, "(Signature of Authorized Representative)", size=9, align=WD_ALIGN_PARAGRAPH.RIGHT)
    _write(right, fields["authorised_by"], bold=True, size=9, align=WD_ALIGN_PARAGRAPH.RIGHT)
    if fields.get("masked"):
        note = document.add_paragraph()
        note_run = note.add_run("Personal details (date of birth, photo, contact details) withheld.")
        note_run.italic, note_run.font.size = True, Pt(8)
        note_run.font.color.rgb = RGBColor(0x7F, 0x7F, 0x7F)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


# ------------------------------------------------------------ PDF

_PDF_LOCK = threading.Lock()


def soffice_path() -> str | None:
    for candidate in (os.getenv("SOFFICE_PATH"), shutil.which("soffice"), shutil.which("soffice.exe"),
                      r"C:\Program Files\LibreOffice\program\soffice.exe",
                      r"C:\Program Files (x86)\LibreOffice\program\soffice.exe", "/usr/bin/soffice",
                      "/usr/lib/libreoffice/program/soffice"):
        if candidate and Path(candidate).is_file():
            return candidate
    return None


class PdfUnavailable(RuntimeError):
    pass


def to_pdf(docx: bytes, cache_key: str | None = None) -> bytes:
    """The Word file as PDF, made by LibreOffice (headless). Cached by cache_key."""
    cached = PDF_CACHE / f"{cache_key}.pdf" if cache_key else None
    if cached and cached.is_file():
        return cached.read_bytes()
    soffice = soffice_path()
    if not soffice:
        raise PdfUnavailable("PDF view needs LibreOffice. Download the Word file instead.")
    with _PDF_LOCK, tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / "cv.docx"
        source.write_bytes(docx)
        profile = (DATA_DIR / "libreoffice-profile").resolve().as_uri()
        result = subprocess.run([soffice, f"-env:UserInstallation={profile}", "--headless", "--norestore",
                                 "--convert-to", "pdf", "--outdir", folder, str(source)],
                                capture_output=True, timeout=120)
        target = Path(folder) / "cv.pdf"
        if result.returncode != 0 or not target.is_file():
            raise PdfUnavailable("The PDF could not be made: " + result.stderr.decode(errors="ignore")[-300:])
        content = target.read_bytes()
    if cached:
        PDF_CACHE.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(content)
    return content
