import base64
import hashlib
import html
import io
import json
import os
import secrets
import time
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote

import requests
import streamlit as st
from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")
BACKEND = os.getenv("BACKEND_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
# Address the browser uses to open CV files; differs from BACKEND when the API runs behind Docker or a proxy.
PUBLIC_BACKEND = os.getenv("BACKEND_PUBLIC_URL", BACKEND).rstrip("/")
st.set_page_config(page_title="HR I Resume Search", page_icon=None,
                   layout="wide", initial_sidebar_state="collapsed")


# ---------------------------------------------------------------- look
# PMC brand, in the style of positivemantraconsulting.com: white page, orange (#DE5C13) as the only strong colour,
# IBM Plex Sans (Calibri when offline), thin orange accent under the header. Status colours only for good / doubtful /
# bad, always with the word.

st.markdown("""
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
:root { --o:#DE5C13; --od:#C24E0A; --peach:#FDEADA; --lpeach:#FDF0E6; --soft:#F4B183; --ink:#1F1F1F;
        --grey:#595959; --lg:#7F7F7F; --fill:#F5F5F4; --line:#E7E5E4; }
html, body, .stMarkdown, input, textarea, button, label, [data-testid="stWidgetLabel"] p {
  font-family: "IBM Plex Sans", Calibri, Carlito, Arial, sans-serif; }
[data-testid="stHeader"], [data-testid="stToolbar"], [data-testid="stDecoration"], #MainMenu, footer,
[data-testid="stSidebar"], [data-testid="collapsedControl"] { display: none !important; }
.block-container { padding-top: 0.4rem; padding-bottom: 0; max-width: 1480px; }
/* header */
.pmc-bar { display:flex; align-items:center; gap:16px; padding: 8px 0 10px; }
.pmc-bar img { height: 36px; }
.pmc-bar .sep { width:1px; height: 30px; background: var(--line); }
.pmc-bar .app { font-size: 19px; font-weight: 600; color: var(--ink); line-height: 1.15; }
.pmc-bar .app small { display:block; font-size: 12.5px; font-weight: 400; color: var(--lg); }
.pmc-accent { height: 3px; border-radius: 2px; margin: 0 0 4px;
              background: linear-gradient(90deg, var(--o) 0 160px, var(--line) 160px); }
[data-testid="stTab"] p { font-size: 15.5px !important; font-weight: 600; }
[data-testid="stTab"] { padding: 6px 2px; margin-right: 22px; }
/* buttons: rounded like the website */
.stButton button, .stDownloadButton button, .stLinkButton a, [data-testid="stFormSubmitButton"] button,
[data-testid="stPopover"] button { border-radius: 20px; }
/* figures */
.kpis { display:flex; gap:12px; margin: 10px 0 8px; flex-wrap: wrap; }
.kpi { flex: 0 0 160px; border: 1px solid var(--line); border-left: 3px solid var(--o); border-radius: 8px;
       padding: 6px 14px; background: #fff; }
.kpi b { display:block; color: var(--ink); font-size: 24px; line-height: 1.15; font-weight: 600; }
.kpi i { color: var(--grey); font-size: 13px; font-style: normal; }
.kpi-note { color: var(--grey); font-size: 13.5px; margin-top: 2px; }
.label { display:inline-block; background:#fff; border:1px solid var(--o); color: var(--od); font-weight:600;
         font-size: 12px; letter-spacing: .04em; padding: 1px 10px; border-radius: 4px; }
.count { color: var(--grey); font-size: 14px; margin-left: 8px; }
.chips { display:flex; flex-wrap:wrap; gap:8px; margin: 2px 0 6px; }
.chip { background: var(--peach); border: 1px solid var(--soft); border-radius: 16px; padding: 3px 12px;
        font-size: 14px; color: var(--ink); }
.chip.req { border-color: var(--o); }
.chip.ex { background: #fff; }
.nm { font-size: 17.5px; font-weight: 600; color: var(--ink); }
.ttl { color: var(--grey); font-size: 14.5px; }
.facts { margin: 6px 0 2px; font-size: 14.5px; color: var(--ink); }
.facts .sep { color: var(--lg); margin: 0 7px; }
.cvline { font-size: 14px; color: var(--grey); border-left: 3px solid var(--o); padding-left: 9px; margin: 6px 0 2px; }
.st { border-radius: 12px; padding: 2px 10px; font-size: 13px; font-weight: 600; white-space: nowrap; display:inline-block; }
.st.good { background:#D9EEDF; color:#1F5C38; } .st.amber { background:#FBEBC8; color:#6B4200; }
.st.bad { background:#F6DAD6; color:#7E241C; } .st.grey { background: var(--fill); color: var(--grey); }
.tag { border: 1px solid var(--o); color: var(--od); background: #fff; border-radius: 12px; padding: 1px 9px;
       font-size: 12px; font-weight: 600; margin-left: 8px; vertical-align: middle; white-space: nowrap; }
.tag.ext { border-color: #BFBFBF; color: var(--grey); }
.bar { height: 6px; background: var(--fill); border-radius: 3px; margin: 8px 0 4px; }
.bar div { height: 6px; background: var(--o); border-radius: 3px; }
.right { text-align: right; }
.mini { font-size: 12.5px; color: var(--lg); }
.reason { font-size: 14.5px; margin: 3px 0; }
.callout { background: var(--lpeach); border-left: 4px solid var(--o); padding: 10px 14px; border-radius: 4px;
           margin: 8px 0; color: var(--ink); }
.callout.amber { background:#FBEBC8; border-left-color:#6B4200; }
.callout.good { background:#D9EEDF; border-left-color:#1F5C38; }
div[data-testid="stExpander"] details summary p { font-weight: 600; color: var(--od); }
/* sign-in page */
.login-head { text-align:center; margin: 7vh 0 18px; }
.login-head img { height: 52px; }
.login-head h1 { font-size: 26px; font-weight: 600; color: var(--ink); margin: 14px 0 2px; padding: 0; }
.login-head p { color: var(--grey); font-size: 15px; margin: 0; }
/* footer */
.pmc-foot { margin-top: 64px; border-top: 1px solid var(--line); padding: 20px 0 16px; }
.pmc-foot .row { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap: 12px; }
.pmc-foot img { height: 28px; }
.pmc-foot .tagline { color: var(--od); font-weight: 600; font-size: 14px; }
.pmc-foot .bottom { margin-top: 12px; color: var(--lg); font-size: 12.5px; display:flex; justify-content:space-between;
                    flex-wrap:wrap; gap: 8px; }
.pmc-foot .bottom b { color: var(--od); font-weight: 600; }
</style>
""", unsafe_allow_html=True)

LOGO_HTML = "<b style='color:#DE5C13;font-size:26px'>HR</b>"


def footer() -> None:
    st.markdown(f"""<div class='pmc-foot'><div class='row'>{LOGO_HTML}
<span class='tagline'>Positive Change. Real Impact.</span></div>
<div class='bottom'><span>© {date.today().year} Positive Mantra Consulting Private Limited. All rights reserved. ·
Confidential, for internal use.</span><span>Designed and developed by <b>PMC</b></span></div></div>""",
                unsafe_allow_html=True)


def esc(value) -> str:
    return html.escape(str(value)) if value not in (None, "") else ""


HIDDEN = "[hidden]"


# ------------------------------------------------------------------ api

class SignedOut(Exception):
    pass


# Sign-ins survive a page refresh: the URL carries a random session id (?s=...), and the API token stays here on
# the server. A session ends after IDLE_MINUTES without any click, on sign-out, or when the UI is restarted.
IDLE_MINUTES = float(os.getenv("IDLE_MINUTES", "30"))


@st.cache_resource
def _sessions() -> dict:
    return {}  # session id -> {"token", "user", "seen"}


def remember_session(token: str, user: dict) -> None:
    sid = secrets.token_urlsafe(24)
    _sessions()[sid] = {"token": token, "user": user, "seen": time.time()}
    st.session_state.sid = sid
    st.query_params["s"] = sid


def check_session() -> None:
    """Restore the sign-in after a refresh, keep an active session alive, and end idle ones."""
    store, now = _sessions(), time.time()
    for key in [k for k, v in list(store.items()) if now - v["seen"] > IDLE_MINUTES * 60]:
        store.pop(key, None)
    idle_note = f"You were signed out after {IDLE_MINUTES:g} minutes without activity. Please sign in again."
    if st.session_state.get("token"):
        entry = store.get(st.session_state.get("sid") or "")
        if entry is None:
            sign_out(idle_note)
        entry["seen"] = now
        if st.query_params.get("s") != st.session_state.sid:
            st.query_params["s"] = st.session_state.sid
        return
    sid = st.query_params.get("s")
    if not sid:
        return
    entry = store.get(sid)
    if entry is None:
        del st.query_params["s"]
        st.session_state.signin_note = idle_note
        return
    entry["seen"] = now
    st.session_state.sid, st.session_state.token, st.session_state.user = sid, entry["token"], entry["user"]


def api(method: str, path: str, timeout: float = 30, **kwargs):
    headers = kwargs.pop("headers", {})
    token = st.session_state.get("token")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.request(method, f"{BACKEND}{path}", timeout=timeout, headers=headers, **kwargs)
    except requests.RequestException:
        st.error("The search service is not running. Start it with `python -m uvicorn backend.main:app --port 8001` "
                 "in the project folder, then refresh this page.")
        st.stop()
    if response.status_code == 401 and token:
        sign_out("Your session has ended. Please sign in again.")
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = response.text
        raise RuntimeError(detail if isinstance(detail, str) else str(detail))
    if not response.content:
        return None
    if "application/json" in response.headers.get("content-type", ""):
        return response.json()
    return response.content


def sign_out(message: str | None = None) -> None:
    _sessions().pop(st.session_state.get("sid") or st.query_params.get("s") or "", None)
    if "s" in st.query_params:
        del st.query_params["s"]
    for key in list(st.session_state):
        del st.session_state[key]
    if message:
        st.session_state.signin_note = message
    st.rerun()


@st.cache_data(ttl=300, show_spinner=False)
def taxonomy_options(_token: str) -> dict:
    return api("GET", "/api/taxonomy")


@st.cache_data(ttl=60, show_spinner=False)
def filter_options(_token: str, group: str) -> dict:
    return api("GET", f"/api/filters?category={group}")


def fmt_years(value) -> str:
    return "—" if value is None else f"{value:g} yrs"


def fmt_months(months) -> str:
    return "" if not months else f" · {months / 12:.1f} yrs"


def short_sector(label: str) -> str:
    """'Government & Public Sector > Social Welfare, Tribal' -> 'Social Welfare, Tribal' (the specific part)."""
    return label.split(" > ")[-1]


def criteria_rows(profile: dict, relevant_years=None) -> list[dict]:
    """The 9 screening criteria in HR's order."""
    sectors = "; ".join(f"{short_sector(s['label'])}{fmt_months(s.get('months'))}"
                        for s in profile.get("sectors") or []) or "—"
    pg = [profile.get("post_graduation")] + list(profile.get("professional_qualifications") or [])
    pg_text = ", ".join(dict.fromkeys(p for p in pg if p)) or "—"
    if profile.get("post_graduation_field"):
        pg_text += f" ({profile['post_graduation_field']})"
    grad = profile.get("graduation") or "—"
    if profile.get("graduation_field"):
        grad += f" ({profile['graduation_field']})"
    functions = profile.get("functions")
    relevant = fmt_years(relevant_years) if relevant_years is not None else (
        "; ".join(f"{f['function']}{fmt_months(f.get('months'))}" for f in functions or []) or "—")
    team = "Yes — " + (profile.get("team_lead_evidence") or "") if profile.get("team_lead") else "No evidence"
    return [
        {"Criteria": "1. Total experience", "Value": fmt_years(profile.get("total_exp_years")) + (
            f" (+{profile['internship_exp_years']:g} yrs internships/training)"
            if profile.get("internship_exp_years") else "")},
        {"Criteria": "2. Relevant experience", "Value": relevant},
        {"Criteria": "3. Graduation", "Value": grad},
        {"Criteria": "4. Post graduation", "Value": pg_text},
        {"Criteria": "5. Area of expertise", "Value": ", ".join(profile.get("expertise") or []) or "—"},
        {"Criteria": "6. Location", "Value": profile.get("location") or "—"},
        {"Criteria": "7. Sector division", "Value": sectors},
        {"Criteria": "8. Team leading", "Value": team},
        {"Criteria": "9. Remarks", "Value": profile.get("remarks") or "—"},
    ]


def profile_status(row: dict) -> tuple[str, str]:
    """(word, colour class) for a profile's extraction quality."""
    if row.get("needs_pmc_details"):
        return "Needs PMC details", "amber"
    if row.get("needs_ai"):
        return "Awaiting AI", "grey"
    issues = [i for i in row.get("validation") or [] if i.get("level") in ("fail", "warn")]
    if not issues:
        return "Verified", "good"
    return ("Reviewed by HR", "good") if row.get("reviewed") else ("Needs review", "amber")


def card_status(card: dict) -> tuple[str, str]:
    if card.get("needs_pmc_details"):
        return "Needs PMC details", "amber"
    if card.get("needs_ai"):
        return "Awaiting AI", "grey"
    if card.get("verified"):
        return "Verified", "good"
    return ("Reviewed by HR", "good") if card.get("reviewed") else ("Needs review", "amber")


def chip(word: str, colour: str) -> str:
    return f"<span class='st {colour}'>{esc(word)}</span>"


# Two separate pools: PMC's own staff (internal resources) and potential hires (external candidates).
# Stored as resumes.category = "employee" / "candidate".
POOLS = {"employee": "Internal pool", "candidate": "External pool"}


def group_of(row: dict) -> str:
    return row.get("category") or "candidate"


def group_tag(row: dict) -> str:
    return ("<span class='tag'>PMC employee</span>" if group_of(row) == "employee"
            else "<span class='tag ext'>External</span>")


# One "Show" switch per list of people: everyone, PMC's own staff, or external candidates.
SCOPES = {"Everyone": None, "Internal pool (PMC employees)": "employee", "External pool": "candidate"}
SCOPE_TITLES = {None: "All candidates", "employee": "Internal pool", "candidate": "External pool"}


def scope_control(key: str, container=None) -> str | None:
    """The Show switch; returns the category to show (None = everyone)."""
    st.session_state.setdefault(key, "Everyone")
    picked = (container or st).segmented_control("Show", list(SCOPES), key=key) or "Everyone"
    return SCOPES[picked]


def in_scope(row: dict, group: str | None) -> bool:
    return group is None or group_of(row) == group


def masked_now() -> bool:
    """Personal details are hidden unless the user may see them and has switched them on."""
    return not (USER["can_unmask"] and st.session_state.get("show-contacts"))


def cv_links(resume_id: str) -> dict:
    """Signed links (valid 1 hour) for one CV, kept for 45 minutes."""
    masked = masked_now()
    cache = st.session_state.setdefault("links", {})
    entry = cache.get((resume_id, masked))
    if not entry or time.time() - entry[0] > 45 * 60:
        entry = (time.time(), api("POST", f"/api/resumes/{resume_id}/links?masked={str(masked).lower()}"))
        cache[(resume_id, masked)] = entry
    return {k: (f"{PUBLIC_BACKEND}{v}" if isinstance(v, str) else v) for k, v in entry[1].items()}


def with_position(url: str, position: str | None) -> str:
    return f"{url}&position={quote(position)}" if position else url


def cv_buttons(container, resume_id: str, stretch: bool = False, position: str | None = None,
               menu: bool = True) -> None:
    """Open the CV in PMC's Form 5 (PDF, new tab), open the original CV, or download either; masked unless contact
    details are switched on. Nothing is downloaded unless Download is used."""
    try:
        links = cv_links(resume_id)
    except RuntimeError as error:
        container.caption(str(error))
        return
    word = " (personal details hidden)" if links["masked"] else ""
    if not menu:  # inside another pop-up (pop-ups cannot be nested): plain buttons, one under the other
        container.link_button("Open CV", with_position(links["cv"], position), width="stretch", type="primary",
                              help="The CV in PMC's Form 5, as PDF in a new tab" + word)
        container.link_button("Original CV", links["view"], width="stretch", help="The CV as uploaded" + word)
        d1, d2, d3 = container.columns(3)
        d1.link_button("PDF", with_position(links["cv_pdf"], position), width="stretch", help="Download the CV (PDF)")
        d2.link_button("Word", with_position(links["cv_docx"], position), width="stretch",
                       help="Download the CV (Word)")
        d3.link_button("Original", links["download"], width="stretch", help="Download the original file" + word)
        return
    c1, c2, c3 = container.columns(3)
    width = "stretch" if stretch else "content"
    c1.link_button("Open CV", with_position(links["cv"], position), width=width, type="primary",
                   help="The CV in PMC's Form 5, as PDF in a new tab" + word)
    c2.link_button("Original CV", links["view"], width=width, help="The CV as uploaded, in a new tab" + word)
    with c3.popover("Download", width=width):
        st.link_button("CV (PDF)", with_position(links["cv_pdf"], position), width="stretch")
        st.link_button("CV (Word)", with_position(links["cv_docx"], position), width="stretch")
        st.link_button("Original file", links["download"], width="stretch")
        if word:
            st.caption("Personal details hidden.")


# ------------------------------------------------------------- sign in

def landing_page() -> None:
    st.markdown(f"<div class='login-head'>{LOGO_HTML}<h1>HR I Resume Search</h1>"
                "<p>Positive Mantra Consulting · HR</p></div>", unsafe_allow_html=True)
    _, middle, _ = st.columns([1.2, 1, 1.2])
    with middle:
        if st.session_state.get("signin_note"):
            st.info(st.session_state.pop("signin_note"))
        with st.form("signin", border=True):
            username = st.text_input("User name", autocomplete="username")
            password = st.text_input("Password", type="password", autocomplete="current-password")
            submitted = st.form_submit_button("Sign in", type="primary", width="stretch")
        if submitted:
            try:
                result = api("POST", "/api/auth/login", json={"username": username, "password": password})
            except RuntimeError as error:
                st.error(str(error))
            else:
                st.session_state.token = result["token"]
                st.session_state.user = result["user"]
                remember_session(result["token"], result["user"])
                st.rerun()
        st.caption("No account? Ask Head HR.")
    footer()


check_session()
if not st.session_state.get("token"):
    landing_page()
    st.stop()

USER = st.session_state.user
TOKEN = st.session_state.token


# ------------------------------------------------------ selection and export
# People ticked in the table or on cards, kept across pages, views and searches until cleared:
# resume_id -> search item ({"resume_id", "candidate", "relevant_years", ...}).

if "picked" not in st.session_state:
    st.session_state.picked = {}
    st.session_state.pick_v = 0


def clear_picked() -> None:
    st.session_state.picked = {}
    st.session_state.pick_v = st.session_state.get("pick_v", 0) + 1  # fresh tick boxes


def toggle_pick(item: dict, key: str) -> None:
    if st.session_state.get(key):
        st.session_state.picked[item["resume_id"]] = item
    else:
        st.session_state.picked.pop(item["resume_id"], None)


def export_rows(items: list[dict]) -> list[dict]:
    rows = []
    for item in items:
        card = item["candidate"]
        row = {"Name": card.get("name") or card.get("filename"),
               "Current role": " @ ".join(filter(None, [card.get("current_title"), card.get("current_company")])),
               "Pool": POOLS[group_of(card)]}
        if not masked_now():  # contact columns only when the user has chosen to see contact details
            row.update({"Email": "" if card.get("email") == HIDDEN else card.get("email") or "",
                        "Phone": "" if card.get("phone") == HIDDEN else card.get("phone") or ""})
        for criterion in criteria_rows(card, item.get("relevant_years")):
            row[criterion["Criteria"].split(". ", 1)[1]] = criterion["Value"]
        row["Profile check"] = card_status(card)[0]
        rows.append(row)
    return rows


def export_excel(items: list[dict]) -> bytes:
    """The selected people as an Excel sheet in PMC style: orange header, white bold text, soft-orange borders."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    rows = export_rows(items)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Candidates"
    sheet.append([f"Selected candidates · {date.today():%d %b %Y}"])
    sheet["A1"].font = Font(name="Calibri", size=14, bold=True, color="262626")
    sheet.append(["Positive Mantra Consulting Pvt. Ltd. | Confidential"
                  + (" · Personal details masked" if masked_now() else "")])
    sheet["A2"].font = Font(name="Calibri", size=10, color="595959")
    headers = list(rows[0]) if rows else ["Name"]
    sheet.append(headers)
    side = Side(style="thin", color="F4B183")
    for cell in sheet[3]:
        cell.font = Font(name="Calibri", bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="DE5C13")
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        cell.border = Border(top=side, bottom=side, left=side, right=side)
    for index, row in enumerate(rows):
        sheet.append([row[h] for h in headers])
        for cell in sheet[sheet.max_row]:
            cell.font = Font(name="Calibri", color="262626")
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = Border(top=side, bottom=side, left=side, right=side)
            if index % 2:
                cell.fill = PatternFill("solid", fgColor="FDF0E6")
    widths = {"Name": 24, "Current role": 34, "Email": 28, "Phone": 16, "Area of expertise": 40, "Sector division": 40,
              "Team leading": 34, "Remarks": 30, "Relevant experience": 30, "Pool": 16}
    for column, header in enumerate(headers, start=1):
        sheet.column_dimensions[sheet.cell(row=3, column=column).column_letter].width = widths.get(header, 20)
    sheet.freeze_panes = "B4"
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# --------------------------------------------------------------- header

ROLE_WORDS = {"admin": "Admin", "hr": "HR", "viewer": "Viewer"}
brand, account = st.columns([6, 1.5], vertical_alignment="center")
brand.markdown(f"<div class='pmc-bar'>{LOGO_HTML}<div class='sep'></div><div class='app'>HR I Resume Search"
               "<small>Find the right people from PMC's CV pool</small></div></div>", unsafe_allow_html=True)
with account.popover(f"{USER['name']} · {ROLE_WORDS.get(USER['role'], USER['role'])}", width="stretch"):
    st.caption(f"Signed in as {USER['username']}")
    if USER["can_unmask"]:
        st.toggle("Show contact details", key="show-contacts",
                  help="Off: email, phone, address and other personal details are hidden on screen and in every "
                       "download. Turn on only when you need to contact someone.")
    else:
        st.caption("Personal details are masked for your role.")
    with st.form("own-password", border=False):
        st.markdown("**Change password**")
        current = st.text_input("Current password", type="password")
        new = st.text_input("New password (8+ characters)", type="password")
        if st.form_submit_button("Change password"):
            try:
                api("POST", "/api/auth/password", json={"current_password": current, "new_password": new})
                st.success("Password changed.")
            except RuntimeError as error:
                st.error(str(error))
    if st.button("Sign out", type="primary", width="stretch"):
        sign_out("You have signed out.")
st.markdown("<div class='pmc-accent'></div>", unsafe_allow_html=True)

llm_status = api("GET", "/api/status")["llm"]


@st.fragment(run_every="10s")
def kpi_tiles() -> None:
    resumes = api("GET", "/api/resumes")["resumes"]
    indexed = [r for r in resumes if r["status"] == "indexed"]
    statuses = [profile_status(r)[0] for r in indexed]
    tiles = [(sum(group_of(r) == "employee" for r in indexed), "Internal pool"),
             (sum(group_of(r) == "candidate" for r in indexed), "External pool"),
             (statuses.count("Needs review") + statuses.count("Awaiting AI"), "Need HR review"),
             (sum(r["status"] in ("queued", "processing") for r in resumes), "Being read")]
    st.markdown("<div class='kpis'>" + "".join(f"<div class='kpi'><b>{n}</b><i>{esc(t)}</i></div>" for n, t in tiles)
                + "</div>", unsafe_allow_html=True)


tab_names = ["Candidates"] + (["Users"] if USER["is_admin"] else [])
tabs = dict(zip(tab_names, st.tabs(tab_names)))


# --------------------------------------------------------------- search

def split_terms(value: str) -> list[str]:
    return [t.strip() for t in value.split(",") if t.strip()]


def query_chips(parsed: dict) -> str:
    """What the typed query added besides the filter panel: function/sector preferences, must-haves, skills."""
    chips = []
    for f in parsed.get("functions") or []:
        chips.append(("req" if parsed.get("function_required") else "", f"Function: {f}"))
    for s in parsed.get("sectors") or []:
        chips.append(("req" if parsed.get("sector_required") else "", f"Sector: {short_sector(s)}"))
    if parsed.get("min_relevant_exp"):
        chips.append(("", f"Relevant: {parsed['min_relevant_exp']:g}+ yrs"))
    chips += [("req", f"Must have: {x}") for x in parsed.get("must_terms") or []]
    chips += [("ex", f"Exclude: {x}") for x in parsed.get("exclude_terms") or []]
    chips += [("", f"Skill: {x}") for x in parsed.get("skills") or []]
    if not chips:
        return ""
    return "<div class='chips'>" + "".join(f"<span class='chip {c}'>{esc(t)}</span>" for c, t in chips) + "</div>"


def edit_terms(parsed: dict, options: dict) -> dict:
    """Editable view of what the query added (the filter panel holds location, education, experience...)."""
    edited = dict(parsed)
    m1, m2 = st.columns(2)
    edited["must_terms"] = split_terms(m1.text_input(
        "Must have (all of; comma separated)", ", ".join(parsed.get("must_terms") or []),
        help="Every term must appear in the CV. Use | for alternatives, e.g. 'java | j2ee'. "
             "Known skills also match their variants (Java ↔ Core Java, J2EE…; never JavaScript)."))
    edited["exclude_terms"] = split_terms(m2.text_input(
        "Exclude CVs containing (comma separated)", ", ".join(parsed.get("exclude_terms") or [])))
    col1, col2 = st.columns(2)
    with col1:
        edited["functions"] = st.multiselect("Function (from the query)", options["functions"], default=[
            f for f in parsed.get("functions") or [] if f in options["functions"]])
        edited["function_required"] = st.checkbox(
            "Function is required", value=parsed.get("function_required", False),
            help="Off: the function boosts ranking, and clearly relevant CVs are kept even if their job tags differ.")
        edited["sectors"] = st.multiselect("Sector (from the query)", options["sectors"], default=[
            s for s in parsed.get("sectors") or [] if s in options["sectors"]])
        edited["sector_required"] = st.checkbox("Sector is required", value=parsed.get("sector_required", False))
    with col2:
        edited["min_relevant_exp"] = st.number_input(
            "Min relevant yrs", 0.0, 50.0, float(parsed.get("min_relevant_exp") or 0), 1.0,
            help="Years in jobs of the chosen function / sector.") or None
        edited["skills"] = split_terms(st.text_input(
            "Preferred skills (boost ranking; comma separated)", ", ".join(parsed.get("skills") or [])))
        edited["keywords"] = split_terms(st.text_area(
            "Extra search keywords (comma separated)", ", ".join(parsed.get("keywords") or []), height=80))
    suggestions = ([f"Function: {f}" for f in parsed.get("suggested_functions") or []]
                   + [f"Sector: {s}" for s in parsed.get("suggested_sectors") or []]
                   + [f"Skill: {k}" for k in parsed.get("suggested_keywords") or []])
    if suggestions:
        picked = st.multiselect("Suggestions from the AI (tick to add; never applied automatically)", suggestions)
        for item in picked:
            kind, _, value = item.partition(": ")
            if kind == "Function" and value not in edited["functions"]:
                edited["functions"].append(value)
            elif kind == "Sector" and value not in edited["sectors"]:
                edited["sectors"].append(value)
            elif kind == "Skill" and value not in edited["skills"]:
                edited["skills"].append(value)
    return edited


# Filter panel: one set of widgets per section, keyed "<section>-f-<name>".
PANEL_DEFAULTS = {"name": "", "sectors": [], "locations": [], "expertise": [], "functions": [], "titles": "", "degrees": [],
                  "team_lead": False, "check": "All"}


def clear_panel(key: str, top: int) -> None:
    for name, value in PANEL_DEFAULTS.items():
        st.session_state[f"{key}-f-{name}"] = value
    st.session_state[f"{key}-f-exp"] = (0, top)
    st.session_state.pop(f"{key}-parsed", None)
    st.session_state[f"{key}-query"] = ""


def counted(values: list[dict]) -> tuple[list[str], dict[str, int]]:
    return [v["value"] for v in values], {v["value"]: v["count"] for v in values}


def filter_panel(key: str, group: str) -> dict:
    """The always-visible filters. Returns them as search filters (hard filters, all must pass)."""
    options = filter_options(TOKEN, group or "all")
    top = max(30, int((options.get("max_experience") or 0) + 0.999))
    pending = st.session_state.pop(f"{key}-pending", None)  # filters read from a typed query / JD
    for name, value in PANEL_DEFAULTS.items():
        st.session_state.setdefault(f"{key}-f-{name}", value)
    st.session_state.setdefault(f"{key}-f-exp", (0, top))
    if pending:
        for name in ("locations", "degrees"):
            if pending.get(name):
                st.session_state[f"{key}-f-{name}"] = list(dict.fromkeys(
                    st.session_state[f"{key}-f-{name}"] + pending[name]))
        if pending.get("min_total_exp") is not None or pending.get("max_total_exp") is not None:
            low = int(min(top, pending.get("min_total_exp") or 0))
            st.session_state[f"{key}-f-exp"] = (low, int(max(low, min(top, pending.get("max_total_exp") or top))))
        if pending.get("team_lead_required"):
            st.session_state[f"{key}-f-team_lead"] = True

    def pick(label: str, name: str, values: list[dict], placeholder: str, short=None, **extra) -> list[str]:
        names, counts = counted(values)
        names += [v for v in st.session_state[f"{key}-f-{name}"] if v not in names]
        show = short or (lambda v: v)
        return st.multiselect(label, names, key=f"{key}-f-{name}", placeholder=placeholder,
                              format_func=lambda v: f"{show(v)} ({counts[v]})" if v in counts else show(v), **extra)

    with st.container(border=True):
        h1, h2 = st.columns([1.4, 1], vertical_alignment="center")
        h1.markdown("<span class='label'>FILTERS</span>", unsafe_allow_html=True)
        h2.button("Clear all", key=f"{key}-clear", type="tertiary", on_click=clear_panel, args=(key, top))
        name = st.text_input("Name or company", key=f"{key}-f-name", placeholder="e.g. Sharma, Deloitte")
        sectors = pick("Sector", "sectors", options["sectors"], "Any sector",
                       short=lambda v: v.replace(" > ", " › "))
        locations = pick("Location", "locations", options["locations"], "Any location")
        expertise = pick("Area of expertise", "expertise", options["expertise"], "Any expertise",
                         accept_new_options=True)
        functions = pick("Role", "functions", options["functions"], "Any role")
        titles = st.text_input("Job title contains", key=f"{key}-f-titles", placeholder="e.g. team leader, manager",
                               help="Matches the current or an earlier job title. Comma separated: any of them.")
        low, high = st.slider("Total experience (years)", 0, top, key=f"{key}-f-exp")
        degrees = pick("Education", "degrees", options["degrees"], "Any qualification")
        team_lead = st.checkbox("Has led a team", key=f"{key}-f-team_lead")
        check = "All"
        if USER["can_edit"]:
            check = st.segmented_control("Profile check", ["All", "Needs review", "Verified"], key=f"{key}-f-check") \
                or "All"
        st.caption(f"{options['profiles']} CVs shown. Numbers show how many have each value.")
    return {"filter_sectors": sectors, "locations": locations, "expertise": expertise, "filter_functions": functions,
            "titles": split_terms(titles), "degrees": degrees, "team_lead_required": team_lead,
            "min_total_exp": float(low) if low > 0 else None,
            "max_total_exp": float(high) if high < top else None, "_check": check,
            "_name": name.strip().lower()}


def match_band(item: dict) -> str:
    """Strong / Possible / Weak from the score and whether any criterion clearly failed."""
    failed = any(r["ok"] is False for r in item["reasons"])
    if item["score"] >= 70 and not failed and not item.get("near_limit"):
        return "Strong"
    if item["score"] >= 45:
        return "Possible"
    return "Weak"


BAND_CHIP = {"Strong": ("Strong match", "good"), "Possible": ("Possible match", "amber"), "Weak": ("Weak match", "grey")}
REASON_WORD = {True: ("Met", "good"), False: ("Not met", "bad"), None: ("Check", "amber")}


@st.dialog("Profile", width="large")
def profile_dialog(resume_id: str) -> None:
    show_profile(resume_id, "dlg")


SORTS = {"Best match": None, "Most experienced": ("total_exp_years", True),
         "Least experienced": ("total_exp_years", False), "Name (A–Z)": ("name", False),
         "Company (A–Z)": ("current_company", False)}
PAGE_SIZES = [10, 25, 50, 100]


def sort_items(items: list[dict], sort: str) -> list[dict]:
    spec = SORTS.get(sort)
    if not spec:
        return items
    field, reverse = spec
    filled = [i for i in items if i["candidate"].get(field) not in (None, "")]
    empty = [i for i in items if i["candidate"].get(field) in (None, "")]
    filled.sort(key=lambda i: (i["candidate"][field].lower() if isinstance(i["candidate"][field], str)
                               else i["candidate"][field]), reverse=reverse)
    return filled + empty


def show_card(item: dict, query_text: str) -> None:
    card = item["candidate"]
    rid = item["resume_id"]
    listing = item.get("listing")
    with st.container(border=True):
        tick, body, side = st.columns([0.35, 6, 1.7])
        pick_key = f"pick-{rid}-{st.session_state.pick_v}"
        tick.checkbox("Select", value=rid in st.session_state.picked, key=pick_key, on_change=toggle_pick,
                      args=(item, pick_key), label_visibility="collapsed", help="Select for Actions")
        title = " @ ".join(filter(None, [card.get("current_title"), card.get("current_company")]))
        degree = card.get("post_graduation") or (card.get("professional_qualifications") or [None])[0] \
            or card.get("graduation")
        facts = [f"<b>{esc(fmt_years(card.get('total_exp_years')))}</b> total"]
        if item.get("relevant_years") is not None:
            facts.append(f"<b>{esc(fmt_years(item['relevant_years']))}</b> relevant")
        facts += [esc(x) for x in (degree, card.get("location")) if x]
        evidence = item.get("cv_line") or next(
            (r["text"].split(": ", 1)[1].strip("“”") for r in item["reasons"] if r.get("type") == "must"), None)
        body.markdown(
            f"<div class='nm'>{esc(card.get('name') or card['filename'])}{group_tag(card)}</div>"
            f"<div class='ttl'>{esc(title)}</div>"
            f"<div class='facts'>{'<span class=sep>|</span>'.join(facts)}</div>"
            + (f"<div class='cvline'>From the CV: “{esc(evidence[:220])}”</div>" if evidence else ""),
            unsafe_allow_html=True)
        cv_buttons(body, rid)
        status_word, status_colour = card_status(card)
        if listing:
            side.markdown(f"<div class='right'>{chip(status_word, status_colour)}</div>", unsafe_allow_html=True)
        else:
            word, colour = BAND_CHIP[match_band(item)]
            side.markdown(f"<div class='right'>{chip(word, colour)}<div class='bar'><div style='width:"
                          f"{min(100, item['score']):.0f}%'></div></div><div class='mini'>score {item['score']:.0f} of "
                          f"100</div><div style='margin-top:6px'>{chip(status_word, status_colour)}</div></div>",
                          unsafe_allow_html=True)
        if side.button("Full profile", key=f"open-{rid}", type="tertiary"):
            profile_dialog(rid)
        met = sum(r["ok"] is True for r in item["reasons"])
        label = "Screening criteria" if listing else f"{met} of {len(item['reasons'])} criteria met · details"
        with body.expander(label):
            if not listing:
                for reason in item["reasons"]:
                    rw, rc = REASON_WORD[reason["ok"]]
                    st.markdown(f"<div class='reason'>{chip(rw, rc)} {esc(reason['text'])}</div>",
                                unsafe_allow_html=True)
            if card.get("issues") and not card.get("reviewed"):
                st.markdown("<div class='callout amber'><b>Profile not yet checked by HR:</b> "
                            + esc("; ".join(card["issues"])) + "</div>", unsafe_allow_html=True)
            st.table(criteria_rows(card, item.get("relevant_years")), hide_index=True)
            if not listing and llm_status["available"] and st.button("Explain with AI", key=f"explain-{rid}"):
                with st.spinner("Asking the AI…"):
                    try:
                        explanation = api("POST", "/api/search/explain", timeout=600,
                                          json={"resume_id": rid, "query_text": query_text})
                        st.markdown(f"<div class='callout'>{esc(explanation['fit_summary'])}</div>",
                                    unsafe_allow_html=True)
                        for strength in explanation["strengths"]:
                            st.markdown(f"<div class='reason'>{chip('Strength', 'good')} {esc(strength)}</div>",
                                        unsafe_allow_html=True)
                        for gap in explanation["gaps"]:
                            st.markdown(f"<div class='reason'>{chip('Gap', 'amber')} {esc(gap)}</div>",
                                        unsafe_allow_html=True)
                    except RuntimeError as error:
                        st.error(str(error))


def results_table(items: list[dict], searching: bool) -> None:
    """One page of people as a table; the first column ticks them for Actions."""
    import pandas as pd

    rows = []
    for item in items:
        card = item["candidate"]
        row = {"Select": item["resume_id"] in st.session_state.picked,
               "Name": card.get("name") or card.get("filename"), "Pool": POOLS[group_of(card)],
               "Current role": card.get("current_title") or "", "Company": card.get("current_company") or "",
               "Experience": card.get("total_exp_years"), "Location": card.get("location") or "",
               "Qualification": card.get("post_graduation") or card.get("graduation") or ""}
        if searching:
            row["Match"] = f"{match_band(item)} · {item['score']:.0f}"
        row["Status"] = card_status(card)[0]
        rows.append(row)
    frame = pd.DataFrame(rows)
    shown = hashlib.sha1("|".join(i["resume_id"] for i in items).encode()).hexdigest()[:12]
    edited = st.data_editor(
        frame, key=f"tbl-{shown}-{st.session_state.pick_v}", hide_index=True, width="stretch",
        disabled=[c for c in frame.columns if c != "Select"], height=min(36 * len(rows) + 40, 950),
        column_config={"Select": st.column_config.CheckboxColumn("", width="small", help="Select for Actions"),
                       "Experience": st.column_config.NumberColumn("Experience", format="%.1f yrs"),
                       "Name": st.column_config.TextColumn("Name", width="medium"),
                       "Current role": st.column_config.TextColumn("Current role", width="medium")})
    for item, ticked in zip(items, edited["Select"].tolist()):
        if ticked:
            st.session_state.picked[item["resume_id"]] = item
        else:
            st.session_state.picked.pop(item["resume_id"], None)


def _go_to(key: str, page: int) -> None:
    st.session_state[f"{key}-page"] = page


def paginate(total: int, key: str, signature: str) -> tuple[int, int, int]:
    """(start, end, pages) of the current page; back to page 1 when the list changes."""
    if st.session_state.get(f"{key}-sig") != signature:
        st.session_state[f"{key}-sig"] = signature
        st.session_state[f"{key}-page"] = 1
    size = st.session_state.setdefault(f"{key}-size", 25)
    pages = max(1, -(-total // size))
    page = min(max(1, st.session_state.get(f"{key}-page", 1)), pages)
    st.session_state[f"{key}-page"] = page
    return (page - 1) * size, min(total, page * size), pages


def page_controls(total: int, key: str, start: int, end: int, pages: int) -> None:
    page = st.session_state[f"{key}-page"]
    c1, c2, c3, c4, c5 = st.columns([1.2, 2.4, 1, 1.4, 1], vertical_alignment="center")
    c1.selectbox("Rows per page", PAGE_SIZES, key=f"{key}-size", on_change=_go_to, args=(key, 1))
    c2.markdown(f"<span class='count'>Showing {start + 1}–{end} of {total}</span>", unsafe_allow_html=True)
    c3.button("‹ Previous", key=f"{key}-prev", disabled=page <= 1, on_click=_go_to, args=(key, page - 1),
              width="stretch")
    c4.selectbox("Page", list(range(1, pages + 1)), key=f"{key}-page", label_visibility="collapsed",
                 format_func=lambda p: f"Page {p} of {pages}")
    c5.button("Next ›", key=f"{key}-next", disabled=page >= pages, on_click=_go_to, args=(key, page + 1),
              width="stretch")


def run_search(request: dict) -> dict:
    """Search, remembering the last few answers so that ticking a box does not search again."""
    cache = st.session_state.setdefault("search-cache", {})
    signature = json.dumps(request, sort_keys=True, default=str)
    if signature not in cache:
        cache[signature] = api("POST", "/api/search", timeout=120, json=request)
        while len(cache) > 12:
            cache.pop(next(iter(cache)))
    return cache[signature]


def candidates_page() -> None:
    """Everyone in one place: search (plain English or a JD) or just filter, as cards or a table, with Actions on
    the ticked people. The Show switch picks everyone, the internal pool or the external pool."""
    key = "cand"
    kpi_tiles()
    top1, top2 = st.columns([4, 1.1], vertical_alignment="bottom")
    group = scope_control("cand-scope", top1)
    if USER["can_edit"]:
        if top2.button("＋ Add CVs", type="primary", width="stretch"):
            add_cvs_dialog()
        st.session_state.pop("read-done", None)  # a full refresh already shows the new CVs
        cv_progress()
        details_followup(api("GET", "/api/resumes")["resumes"])
    title = SCOPE_TITLES[group]
    panel_col, main_col = st.columns([1.05, 3.6], gap="medium")
    with panel_col:
        panel = filter_panel(key, group)
    with main_col:
        q1, q2, q3 = st.columns([7, 1.1, 1.4], vertical_alignment="bottom")
        hint = {"employee": "e.g. IEC expert for a health programme, 5+ years",
                "candidate": "e.g. Tender executive with GeM experience, 5+ years, Delhi"}.get(
            group, "e.g. Project manager for an e-governance programme, 10+ years, Delhi")
        query = q1.text_input(f"Search {title.lower()}", placeholder=hint, key=f"{key}-query")
        run = q2.button("Search", type="primary", width="stretch", key=f"{key}-run")
        with q3.popover("Upload a JD", width="stretch"):
            jd = st.file_uploader("Job description (PDF/DOCX)", type=["pdf", "docx"], key=f"{key}-jd")
        o1, o2, _ = st.columns([2.2, 1.8, 3])
        use_llm = o1.toggle("Use AI to read the query", value=False, disabled=not llm_status["available"],
                            key=f"{key}-llm", help="Adds related keywords and reads JDs better. Takes a few seconds (longer with a local model).")
        include_weak = o2.toggle("Show weak matches", value=False, key=f"{key}-weak",
                                 help="Also list people with a different function or low relevance.")
        if run:
            if not query.strip() and jd is None:
                st.session_state.pop(f"{key}-parsed", None)  # empty search: list everyone matching the filters
            else:
                with st.spinner("Reading your request…"):
                    try:
                        files = {"jd_file": (jd.name, jd.getvalue())} if jd is not None else None
                        parsed = api("POST", "/api/search/parse", timeout=600,
                                     data={"query": query, "use_llm": str(use_llm).lower()}, files=files)
                    except RuntimeError as error:
                        st.error(str(error))
                    else:
                        st.session_state[f"{key}-parsed"] = parsed
                        st.session_state[f"{key}-pending"] = parsed  # location/education/experience → panel
                        st.rerun()

        parsed = st.session_state.get(f"{key}-parsed") or {}
        if parsed:
            st.markdown(query_chips(parsed), unsafe_allow_html=True)
            for note in parsed.get("notes") or []:
                st.caption(note)
            with st.expander("Refine the search terms", expanded=False):
                with st.form(f"{key}-terms", border=False):
                    edited = edit_terms(parsed, taxonomy_options(TOKEN))
                    if st.form_submit_button("Apply", type="primary"):
                        st.session_state[f"{key}-parsed"] = {**parsed, **edited}
                        st.rerun()

        check = panel.pop("_check")
        name_filter = panel.pop("_name")
        # The panel owns location, education, experience and team leading; the query adds the rest.
        request_filters = {**{k: v for k, v in parsed.items() if k not in (
            "locations", "degrees", "min_total_exp", "max_total_exp", "team_lead_required")}, **panel,
            "category": group}
        request_filters.setdefault("text", "")
        results = run_search({"parsed": request_filters, "top_k": 200 if parsed else 2000,
                              "include_weak": include_weak, "masked": masked_now()})
        searching = not results.get("listing")
        items = results["results"]
        if check != "All":
            items = [i for i in items if (card_status(i["candidate"])[0] in ("Verified", "Reviewed by HR"))
                     == (check == "Verified")]
        if name_filter:
            items = [i for i in items if name_filter in " ".join(
                str(i["candidate"].get(k) or "") for k in ("name", "current_company", "filename")).lower()]
        for item in items:
            item["listing"] = results.get("listing")

        h1, h2, h3, h4 = st.columns([2.6, 1.4, 1.3, 1.6], vertical_alignment="bottom")
        if searching:
            groups = {"Strong": 0, "Possible": 0, "Weak": 0}
            for item in items:
                groups[match_band(item)] += 1
            h1.markdown(f"<span class='label'>RESULTS</span><span class='count'>{groups['Strong']} strong · "
                        f"{groups['Possible']} possible · {groups['Weak']} weak</span>", unsafe_allow_html=True)
        else:
            h1.markdown(f"<span class='label'>{esc(title.upper())}</span><span class='count'>{len(items)} people"
                        "</span>", unsafe_allow_html=True)
        sorts = list(SORTS) if searching else list(SORTS)[1:]
        sort = h2.selectbox("Sort by", sorts, key=f"{key}-sort-{'q' if searching else 'all'}")
        view = h3.segmented_control("View", ["Cards", "Table"], key=f"{key}-view", default="Cards") or "Cards"
        # Filled after the list, so the ticks made in the table on this run are counted.
        actions_slot, selection_slot = h4.empty(), st.empty()

        left_out = [f"{n} {reason}" for reason, n in results["excluded"].items() if not reason.startswith("not in ")]
        if left_out:
            st.caption("Left out: " + ", ".join(left_out))
        if not items:
            if not filter_options(TOKEN, group or "all")["profiles"]:
                where = ("Add them with <b>＋ Add CVs</b> and <b>Internal pool</b> selected, or move a person here "
                         "with Actions." if group == "employee" else "Add them with <b>＋ Add CVs</b>.")
                st.markdown(f"<div class='callout'>No CVs in the {esc(title.lower())} yet. {where}</div>",
                            unsafe_allow_html=True)
            else:
                st.markdown("<div class='callout'>No one passed these filters. Remove a filter on the left"
                            + ("" if not searching else ", or turn on <b>Show weak matches</b>")
                            + ".</div>", unsafe_allow_html=True)
            show_selection(actions_slot, selection_slot)
            return
        items = sort_items(items, sort)
        signature = hashlib.sha1(("|".join(i["resume_id"] for i in items) + sort).encode()).hexdigest()
        start, end, pages = paginate(len(items), key, signature)
        query_text = (results.get("interpreted_query") or {}).get("text", "")
        if view == "Table":
            results_table(items[start:end], searching)
        else:
            for item in items[start:end]:
                show_card(item, query_text)
        page_controls(len(items), key, start, end, pages)
        show_selection(actions_slot, selection_slot)


def show_selection(actions_slot, selection_slot) -> None:
    picked = list(st.session_state.picked.values())
    pool_actions(actions_slot.container(), picked)
    if picked:
        with selection_slot.container():
            s1, s2 = st.columns([5, 1], vertical_alignment="center")
            s1.caption(f"{len(picked)} selected (kept across pages and searches): "
                       + ", ".join(esc(p["candidate"].get("name") or p["candidate"].get("filename"))
                                   for p in picked[:6]) + (" …" if len(picked) > 6 else ""))
            s2.button("Clear selection", type="tertiary", on_click=clear_picked, key="clear-picked")


# ------------------------------------------------------------- profile

def show_profile(resume_id: str, key: str) -> None:
    """One person's profile: checks, the 9 criteria, work history, then remarks and corrections."""
    masked = masked_now()
    profile = api("GET", f"/api/candidates/{resume_id}?masked={str(masked).lower()}")
    word, colour = profile_status(profile)
    contacts = [profile.get("email"), profile.get("phone")]
    contact_text = "Contact details hidden" if masked else " · ".join(filter(None, contacts))
    st.markdown(f"<div class='nm' style='font-size:22px'>{esc(profile.get('name') or profile['filename'])}"
                f" &nbsp;{chip(word, colour)}{group_tag(profile)}</div><div class='ttl'>"
                + esc(" · ".join(filter(None, [profile.get("current_title"), contact_text]))) + "</div>",
                unsafe_allow_html=True)
    issues = [i for i in profile.get("validation") or [] if i["level"] in ("fail", "warn")]
    notes = [i for i in profile.get("validation") or [] if i["level"] in ("minor", "info")]
    fyi = [i for i in profile.get("validation") or [] if i["level"] == "note"]
    if issues and not profile.get("reviewed"):
        st.markdown("<div class='callout amber'><b>Please check against the CV:</b><ul>"
                    + "".join(f"<li>{esc(i['message'])}</li>" for i in issues) + "</ul></div>",
                    unsafe_allow_html=True)
    elif issues:
        st.markdown("<div class='callout good'><b>Reviewed by HR.</b> Earlier flags: "
                    + esc("; ".join(i["message"] for i in issues)) + "</div>", unsafe_allow_html=True)
    if fyi:
        st.markdown("<div class='callout'><b>For information</b> (no review needed; CVs are often not fully up to "
                    "date): " + esc("; ".join(i["message"] for i in fyi)) + "</div>", unsafe_allow_html=True)
    cv_buttons(st.container(), resume_id, stretch=True)
    if USER["can_edit"]:
        b1, b2, b3 = st.columns([1.2, 1, 1.6])
        if issues and not profile.get("reviewed") and b1.button(
                "Mark as checked", type="primary", width="stretch", key=f"{key}-chk-{resume_id}",
                help="You have checked the flagged fields against the CV (correct them below first if needed)."):
            api("PATCH", f"/api/candidates/{resume_id}", json={"reviewed": True})
            st.session_state.pop("search-cache", None)
            st.rerun()
        if b2.button("Read this CV again", width="stretch", key=f"{key}-rp-{resume_id}"):
            api("POST", f"/api/resumes/{resume_id}/reprocess")
            st.toast("Queued.")
        b3.caption(f"{POOLS[group_of(profile)]} · change with Actions → Joined / Left PMC")
    hr = profile.get("hr_details") or {}
    pmc, current = hr.get("pmc") or {}, hr.get("current") or {}
    if profile.get("needs_pmc_details"):
        st.markdown("<div class='callout amber'><b>PMC details missing.</b> Add the designation and joining date "
                    "with Actions → PMC details, so the PMC-format CV shows the current PMC job.</div>",
                    unsafe_allow_html=True)
    if pmc:
        since = f"since {pmc['joined_on']}" if pmc.get("joined_on") else ""
        until = f"until {pmc['left_on']}" if pmc.get("left_on") else ""
        st.markdown("<div class='callout good'><b>At PMC:</b> " + esc(" · ".join(filter(None, [
            pmc.get("designation"), since, until, pmc.get("department"), pmc.get("project_role"), pmc.get("location"),
            pmc.get("employee_id") and f"ID {pmc['employee_id']}", pmc.get("pmc_email"), pmc.get("notes")])))
            + "</div>", unsafe_allow_html=True)
    if current:
        words = {"current_title": "Title", "current_company": "Company", "joined_current_on": "Joined",
                 "current_role": "Role", "location": "Location", "total_exp_years": "Experience (yrs)",
                 "notes": "Notes"}
        st.markdown("<div class='callout'><b>Added by HR:</b> " + esc(" · ".join(
            f"{words[k]}: {v}" for k, v in current.items() if k in words)) + "</div>", unsafe_allow_html=True)
    if profile.get("summary"):
        st.write(profile["summary"])
    st.table(criteria_rows(profile), hide_index=True)
    st.markdown("**Work history**")
    st.dataframe([{"Title": e["title"], "Company": e["company"], "From": e["start_ym"], "To": e["end_ym"],
                   "Employer sector": short_sector(e["subsector"] or e["sector"] or ""),
                   "Client domain": (e.get("domain") or "").split(" > ")[-1],
                   "Function": e["function"], "Internship": "yes" if e.get("is_internship") else "",
                   "Team": e["team_size"]} for e in profile["experiences"]],
                 width="stretch", hide_index=True)
    st.markdown("**Skills:** " + (", ".join(profile.get("skills") or []) or "—"))
    if not USER["can_edit"]:
        return
    with st.expander("Remarks and corrections", expanded=bool(issues and not profile.get("reviewed"))):
        st.caption("Corrections are kept even if the CV is read again.")
        with st.form(f"{key}-edit-{resume_id}", border=False):
            remarks = st.text_area("Remarks", profile.get("remarks") or "", height=100)
            c1, c2 = st.columns(2)
            name = c1.text_input("Name", profile.get("name") or "")
            location = c2.text_input("Location", profile.get("location") or "")
            total = c1.number_input("Total experience (yrs)", 0.0, 60.0, float(profile.get("total_exp_years") or 0), 0.5)
            team_lead = c2.checkbox("Team leading experience", value=bool(profile.get("team_lead")))
            graduation = c1.text_input("Graduation", profile.get("graduation") or "")
            post_graduation = c2.text_input("Post graduation", profile.get("post_graduation") or "")
            expertise = st.text_input("Areas of expertise (comma separated)", ", ".join(profile.get("expertise") or []))
            if st.form_submit_button("Save", type="primary"):
                changes = {
                    "remarks": remarks, "name": name or None, "location": location or None,
                    "total_exp_years": total or None, "graduation": graduation or None,
                    "post_graduation": post_graduation or None,
                    "expertise": [e.strip() for e in expertise.split(",") if e.strip()], "team_lead": team_lead,
                }
                current = {"remarks": profile.get("remarks") or "", "name": profile.get("name"),
                           "location": profile.get("location"), "total_exp_years": profile.get("total_exp_years"),
                           "graduation": profile.get("graduation"), "post_graduation": profile.get("post_graduation"),
                           "expertise": profile.get("expertise") or [], "team_lead": bool(profile.get("team_lead"))}
                changed = {k: v for k, v in changes.items() if v != current[k]}
                if changed:
                    api("PATCH", f"/api/candidates/{resume_id}", json=changed)
                    st.session_state.pop("search-cache", None)
                    filter_options.clear()
                    st.toast("Saved.")
                    st.rerun()
                else:
                    st.info("Nothing changed.")
    with st.expander("Extraction details (for admins)"):
        st.caption(f"Read by: {profile.get('extraction_method')} · quality score {profile.get('quality_score')}")
        for i in notes:
            st.caption(i["message"])


# ------------------------------------------------------- forms: PMC details and HR's own details
# Kept on the CV record by the API (backend/hr_details.py): they win over what was read from the CV, survive
# "Read again", and can be filled in before the CV has been read.

def person_from_card(card: dict) -> dict:
    return {"resume_id": card["resume_id"], "name": card.get("name") or card.get("filename"),
            "current_title": card.get("current_title"), "current_company": card.get("current_company"),
            "total_exp_years": card.get("total_exp_years"), "category": group_of(card)}


def person_from_row(row: dict) -> dict:
    return {"resume_id": row["id"], "name": row.get("name") or row["filename"],
            "current_title": row.get("current_title"), "current_company": row.get("current_company"),
            "total_exp_years": row.get("total_exp_years"), "category": group_of(row)}


def _as_date(value: str | None):
    if not value:
        return None
    parts = value.split("-")
    return date(int(parts[0]), int(parts[1]), int(parts[2]) if len(parts) > 2 else 1)


def _details_of(resume_id: str) -> dict:
    return api("GET", f"/api/resumes/{resume_id}/details?masked={str(masked_now()).lower()}")["details"]


def _cv_says(person: dict) -> str:
    job = " @ ".join(filter(None, [person.get("current_title"), person.get("current_company")])) or "no current job"
    return f"The CV says: {job}, {fmt_years(person.get('total_exp_years'))} experience."


def _save_all(people: list[dict], save) -> None:
    """Run save(person) for everyone; show what failed, else close the form and refresh the list."""
    errors = []
    for person in people:
        try:
            save(person)
        except RuntimeError as error:
            errors.append(f"{person['name']}: {error}")
    if errors:
        for error in errors:
            st.error(error)
        return
    st.toast(f"Saved for {len(people)} {'person' if len(people) == 1 else 'people'}.")
    pool_changed()


@st.dialog("PMC employee details", width="large")
def joined_dialog(people: list[dict]) -> None:
    """Joined PMC (moves to the internal pool) or update the PMC details of an employee."""
    st.caption("The PMC job becomes the person's current job: the top row of the employment record in their "
               "PMC-format CV. Fields marked * are required.")
    today = date.today()
    with st.form("joined-pmc", border=False):
        values = {}
        for person in people:
            details = _details_of(person["resume_id"])
            pmc, current = details.get("pmc") or {}, details.get("current") or {}
            rid = person["resume_id"]
            with st.expander(person["name"], expanded=len(people) <= 3):
                st.caption(_cv_says(person))
                up_to_date = st.checkbox(UP_TO_DATE, bool(pmc.get("cv_up_to_date")), key=f"j-ok-{rid}",
                                         help="Tick if the CV already shows the current PMC job; the fields below "
                                              "are then ignored.")
                c1, c2 = st.columns(2)
                designation = c1.text_input("Job title at PMC *", pmc.get("designation", ""), key=f"j-des-{rid}",
                                            placeholder="e.g. Senior Consultant")
                joined_on = c2.date_input("Date of joining PMC *", _as_date(pmc.get("joined_on")), key=f"j-on-{rid}",
                                          min_value=date(1980, 1, 1), max_value=today, format="DD/MM/YYYY")
                department = c1.text_input("Department / practice", pmc.get("department", ""), key=f"j-dep-{rid}",
                                           placeholder="e.g. e-Governance")
                project_role = c2.text_input("Role on current project", pmc.get("project_role", ""),
                                             key=f"j-role-{rid}", placeholder="e.g. PMU lead, JK RAMP")
                location = c1.text_input("Work location", pmc.get("location", ""), key=f"j-loc-{rid}")
                employee_id = c2.text_input("Employee ID", pmc.get("employee_id", ""), key=f"j-id-{rid}")
                pmc_email = c1.text_input("PMC email", pmc.get("pmc_email", ""), key=f"j-mail-{rid}")
                total = c2.number_input("Total experience now (years)", 0.0, 60.0,
                                        float(current.get("total_exp_years") or person.get("total_exp_years") or 0),
                                        0.5, key=f"j-exp-{rid}",
                                        help="Including the time at PMC. The CV may be out of date.")
                summary = st.text_area("Summary of work at PMC", pmc.get("work_summary", ""), key=f"j-sum-{rid}",
                                       height=80, placeholder="Projects, role and main responsibilities at PMC")
                values[rid] = ({"designation": designation, "joined_on": joined_on.isoformat() if joined_on else "",
                                "department": department, "project_role": project_role, "location": location,
                                "employee_id": employee_id, "pmc_email": pmc_email, "work_summary": summary,
                                "notes": pmc.get("notes", ""), "up_to_date": up_to_date},
                               {**current, "total_exp_years": total if total and abs(
                                   total - float(person.get("total_exp_years") or 0)) > 0.05
                                else current.get("total_exp_years")})
        submitted = st.form_submit_button("Save", type="primary", width="stretch")
    if submitted:
        def save(person):
            pmc_values, current_values = values[person["resume_id"]]
            if pmc_values.pop("up_to_date"):
                api("PUT", f"/api/resumes/{person['resume_id']}/details",
                    json={"pmc": {"cv_up_to_date": True}})
                if person.get("category") != "employee":
                    api("PATCH", f"/api/candidates/{person['resume_id']}", json={"category": "employee"})
                return
            api("POST", f"/api/resumes/{person['resume_id']}/joined-pmc", json=pmc_values)
            api("PUT", f"/api/resumes/{person['resume_id']}/details", json={"current": current_values})
        _save_all(people, save)


@st.dialog("Left PMC")
def left_dialog(people: list[dict]) -> None:
    """Moves PMC employees to the external pool; their PMC job ends on the exit date."""
    st.markdown("**" + ", ".join(esc(p["name"]) for p in people) + "**")
    wrong_pool = st.checkbox("Never worked at PMC (was added to the internal pool by mistake)")
    left_on = st.date_input("Last working day at PMC", None, max_value=date.today(), format="DD/MM/YYYY",
                            disabled=wrong_pool)
    notes = st.text_area("Notes (optional)", height=70, disabled=wrong_pool)
    if st.button("Move to external pool", type="primary", width="stretch",
                 disabled=not (wrong_pool or left_on)):
        def save(person):
            if wrong_pool:
                try:
                    api("PATCH", f"/api/candidates/{person['resume_id']}", json={"category": "candidate"})
                except RuntimeError:
                    pass  # not read yet: the pool is changed all the same
            else:
                api("POST", f"/api/resumes/{person['resume_id']}/left-pmc",
                    json={"left_on": left_on.isoformat(), "notes": notes or None})
        _save_all(people, save)


@st.dialog("Add / correct details", width="large")
def details_dialog(people: list[dict]) -> None:
    """Anything HR wants stated explicitly; wins over what was read from the CV and is used in the PMC-format CV."""
    st.caption("Fill in only what the CV doesn't say or gets wrong. Empty fields keep what was read from the CV.")
    with st.form("hr-details", border=False):
        values = {}
        for person in people:
            current = _details_of(person["resume_id"]).get("current") or {}
            rid = person["resume_id"]
            with st.expander(person["name"], expanded=len(people) <= 3):
                st.caption(_cv_says(person))
                c1, c2 = st.columns(2)
                title = c1.text_input("Current job title", current.get("current_title", ""), key=f"d-title-{rid}")
                company = c2.text_input("Current company", current.get("current_company", ""), key=f"d-co-{rid}")
                joined = c1.date_input("Joined the current company on", _as_date(current.get("joined_current_on")),
                                       key=f"d-on-{rid}", min_value=date(1980, 1, 1), max_value=date.today(),
                                       format="DD/MM/YYYY")
                location = c2.text_input("Location", current.get("location", ""), key=f"d-loc-{rid}")
                total = c1.number_input("Total experience (years, 0 = as in the CV)", 0.0, 60.0,
                                        float(current.get("total_exp_years") or 0), 0.5, key=f"d-exp-{rid}")
                role = st.text_area("Role and responsibilities in the current job", current.get("current_role", ""),
                                    key=f"d-role-{rid}", height=70)
                notes = st.text_area("Anything else to state in the CV", current.get("notes", ""),
                                     key=f"d-notes-{rid}", height=70)
                values[rid] = {"current_title": title, "current_company": company,
                               "joined_current_on": joined.isoformat() if joined else "", "location": location,
                               "total_exp_years": total or None, "current_role": role, "notes": notes}
        submitted = st.form_submit_button("Save", type="primary", width="stretch")
    if submitted:
        _save_all(people, lambda person: api("PUT", f"/api/resumes/{person['resume_id']}/details",
                                              json={"current": values[person["resume_id"]]}))


@st.dialog("CV details (Form 5)", width="large")
def cv_details_dialog(person: dict) -> None:
    """What goes on the person's Form 5 CV. Prefilled with what the system would use; saved values win."""
    rid = person["resume_id"]
    try:
        data = api("GET", f"/api/resumes/{rid}/cv-fields?masked={str(masked_now()).lower()}")
    except RuntimeError as error:
        st.error(str(error))
        return
    fields, saved = data["fields"], data["saved"]
    st.markdown(f"**{esc(person['name'])}**")
    st.caption("Prefilled with what the system read from the CV; change anything. Employment record and education "
               "come from the profile (and the PMC details).")
    with st.form(f"cv-{rid}", border=False):
        c1, c2 = st.columns(2)
        position = c1.text_input("Position (default for this person)", saved.get("position") or fields["position"])
        dob_value = saved.get("date_of_birth") or ("" if fields["date_of_birth"] == "Withheld"
                                                    else fields["date_of_birth"])
        dob = c2.text_input("Date of birth", dob_value, help="Hidden in masked CVs.",
                            disabled=bool(fields["masked"] and not saved.get("date_of_birth") and
                                          fields["date_of_birth"] == "Withheld"))
        languages = c1.text_input("Languages known", saved.get("languages") or fields["languages"],
                                  placeholder="e.g. English, Hindi")
        countries = c2.text_input("Countries of work experience", saved.get("countries") or fields["countries"])
        brief = st.text_area("Brief profile", saved.get("brief_profile") or fields["brief_profile"], height=110)
        st.markdown("**Work undertaken that best illustrates capability** (one row per project)")
        import pandas as pd

        columns = {"name": "Project", "year": "Year", "location": "Location", "client": "Client",
                   "position": "Position held", "features": "Main features", "activities": "Activities performed"}
        projects = pd.DataFrame(saved.get("projects") or fields["projects"] or [{}], columns=list(columns))
        edited = st.data_editor(projects.rename(columns=columns), num_rows="dynamic", hide_index=True,
                                width="stretch", key=f"cv-projects-{rid}")
        submitted = st.form_submit_button("Save", type="primary", width="stretch")
    if submitted:
        rows = edited.rename(columns={v: k for k, v in columns.items()}).fillna("").to_dict("records")
        values = {"position": position, "date_of_birth": dob, "languages": languages, "countries": countries,
                  "brief_profile": brief, "projects": [{k: str(v) for k, v in r.items()} for r in rows]}
        try:
            api("PUT", f"/api/resumes/{rid}/details", json={"cv": values})
        except RuntimeError as error:
            st.error(str(error))
            return
        st.toast("CV details saved.")
        pool_changed()


def details_followup(resumes: list[dict]) -> None:
    """After an upload: ask for the details HR may want to add. And always: employees still missing PMC details."""
    by_id = {r["id"]: r for r in resumes}
    added = st.session_state.get("just-added")
    if added:
        people = [person_from_row(by_id[i]) for i in added["ids"] if i in by_id]
        if not people:
            st.session_state.pop("just-added", None)
        else:
            internal = added["pool"] == "employee"
            text = (f"<b>{len(people)} CV(s) added to the internal pool.</b> PMC employees' CVs are usually out of "
                    "date and may still show a previous employer as the current one. Add each person's PMC "
                    "designation, joining date and role so their PMC-format CV is up to date." if internal else
                    f"<b>{len(people)} CV(s) added.</b> Anything the CVs don't say or get wrong (current title, "
                    "company, joining date, role)? Add it now; it is used in the PMC-format CV.")
            st.markdown(f"<div class='callout{' amber' if internal else ''}'>{text}</div>", unsafe_allow_html=True)
            b1, b2, _ = st.columns([1.3, 1, 4])
            if b1.button("Add PMC details" if internal else "Add details", type="primary", key="followup-add",
                         width="stretch"):
                (joined_dialog if internal else details_dialog)(people)
            if b2.button("Later", key="followup-later", width="stretch"):
                st.session_state.pop("just-added", None)
                st.rerun()
    waiting = [r for r in resumes if r.get("needs_pmc_details") and r["status"] != "failed"
               and r["id"] not in ((added or {}).get("ids") or [])]
    if waiting:
        n1, n2 = st.columns([5, 1.3], vertical_alignment="center")
        n1.markdown(f"<div class='callout amber'><b>{len(waiting)} PMC employee(s) still need their PMC details</b> "
                    "(designation and joining date): " + ", ".join(esc(person_from_row(r)["name"]) for r in waiting[:5])
                    + (" …" if len(waiting) > 5 else "") + "</div>", unsafe_allow_html=True)
        if n2.button("Add PMC details", key="needs-pmc", width="stretch"):
            joined_dialog([person_from_row(r) for r in waiting[:10]])


# ------------------------------------------------------- actions, adding CVs, progress

def seconds_since(iso: str | None) -> float:
    if not iso:
        return 0.0
    return max(0.0, (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds())


def fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return ""
    return f"{seconds:.0f} s" if seconds < 90 else f"{seconds / 60:.1f} min"


@st.fragment(run_every="5s")
def cv_progress() -> None:
    """While CVs are being read: a progress bar. CVs that could not be read: listed, with Read again / Delete.
    Refreshes the whole page once reading is finished."""
    resumes = api("GET", "/api/resumes")["resumes"]
    waiting = [r for r in resumes if r["status"] == "queued"]
    running = [r for r in resumes if r["status"] == "processing"]
    failed = [r for r in resumes if r["status"] == "failed"]
    if waiting or running:
        st.session_state["was-reading"] = True
        timings = [r["processing_seconds"] for r in resumes if r.get("processing_seconds")]
        average = sum(timings) / len(timings) if timings else 75.0
        remaining = len(waiting) * average + sum(max(0.0, average - seconds_since(r.get("started_at")))
                                                 for r in running)
        busy = len(waiting) + len(running)
        st.progress((len(resumes) - busy) / len(resumes),
                    text=f"**Reading {busy} CV(s)** · about {fmt_duration(remaining)} left"
                         + (f" · now: {running[0]['filename']}" if running else ""))
    elif st.session_state.pop("was-reading", False):
        # Not st.rerun(scope="app"): a full refresh would close a form HR may have open (e.g. Add CVs).
        st.session_state.pop("search-cache", None)
        filter_options.clear()
        st.session_state["read-done"] = True
    if st.session_state.get("read-done") and not (waiting or running):
        d1, d2 = st.columns([4, 1.3], vertical_alignment="center")
        d1.markdown("<div class='callout good'>Reading finished.</div>", unsafe_allow_html=True)
        if d2.button("Show the new CVs", key="read-done-btn", width="stretch"):
            st.session_state.pop("read-done", None)
            st.rerun(scope="app")
    if failed:
        with st.expander(f"{len(failed)} CV(s) could not be read"):
            for r in failed:
                c1, c2, c3 = st.columns([5, 1, 1], vertical_alignment="center")
                c1.markdown(f"**{esc(r['filename'])}** · {esc(r.get('error') or 'unknown error')}")
                if c2.button("Read again", key=f"fail-rp-{r['id']}", width="stretch"):
                    api("POST", f"/api/resumes/{r['id']}/reprocess")
                    st.rerun(scope="fragment")
                if USER["is_admin"] and c3.button("Delete", key=f"fail-del-{r['id']}", width="stretch"):
                    api("POST", "/api/resumes/delete", json={"ids": [r["id"]]})
                    st.rerun(scope="fragment")


def fetch_file(path: str) -> tuple[str, bytes]:
    """(file name, bytes) of a CV download from the API."""
    response = requests.get(f"{BACKEND}{path}", timeout=120, headers={"Authorization": f"Bearer {TOKEN}"})
    if response.status_code >= 400:
        raise RuntimeError(f"Could not download ({response.status_code}).")
    disposition = response.headers.get("content-disposition", "")
    name = disposition.split("filename*=UTF-8''")[-1] if "filename*=" in disposition else "cv"
    return unquote(name), response.content


def cvs_zip(ids: list[str], pmc_format: bool) -> bytes:
    """Several CVs in one zip: the original files, or PMC's standard format. Masked unless contacts are on."""
    masked = str(masked_now()).lower()
    buffer, used = io.BytesIO(), set()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for rid in ids:
            path = (f"/api/resumes/{rid}/standard-cv?masked={masked}" if pmc_format
                    else f"/api/resumes/{rid}/file?download=1&masked={masked}")
            try:
                name, content = fetch_file(path)
            except RuntimeError:
                continue
            stem, _, ext = name.rpartition(".")
            unique, n = name, 1
            while unique in used:
                n += 1
                unique = f"{stem} ({n}).{ext}"
            used.add(unique)
            archive.writestr(unique, content)
    return buffer.getvalue()


def pool_changed() -> None:
    """After an action: forget cached searches and filter counts, clear the ticks, show the new list."""
    st.session_state.pop("search-cache", None)
    st.session_state.pop("pick-zip", None)
    filter_options.clear()
    clear_picked()
    st.rerun()


def pool_actions(container, chosen: list[dict]) -> None:
    """The Actions menu for the ticked people (one or many)."""
    ids = [i["resume_id"] for i in chosen]
    one = chosen[0] if len(chosen) == 1 else None
    label = f"Actions · {len(chosen)} selected" if chosen else "Actions"
    with container.popover(label, width="stretch", disabled=not chosen,
                           help=None if chosen else "Tick one or more people first"):
        word = " (masked)" if masked_now() else ""
        if one:
            card = one["candidate"]
            st.markdown(f"**{esc(card.get('name') or card.get('filename'))}**")
            if st.button("Edit profile" if USER["can_edit"] else "View profile", width="stretch",
                         key="act-profile"):
                profile_dialog(one["resume_id"])
            try:
                links = cv_links(one["resume_id"])
            except RuntimeError as error:
                st.caption(str(error))
            else:
                position = st.text_input("Position on the CV", key=f"act-pos-{one['resume_id']}",
                                         placeholder=card.get("current_title") or "e.g. Team Leader",
                                         help="The position being bid for. Empty: the one saved in CV details, "
                                              "else the current title.")
                cv_buttons(st.container(), one["resume_id"], position=position, menu=False)
                if USER["can_edit"] and st.button("CV details", width="stretch", key="act-cv",
                                                  help="What goes on the Form 5 CV: position, date of birth, "
                                                       "languages, countries, brief profile, projects"):
                    cv_details_dialog(person_from_card(card))
        else:
            st.markdown(f"**{len(chosen)} people selected**")
            z1, z2 = st.columns(2)
            if z1.button("CVs (zip)", width="stretch", key="act-zip", help="The original files in one zip" + word):
                with st.spinner("Preparing…"):
                    st.session_state["pick-zip"] = ("CVs.zip", cvs_zip(ids, False))
            if z2.button("PMC format (zip)", width="stretch", key="act-zip-pmc",
                         help="Every selected CV in PMC's Form 5 (Word)" + word):
                with st.spinner("Writing the CVs…"):
                    st.session_state["pick-zip"] = ("CVs - PMC format.zip", cvs_zip(ids, True))
            if st.session_state.get("pick-zip"):
                name, content = st.session_state["pick-zip"]
                st.download_button(f"Save {name}", content, file_name=name, mime="application/zip",
                                   type="primary", width="stretch", key="act-zip-save")
        st.download_button(f"Export to Excel ({len(chosen)})", export_excel(chosen) if chosen else b"",
                           file_name=f"Candidates {date.today():%d %b %Y}.xlsx", width="stretch", key="act-xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                           help="HR's 9 screening criteria side by side" + word)
        if not USER["can_edit"]:
            return
        st.divider()
        employees = [person_from_card(i["candidate"]) for i in chosen if group_of(i["candidate"]) == "employee"]
        others = [person_from_card(i["candidate"]) for i in chosen if group_of(i["candidate"]) != "employee"]
        if st.button("Add / correct details", width="stretch", key="act-details",
                     help="State things explicitly: current title, company, joining date, role, notes for the CV"):
            details_dialog(employees + others)
        if employees and st.button("PMC details", width="stretch", key="act-pmc",
                                   help="Designation, joining date, department and role at PMC"):
            joined_dialog(employees)
        m1, m2 = st.columns(2)
        if m1.button("Joined PMC", width="stretch", key="act-joined", disabled=not others,
                     help="Moves to the internal pool and records the PMC job"):
            joined_dialog(others)
        if m2.button("Left PMC", width="stretch", key="act-left", disabled=not employees,
                     help="Moves to the external pool; the PMC job ends on the exit date"):
            left_dialog(employees)
        if st.button("Read again", width="stretch", key="act-reread",
                     help="Reads the file again (with the AI if it is on)."):
            for rid in ids:
                api("POST", f"/api/resumes/{rid}/reprocess")
            st.toast(f"Queued {len(ids)} CV(s).")
            st.session_state["was-reading"] = True
            pool_changed()
        if USER["is_admin"]:
            sure = st.checkbox(f"Yes, delete {len(ids)} CV(s) permanently", key="act-del-ok")
            if st.button("Delete", type="primary", width="stretch", disabled=not sure, key="act-del"):
                deleted = api("POST", "/api/resumes/delete", json={"ids": ids})["deleted"]
                st.session_state.pop("act-del-ok", None)
                st.toast(f"Deleted {deleted} CV(s).")
                pool_changed()


UP_TO_DATE = "CV is already up to date, no details needed"
ADD_DETAILS = "Add PMC details"
FILL_NOW, FILL_LATER = "Fill in now", "Fill in later for all (they show as Needs PMC details)"
PMC_COLUMNS = ["Up to date", "Job title at PMC", "Date of joining", "Location", "Summary of work at PMC"]


def _pmc_one(upload) -> tuple[dict | str, list[str]]:
    """One file: a short form. Returns ("up to date" or the details) and what is missing."""
    st.markdown(f"**{esc(upload.name)}**")
    choice = st.radio("PMC details", [ADD_DETAILS, UP_TO_DATE], key="up-one-choice", label_visibility="collapsed")
    if choice == UP_TO_DATE:
        return "up to date", []
    c1, c2 = st.columns(2)
    title = c1.text_input("Job title at PMC *", key="up-one-title", placeholder="e.g. Senior Consultant")
    joined = c2.date_input("Date of joining PMC *", None, key="up-one-date", min_value=date(1980, 1, 1),
                           max_value=date.today(), format="DD/MM/YYYY")
    location = st.text_input("Location *", key="up-one-loc", placeholder="e.g. Srinagar")
    summary = st.text_area("Summary of work at PMC *", key="up-one-summary", height=90,
                           placeholder="Projects, role and main responsibilities at PMC")
    values = {"designation": title.strip(), "joined_on": joined.isoformat() if joined else "",
              "location": location.strip(), "work_summary": summary.strip()}
    missing = [label for label, value in (("job title", values["designation"]), ("date of joining", joined),
                                          ("location", values["location"]),
                                          ("summary of work", values["work_summary"])) if not value]
    return values, ([f"{upload.name}: " + ", ".join(missing)] if missing else [])


def _pmc_table(uploads) -> tuple[list[dict | str], list[str]]:
    """Several files: one row each in an editable table."""
    import pandas as pd

    names = [u.name for u in uploads]
    frame = pd.DataFrame({"File": names, "Up to date": [False] * len(names), "Job title at PMC": [""] * len(names),
                          "Date of joining": pd.to_datetime([None] * len(names)), "Location": [""] * len(names),
                          "Summary of work at PMC": [""] * len(names)})
    same_place = st.text_input("Location for all (optional)", key="up-all-loc",
                               help="Used for every row whose Location is empty.")
    key = "up-table-" + hashlib.sha1("|".join(names).encode()).hexdigest()[:10]
    edited = st.data_editor(
        frame, key=key, hide_index=True, width="stretch", disabled=["File"], num_rows="fixed",
        column_config={
            "File": st.column_config.TextColumn("File", width="medium"),
            "Up to date": st.column_config.CheckboxColumn("Up to date", help="Tick if the CV already shows the "
                                                                             "current PMC job: no details needed"),
            "Job title at PMC": st.column_config.TextColumn("Job title at PMC *"),
            "Date of joining": st.column_config.DateColumn("Date of joining *", format="DD/MM/YYYY",
                                                           min_value=date(1980, 1, 1), max_value=date.today()),
            "Location": st.column_config.TextColumn("Location *"),
            "Summary of work at PMC": st.column_config.TextColumn("Summary of work at PMC *", width="large")})
    plans, problems = [], []
    for row in edited.to_dict("records"):
        if row["Up to date"]:
            plans.append("up to date")
            continue
        joined = row["Date of joining"]
        joined = None if joined is None or pd.isna(joined) else pd.Timestamp(joined).date()
        values = {"designation": str(row["Job title at PMC"] or "").strip(),
                  "joined_on": joined.isoformat() if joined else "",
                  "location": str(row["Location"] or "").strip() or same_place.strip(),
                  "work_summary": str(row["Summary of work at PMC"] or "").strip()}
        missing = [label for label, value in (("job title", values["designation"]), ("date of joining", joined),
                                              ("location", values["location"]),
                                              ("summary of work", values["work_summary"])) if not value]
        if missing:
            problems.append(f"{row['File']}: " + ", ".join(missing))
        plans.append(values)
    return plans, problems


@st.dialog("Add CVs", width="large")
def add_cvs_dialog() -> None:
    st.caption("PDF or Word, including scanned PDFs. They are read in the background (seconds each with Gemini, "
               "minutes with a local model); you can keep working.")
    upload_group = st.radio("Add to", ["External pool", "Internal pool (PMC employees)"], horizontal=True,
                            key="up-pool", help="Can be changed later with Actions → Joined / Left PMC.")
    uploads = st.file_uploader("CVs", type=["pdf", "docx"], accept_multiple_files=True, label_visibility="collapsed",
                               key=f"up-files-{st.session_state.get('up-n', 0)}")
    internal = upload_group.startswith("Internal")
    plans: list = [None] * len(uploads or [])
    problems: list[str] = []
    if internal and uploads:
        st.markdown("<div class='callout amber'><b>PMC details.</b> PMC employees' CVs are almost always out of "
                    "date. Add each person's current PMC job so their CV in PMC format is up to date, or mark the CV "
                    "as already up to date.</div>", unsafe_allow_html=True)
        mode = FILL_NOW
        if len(uploads) > 1:
            mode = st.radio("When", [FILL_NOW, FILL_LATER], horizontal=True, key="up-mode",
                            label_visibility="collapsed")
        if mode == FILL_NOW:
            if len(uploads) == 1:
                plan, problems = _pmc_one(uploads[0])
                plans = [plan]
            else:
                plans, problems = _pmc_table(uploads)
        if problems:
            st.warning("To upload, fill in (or tick Up to date): " + "; ".join(problems))
    if st.button("Upload", type="primary", width="stretch", disabled=not uploads or bool(problems)):
        with st.spinner("Uploading…"):
            batch = api("POST", "/api/resumes/ingest-batch", timeout=900,
                        data={"category": "employee" if internal else "candidate"},
                        files=[("files", (f.name, f.getvalue())) for f in uploads])
        results = batch["results"]
        added = [r for r in results if r.get("status") == "queued" and r.get("id")]
        duplicates = [r.get("filename") for r in results if r.get("status") == "duplicate"]
        failures = [f"{r.get('filename')}: {r.get('error')}" for r in results
                    if r.get("status") not in ("queued", "duplicate")]
        later = []
        for result, plan in zip(results, plans):  # the API answers in the order the files were sent
            if result.get("status") != "queued" or not result.get("id"):
                continue
            try:
                if plan == "up to date":
                    api("PUT", f"/api/resumes/{result['id']}/details", json={"pmc": {"cv_up_to_date": True}})
                elif isinstance(plan, dict):
                    api("POST", f"/api/resumes/{result['id']}/joined-pmc", json=plan)
                else:
                    later.append(result["id"])
            except RuntimeError as error:
                failures.append(f"{result.get('filename')}: PMC details not saved ({error})")
                later.append(result["id"])
        st.toast(f"Added {len(added)} CV(s)." + (f" {len(duplicates)} already in the pool." if duplicates else ""))
        for failure in failures:
            st.toast(failure)
        st.session_state["was-reading"] = True
        st.session_state["up-n"] = st.session_state.get("up-n", 0) + 1  # an empty file picker next time
        for widget in ("up-one-title", "up-one-date", "up-one-loc", "up-one-summary", "up-one-choice", "up-all-loc"):
            st.session_state.pop(widget, None)
        follow = later if internal else [r["id"] for r in added]
        if follow:
            st.session_state["just-added"] = {"ids": follow, "pool": "employee" if internal else "candidate"}
        pool_changed()


with tabs["Candidates"]:
    candidates_page()


# ---------------------------------------------------------------- users

if "Users" in tabs:
    with tabs["Users"]:
        st.markdown("<span class='label'>USERS</span>", unsafe_allow_html=True)
        st.caption("Admin: everything, including users and deleting CVs. HR: search, upload and correct profiles, and "
                   "may switch on contact details. Viewer: search and read only, always masked.")
        data = api("GET", "/api/users")
        st.dataframe([{"User name": u["username"], "Name": u["name"], "Role": ROLE_WORDS.get(u["role"], u["role"]),
                       "Active": "yes" if u["active"] else "no",
                       "Last sign-in": (u["last_login"] or "")[:16].replace("T", " ")} for u in data["users"]],
                     width="stretch", hide_index=True)
        add, change = st.columns(2, gap="large")
        with add, st.form("add-user", clear_on_submit=True):
            st.markdown("**Add a user**")
            username = st.text_input("User name (e.g. pankhuri)")
            name = st.text_input("Full name")
            role = st.selectbox("Role", data["roles"], index=data["roles"].index("hr"), format_func=ROLE_WORDS.get)
            password = st.text_input("Temporary password (8+ characters)", type="password")
            if st.form_submit_button("Add user", type="primary"):
                try:
                    api("POST", "/api/users", json={"username": username, "name": name, "role": role,
                                                    "password": password})
                    st.toast(f"Added {username}.")
                    st.rerun()
                except RuntimeError as error:
                    st.error(str(error))
        with change:
            st.markdown("**Change a user**")
            who = st.selectbox("User", [u["username"] for u in data["users"]], key="user-pick")
            current = next(u for u in data["users"] if u["username"] == who)
        with change, st.form(f"change-user-{who}", border=False):
            new_role = st.selectbox("Role", data["roles"], index=data["roles"].index(current["role"]),
                                    format_func=ROLE_WORDS.get)
            active = st.checkbox("Active (can sign in)", value=current["active"])
            new_password = st.text_input("New password (leave empty to keep)", type="password")
            if st.form_submit_button("Save changes"):
                try:
                    api("PATCH", f"/api/users/{who}", json={"role": new_role, "active": active,
                                                            "password": new_password or None})
                    st.toast("Saved.")
                    st.rerun()
                except RuntimeError as error:
                    st.error(str(error))
        with st.form("cv-settings", border=True):
            st.markdown("**CVs in PMC format**")
            signer = st.text_input("Authorised representative (signs every CV)",
                                   api("GET", "/api/settings")["cv_authorised_by"],
                                   help="Default: the name of the user 'headhr'.")
            if st.form_submit_button("Save"):
                try:
                    api("PUT", "/api/settings", json={"cv_authorised_by": signer})
                    st.toast("Saved.")
                except RuntimeError as error:
                    st.error(str(error))
        with st.expander("System"):
            st.caption((f"AI ready: {llm_status.get('provider', '')} {llm_status['model']} ({llm_status['detail']})")
                       if llm_status["available"] else f"AI off, rules only: {llm_status['detail']}")
            if st.button("Apply rule / taxonomy changes", help="Rebuilds every profile from its saved AI output "
                         "with the current taxonomy and checks. Takes seconds; use after editing data/taxonomy/*.yaml."):
                with st.spinner("Re-applying rules…"):
                    done = api("POST", "/api/resumes/renormalize-all", timeout=900)["renormalized"]
                st.toast(f"Updated {done} profiles.")
                pool_changed()

footer()
