import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

from backend import hr_details as hr
from backend.config import DATA_DIR


DATABASE_PATH = DATA_DIR / "resume_search.db"
RESUMES_PATH = DATA_DIR / "resumes"
CHROMA_PATH = DATA_DIR / "chroma"
DATA_DIR_MASKED = DATA_DIR / "masked"  # cached masked PDFs (personal details redacted)

PROFILE_JSON_FIELDS = (
    "education",
    "professional_qualifications",
    "expertise",
    "skills",
    "certifications",
    "sectors",
    "functions",
    "edited_fields",
    "validation",
)
# Fields HR may correct by hand. Corrections survive re-extraction.
EDITABLE_PROFILE_FIELDS = {
    "name",
    "email",
    "phone",
    "location",
    "total_exp_years",
    "current_title",
    "current_company",
    "graduation",
    "graduation_field",
    "post_graduation",
    "post_graduation_field",
    "expertise",
    "skills",
    "team_lead",
    "max_team_size",
    "remarks",
    "reviewed",
}
# Edits to these are bookkeeping, not corrections of extracted data.
NOT_CORRECTIONS = {"remarks", "reviewed"}
# Who a CV belongs to. Stored on the resume, so it survives re-processing.
CATEGORIES = ("candidate", "employee")  # potential candidate / PMC (in-house) employee


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _connection() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(DATABASE_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _add_missing_columns(connection: sqlite3.Connection, table: str, columns) -> None:
    """Lightweight migration: add columns introduced after a database was created."""
    existing = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
    for column, definition in columns:
        if column not in existing:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def initialize_database() -> None:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESUMES_PATH.mkdir(parents=True, exist_ok=True)
    CHROMA_PATH.mkdir(parents=True, exist_ok=True)
    with _connection() as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS app_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS resumes (
                id TEXT PRIMARY KEY,
                filename TEXT NOT NULL,
                sha256 TEXT NOT NULL UNIQUE,
                extracted_text TEXT NOT NULL,
                status TEXT NOT NULL,
                uploaded_at TEXT NOT NULL
            )
            """
        )
        _add_missing_columns(connection, "resumes", (
            ("ocr_used", "INTEGER NOT NULL DEFAULT 0"),
            ("error", "TEXT"),
            ("updated_at", "TEXT"),
            ("stage", "TEXT"),
            ("started_at", "TEXT"),
            ("processing_seconds", "REAL"),
            ("ai_retries", "INTEGER NOT NULL DEFAULT 0"),
            ("category", "TEXT NOT NULL DEFAULT 'candidate'"),
            ("hr_details", "TEXT NOT NULL DEFAULT '{}'"),  # typed in by HR; see backend/hr_details.py
        ))
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS candidate_profiles (
                resume_id TEXT PRIMARY KEY REFERENCES resumes(id) ON DELETE CASCADE,
                name TEXT,
                email TEXT,
                phone TEXT,
                location TEXT,
                total_exp_years REAL,
                current_title TEXT,
                current_company TEXT,
                graduation TEXT,
                graduation_field TEXT,
                post_graduation TEXT,
                post_graduation_field TEXT,
                education TEXT NOT NULL DEFAULT '[]',
                professional_qualifications TEXT NOT NULL DEFAULT '[]',
                expertise TEXT NOT NULL DEFAULT '[]',
                skills TEXT NOT NULL DEFAULT '[]',
                certifications TEXT NOT NULL DEFAULT '[]',
                sectors TEXT NOT NULL DEFAULT '[]',
                functions TEXT NOT NULL DEFAULT '[]',
                team_lead INTEGER NOT NULL DEFAULT 0,
                max_team_size INTEGER,
                team_lead_evidence TEXT,
                summary TEXT,
                remarks TEXT NOT NULL DEFAULT '',
                edited_fields TEXT NOT NULL DEFAULT '[]',
                extraction_method TEXT,
                raw_json TEXT,
                updated_at TEXT
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS experiences (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                resume_id TEXT NOT NULL REFERENCES resumes(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                company TEXT,
                title TEXT,
                start_ym TEXT,
                end_ym TEXT,
                months INTEGER,
                sector TEXT,
                subsector TEXT,
                sector_evidence TEXT,
                function TEXT,
                team_size INTEGER,
                description TEXT
            )
            """
        )
        _add_missing_columns(connection, "candidate_profiles", (
            ("stated_exp_years", "REAL"),
            ("internship_exp_years", "REAL"),
            ("exp_check", "TEXT"),
            ("needs_ai", "INTEGER NOT NULL DEFAULT 0"),
            ("quality_score", "INTEGER"),
            ("validation", "TEXT NOT NULL DEFAULT '[]'"),
            ("reviewed", "INTEGER NOT NULL DEFAULT 0"),
        ))
        _add_missing_columns(connection, "experiences", (
            ("domain", "TEXT"),
            ("is_internship", "INTEGER NOT NULL DEFAULT 0"),
        ))
        connection.execute("CREATE INDEX IF NOT EXISTS experiences_resume ON experiences(resume_id)")
        connection.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS resume_fts USING fts5(
                resume_id UNINDEXED, name, titles, companies, skills, body,
                tokenize = 'porter unicode61'
            )
            """
        )


# ---------------------------------------------------------------- resumes

def get_resume_by_hash(file_hash: str) -> dict | None:
    with _connection() as connection:
        row = connection.execute(
            "SELECT id, filename, sha256, status, uploaded_at FROM resumes WHERE sha256 = ?",
            (file_hash,),
        ).fetchone()
    return dict(row) if row else None


def get_resume(resume_id: str) -> dict | None:
    with _connection() as connection:
        row = connection.execute("SELECT * FROM resumes WHERE id = ?", (resume_id,)).fetchone()
    return dict(row) if row else None


def insert_resume(
    resume_id: str,
    filename: str,
    file_hash: str,
    extracted_text: str,
    status: str,
    uploaded_at: str,
    ocr_used: bool = False,
    category: str = "candidate",
) -> None:
    with _connection() as connection:
        connection.execute(
            """
            INSERT INTO resumes (id, filename, sha256, extracted_text, status, uploaded_at, ocr_used, updated_at,
                                 category)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (resume_id, filename, file_hash, extracted_text, status, uploaded_at, int(ocr_used), uploaded_at,
             category),
        )


def get_hr_details(resume_id: str) -> dict:
    with _connection() as connection:
        row = connection.execute("SELECT hr_details FROM resumes WHERE id = ?", (resume_id,)).fetchone()
    return json.loads(row["hr_details"] or "{}") if row else {}


def set_hr_details(resume_id: str, details: dict, category: str | None = None) -> bool:
    """Store HR's details (and optionally the pool) for one CV."""
    if category is not None and category not in CATEGORIES:
        raise ValueError(f"Category must be one of: {', '.join(CATEGORIES)}")
    with _connection() as connection:
        if category is None:
            changed = connection.execute("UPDATE resumes SET hr_details = ?, updated_at = ? WHERE id = ?",
                                         (json.dumps(details), now_iso(), resume_id)).rowcount
        else:
            changed = connection.execute(
                "UPDATE resumes SET hr_details = ?, category = ?, updated_at = ? WHERE id = ?",
                (json.dumps(details), category, now_iso(), resume_id)).rowcount
    return changed > 0


def _with_hr_details(profile: dict) -> dict:
    details = profile.pop("hr_details_json", None)
    return hr.apply(profile, json.loads(details or "{}"), profile.get("category"))


def set_category(resume_id: str, category: str) -> bool:
    if category not in CATEGORIES:
        raise ValueError(f"Category must be one of: {', '.join(CATEGORIES)}")
    with _connection() as connection:
        return connection.execute("UPDATE resumes SET category = ? WHERE id = ?", (category, resume_id)).rowcount > 0


def update_resume_status(resume_id: str, status: str, error: str | None = None,
                         processing_seconds: float | None = None) -> None:
    with _connection() as connection:
        connection.execute(
            "UPDATE resumes SET status = ?, error = ?, stage = NULL, processing_seconds = ?, updated_at = ? WHERE id = ?",
            (status, error, processing_seconds, now_iso(), resume_id),
        )


def update_extracted_text(resume_id: str, text: str, ocr_used: bool) -> None:
    with _connection() as connection:
        connection.execute("UPDATE resumes SET extracted_text = ?, ocr_used = ? WHERE id = ?",
                           (text, int(ocr_used), resume_id))


def set_stage(resume_id: str, stage: str) -> None:
    """Human-readable step of a resume being processed, shown live in the UI."""
    with _connection() as connection:
        connection.execute("UPDATE resumes SET stage = ? WHERE id = ?", (stage, resume_id))


def delete_resume(resume_id: str) -> None:
    with _connection() as connection:
        _delete_profile_rows(connection, resume_id)
        connection.execute("DELETE FROM resumes WHERE id = ?", (resume_id,))


def list_resumes(statuses: tuple[str, ...] | None = None) -> list[dict]:
    query = (
        "SELECT r.id, r.filename, r.sha256, r.status, r.error, r.ocr_used, r.uploaded_at, r.updated_at, "
        "r.stage, r.started_at, r.processing_seconds, r.category, r.hr_details AS hr_details_json, "
        "p.name, p.current_title, p.current_company, p.total_exp_years, p.location, p.graduation, p.post_graduation, "
        "p.extraction_method, "
        "p.quality_score, p.validation, p.reviewed, p.needs_ai, p.exp_check "
        "FROM resumes r LEFT JOIN candidate_profiles p ON p.resume_id = r.id"
    )
    params: tuple = ()
    if statuses:
        query += f" WHERE r.status IN ({','.join('?' * len(statuses))})"
        params = statuses
    query += " ORDER BY r.uploaded_at DESC"
    with _connection() as connection:
        rows = [dict(row) for row in connection.execute(query, params).fetchall()]
    for row in rows:
        row["validation"] = json.loads(row["validation"]) if row.get("validation") else []
        _with_hr_details(row)
        row.pop("experiences", None)
        (row["hr_details"].get("pmc") or {}).pop("pmc_email", None)  # not needed in the list
    return rows


def needs_ai_retry() -> list[str]:
    """Indexed resumes extracted without the LLM that have not been retried yet."""
    with _connection() as connection:
        rows = connection.execute(
            "SELECT r.id FROM resumes r JOIN candidate_profiles p ON p.resume_id = r.id "
            "WHERE r.status = 'indexed' AND p.needs_ai = 1 AND r.ai_retries < 1"
        ).fetchall()
        ids = [row["id"] for row in rows]
        if ids:
            marks = ",".join("?" * len(ids))
            connection.execute(
                f"UPDATE resumes SET status = 'queued', ai_retries = ai_retries + 1 WHERE id IN ({marks})", ids)
    return ids


def status_counts() -> dict[str, int]:
    with _connection() as connection:
        rows = connection.execute("SELECT status, COUNT(*) AS n FROM resumes GROUP BY status").fetchall()
    return {row["status"]: row["n"] for row in rows}


def claim_next_queued() -> dict | None:
    """Atomically move the oldest queued resume to 'processing' and return it."""
    with _connection() as connection:
        row = connection.execute(
            """
            UPDATE resumes SET status = 'processing', error = NULL, stage = 'starting', started_at = ?, updated_at = ?
            WHERE id = (SELECT id FROM resumes WHERE status = 'queued' ORDER BY uploaded_at LIMIT 1)
            RETURNING id, filename, sha256, extracted_text
            """,
            (now_iso(), now_iso()),
        ).fetchone()
    return dict(row) if row else None


def requeue_interrupted() -> int:
    with _connection() as connection:
        return connection.execute(
            "UPDATE resumes SET status = 'queued', stage = NULL WHERE status = 'processing'"
        ).rowcount


def queue_resumes(resume_ids: list[str] | None = None) -> int:
    """Re-queue resumes for extraction (all indexed/failed ones when no ids are given)."""
    with _connection() as connection:
        if resume_ids:
            marks = ",".join("?" * len(resume_ids))
            return connection.execute(
                f"UPDATE resumes SET status = 'queued', error = NULL, ai_retries = 0 WHERE id IN ({marks})", resume_ids
            ).rowcount
        return connection.execute(
            "UPDATE resumes SET status = 'queued', error = NULL, ai_retries = 0 WHERE status IN ('indexed', 'failed')"
        ).rowcount


# --------------------------------------------------------------- profiles

def _delete_profile_rows(connection: sqlite3.Connection, resume_id: str) -> None:
    connection.execute("DELETE FROM experiences WHERE resume_id = ?", (resume_id,))
    connection.execute("DELETE FROM resume_fts WHERE resume_id = ?", (resume_id,))
    connection.execute("DELETE FROM candidate_profiles WHERE resume_id = ?", (resume_id,))


def save_profile(resume_id: str, profile: dict, experiences: list[dict], fts: dict) -> None:
    """Replace the extracted profile, keeping HR remarks and hand-corrected fields."""
    with _connection() as connection:
        previous = connection.execute(
            "SELECT * FROM candidate_profiles WHERE resume_id = ?", (resume_id,)
        ).fetchone()
        profile = dict(profile)
        if previous:
            edited = json.loads(previous["edited_fields"] or "[]")
            for field in edited:
                profile[field] = _decode(field, previous[field])
            profile["remarks"] = previous["remarks"]
            profile["edited_fields"] = edited
            profile["reviewed"] = previous["reviewed"]
        _delete_profile_rows(connection, resume_id)

        profile["resume_id"] = resume_id
        profile["updated_at"] = now_iso()
        columns = list(profile)
        connection.execute(
            f"INSERT INTO candidate_profiles ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
            [_encode(column, profile[column]) for column in columns],
        )
        for position, experience in enumerate(experiences):
            connection.execute(
                """
                INSERT INTO experiences (resume_id, position, company, title, start_ym, end_ym, months,
                    sector, subsector, sector_evidence, domain, function, is_internship, team_size, description)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    resume_id,
                    position,
                    experience.get("company"),
                    experience.get("title"),
                    experience.get("start_ym"),
                    experience.get("end_ym"),
                    experience.get("months"),
                    experience.get("sector"),
                    experience.get("subsector"),
                    experience.get("sector_evidence"),
                    experience.get("domain"),
                    experience.get("function"),
                    int(bool(experience.get("is_internship"))),
                    experience.get("team_size"),
                    experience.get("description"),
                ),
            )
        connection.execute(
            "INSERT INTO resume_fts (resume_id, name, titles, companies, skills, body) VALUES (?, ?, ?, ?, ?, ?)",
            (
                resume_id,
                fts.get("name", ""),
                fts.get("titles", ""),
                fts.get("companies", ""),
                fts.get("skills", ""),
                fts.get("body", ""),
            ),
        )


def get_profile(resume_id: str) -> dict | None:
    with _connection() as connection:
        row = connection.execute(
            "SELECT p.*, r.filename, r.status, r.ocr_used, r.uploaded_at, r.category, r.hr_details AS hr_details_json "
            "FROM candidate_profiles p "
            "JOIN resumes r ON r.id = p.resume_id WHERE p.resume_id = ?",
            (resume_id,),
        ).fetchone()
        if not row:
            return None
        experiences = connection.execute(
            "SELECT * FROM experiences WHERE resume_id = ? ORDER BY position", (resume_id,)
        ).fetchall()
    profile = _row_to_profile(row)
    profile["experiences"] = [dict(e) for e in experiences]
    return _with_hr_details(profile)


def all_indexed_profiles(with_hr_details: bool = True) -> list[dict]:
    """Every indexed profile; with_hr_details=False gives them as read from the CV (for checks of the extraction)."""
    with _connection() as connection:
        rows = connection.execute(
            "SELECT p.*, r.filename, r.category, r.hr_details AS hr_details_json FROM candidate_profiles p "
            "JOIN resumes r ON r.id = p.resume_id "
            "WHERE r.status = 'indexed'"
        ).fetchall()
        experiences = connection.execute(
            "SELECT e.* FROM experiences e JOIN resumes r ON r.id = e.resume_id "
            "WHERE r.status = 'indexed' ORDER BY e.resume_id, e.position"
        ).fetchall()
    by_resume: dict[str, list[dict]] = {}
    for experience in experiences:
        by_resume.setdefault(experience["resume_id"], []).append(dict(experience))
    profiles = []
    for row in rows:
        profile = _row_to_profile(row)
        profile["experiences"] = by_resume.get(profile["resume_id"], [])
        if with_hr_details:
            profile = _with_hr_details(profile)
        else:
            profile.pop("hr_details_json", None)
        profiles.append(profile)
    return profiles


def update_profile_fields(resume_id: str, fields: dict) -> dict | None:
    unknown = set(fields) - EDITABLE_PROFILE_FIELDS
    if unknown:
        raise ValueError(f"Fields cannot be edited: {', '.join(sorted(unknown))}")
    with _connection() as connection:
        row = connection.execute(
            "SELECT edited_fields FROM candidate_profiles WHERE resume_id = ?", (resume_id,)
        ).fetchone()
        if not row:
            return None
        edited = set(json.loads(row["edited_fields"] or "[]"))
        edited.update(field for field in fields if field not in NOT_CORRECTIONS)
        assignments = {**fields, "edited_fields": sorted(edited), "updated_at": now_iso()}
        connection.execute(
            f"UPDATE candidate_profiles SET {', '.join(f'{c} = ?' for c in assignments)} WHERE resume_id = ?",
            [_encode(c, v) for c, v in assignments.items()] + [resume_id],
        )
    return get_profile(resume_id)


def update_validation(resume_id: str, validation: list[dict], quality_score: int) -> None:
    """Store re-run profile checks without touching the extracted data."""
    with _connection() as connection:
        connection.execute("UPDATE candidate_profiles SET validation = ?, quality_score = ? WHERE resume_id = ?",
                            (_encode("validation", validation), quality_score, resume_id))


def get_metadata(key: str) -> str | None:
    with _connection() as connection:
        row = connection.execute("SELECT value FROM app_metadata WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_metadata(key: str, value: str) -> None:
    with _connection() as connection:
        connection.execute("INSERT INTO app_metadata (key, value) VALUES (?, ?) "
                           "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def fts_search(match_expression: str, limit: int = 200) -> list[dict]:
    with _connection() as connection:
        try:
            rows = connection.execute(
                """
                SELECT resume_id, bm25(resume_fts, 0.0, 1.0, 3.0, 3.0, 2.0, 1.0) AS rank,
                       snippet(resume_fts, 5, '**', '**', ' … ', 24) AS snippet
                FROM resume_fts WHERE resume_fts MATCH ? ORDER BY rank LIMIT ?
                """,
                (match_expression, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    return [dict(row) for row in rows]


def _encode(column: str, value):
    if column in PROFILE_JSON_FIELDS:
        return json.dumps(value or [], ensure_ascii=False)
    if isinstance(value, bool):
        return int(value)
    return value


def _decode(column: str, value):
    if column in PROFILE_JSON_FIELDS:
        return json.loads(value or "[]")
    return value


def _row_to_profile(row: sqlite3.Row) -> dict:
    profile = {key: _decode(key, row[key]) for key in row.keys()}
    for flag in ("team_lead", "needs_ai", "reviewed"):
        profile[flag] = bool(profile.get(flag))
    return profile
