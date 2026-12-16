"""Users, sign-in and signed links.

Three roles:
  admin   - everything, including user management and deleting CVs;
  hr      - search, upload, correct profiles; may reveal contact details;
  viewer  - search and read only; always sees masked CVs.

Passwords are stored as PBKDF2-SHA256 hashes. A sign-in returns a signed token (HMAC, no server-side session) that
the UI sends as "Authorization: Bearer <token>". Links opened in a new browser tab (Open CV, downloads) cannot send
that header, so they carry a short-lived signed link token (?t=...) bound to one CV and one masking choice.

Default users come from .env and are checked on every start (see default_users()):
  DEFAULT_USERS=gourav:admin,admin:admin     (user:role[:Full Name], comma separated)
  <USER>_PASSWORD, e.g. GOURAV_PASSWORD, ADMIN_PASSWORD
A missing default user is created. When its <USER>_PASSWORD is set, that password is applied on every start, so
changing .env and restarting fixes a forgotten password. A new user without one gets a random password, written to
data/initial-admin-password.txt. ADMIN_USERNAME (older setting) adds that user as an admin, using ADMIN_PASSWORD.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass

from fastapi import Header, HTTPException, Query

from backend import config, database


logger = logging.getLogger(__name__)

ROLES = ("admin", "hr", "viewer")
ROLE_WORDS = {"admin": "Admin", "hr": "HR", "viewer": "Viewer"}
SESSION_HOURS = float(os.getenv("SESSION_HOURS", "12"))
LINK_MINUTES = 60
PBKDF2_ROUNDS = 240_000
USERNAME_RE = re.compile(r"^[a-z0-9._@-]{3,60}$")
MIN_PASSWORD = 8


@dataclass(frozen=True)
class User:
    username: str
    name: str
    role: str

    @property
    def can_edit(self) -> bool:
        return self.role in ("admin", "hr")

    @property
    def can_unmask(self) -> bool:
        return self.role in ("admin", "hr")

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def public(self) -> dict:
        return {"username": self.username, "name": self.name, "role": self.role,
                "can_edit": self.can_edit, "can_unmask": self.can_unmask, "is_admin": self.is_admin}


# ------------------------------------------------------------- passwords

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, rounds, salt, digest = stored.split("$")
        candidate = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate.hex(), digest)


def _check_password(password: str) -> None:
    if len(password or "") < MIN_PASSWORD:
        raise ValueError(f"The password must have at least {MIN_PASSWORD} characters.")


# ----------------------------------------------------------------- users

DEFAULT_USERS = "gourav:admin,admin:admin"


def default_users() -> list[tuple[str, str, str]]:
    """(username, role, full name) for each default user in DEFAULT_USERS (and ADMIN_USERNAME)."""
    users: dict[str, tuple[str, str, str]] = {}
    for item in (os.getenv("DEFAULT_USERS") or DEFAULT_USERS).split(","):
        parts = [p.strip() for p in item.split(":")]
        username = parts[0].lower()
        if not username:
            continue
        role = parts[1].lower() if len(parts) > 1 and parts[1] else "viewer"
        name = parts[2] if len(parts) > 2 and parts[2] else ("Administrator" if username == "admin" else
                                                             username.capitalize())
        if role not in ROLES or not USERNAME_RE.match(username):
            logger.error("DEFAULT_USERS: skipped '%s' (bad user name or role)", item.strip())
            continue
        users[username] = (username, role, name)
    legacy = (os.getenv("ADMIN_USERNAME") or "").strip().lower()
    if legacy and legacy not in users and USERNAME_RE.match(legacy):
        users[legacy] = (legacy, "admin", "Administrator")
    return list(users.values())


def _env_password(username: str) -> str:
    """GOURAV_PASSWORD for 'gourav'; ADMIN_PASSWORD also covers the ADMIN_USERNAME user."""
    key = re.sub(r"[^A-Z0-9]", "_", username.upper()) + "_PASSWORD"
    password = os.getenv(key) or ""
    if not password and username == (os.getenv("ADMIN_USERNAME") or "").strip().lower():
        password = os.getenv("ADMIN_PASSWORD") or ""
    return password


def initialize() -> None:
    """Create the users table and the default users; apply passwords set in .env."""
    with database._connection() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                role TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                last_login TEXT
            )
            """
        )
        stored = {row["username"]: row["password_hash"]
                  for row in connection.execute("SELECT username, password_hash FROM users").fetchall()}
    generated: list[tuple[str, str]] = []
    for username, role, name in default_users():
        password = _env_password(username)
        if password and len(password) < MIN_PASSWORD:
            logger.error("The .env password for '%s' is shorter than %d characters; ignored.", username, MIN_PASSWORD)
            password = ""
        if username not in stored:
            if not password:
                password = secrets.token_urlsafe(9)
                generated.append((username, password))
            create_user(username, name, role, password)
            logger.info("Created default user '%s' (%s)", username, role)
        elif password and not verify_password(password, stored[username]):
            with database._connection() as connection:
                connection.execute("UPDATE users SET password_hash = ?, active = 1 WHERE username = ?",
                                   (hash_password(password), username))
            logger.info("Applied the .env password for '%s'", username)
    if generated:
        note = database.DATABASE_PATH.parent / "initial-admin-password.txt"
        lines = "".join(f"username: {u}\npassword: {p}\n\n" for u, p in generated)
        if not note.exists():
            note.write_text("Resume Search first sign-in. Change these under Users after signing in (or set "
                            "<USER>_PASSWORD in .env), then delete this file.\n\n", encoding="utf-8")
        with note.open("a", encoding="utf-8") as handle:  # keeps passwords written on earlier starts
            handle.write(lines)
        logger.warning("Created users %s. Their passwords are in %s", ", ".join(u for u, _ in generated), note)


def _row_to_user(row) -> dict:
    return {"username": row["username"], "name": row["name"], "role": row["role"], "active": bool(row["active"]),
            "created_at": row["created_at"], "last_login": row["last_login"]}


def list_users() -> list[dict]:
    with database._connection() as connection:
        rows = connection.execute("SELECT * FROM users ORDER BY role, username").fetchall()
    return [_row_to_user(row) for row in rows]


def create_user(username: str, name: str, role: str, password: str, replace: bool = False) -> dict:
    username = (username or "").strip().lower()
    if not USERNAME_RE.match(username):
        raise ValueError("User name: 3 to 60 characters; letters, digits and . _ @ - only.")
    if role not in ROLES:
        raise ValueError(f"Role must be one of: {', '.join(ROLES)}")
    _check_password(password)
    with database._connection() as connection:
        if not replace and connection.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
            raise ValueError(f"User '{username}' already exists.")
        connection.execute(
            "INSERT OR REPLACE INTO users (username, name, role, password_hash, active, created_at) "
            "VALUES (?, ?, ?, ?, 1, ?)",
            (username, (name or username).strip(), role, hash_password(password), database.now_iso()))
    return next(u for u in list_users() if u["username"] == username)


def update_user(username: str, *, name: str | None = None, role: str | None = None, active: bool | None = None,
                password: str | None = None) -> dict:
    users = {u["username"]: u for u in list_users()}
    if username not in users:
        raise KeyError(username)
    if role is not None and role not in ROLES:
        raise ValueError(f"Role must be one of: {', '.join(ROLES)}")
    current = users[username]
    losing_admin = current["role"] == "admin" and current["active"] and (
        (role is not None and role != "admin") or active is False)
    if losing_admin and sum(u["role"] == "admin" and u["active"] for u in users.values()) <= 1:
        raise ValueError("There must be at least one active admin.")
    changes: dict = {}
    if name is not None:
        changes["name"] = name.strip() or username
    if role is not None:
        changes["role"] = role
    if active is not None:
        changes["active"] = int(active)
    if password:
        _check_password(password)
        changes["password_hash"] = hash_password(password)
    if changes:
        with database._connection() as connection:
            connection.execute(f"UPDATE users SET {', '.join(f'{c} = ?' for c in changes)} WHERE username = ?",
                               [*changes.values(), username])
    return next(u for u in list_users() if u["username"] == username)


def authenticate(username: str, password: str) -> User | None:
    username = (username or "").strip().lower()
    with database._connection() as connection:
        row = connection.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if not row or not row["active"] or not verify_password(password or "", row["password_hash"]):
            return None
        connection.execute("UPDATE users SET last_login = ? WHERE username = ?", (database.now_iso(), username))
    return User(row["username"], row["name"], row["role"])


def _load_user(username: str) -> User | None:
    with database._connection() as connection:
        row = connection.execute("SELECT * FROM users WHERE username = ? AND active = 1", (username,)).fetchone()
    return User(row["username"], row["name"], row["role"]) if row else None


# ---------------------------------------------------------------- tokens

def _secret() -> bytes:
    """AUTH_SECRET from .env, else a random secret kept in the database (so restarts keep people signed in)."""
    configured = os.getenv("AUTH_SECRET")
    if configured:
        return configured.encode()
    stored = database.get_metadata("auth_secret")
    if not stored:
        stored = secrets.token_hex(32)
        database.set_metadata("auth_secret", stored)
    return stored.encode()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign(payload: dict) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    mac = _b64(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{mac}"


def unsign(token: str) -> dict | None:
    try:
        body, mac = token.split(".")
        expected = _b64(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(mac, expected):
            return None
        payload = json.loads(_unb64(body))
    except (ValueError, TypeError):
        return None
    if payload.get("exp", 0) < time.time():
        return None
    return payload


def session_token(user: User) -> str:
    return sign({"u": user.username, "k": "session", "exp": int(time.time() + SESSION_HOURS * 3600)})


def link_token(user: User, resume_id: str, masked: bool) -> str:
    """For one CV link opened in a new tab. masked=False only for users who may see contact details."""
    return sign({"u": user.username, "k": "link", "r": resume_id, "m": bool(masked or not user.can_unmask),
                 "exp": int(time.time() + LINK_MINUTES * 60)})


# ---------------------------------------------------------- dependencies

def current_user(authorization: str | None = Header(None)) -> User:
    """FastAPI dependency: the signed-in user, or 401."""
    token = authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else ""
    payload = unsign(token) if token else None
    user = _load_user(payload["u"]) if payload and payload.get("k") == "session" else None
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in again.")
    return user


def editor(authorization: str | None = Header(None)) -> User:
    user = current_user(authorization)
    if not user.can_edit:
        raise HTTPException(status_code=403, detail="Your role can only search and view CVs.")
    return user


def admin(authorization: str | None = Header(None)) -> User:
    user = current_user(authorization)
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Only an admin can do this.")
    return user


def link_access(resume_id: str, t: str = Query(""), masked: bool = Query(True),
                authorization: str | None = Header(None)) -> bool:
    """For CV file links: whether the file must be masked. A link token (?t=) carries its own masking choice;
    a signed-in API call gets what it asks for (masked by default), but never unmasked for a viewer."""
    payload = unsign(t) if t else None
    if payload and payload.get("k") == "link" and payload.get("r") == resume_id and _load_user(payload["u"]):
        return bool(payload.get("m", True))
    if t:
        raise HTTPException(status_code=401, detail="This link has expired. Open the CV again from the app.")
    user = current_user(authorization)
    return masked or not user.can_unmask
