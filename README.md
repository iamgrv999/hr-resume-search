# Resume Search Prototype

Local, zero-cost resume search for HR. Upload resumes (PDF/DOCX, including scanned PDFs); the system extracts
the screening criteria and lets HR search with plain English or a JD, returning ranked candidates with the
reasons each was selected.

FastAPI + Streamlit, SQLite (profiles + FTS5 keyword index), ChromaDB (semantic index), RapidOCR (scanned
PDFs) and `BAAI/bge-small-en-v1.5` embeddings all run on this machine. The AI that reads CVs and queries is
**Google Gemini** (`gemini-3.5-flash-lite`, paid API key, `LLM_PROVIDER=gemini`) or a small local LLM through
[Ollama](https://ollama.com) (`LLM_PROVIDER=ollama`, or `LLM_FALLBACK=ollama` as a backup when Gemini fails).
Before CV text is sent to Gemini, email, phone, address, date of birth and ID numbers are hidden
(`LLM_MASK_PERSONAL=1`). Without any AI everything still works with rule-based extraction.

## Sign-in, sections and privacy

- **Landing page and sign-in.** Every page and API call needs a signed-in user. Three roles:
  **Admin** (everything, including the Users tab and deleting CVs), **HR** (search, upload, correct profiles;
  may switch on contact details) and **Viewer** (search and read only; always masked).
  Default users (`gourav`, `admin`) come from `DEFAULT_USERS` and `GOURAV_PASSWORD` / `ADMIN_PASSWORD` in `.env`, applied on every start (see `.env.example`); add others in the
  **Users** tab or with `python -m backend.cli user <name> --role hr`. Refreshing the page keeps you signed in; you are signed out after `IDLE_MINUTES` (default 30) without activity.
- **Two pools, one Candidates page.** Every CV is in the *Internal pool* (PMC employees) or the *External pool*.
  The Candidates page has a **Show** switch (*Everyone* by default, *Internal pool*, *External pool*) that scopes the
  search, the no-query list and the filter counts. Search in plain English or upload a JD, or just filter; with no
  search everyone is listed. Results show as **Cards** (each with Open CV, Download and PMC format buttons, the match
  score and the reasons) or as a **Table** (name, pool, current role, company, experience, location, qualification,
  match, status), sortable, with **pagination** (10 / 25 / 50 / 100 per page).
- **Actions.** Tick people on cards or in the table (ticks are kept across pages, views and searches) and use
  **Actions**: view / edit the profile, open / download the CV or the PMC format (one person; several as a zip),
  **Export to Excel** (HR's 9 criteria side by side), and for HR / admin move to the internal / external pool, read
  again, and delete (admin). **＋ Add CVs** (HR / admin) uploads to either pool; a progress bar shows while CVs are
  read, and CVs that could not be read are listed with Read again / Delete. CVs already on disk can be moved in bulk:
  `python -m backend.cli set-section data/samples employee`.
- **PMC details and HR's own details** (`backend/hr_details.py`). Kept on the CV record, so they survive
  *Read again* and can be added before a CV has been read; they always win over what was read from the CV.
  **Joined PMC** (Actions) moves a person to the internal pool with a form: designation and date of joining
  (required), department, role on current project, work location, employee ID, PMC email (masked like other contact
  details), total experience now and notes. The PMC job becomes the current job and the top row of the employment
  record. **Left PMC** moves them to the external pool with the last working day (or "never worked at PMC" for a
  wrong pool). CVs in the internal pool without PMC details show **Needs PMC details**, and the page lists them with
  an *Add PMC details* button; right after an upload to the internal pool HR is asked for them. **Add / correct
  details** (any CV, also right after an upload) states the current title, company, joining date, role, location,
  total experience and notes explicitly. API: `GET/PUT /api/resumes/{id}/details`, `POST /api/resumes/{id}/joined-pmc`,
  `POST /api/resumes/{id}/left-pmc`.
- **Filter panel** (always visible, works with or without a search): sector, location, area of expertise, role,
  job title, total experience range, education, team leading, and (HR) profile check. Each option shows how many
  CVs have it. A typed query's location, education and experience land in the panel, so there is one place to
  change them. With no query, the section lists everyone who passes the filters, most experienced first.
- **Masking** (`backend/masking.py`). Email, phone, LinkedIn/social links, postal address, date of birth,
  parents'/spouse's names, marital status, ID numbers (Aadhaar, PAN, passport) and the photo are hidden on screen,
  in **Open CV**, in **Download**, in the Excel export and in the PMC-format CV. PDFs are redacted (the text is
  removed, not covered; links and metadata stripped) and checked afterwards; a scanned PDF, which cannot be
  redacted reliably, is shown as its masked text instead. Masking is on for everyone by default; Admin and HR can
  switch on **Show contact details** when they need to contact someone. CV links carry a signed token that expires
  after an hour and fixes the masking choice.
- **CVs in PMC's Form 5** (`backend/form5_cv.py`). **Open CV** shows any CV in the Form 5 layout used in bids, as a
  PDF in a new browser tab (nothing is downloaded); **Download** saves it as PDF or Word, or saves the original file;
  **Original CV** opens the CV as uploaded (Word files are shown as PDF too). The form: title *CV - Position - Name*,
  photo, name, position, date of birth, education, employment record (from / to / company / position held), brief
  profile, countries of work experience, languages, the project blocks, the certification and the signatures, with
  the **authorised representative** set by an admin in the Users tab (default: the name of the user `headhr`).
  The **position** is typed in Actions when opening the CV (the post being bid for), else the one saved in
  **CV details**, else the current title. **CV details** (Actions) lets HR set the position, date of birth,
  languages, countries, brief profile and the project list; until then they are taken from the CV text and file
  when the CV is made (no re-reading needed). PMC details and HR's corrections apply (the PMC job is the first row).
  Masked: date of birth and photo are withheld. The PDF needs **LibreOffice** (free; `winget install
  TheDocumentFoundation.LibreOffice`, or `SOFFICE_PATH`); without it the Word file still works. If HR's template
  is saved as `data/templates/form5_cv.docx`, its page set-up and styles are used.

## How it works

**Ingestion** (`backend/resume_service.py`, `backend/jobs.py`)
1. Text extraction: PDF text layer in natural reading order (two-column layouts stay readable), OCR for pages
   without text, DOCX body + tables + headers/footers + text boxes. Re-processing re-reads the original file.
2. The resume is queued; a background worker extracts the profile:
   - rules: email, phone, date ranges (incl. DD/MM/YYYY), degrees, city, team-size phrases;
   - local LLM (if available): jobs (with role family and internship flag), education, expertise, skills, summary
     as schema-constrained JSON. All work-history text is sent; personal details are not;
   - taxonomy normalisation: every job gets an **employer sector** (EY → Consulting), a **client domain**
     (Ministry of Tribal Affairs → Social Welfare, Tribal, Women & Child) and a **function**. Total experience is
     computed from merged date ranges, excluding internships, and cross-checked with the resume's own "N years".
3. **Validation** (`backend/validation.py`): the profile is checked against the resume text - employers/titles
   must appear in it, schools are not employers, no missed jobs, plausible dates and experience, real city,
   sensible name. Bad entries are dropped; missed jobs trigger one targeted AI re-read of the work history; the
   profile is then re-validated and saved with a quality score and ✅ Verified / ⚠️ Needs review status.
   If the AI was unavailable, the profile is marked 🔄 and retried automatically once the AI is back.
4. Stored in SQLite (`candidate_profiles`, `experiences`, `resume_fts`) and Chroma (section-aware chunks).

The 9 screening criteria map to: total experience · relevant experience (computed per query from the jobs that
match the asked function + sector) · graduation · post-graduation (+ CA/CS/CFA…) · areas of expertise · location ·
sector division · team leading (with evidence) · remarks (HR-editable; survives re-processing).

**Search** (`backend/query_parser.py`, `backend/search.py`)
1. The query/JD is interpreted into filters: functions, sectors/client domains, experience bounds, location,
   degrees, team lead. Skills named in a query (`data/taxonomy/skills.yaml`) become **Must include** terms:
   "java developer" only returns resumes containing Java (or Core Java, J2EE… - never JavaScript).
   "without X" becomes an **Exclude** term. Generic words ("developer", "expert") are ignored.
2. HR sees the interpretation as editable filters: Must include / Exclude, function and sector (each can be
   marked *required*), experience, location, qualification. The local LLM only adds search keywords and
   **suggestions** HR can tick - it never changes a filter by itself.
3. Hard filters → keyword search (BM25 over taxonomy-expanded terms) + semantic similarity calibrated per
   query → structured score (function, sector, relevant years, preferred skills). Function/sector are boosts;
   a clearly relevant resume is kept even if its job tags are wrong.
4. Each result lists ✅/❌/⚠️ reasons built from evidence - including the resume line where each must-have
   term was found - and flags unverified profiles. "Explain with AI" asks the local LLM for a fit summary.

## Server deployment

For a Docker deployment on a Linux server (HR testing), see [DEPLOY.md](DEPLOY.md).

## Setup on a new machine (Windows PowerShell)

Needs Python 3.12 (`winget install Python.Python.3.12`) and Git. About 2 GB of disk for the Python packages.

```powershell
git clone https://github.com/gourav-pmc/resume-search-prototype.git
cd resume-search-prototype
python -m venv .venv            # Python 3.12; check with: python --version
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
Copy-Item .env.example .env
```

AI: put a Gemini API key in `.env` (`GEMINI_API_KEY=...`, from https://aistudio.google.com/apikey; a few seconds
and well under ₹1 per resume). Or, instead or as a fallback, the local LLM (free, runs on CPU; about 1–2 min per
resume on a laptop without a GPU; set `LLM_PROVIDER=ollama` or `LLM_FALLBACK=ollama`):

```powershell
winget install Ollama.Ollama
ollama pull qwen2.5:3b-instruct
```

The embedding model (~130 MB) and the OCR models download automatically on first use.

## Run

Easiest: double-click `Start-Resume-Search.bat` (starts both parts and opens the browser). Or by hand:

```powershell
# terminal 1 - API + background worker on port 8001 (must match BACKEND_BASE_URL in .env)
python -m uvicorn backend.main:app --port 8001
# terminal 2 - UI at http://localhost:8501
streamlit run frontend/app.py
```

A fresh clone has the sample CVs in `data/samples/` but an empty database and search index (those, and the
uploaded copies in `data/resumes/`, stay on the machine that built them). Load the samples once:
`python -m backend.cli ingest data/samples` (add `--no-llm` if no AI is set up).

## Bulk load and command line

Sample resumes are in `data/samples/` (add your own there too), then:

```powershell
python -m backend.cli ingest data/samples          # with the AI (Gemini, or Ollama) when available
python -m backend.cli ingest data/samples --no-llm # rules only, a few seconds per resume
python -m backend.cli search "HR candidates with consumer sector experience, 8+ years"
python -m backend.cli reprocess                    # re-extract everything (e.g. after changing model or taxonomy)
python -m backend.cli evaluate data/eval_queries.yaml --profiles data/eval_profiles.yaml  # search + extraction quality
python -m backend.cli status
```

If the API is running, the CLI only queues files and leaves processing to the API worker (one AI job at a time is
fastest); use `--force` to process from the CLI anyway. In the UI, "Re-process all" does the same as `reprocess`.

## Tuning

- **Taxonomy** — `data/taxonomy/*.yaml`: sectors → client domains → keywords/organisations, functions (role families), skills (tools with aliases), degrees, cities by state.
  Add your own sector divisions, client names and role words; run `python -m backend.cli reprocess` afterwards.
- **Model** — set `OLLAMA_MODEL` in `.env`; compare models with `evaluate` (labelled queries in `data/eval_queries.yaml`, field checks in `data/eval_profiles.yaml`; both are set up for the CVs in `data/samples/`).
- **Scoring weights** — `WEIGHTS` in `backend/search.py`.

## API

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/resumes/ingest`, `/api/resumes/ingest-batch` | upload (field `file` / repeated `files`); returns `queued` |
| GET | `/api/resumes` | all resumes with processing status |
| POST | `/api/auth/login` | `{username, password}` → `{token, user}`; send `Authorization: Bearer <token>` on every call |
| GET / POST / PATCH | `/api/users`, `/api/users/{name}` | users (admin only) |
| POST | `/api/resumes/{id}/links?masked=` | signed 1-hour links for view / download / PMC-format CV |
| GET | `/api/resumes/{id}/view` | open the CV in the browser (PDF as is or redacted; DOCX/scanned as text) |
| GET | `/api/resumes/{id}/file` | the file, masked unless `masked=false` and the role allows (`?download=1` to download) |
| GET | `/api/resumes/{id}/standard-cv` | the CV in PMC's standard format (Word), masked by default |
| GET | `/api/filters?category=` | filter-panel values found in the pool, with counts |
| POST | `/api/resumes/{id}/reprocess`, `/api/resumes/reprocess-all` | re-extract |
| DELETE | `/api/resumes/{id}` | remove a resume everywhere |
| GET / PATCH | `/api/candidates/{id}` | profile (masked unless `?masked=false`); PATCH remarks and corrections |
| POST | `/api/search/parse` | query text and/or `jd_file` → editable filters |
| POST | `/api/search` | `{query}` or `{parsed}` → ranked results with reasons |
| POST | `/api/search/explain` | LLM fit summary for one candidate |
| GET | `/api/status`, `/api/taxonomy` | health of LLM/queue; filter options |

**Internal and external.** Each CV is an external candidate (`category` "candidate", default) or an internal
resource (`"employee"`, PMC staff): chosen when uploading (`category` form field; `--category employee` in the
CLI), changeable on the profile (`PATCH /api/candidates/{id}` with `{"category": "employee"}`). Search with
`"category"` in the filters.

**Review flags.** Only problems that suggest wrong data (missed jobs, an employer that is not in the CV, a wrong
name or city…) put a profile in "Needs review". Experience-year gaps (the CV's own "N years" vs its job dates)
are shown as information only, because many CVs are months or years out of date.

Duplicates are detected by SHA-256; a resume whose processing failed can simply be uploaded again.

## Tests

```powershell
python -m unittest discover -s tests -v
```
