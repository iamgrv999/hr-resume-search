import json
import logging
import sqlite3
import time
from hashlib import sha256
from uuid import uuid4

from fastapi import UploadFile
from starlette.concurrency import run_in_threadpool

from backend import database, indexing, llm
from backend.document_extraction import InvalidResumeError, extract_document, safe_filename
from backend.profile_extraction import build_profile, extract_profile
from backend.validation import validate_and_repair


logger = logging.getLogger(__name__)


class DuplicateResumeError(ValueError):
    def __init__(self, existing_resume: dict):
        self.existing_resume = existing_resume
        super().__init__("This resume has already been uploaded.")


async def ingest_upload(upload: UploadFile, category: str = "candidate") -> dict:
    filename = safe_filename(upload.filename)
    content = await upload.read()
    return await run_in_threadpool(ingest_content, filename, content, category)


def stored_path(resume_id: str, filename: str):
    return database.RESUMES_PATH / f"{resume_id}{filename[filename.rfind('.'):].lower()}"


def ingest_content(filename: str, content: bytes, category: str = "candidate") -> dict:
    """Validate, extract text (with OCR if needed) and queue the resume for profile extraction.

    category: "candidate" (potential candidate) or "employee" (PMC in-house employee)."""
    if not content:
        raise InvalidResumeError("The uploaded file is empty.")
    if category not in database.CATEGORIES:
        raise InvalidResumeError(f"Unknown category '{category}'.")

    file_hash = sha256(content).hexdigest()
    existing_resume = database.get_resume_by_hash(file_hash)
    if existing_resume:
        if existing_resume["status"] != "failed":
            raise DuplicateResumeError(existing_resume)
        remove_resume(existing_resume["id"])  # a failed upload may be retried

    document = extract_document(filename, content)
    resume_id = str(uuid4())
    uploaded_at = database.now_iso()
    original_path = stored_path(resume_id, filename)
    original_path.write_bytes(content)

    try:
        database.insert_resume(
            resume_id=resume_id,
            filename=filename,
            file_hash=file_hash,
            extracted_text=document.text,
            status="queued",
            uploaded_at=uploaded_at,
            ocr_used=document.ocr_used,
            category=category,
        )
    except sqlite3.IntegrityError as error:
        original_path.unlink(missing_ok=True)
        existing_resume = database.get_resume_by_hash(file_hash)
        if existing_resume:
            raise DuplicateResumeError(existing_resume) from error
        raise
    except Exception:
        original_path.unlink(missing_ok=True)
        raise

    return {
        "id": resume_id,
        "filename": filename,
        "sha256": file_hash,
        "status": "queued",
        "ocr_used": document.ocr_used,
        "uploaded_at": uploaded_at,
        "category": category,
    }


def process_resume(resume: dict, use_llm: bool = True) -> None:
    """Worker step: structured extraction + keyword and vector indexing. Marks the resume indexed/failed."""
    resume_id = resume["id"]
    started = time.monotonic()
    try:
        database.set_stage(resume_id, "reading file")
        resume = {**resume, "extracted_text": _fresh_text(resume)}
        ai = use_llm and llm.is_available()
        database.set_stage(resume_id, "AI extraction" if ai else "rule extraction")
        profile, experiences, fts = extract_profile(resume["extracted_text"], use_llm=use_llm,
                                                    filename=resume["filename"])
        if not database.get_resume(resume_id):
            return  # deleted while the LLM was running
        database.set_stage(resume_id, "validating")
        profile, experiences, fts = validate_and_repair(resume["extracted_text"], profile, experiences, fts,
                                                        use_llm=ai, filename=resume["filename"])
        if not database.get_resume(resume_id):
            return
        database.set_stage(resume_id, "indexing")
        database.save_profile(resume_id, profile, experiences, fts)
        saved = database.get_profile(resume_id) or profile
        indexing.index_resume(
            resume_id,
            resume["filename"],
            resume.get("sha256", ""),
            resume["extracted_text"],
            indexing.profile_summary_text(saved, experiences),
        )
    except Exception as error:
        logger.exception("Processing failed for %s", resume["filename"])
        try:
            indexing.delete_resume_vectors(resume_id)
        except Exception:
            logger.exception("Could not clean up vectors for %s", resume_id)
        database.update_resume_status(resume_id, "failed", f"{type(error).__name__}: {error}"[:500],
                                      round(time.monotonic() - started, 1))
        return
    if not database.get_resume(resume_id):  # deleted while indexing: drop what was just written
        indexing.delete_resume_vectors(resume_id)
        database.delete_resume(resume_id)
        return
    database.update_resume_status(resume_id, "indexed", processing_seconds=round(time.monotonic() - started, 1))


def renormalize_resume(resume_id: str) -> bool:
    """Rebuild a profile from its stored text and saved AI output with the current rules and taxonomy.

    No new LLM call, so it takes a second: use it after editing data/taxonomy/*.yaml or improving the rules.
    Returns False when there is nothing to rebuild from.
    """
    resume = database.get_resume(resume_id)
    previous = database.get_profile(resume_id)
    if not resume or not previous:
        return False
    text = resume["extracted_text"]
    llm_data = json.loads(previous.get("raw_json") or "null")
    method = previous.get("extraction_method") or "rules"
    profile, experiences, fts = build_profile(text, llm_data, method, filename=resume["filename"])
    profile["raw_json"] = previous.get("raw_json")
    profile, experiences, fts = validate_and_repair(text, profile, experiences, fts, use_llm=False,
                                                    filename=resume["filename"])
    database.save_profile(resume_id, profile, experiences, fts)
    saved = database.get_profile(resume_id) or profile
    indexing.index_resume(resume_id, resume["filename"], resume["sha256"], text,
                          indexing.profile_summary_text(saved, experiences))
    return True


def _fresh_text(resume: dict) -> str:
    """Re-read the original file so improvements to text extraction apply when a resume is re-processed."""
    path = stored_path(resume["id"], resume["filename"])
    if not path.is_file():
        return resume["extracted_text"]
    try:
        document = extract_document(resume["filename"], path.read_bytes())
    except InvalidResumeError:
        return resume["extracted_text"]
    if document.text != resume["extracted_text"]:
        database.update_extracted_text(resume["id"], document.text, document.ocr_used)
        from backend.search import forget_text  # local import: search depends on this module's siblings

        forget_text(resume["id"])
    return document.text


def remove_resume(resume_id: str) -> None:
    resume = database.get_resume(resume_id)
    if not resume:
        return
    try:
        indexing.delete_resume_vectors(resume_id)
    except Exception:
        logger.exception("Could not delete vectors for %s", resume_id)
    stored_path(resume_id, resume["filename"]).unlink(missing_ok=True)
    for cached in database.DATA_DIR_MASKED.glob(f"{resume_id}-*"):
        cached.unlink(missing_ok=True)
    database.delete_resume(resume_id)
