import hashlib
import html
import logging
import time
from urllib.parse import quote
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from backend import auth, config, database, form5_cv, hr_details, llm, masking, search, taxonomy, validation
from backend.auth import User
from backend.document_extraction import InvalidResumeError, extract_text, safe_filename
from backend.jobs import Worker
from backend.query_parser import ParsedQuery, parse_query
from backend.resume_service import (
    DuplicateResumeError,
    ingest_upload,
    remove_resume,
    renormalize_resume,
    stored_path,
)


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)
worker = Worker()


@asynccontextmanager
async def lifespan(_: FastAPI):
    database.initialize_database()
    auth.initialize()
    validation.recheck_all()
    if config.START_WORKER:
        worker.start()
    yield
    worker.stop()


app = FastAPI(title="Resume Search Prototype", lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


# ------------------------------------------------------------- sign-in

class LoginRequest(BaseModel):
    username: str
    password: str


@app.post("/api/auth/login")
def login(request: LoginRequest) -> dict:
    user = auth.authenticate(request.username, request.password)
    if not user:
        time.sleep(1)  # slows down password guessing
        raise HTTPException(status_code=401, detail="Wrong user name or password.")
    return {"token": auth.session_token(user), "user": user.public()}


@app.get("/api/auth/me")
def me(user: User = Depends(auth.current_user)) -> dict:
    return user.public()


class PasswordChange(BaseModel):
    current_password: str
    new_password: str


@app.post("/api/auth/password")
def change_password(request: PasswordChange, user: User = Depends(auth.current_user)) -> dict:
    if not auth.authenticate(user.username, request.current_password):
        raise HTTPException(status_code=400, detail="The current password is wrong.")
    try:
        auth.update_user(user.username, password=request.new_password)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {"changed": True}


class NewUser(BaseModel):
    username: str
    name: str = ""
    role: str = "viewer"
    password: str


class UserChange(BaseModel):
    name: str | None = None
    role: str | None = None
    active: bool | None = None
    password: str | None = None


@app.get("/api/users")
def get_users(_: User = Depends(auth.admin)) -> dict:
    return {"users": auth.list_users(), "roles": list(auth.ROLES)}


@app.post("/api/users", status_code=201)
def add_user(request: NewUser, _: User = Depends(auth.admin)) -> dict:
    try:
        return auth.create_user(request.username, request.name, request.role, request.password)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.patch("/api/users/{username}")
def change_user(username: str, request: UserChange, _: User = Depends(auth.admin)) -> dict:
    try:
        return auth.update_user(username, **request.model_dump(exclude_none=True))
    except KeyError as error:
        raise HTTPException(status_code=404, detail="User not found.") from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


# ---------------------------------------------------------------- status

@app.get("/api/status")
def get_status(_: User = Depends(auth.current_user)) -> dict:
    return {
        "llm": llm.status(),
        "embedding_model": config.EMBEDDING_MODEL,
        "resumes": database.status_counts(),
        "worker_processing": worker.current,
    }


@app.get("/api/taxonomy")
def get_taxonomy(_: User = Depends(auth.current_user)) -> dict:
    return {
        "sectors": taxonomy.sector_labels(),
        "functions": taxonomy.function_names(),
        "locations": taxonomy.location_names(),
        "degrees": taxonomy.degree_names(),
        "skills": taxonomy.skill_names(),
    }


# ----------------------------------------------------------- ingestion

@app.post("/api/resumes/ingest", status_code=201)
async def ingest_resume(file: UploadFile = File(...), category: str = Form("candidate"),
                        _: User = Depends(auth.editor)) -> dict:
    """category: "candidate" (potential candidate, default) or "employee" (PMC in-house employee)."""
    try:
        result = await ingest_upload(file, category)
    except InvalidResumeError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except DuplicateResumeError as error:
        raise HTTPException(
            status_code=409,
            detail={"message": str(error), "existing_resume": error.existing_resume},
        ) from error
    except Exception as error:
        raise HTTPException(status_code=500, detail="Resume ingestion failed.") from error
    worker.notify()
    return result


@app.post("/api/resumes/ingest-batch")
async def ingest_resume_batch(files: list[UploadFile] = File(...), category: str = Form("candidate"),
                              _: User = Depends(auth.editor)) -> dict:
    if category not in database.CATEGORIES:
        raise HTTPException(status_code=400, detail=f"Unknown category '{category}'.")
    results = []
    for upload in files:
        try:
            results.append(await ingest_upload(upload, category))
        except DuplicateResumeError as error:
            results.append({"filename": upload.filename, "status": "duplicate", "existing_resume": error.existing_resume})
        except InvalidResumeError as error:
            results.append({"filename": upload.filename, "status": "rejected", "error": str(error)})
        except Exception as error:
            results.append({"filename": upload.filename, "status": "failed", "error": str(error)})
    worker.notify()
    return {"results": results}


@app.get("/api/resumes")
def get_resumes(_: User = Depends(auth.current_user)) -> dict:
    return {"resumes": database.list_resumes()}


def _resume_and_path(resume_id: str):
    resume = database.get_resume(resume_id)
    if not resume:
        raise HTTPException(status_code=404, detail="Resume not found.")
    path = stored_path(resume_id, resume["filename"])
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Original file is missing.")
    return resume, path


def _known(resume_id: str) -> list[str]:
    profile = database.get_profile(resume_id) or {}
    return [profile.get("email"), profile.get("phone")]


def _masked_pdf(resume_id: str, path) -> bytes | None:
    """The masked PDF, cached in data/masked (rebuilt when the masking rules or the contact details change)."""
    known = _known(resume_id)
    key = hashlib.sha1("|".join([masking.MASK_VERSION] + [k or "" for k in known]).encode()).hexdigest()[:10]
    cache = database.DATA_DIR_MASKED / f"{resume_id}-{key}.pdf"
    failed = cache.with_suffix(".none")
    if cache.is_file():
        return cache.read_bytes()
    if failed.is_file():
        return None
    result = masking.masked_pdf(path.read_bytes(), known)
    database.DATA_DIR_MASKED.mkdir(parents=True, exist_ok=True)
    for old in database.DATA_DIR_MASKED.glob(f"{resume_id}-*"):
        old.unlink(missing_ok=True)
    if result is None:
        failed.write_bytes(b"")
    else:
        cache.write_bytes(result)
    return result


def _download_name(filename: str, masked: bool, suffix: str | None = None) -> str:
    stem, dot, extension = filename.rpartition(".")
    extension = suffix or extension
    return f"{stem} (masked).{extension}" if masked else f"{stem}.{extension}"


def _text_page(title: str, text: str, note: str, download: str) -> HTMLResponse:
    name = html.escape(title)
    return HTMLResponse(f"""<!doctype html><html><head><meta charset="utf-8"><title>{name}</title>
<meta name="viewport" content="width=device-width, initial-scale=1"><style>
body{{font-family:Calibri,Carlito,Arial,sans-serif;color:#262626;background:#fff;margin:0}}
header{{border-bottom:3px solid #DE5C13;padding:14px 24px;display:flex;gap:16px;align-items:center;flex-wrap:wrap}}
h1{{font-size:18px;margin:0;flex:1}} a{{color:#fff;background:#DE5C13;padding:8px 14px;border-radius:8px;
text-decoration:none}} pre{{white-space:pre-wrap;font:15px/1.5 Calibri,Carlito,Arial,sans-serif;max-width:900px;
margin:24px auto;padding:0 24px}} .note{{color:#595959;font-size:13px;max-width:900px;margin:12px auto 0;
padding:0 24px}}</style></head><body><header><h1>{name}</h1><a href="{html.escape(download)}">Download</a></header>
<div class="note">{note}</div><pre>{html.escape(text)}</pre></body></html>""",
                        headers={"Cache-Control": "no-store"})


@app.post("/api/resumes/{resume_id}/links")
def resume_links(resume_id: str, masked: bool = True, user: User = Depends(auth.current_user)) -> dict:
    """Signed links (valid 1 hour) to open or download one CV in a new browser tab. Viewers always get masked."""
    _resume_and_path(resume_id)
    token = auth.link_token(user, resume_id, masked)
    base = f"/api/resumes/{resume_id}"
    return {"masked": masked or not user.can_unmask, "view": f"{base}/view?t={token}",
            "download": f"{base}/file?download=1&t={token}",
            # the CV in PMC's Form 5: shown as PDF in the browser; downloaded only with these two
            "cv": f"{base}/cv?t={token}", "cv_pdf": f"{base}/cv?download=1&t={token}",
            "cv_docx": f"{base}/cv?format=docx&download=1&t={token}",
            "standard_cv": f"{base}/cv?format=docx&download=1&t={token}"}


@app.get("/api/resumes/{resume_id}/file", response_model=None)
def get_resume_file(resume_id: str, download: bool = False,
                    masked: bool = Depends(auth.link_access)) -> FileResponse | Response:
    """The CV file (masked unless the link allows otherwise). Opens in the browser (PDF) unless ?download=1."""
    resume, path = _resume_and_path(resume_id)
    disposition = "attachment" if download else "inline"
    if not masked:
        return FileResponse(path, filename=resume["filename"], content_disposition_type=disposition,
                            headers={"Cache-Control": "no-store"})
    if path.suffix == ".pdf":
        content = _masked_pdf(resume_id, path)
        if content is not None:
            return _attachment(content, "application/pdf", _download_name(resume["filename"], True), disposition)
        text = masking.mask_text(resume["extracted_text"], _known(resume_id))
        return _attachment(text.encode("utf-8"), "text/plain; charset=utf-8",
                           _download_name(resume["filename"], True, "txt"), disposition)
    content = masking.masked_docx(path.read_bytes(), _known(resume_id))
    return _attachment(content, "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                       _download_name(resume["filename"], True), disposition)


def _attachment(content: bytes, media_type: str, filename: str, disposition: str) -> Response:
    quoted = quote(filename)
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quoted}", "Cache-Control": "no-store"})


@app.get("/api/resumes/{resume_id}/view", response_model=None)
def view_resume(resume_id: str, t: str = "", masked: bool = Depends(auth.link_access)) -> Response:
    """Open a CV in a browser tab. A PDF is shown as it is (masked: with personal details redacted). Browsers cannot
    show Word files, and a scanned PDF cannot be redacted reliably, so those are shown as their (masked) text."""
    resume, path = _resume_and_path(resume_id)
    download = f"file?download=1&t={quote(t)}" if t else "file?download=1"
    if path.suffix == ".pdf":
        content = path.read_bytes() if not masked else _masked_pdf(resume_id, path)
        if content is not None:
            return _attachment(content, "application/pdf", _download_name(resume["filename"], masked), "inline")
        note = ("Personal details are hidden. This CV is a scanned image, so its text is shown instead of the "
                "original pages.")
    else:
        content = path.read_bytes() if not masked else masking.masked_docx(path.read_bytes(), _known(resume_id))
        try:  # a Word file is shown as PDF when LibreOffice is installed
            key = "orig-" + hashlib.sha1(content).hexdigest()[:16]
            pdf = form5_cv.to_pdf(content, key)
            return _attachment(pdf, "application/pdf", _download_name(resume["filename"], masked, "pdf"), "inline")
        except Exception as error:
            logger.info("Word file shown as text (%s)", error)
        note = "Text of the Word file, as read by the system. Download it to see its layout."
        if masked:
            note += " Personal details are hidden."
    text = resume["extracted_text"] or ""
    if masked:
        text = masking.mask_text(text, _known(resume_id))
    return _text_page(_download_name(resume["filename"], masked), text, note, download)


def authorised_by() -> str:
    """Who signs the CVs as authorised representative: the admin setting, else the user "headhr", else Head HR."""
    saved = database.get_metadata("cv_authorised_by")
    if saved:
        return saved
    head = next((u for u in auth.list_users() if u["username"] == "headhr" and u["active"]), None)
    return head["name"] if head else "Head HR"


def _cv_fields(resume_id: str, masked: bool, position: str | None = None, with_photo: bool = True) -> dict:
    profile = database.get_profile(resume_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Candidate profile not found (it may still be processing).")
    resume, path = _resume_and_path(resume_id)
    return form5_cv.cv_fields(profile, resume["extracted_text"] or "", path, position=position, masked=masked,
                              authorised_by=authorised_by(), with_photo=with_photo)


@app.get("/api/resumes/{resume_id}/cv", response_model=None)
def get_form5_cv(resume_id: str, format: str = "pdf", download: bool = False, position: str = "",
                 masked: bool = Depends(auth.link_access)) -> Response:
    """The CV in PMC's Form 5. format=pdf (default) opens in the browser; download=1 saves it. format=docx: Word.
    position: the position being bid for (default: the one saved in CV details, else the current title)."""
    fields = _cv_fields(resume_id, masked, position[:200] or None)
    content = form5_cv.build_docx(fields)
    name = f"CV - {fields['position'] or 'Position'} - {fields['name']}{' (masked)' if masked else ''}"
    name = name.replace("/", "-").replace("\\", "-")
    if format == "docx":
        return _attachment(content, "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                           f"{name}.docx", "attachment")
    try:
        pdf = form5_cv.to_pdf(content, f"{resume_id}-{form5_cv.fields_key(fields)}")
    except form5_cv.PdfUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    return _attachment(pdf, "application/pdf", f"{name}.pdf", "attachment" if download else "inline")


@app.get("/api/resumes/{resume_id}/standard-cv", response_model=None)
def get_standard_cv(resume_id: str, masked: bool = Depends(auth.link_access)) -> Response:
    """The CV in PMC's Form 5, as Word (used for zips of several CVs)."""
    return get_form5_cv(resume_id, format="docx", download=True, position="", masked=masked)


@app.get("/api/resumes/{resume_id}/cv-fields")
def get_cv_fields(resume_id: str, masked: bool = True, user: User = Depends(auth.current_user)) -> dict:
    """What would go on the Form 5 CV (for the CV details form), and what HR has saved."""
    hide = masked or not user.can_unmask
    fields = _cv_fields(resume_id, hide, with_photo=False)
    fields.pop("photo", None)
    saved = dict(database.get_hr_details(resume_id).get("cv") or {})
    if saved.get("date_of_birth") and hide:
        saved["date_of_birth"] = masking.HIDDEN
    return {"fields": fields, "saved": saved}


class SettingsRequest(BaseModel):
    cv_authorised_by: str


@app.get("/api/settings")
def get_settings(_: User = Depends(auth.current_user)) -> dict:
    return {"cv_authorised_by": authorised_by()}


@app.put("/api/settings")
def put_settings(request: SettingsRequest, user: User = Depends(auth.admin)) -> dict:
    name = request.cv_authorised_by.strip()
    if not name or len(name) > 120:
        raise HTTPException(status_code=400, detail="Give the name of the authorised representative.")
    database.set_metadata("cv_authorised_by", name)
    logger.info("%s set the CV authorised representative", user.username)
    return {"cv_authorised_by": name}


@app.post("/api/resumes/{resume_id}/reprocess")
def reprocess_resume(resume_id: str, _: User = Depends(auth.editor)) -> dict:
    if not database.queue_resumes([resume_id]):
        raise HTTPException(status_code=404, detail="Resume not found.")
    worker.notify()
    return {"id": resume_id, "status": "queued"}


@app.post("/api/resumes/renormalize-all")
def renormalize_all(_: User = Depends(auth.admin)) -> dict:
    """Re-apply the current rules and taxonomy to saved AI output - seconds, no AI calls."""
    taxonomy.reload()
    rows = database.list_resumes(("indexed",))
    done = sum(renormalize_resume(row["id"]) for row in rows)
    return {"renormalized": done}


@app.post("/api/resumes/reprocess-all")
def reprocess_all(_: User = Depends(auth.admin)) -> dict:
    count = database.queue_resumes()
    worker.notify()
    return {"queued": count}


class DeleteRequest(BaseModel):
    ids: list[str] = []
    all: bool = False


@app.post("/api/resumes/delete")
def delete_resumes(request: DeleteRequest, _: User = Depends(auth.admin)) -> dict:
    """Delete the given resumes (or all). One being processed is discarded when its current step ends."""
    ids = [r["id"] for r in database.list_resumes()] if request.all else request.ids
    for resume_id in ids:
        remove_resume(resume_id)
    return {"deleted": len(ids)}


@app.delete("/api/resumes/{resume_id}", status_code=204)
def delete_resume(resume_id: str, _: User = Depends(auth.admin)) -> None:
    if not database.get_resume(resume_id):
        raise HTTPException(status_code=404, detail="Resume not found.")
    remove_resume(resume_id)


# ---------------------------------------------------------- candidates

def _shown(profile: dict, masked: bool, user: User) -> dict:
    profile.pop("raw_json", None)
    if not (masked or not user.can_unmask):
        return profile
    pmc = (profile.get("hr_details") or {}).get("pmc") or {}
    if pmc.get("pmc_email"):
        profile["hr_details"] = {**profile["hr_details"], "pmc": {**pmc, "pmc_email": masking.HIDDEN}}
    return masking.mask_profile(profile)


@app.get("/api/candidates/{resume_id}")
def get_candidate(resume_id: str, masked: bool = True, user: User = Depends(auth.current_user)) -> dict:
    """The profile; contact details hidden unless masked=false and the user's role allows it."""
    profile = database.get_profile(resume_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Candidate profile not found (it may still be processing).")
    return _shown(profile, masked, user)


@app.patch("/api/candidates/{resume_id}")
def patch_candidate(resume_id: str, fields: dict[str, Any], masked: bool = True,
                    user: User = Depends(auth.editor)) -> dict:
    """Remarks/corrections; also "category" ("candidate" or "employee")."""
    try:
        if "category" in fields:
            database.set_category(resume_id, fields.pop("category"))
        profile = database.update_profile_fields(resume_id, fields) if fields else database.get_profile(resume_id)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if not profile:
        raise HTTPException(status_code=404, detail="Candidate profile not found.")
    return _shown(profile, masked, user)


class DetailsRequest(BaseModel):
    current: dict[str, Any] | None = None  # see hr_details.CURRENT_FIELDS; replaces what was there
    pmc: dict[str, Any] | None = None  # see hr_details.PMC_FIELDS; replaces what was there
    cv: dict[str, Any] | None = None  # see hr_details.CV_FIELDS; replaces what was there


class LeftPmcRequest(BaseModel):
    left_on: str
    notes: str | None = None


def _details_or_404(resume_id: str) -> dict:
    if not database.get_resume(resume_id):
        raise HTTPException(status_code=404, detail="Resume not found.")
    return database.get_hr_details(resume_id)


@app.get("/api/resumes/{resume_id}/details")
def get_details(resume_id: str, masked: bool = True, user: User = Depends(auth.current_user)) -> dict:
    """What HR has typed in for this CV (works before the CV has been read)."""
    details = _details_or_404(resume_id)
    pmc = details.get("pmc") or {}
    if pmc.get("pmc_email") and (masked or not user.can_unmask):
        details["pmc"] = {**pmc, "pmc_email": masking.HIDDEN}
    return {"details": details, "category": database.get_resume(resume_id)["category"]}


@app.put("/api/resumes/{resume_id}/details")
def put_details(resume_id: str, request: DetailsRequest, user: User = Depends(auth.editor)) -> dict:
    """Add or correct details HR wants stated explicitly. They win over what was read from the CV and survive
    "Read again"."""
    details = _details_or_404(resume_id)
    try:
        for kind in ("current", "pmc", "cv"):
            values = getattr(request, kind)
            if values is not None:
                for secret_kind, secret in (("pmc", "pmc_email"), ("cv", "date_of_birth")):
                    if kind == secret_kind and values.get(secret) == masking.HIDDEN:  # unchanged, was shown masked
                        values = {**values, secret: (details.get(kind) or {}).get(secret)}
                details = hr_details.merge(details, kind, values)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    database.set_hr_details(resume_id, details)
    logger.info("%s updated HR details of %s", user.username, resume_id)
    return {"details": details}


@app.post("/api/resumes/{resume_id}/joined-pmc")
def joined_pmc(resume_id: str, values: dict[str, Any], user: User = Depends(auth.editor)) -> dict:
    """The person is (now) a PMC employee: moves the CV to the internal pool and records the PMC job
    (designation and joining date required). Their PMC job becomes the current job."""
    details = _details_or_404(resume_id)
    if values.get("pmc_email") == masking.HIDDEN:
        values = {**values, "pmc_email": (details.get("pmc") or {}).get("pmc_email")}
    try:
        details = hr_details.joined_pmc(details, values)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    database.set_hr_details(resume_id, details, category="employee")
    logger.info("%s recorded %s as a PMC employee", user.username, resume_id)
    return {"details": details, "category": "employee"}


@app.post("/api/resumes/{resume_id}/left-pmc")
def left_pmc(resume_id: str, request: LeftPmcRequest, user: User = Depends(auth.editor)) -> dict:
    """The person has left PMC: moves the CV to the external pool; the PMC job ends on left_on."""
    details = _details_or_404(resume_id)
    try:
        details = hr_details.left_pmc(details, request.left_on, request.notes)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    database.set_hr_details(resume_id, details, category="candidate")
    logger.info("%s recorded that %s left PMC", user.username, resume_id)
    return {"details": details, "category": "candidate"}


# -------------------------------------------------------------- search

@app.post("/api/search/parse")
async def parse_search(query: str = Form(""), use_llm: bool = Form(True), jd_file: UploadFile | None = File(None),
                       _: User = Depends(auth.current_user)) -> dict:
    """Interpret a query and/or uploaded JD into editable filters."""
    text = query.strip()
    if jd_file is not None and jd_file.filename:
        try:
            filename = safe_filename(jd_file.filename)
            jd_text = await run_in_threadpool(extract_text, filename, await jd_file.read())
        except InvalidResumeError as error:
            raise HTTPException(status_code=400, detail=f"JD file: {error}") from error
        text = f"{text}\n\n{jd_text}".strip()
    if not text:
        raise HTTPException(status_code=400, detail="Enter a query or upload a JD.")
    parsed = await run_in_threadpool(parse_query, text, use_llm)
    return parsed.model_dump()


class SearchRequest(BaseModel):
    query: str | None = None
    parsed: ParsedQuery | None = None
    use_llm: bool = True
    top_k: int = 20
    include_weak: bool = False
    masked: bool = True


@app.post("/api/search")
def run_search(request: SearchRequest, user: User = Depends(auth.current_user)) -> dict:
    """Search with already-interpreted (possibly HR-edited) filters, or parse `query` first."""
    if request.parsed is None:
        if not (request.query or "").strip():
            raise HTTPException(status_code=400, detail="Provide a query or parsed filters.")
        parsed = parse_query(request.query, request.use_llm)
    else:
        parsed = request.parsed
    result = search.search(parsed, top_k=max(1, min(request.top_k, 500)), include_weak=request.include_weak)
    masked = request.masked or not user.can_unmask
    for item in result["results"]:
        if masked:
            item["candidate"] = masking.mask_profile(item["candidate"])
            item["snippet"] = masking.mask_text(item.get("snippet"))
            item["cv_line"] = masking.mask_text(item.get("cv_line")) if item.get("cv_line") else item.get("cv_line")
    result["masked"] = masked
    return result


@app.get("/api/filters")
def get_filter_options(category: str | None = None, _: User = Depends(auth.current_user)) -> dict:
    """Filter-panel values found in the CV pool, with counts (category: employee / candidate / all)."""
    return search.filter_options(category if category in database.CATEGORIES else None)


class ExplainRequest(BaseModel):
    resume_id: str
    query_text: str


@app.post("/api/search/explain")
def explain_candidate(request: ExplainRequest, _: User = Depends(auth.current_user)) -> dict:
    try:
        return search.explain(request.resume_id, request.query_text)
    except KeyError as error:
        raise HTTPException(status_code=404, detail="Candidate profile not found.") from error
    except llm.LLMUnavailableError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
