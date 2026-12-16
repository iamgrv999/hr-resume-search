"""Hide a person's contact and personal details in CVs and profiles.

Hidden: email addresses, phone numbers, social-profile links (LinkedIn, GitHub...), postal addresses, date of
birth, parents'/spouse's names, marital status and ID numbers (Aadhaar, PAN, passport), and the photo on page 1.

The same line rules drive every output:
  - mask_text():   the CV text (Word CVs, scanned CVs, previews);
  - masked_pdf():  the original PDF with those parts redacted (the text is removed, not just covered),
                   links and document metadata stripped. If the result still contains an email or phone number
                   (unusual fonts, text drawn as curves...) it returns None and the caller shows the masked text.
  - mask_profile(): the extracted profile (email/phone fields, plus any of the above inside free text).
"""

import logging
import re

import pymupdf

from backend.profile_extraction import EMAIL_RE


logger = logging.getLogger(__name__)

MASK_VERSION = "1"  # bump when the rules change, so cached masked PDFs are rebuilt
HIDDEN = "[hidden]"

PHONE_CANDIDATE_RE = re.compile(r"(?<![\w/])\+?\(?\d[\d\s().\-]{7,18}\d(?![\w/])")
YEAR_RE = re.compile(r"(?:19|20)\d\d")
SOCIAL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:[a-z]{2}\.)?(?:linkedin\.com|github\.com|facebook\.com|fb\.com|instagram\.com|"
    r"twitter\.com|x\.com|wa\.me|t\.me|skype:)[^\s,;|)]*", re.IGNORECASE)
PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
AADHAAR_RE = re.compile(r"\b\d{4}[\s-]?\d{4}[\s-]?\d{4}\b")
PIN_RE = re.compile(r"\b(?:pin(?:\s*code)?|pincode|zip)\b[\s:.\-]*\d{3}\s?\d{3}\b|\b\d{6}\b", re.IGNORECASE)
# "Label: value" lines whose value is personal. Group 1 is the label, the rest of the line is hidden.
LABEL_RE = re.compile(
    r"^\W*((?:(?:permanent|present|current|residential|correspondence|home|postal|mailing|local)\s+)?address"
    r"|addr\.?|residence|date\s+of\s+birth|d\.?\s?o\.?\s?b\.?|birth\s*date|born\s+on|age"
    r"|father'?s?\s*(?:/\s*husband'?s?\s*)?name|mother'?s?\s+name|husband'?s?\s+name|spouse'?s?\s+name|parents?"
    r"|marital\s+status|passport(?:\s*(?:no\.?|number|details))?|aadh?aa?r(?:\s*(?:no\.?|number|card))?"
    r"|pan(?:\s*(?:no\.?|number|card))?|religion|caste|blood\s+group|e-?mail(?:\s*id)?|mobile(?:\s*no\.?)?"
    r"|phone(?:\s*no\.?)?|contact(?:\s*(?:no\.?|number|details))?|tel(?:ephone)?\.?|whatsapp|linkedin|skype)"
    r"(?:\s*[:|]|\s+[-–])\s*(?=\S)", re.IGNORECASE)
LABEL_WORDS = LABEL_RE.pattern[len(r"^\W*("):LABEL_RE.pattern.index(r")(?:\s*[:|]")]
# The label alone ("Date of Birth" in one table cell, the value in the next): the next line is the value. Words that
# also start ordinary lines ("Contact", "Age", "PAN") count only with a colon.
LABEL_ONLY_RE = re.compile(
    rf"^\W*(?:({LABEL_WORDS})\s*[:|]\s*|((?:(?:permanent|present|current|residential|correspondence)\s+)?address"
    r"|date\s+of\s+birth|d\.?o\.?b\.?|father'?s?\s+name|mother'?s?\s+name|marital\s+status|e-?mail(?:\s*id)?"
    r"|mobile(?:\s*no\.?)?|phone(?:\s*no\.?)?|telephone(?:\s*number)?|contact\s+(?:no\.?|number))\s*)$", re.IGNORECASE)
ADDRESS_LABEL_RE = re.compile(r"address|residence|addr", re.IGNORECASE)
HEADING_RE = re.compile(r"^\W*(?:experience|work|education|skills|summary|profile|objective|projects?|"
                        r"languages?|declaration|personal|professional|employment|career|qualifications?)\b",
                        re.IGNORECASE)


def _phone_like(candidate: str) -> bool:
    digits = re.sub(r"\D", "", candidate)
    if not 10 <= len(digits) <= 13:
        return False
    groups = re.findall(r"\d+", candidate)
    # "2015 - 2019 2020", "01/2015 - 12/2019" are date runs, not phone numbers.
    if all(YEAR_RE.fullmatch(g) or len(g) <= 2 for g in groups):
        return False
    return True


def _known_patterns(known: list[str] | None) -> list[re.Pattern]:
    patterns = []
    for value in known or []:
        value = (value or "").strip()
        if len(value) < 5 or value == HIDDEN:
            continue
        digits = re.sub(r"\D", "", value)
        if len(digits) >= 10 and not re.search(r"[a-z]", value, re.IGNORECASE):
            # a phone number written differently in the CV: 9000000001 vs +91 90000 00001
            patterns.append(re.compile(r"[\s().\-]*".join(re.escape(d) for d in digits[-10:])))
        else:
            patterns.append(re.compile(re.escape(value), re.IGNORECASE))
    return patterns


def line_ranges(lines: list[str], known: list[str] | None = None) -> list[list[tuple[int, int]]]:
    """For each line, the (start, end) character ranges to hide. Lines are processed in order, so an address that
    continues on the next lines is hidden too."""
    known_patterns = _known_patterns(known)
    result: list[list[tuple[int, int]]] = []
    address_lines_left = 0
    value_next = False
    for line in lines:
        ranges: list[tuple[int, int]] = []
        stripped = line.strip()
        if value_next and stripped:
            value_next = False
            if len(stripped) <= 90 and not HEADING_RE.match(stripped) and not LABEL_ONLY_RE.match(stripped):
                ranges.append((0, len(line)))
        if address_lines_left and stripped:
            if (len(stripped) <= 90 and not HEADING_RE.match(stripped) and not LABEL_RE.match(stripped)
                    and (re.search(r"\d|,", stripped) or len(stripped) <= 40)):
                ranges.append((0, len(line)))
                address_lines_left -= 1
            else:
                address_lines_left = 0
        elif not stripped:
            address_lines_left = 0
        label = LABEL_RE.match(line)
        if label:
            ranges.append((label.end(), len(line)))
            if ADDRESS_LABEL_RE.search(label.group(1)) and not PIN_RE.search(line):
                address_lines_left = 3  # the address may continue on the next lines, until its PIN code
        else:
            label_only = LABEL_ONLY_RE.match(line)
            if label_only and not HEADING_RE.match(stripped):
                value_next = True
                if ADDRESS_LABEL_RE.search(label_only.group(1) or label_only.group(2)):
                    address_lines_left = 3  # "Address" alone as a heading: the next lines are the address
        for regex in (EMAIL_RE, SOCIAL_RE, PAN_RE):
            ranges += [m.span() for m in regex.finditer(line)]
        ranges += [m.span() for m in PHONE_CANDIDATE_RE.finditer(line) if _phone_like(m.group())]
        ranges += [m.span() for m in AADHAAR_RE.finditer(line) if not _all_years(m.group())]
        for pattern in known_patterns:
            ranges += [m.span() for m in pattern.finditer(line)]
        pin = PIN_RE.search(line)
        if pin and not label and ("," in line or re.search(r"pin|zip", pin.group(), re.IGNORECASE)) \
                and len(stripped) <= 140:
            ranges.append((0, len(line)))  # "12, MG Road, Lucknow, UP 226001": a postal address
        if pin:
            address_lines_left = 0
        result.append(_merge(ranges))
    return result


def _all_years(text: str) -> bool:
    groups = re.findall(r"\d+", text)
    return all(YEAR_RE.fullmatch(g) for g in groups)


def _merge(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(r for r in ranges if r[1] > r[0]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def mask_text(text: str | None, known: list[str] | None = None) -> str:
    if not text:
        return text or ""
    lines = text.split("\n")
    out = []
    for line, ranges in zip(lines, line_ranges(lines, known)):
        for start, end in reversed(ranges):
            line = line[:start] + HIDDEN + line[end:]
        out.append(line)
    return "\n".join(out)


def contains_personal(text: str, known: list[str] | None = None) -> bool:
    """Is an email, phone number, profile link or one of the known values still in the text? (The check run on a
    masked PDF; the address/label rules are not repeated because the labels themselves stay in the CV.)"""
    text = (text or "").replace(HIDDEN, " ")
    if EMAIL_RE.search(text) or SOCIAL_RE.search(text):
        return True
    if any(_phone_like(m.group()) for m in PHONE_CANDIDATE_RE.finditer(text)):
        return True
    return any(p.search(text) for p in _known_patterns(known))


# --------------------------------------------------------------- profile

PROFILE_TEXT_FIELDS = ("summary", "team_lead_evidence", "remarks", "location_detail")


def mask_profile(profile: dict) -> dict:
    """A copy of a profile or search card with contact details hidden."""
    masked = dict(profile)
    known = [profile.get("email"), profile.get("phone")]
    for field in ("email", "phone"):
        if masked.get(field):
            masked[field] = HIDDEN
    for field in PROFILE_TEXT_FIELDS:
        if isinstance(masked.get(field), str):
            masked[field] = mask_text(masked[field], known)
    if masked.get("experiences"):
        masked["experiences"] = [{**e, "description": mask_text(e.get("description"), known)}
                                 for e in masked["experiences"]]
    masked.pop("extracted_text", None)
    masked["masked"] = True
    return masked


# ------------------------------------------------------------------- pdf

def _is_photo(bbox: pymupdf.Rect, page: pymupdf.Rect) -> bool:
    width, height = bbox.width, bbox.height
    if width < 40 or height < 40 or width > page.width * 0.4:
        return False
    return 0.6 <= width / height <= 1.25 and bbox.y0 < page.height * 0.45


def masked_pdf(content: bytes, known: list[str] | None = None) -> bytes | None:
    """The PDF with personal details redacted, or None if they could not all be removed."""
    try:
        document = pymupdf.open(stream=content, filetype="pdf")
    except Exception:
        return None
    try:
        for page_number, page in enumerate(document):
            lines, boxes = [], []
            for block in page.get_text("rawdict")["blocks"]:
                for line in block.get("lines", []):
                    chars = [c for span in line["spans"] for c in span["chars"]]
                    lines.append("".join(c["c"] for c in chars))
                    boxes.append([pymupdf.Rect(c["bbox"]) for c in chars])
            for ranges, char_boxes in zip(line_ranges(lines, known), boxes):
                for start, end in ranges:
                    rect = pymupdf.Rect()
                    for box in char_boxes[start:end]:
                        rect |= box
                    if not rect.is_empty:
                        page.add_redact_annot(rect + (-1, -1, 1, 1), fill=(0.85, 0.85, 0.85))
            if page_number == 0:
                for image in page.get_image_info():
                    bbox = pymupdf.Rect(image["bbox"])
                    if _is_photo(bbox, page.rect):
                        page.add_redact_annot(bbox, fill=(0.93, 0.93, 0.93))
            page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_REMOVE if page_number == 0
                                  else pymupdf.PDF_REDACT_IMAGE_NONE)
            for link in page.get_links():
                if link.get("kind") == pymupdf.LINK_URI:
                    page.delete_link(link)
        document.set_metadata({})
        document.del_xml_metadata()
        result = document.tobytes(garbage=3, deflate=True)
    except Exception:
        logger.exception("Masking a PDF failed")
        return None
    finally:
        document.close()
    with pymupdf.open(stream=result, filetype="pdf") as check:
        text = "\n".join(page.get_text() for page in check)
    if len(text.strip()) < 50:
        return None  # scanned PDF: the personal details are in the image, so they cannot be redacted as text
    if contains_personal(text, known):
        logger.warning("Masked PDF still contains personal details; falling back to masked text")
        return None
    return result


# ------------------------------------------------------------------ docx

def masked_docx(content: bytes, known: list[str] | None = None) -> bytes:
    """The Word CV with personal details replaced by [hidden] (body, tables, headers and footers); links,
    pictures and document properties removed. A changed paragraph keeps the style of its first run."""
    from io import BytesIO

    from docx import Document

    document = Document(BytesIO(content))
    paragraphs = []

    def collect(container):
        paragraphs.extend(container.paragraphs)
        for table in getattr(container, "tables", []):
            for row in table.rows:
                for cell in row.cells:
                    collect(cell)

    collect(document)
    for section in document.sections:
        for part in (section.header, section.footer, section.first_page_header, section.first_page_footer):
            collect(part)
    texts = [p.text for p in paragraphs]
    for paragraph, text, ranges in zip(paragraphs, texts, line_ranges(texts, known)):
        if not ranges:
            continue
        masked = text
        for start, end in reversed(ranges):
            masked = masked[:start] + HIDDEN + masked[end:]
        for hyperlink in paragraph._p.xpath(".//w:hyperlink"):
            hyperlink.getparent().remove(hyperlink)
        runs = paragraph.runs
        if runs:
            runs[0].text = masked
            for run in runs[1:]:
                run._r.getparent().remove(run._r)
        else:
            paragraph.add_run(masked)
    body = document.element.body
    for drawing in body.xpath(".//w:drawing") + body.xpath(".//w:pict"):
        drawing.getparent().remove(drawing)  # the photo (and other pictures)
    properties = document.core_properties
    properties.author = properties.last_modified_by = properties.comments = properties.title = ""
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()
