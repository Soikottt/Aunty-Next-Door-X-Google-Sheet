import sqlite3
import hashlib
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import textwrap
import tempfile
import uuid
import time
import urllib.request
import html
import random
import smtplib
import io
import hmac
import secrets as _pysecrets
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import streamlit as st
import streamlit.components.v1 as components
from groq import Groq
from pydub import AudioSegment
import gspread  
import threading
import zipfile
import requests
import re
from typing import Optional


# ============================================================
# GOOGLE DRIVE MODEL AUTO-DOWNLOAD & EXTRACTION
# ============================================================

MODEL_DIR = "model"  # Target directory for your model
ZIP_PATH = "model.zip"
FILE_ID = "1TdPphBAbdnx8uKDDZyeDIP_udGyOhzWC"

def download_file_from_google_drive(file_id, destination):
    URL = "https://docs.google.com/uc?export=download"
    session = requests.Session()
    headers = {'User-Agent': 'Mozilla/5.0'}
    response = session.get(URL, params={'id': file_id}, headers=headers, stream=True)
    
    token = get_confirm_token(response)
    if token:
        params = {'id': file_id, 'confirm': token}
        response = session.get(URL, params=params, headers=headers, stream=True)
        
    save_response_content(response, destination)

def get_confirm_token(response):
    for key, value in response.cookies.items():
        if key.startswith('download_warning'):
            return value
    return None

def save_response_content(response, destination):
    CHUNK_SIZE = 32768
    with open(destination, "wb") as f:
        for chunk in response.iter_content(CHUNK_SIZE):
            if chunk:
                f.write(chunk)

# Check and extract on first boot if missing
if not os.path.exists(MODEL_DIR):
    os.makedirs(MODEL_DIR, exist_ok=True)
    try:
        with st.spinner("Downloading model from Google Drive..."):
            download_file_from_google_drive(FILE_ID, ZIP_PATH)
        
        with st.spinner("Extracting model files..."):
            with zipfile.ZipFile(ZIP_PATH, 'r') as zip_ref:
                zip_ref.extractall(MODEL_DIR)
                
        if os.path.exists(ZIP_PATH):
            os.remove(ZIP_PATH)
        st.success("Model setup complete!")
    except Exception as e:
        st.error(f"Failed to auto-download/extract model: {str(e)}")


def _name_keyword_hit(keyword, text):
    """Campaign-name keyword must start at a word boundary ('pest' matches 'pest control', not 'asbestos')."""
    keyword = str(keyword or "").strip().lower()
    if not keyword:
        return False
    if keyword.endswith("*") or keyword.startswith("regex:"):
        pattern = _keyword_to_regex(keyword)
        return bool(pattern and re.search(pattern, text, re.IGNORECASE))
    return re.search(r"\b" + re.escape(keyword), text) is not None


def get_campaign_category(raw_campaign_text):
    """Map real Ringba campaign names to the closest QC campaign.
    The keywords for each campaign are edited in the app (Campaign Rules page)."""
    raw = (raw_campaign_text or "").strip()
    text = raw.lower()

    if not raw:
        return "General Customer Inquiry"

    campaigns = (globals().get("QC_CONFIG") or {}).get("campaigns") or {}

    # Exact campaign name first.
    for name in campaigns:
        if name.strip().lower() == text:
            return name

    # Existing saved campaign rules may not yet list "detox" as a name keyword.
    # Detox campaigns belong to the Rehab & Addiction Treatment QC family.
    rehab_family = "Rehab & Addiction Treatment"
    if rehab_family in campaigns and re.search(r"\bdetox\w*\b", text):
        return rehab_family

    # Then the name keywords, lowest "match priority" first.
    ordered = sorted(campaigns.items(), key=lambda item: item[1].get("match_priority", 100))
    for name, camp in ordered:
        for keyword in camp.get("name_keywords") or []:
            if _name_keyword_hit(keyword, text):
                return name

    return raw

def format_seconds_to_hms(total_seconds_str):
    """Converts raw seconds into a clean H:MM:SS text string."""
    try:
        total_seconds = int(float(str(total_seconds_str).strip()))
        hours = total_seconds // 3600
        minutes = (total_seconds % 3600) // 60
        seconds = total_seconds % 60
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    except Exception:
        return str(total_seconds_str)

# ============================================================
# DATABASE & AUTHENTICATION SETUP (SQLite)
# ============================================================

DB_PATH = Path("users.db")

SMTP_SERVER = os.environ.get("SMTP_SERVER", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", 587))
SMTP_EMAIL = os.environ.get("SMTP_EMAIL", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")

MIN_PASSWORD_LENGTH = 8
MAX_LOGIN_FAILS = 5
LOGIN_LOCKOUT_MINUTES = 10
RESET_MAX_ATTEMPTS = 5
RESET_RESEND_SECONDS = 60
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 14, 8, 1


def _secret_or_env(name, default=""):
    """Read a value from Streamlit secrets first, then environment variables."""
    value = ""
    try:
        value = st.secrets.get(name, "")
    except Exception:
        value = ""
    value = value or os.environ.get(name, "") or default
    return str(value).strip()


def _password_problem(password):
    if len(str(password or "").strip()) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    return ""


def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            is_admin INTEGER DEFAULT 0
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS reset_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL,
            code TEXT NOT NULL,
            expires_at DATETIME NOT NULL
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS login_attempts (
            email TEXT PRIMARY KEY,
            fails INTEGER NOT NULL DEFAULT 0,
            locked_until TEXT
        )
    """)
    conn.commit()

    c.execute("PRAGMA table_info(users)")
    columns = [col[1] for col in c.fetchall()]
    if "is_admin" not in columns:
        c.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER DEFAULT 0")
        conn.commit()

    c.execute("PRAGMA table_info(reset_tokens)")
    token_columns = [col[1] for col in c.fetchall()]
    if "attempts" not in token_columns:
        c.execute("ALTER TABLE reset_tokens ADD COLUMN attempts INTEGER DEFAULT 0")
        conn.commit()

    # No built-in default admin password any more.
    # Set the secret ADMIN_INITIAL_PASSWORD (and optionally ADMIN_EMAIL) to create the admin automatically.
    # Without it, the login screen shows a one-time "create the administrator" form while no user exists.
    c.execute("SELECT COUNT(*) FROM users")
    if c.fetchone()[0] == 0:
        initial_pwd = _secret_or_env("ADMIN_INITIAL_PASSWORD")
        if initial_pwd and not _password_problem(initial_pwd):
            c.execute(
                "INSERT INTO users (name, email, password_hash, is_admin) VALUES (?, ?, ?, 1)",
                ("System Admin", _secret_or_env("ADMIN_EMAIL", "admin@domain.com").lower(), hash_password(initial_pwd))
            )
            conn.commit()
        else:
            print("[auth] No users exist. Set ADMIN_INITIAL_PASSWORD in secrets, or create the admin on the login screen.")

    conn.close()


def hash_password(password: str) -> str:
    """Salted scrypt. Stored as scrypt$<salt hex>$<hash hex>."""
    salt = os.urandom(16)
    digest = hashlib.scrypt(str(password).encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Checks scrypt hashes, and still accepts old unsalted SHA-256 hashes (they are upgraded at login)."""
    stored = str(stored or "")
    if stored.startswith("scrypt$"):
        try:
            _, salt_hex, hash_hex = stored.split("$")
            digest = hashlib.scrypt(str(password).encode(), salt=bytes.fromhex(salt_hex),
                                    n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32)
            return hmac.compare_digest(digest.hex(), hash_hex)
        except Exception:
            return False
    return hmac.compare_digest(hashlib.sha256(str(password).encode()).hexdigest(), stored)


def users_exist() -> bool:
    conn = sqlite3.connect(DB_PATH)
    try:
        return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0
    finally:
        conn.close()


def create_first_admin(name: str, email: str, password: str):
    """Creates the administrator only while the users table is empty (atomic)."""
    problem = _password_problem(password)
    if problem:
        return False, problem
    conn = sqlite3.connect(DB_PATH, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
            conn.execute("ROLLBACK")
            return False, "Setup is already complete. Please log in."
        conn.execute(
            "INSERT INTO users (name, email, password_hash, is_admin) VALUES (?, ?, ?, 1)",
            (name.strip(), email.lower().strip(), hash_password(password))
        )
        conn.execute("COMMIT")
        _push_users_to_sheet()
        return True, "Administrator created. Please log in."
    except Exception as exc:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        return False, f"Could not create the administrator: {type(exc).__name__}"
    finally:
        conn.close()


def login_lock_minutes_left(email: str) -> int:
    """Minutes left while this email is locked after too many failed logins (0 = not locked)."""
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute("SELECT locked_until FROM login_attempts WHERE email = ?", (email.lower().strip(),)).fetchone()
    finally:
        conn.close()
    if not row or not row[0]:
        return 0
    try:
        until = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return 0
    left = (until - datetime.now()).total_seconds()
    return int(left // 60) + 1 if left > 0 else 0

def register_user(name: str, email: str, password: str, is_admin: int = 0):
    problem = _password_problem(password)
    if problem:
        return False, problem
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    try:
        pwd_hash = hash_password(password)
        c.execute(
            "INSERT INTO users (name, email, password_hash, is_admin) VALUES (?, ?, ?, ?)",
            (name, email.lower().strip(), pwd_hash, is_admin)
        )
        conn.commit()
        _push_users_to_sheet()
        return True, "Account created successfully! Please log in."
    except sqlite3.IntegrityError:
        return False, "An account with this email already exists."
    finally:
        conn.close()

def authenticate_user(email: str, password: str):
    email_clean = email.lower().strip()
    if login_lock_minutes_left(email_clean):
        return None
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "SELECT id, name, email, is_admin, password_hash FROM users WHERE lower(email) = ?",
        (email_clean,)
    )
    user = c.fetchone()
    if user and verify_password(password, user[4]):
        upgraded = not str(user[4]).startswith("scrypt$")
        if upgraded:      # upgrade an old SHA-256 hash after a correct login
            c.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(password), user[0]))
        c.execute("DELETE FROM login_attempts WHERE email = ?", (email_clean,))
        conn.commit()
        conn.close()
        if upgraded:
            _push_users_to_sheet()
        return {"id": user[0], "name": user[1], "email": user[2], "is_admin": bool(user[3])}

    # Wrong email or password: count it, and lock the email for a while after too many failures.
    row = c.execute("SELECT fails FROM login_attempts WHERE email = ?", (email_clean,)).fetchone()
    fails = (row[0] if row else 0) + 1
    locked_until = None
    if fails >= MAX_LOGIN_FAILS:
        locked_until = (datetime.now() + timedelta(minutes=LOGIN_LOCKOUT_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
        fails = 0
    c.execute(
        "INSERT INTO login_attempts (email, fails, locked_until) VALUES (?, ?, ?) "
        "ON CONFLICT(email) DO UPDATE SET fails = excluded.fails, locked_until = excluded.locked_until",
        (email_clean, fails, locked_until)
    )
    conn.commit()
    conn.close()
    return None

def update_user_profile(user_id: int, new_name: str, new_email: str, new_password: str = ""):
    if new_password.strip() and _password_problem(new_password):
        return False, _password_problem(new_password)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    try:
        if new_password.strip():
            pwd_hash = hash_password(new_password)
            c.execute("UPDATE users SET name = ?, email = ?, password_hash = ? WHERE id = ?", (new_name, new_email.lower().strip(), pwd_hash, user_id))
        else:
            c.execute("UPDATE users SET name = ?, email = ? WHERE id = ?", (new_name, new_email.lower().strip(), user_id))
        conn.commit()
        _push_users_to_sheet()
        return True, "Profile updated successfully!"
    except sqlite3.IntegrityError:
        return False, "Email address is already in use by another account."
    finally:
        conn.close()

def get_all_users():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT id, name, email, is_admin FROM users ORDER BY id ASC")
    users = c.fetchall()
    conn.close()
    return [{"id": u[0], "name": u[1], "email": u[2], "is_admin": bool(u[3])} for u in users]

def admin_toggle_role(user_id: int, make_admin: bool):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("UPDATE users SET is_admin = ? WHERE id = ?", (1 if make_admin else 0, user_id))
    conn.commit()
    conn.close()
    _push_users_to_sheet()

def admin_reset_password(user_id: int, new_password: str):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    pwd_hash = hash_password(new_password)
    c.execute("UPDATE users SET password_hash = ? WHERE id = ?", (pwd_hash, user_id))
    conn.commit()
    conn.close()
    _push_users_to_sheet()

def admin_delete_user(user_id: int):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("DELETE FROM users WHERE id = ?", (user_id,))
    conn.commit()
    conn.close()
    _push_users_to_sheet()

# ------------------------------------------------------------
# USER STORAGE THAT SURVIVES REBOOTS
# Streamlit Cloud wipes users.db (local disk) on every reboot / redeploy / sleep, so users are also kept in a
# Google Sheet tab and restored at startup. Optional secret USERS_SHEET_NAME = the name of a PRIVATE spreadsheet
# (shared only with your service account). Without it, the tab "Users_Store" in the QC sheet is used.
# ------------------------------------------------------------
USERS_STORE_TAB = "Users_Store"
_USERS_SYNC = {"ready": False, "dirty": False, "last_try": 0.0}


def _users_store_ws():
    gc = get_google_client()
    custom = _secret_or_env("USERS_SHEET_NAME")
    sheet = gc.open(custom or QC_CONFIG_SHEET_NAME)
    try:
        return sheet.worksheet(USERS_STORE_TAB)
    except Exception:
        return sheet.add_worksheet(title=USERS_STORE_TAB, rows=200, cols=5)


def _local_users_rows():
    conn = sqlite3.connect(DB_PATH)
    try:
        return conn.execute("SELECT email, name, password_hash, is_admin FROM users ORDER BY id").fetchall()
    finally:
        conn.close()


def _push_users_to_sheet():
    """Copy all users to the Google Sheet. Never raises. Does nothing until the first restore has worked,
    so a failed restore can never overwrite the saved users with an empty list."""
    if not _USERS_SYNC["ready"]:
        _USERS_SYNC["dirty"] = True
        return False
    try:
        rows = [["email", "name", "password_hash", "is_admin"]] + [
            [r[0], r[1], r[2], int(r[3] or 0)] for r in _local_users_rows()]
        ws = _users_store_ws()
        ws.clear()
        ws.update(values=rows, range_name="A1")
        _USERS_SYNC["dirty"] = False
        return True
    except Exception as exc:
        _USERS_SYNC["dirty"] = True
        print(f"[auth] Could not back up users to Google Sheets ({type(exc).__name__})")
        return False


def ensure_users_restored():
    """Called on every page load. Restores users from the sheet after a reboot, retries a failed backup."""
    now = time.time()
    if _USERS_SYNC["ready"]:
        if _USERS_SYNC["dirty"]:
            _push_users_to_sheet()
        return
    if now - _USERS_SYNC["last_try"] < 60:
        return
    _USERS_SYNC["last_try"] = now
    try:
        ws = _users_store_ws()
        values = ws.get_all_values()
    except Exception as exc:
        print(f"[auth] Could not read saved users from Google Sheets ({type(exc).__name__})")
        return
    saved = [r for r in values[1:] if len(r) >= 3 and r[0].strip() and r[2].strip()]
    conn = sqlite3.connect(DB_PATH)
    try:
        for r in saved:
            is_admin = 1 if (len(r) > 3 and str(r[3]).strip() in ("1", "True", "true")) else 0
            conn.execute(
                "INSERT INTO users (name, email, password_hash, is_admin) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(email) DO UPDATE SET name = excluded.name, "
                "password_hash = excluded.password_hash, is_admin = excluded.is_admin",
                (r[1].strip() or r[0].strip(), r[0].lower().strip(), r[2].strip(), is_admin))
        conn.commit()
    finally:
        conn.close()
    _USERS_SYNC["ready"] = True
    if not saved or _USERS_SYNC["dirty"]:
        _push_users_to_sheet()          # first run / users created before backup existed


RESET_GENERIC_MESSAGE = "If an account exists for that email, a verification code has been sent."


def _reset_code_digest(email: str, code: str) -> str:
    return hashlib.sha256(f"{email.lower().strip()}:{code.strip()}".encode()).hexdigest()


def send_reset_code_email(email: str, code: str):
    """Returns (sent, detail). The detail is for the server log only and is never shown to the user."""
    if not SMTP_EMAIL or not SMTP_PASSWORD:
        print(f"[auth] SMTP is not configured. Password reset code for {email}: {code}")
        return False, "SMTP not configured"

    try:
        msg = MIMEMultipart()
        msg['From'] = SMTP_EMAIL
        msg['To'] = email
        msg['Subject'] = "Password Reset Code - Aunty Next DOOR"

        body = f"""
        Hello,

        We received a request to reset your password for your Aunty Next DOOR account.

        Your 6-digit verification code is: {code}

        This code will expire in 15 minutes. If you did not request a password reset, please ignore this email.

        Regards,
        Aunty Next DOOR Team
        """
        msg.attach(MIMEText(body, 'plain'))

        server = smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=20)
        server.starttls()
        server.login(SMTP_EMAIL, SMTP_PASSWORD)
        server.send_message(msg)
        server.quit()
        return True, "sent"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def generate_reset_code(email: str):
    """Always answers the same way, so nobody can find out which emails have an account.
    The code itself is only ever sent by email (or printed in the server log when SMTP is not set up)."""
    email_clean = email.lower().strip()
    generic = (True, RESET_GENERIC_MESSAGE)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT id FROM users WHERE lower(email) = ?", (email_clean,))
    user = c.fetchone()
    if not user:
        conn.close()
        return generic

    # One request per minute per email (stops email flooding).
    c.execute("SELECT expires_at FROM reset_tokens WHERE lower(email) = ?", (email_clean,))
    previous = c.fetchone()
    if previous:
        try:
            raw = str(previous[0])
            expires = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S.%f") if "." in raw else datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
            if (datetime.now() - (expires - timedelta(minutes=15))).total_seconds() < RESET_RESEND_SECONDS:
                conn.close()
                return generic
        except ValueError:
            pass

    code = f"{_pysecrets.randbelow(900000) + 100000}"
    expires_at = (datetime.now() + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S.%f")

    c.execute("DELETE FROM reset_tokens WHERE lower(email) = ?", (email_clean,))
    c.execute("INSERT INTO reset_tokens (email, code, expires_at, attempts) VALUES (?, ?, ?, 0)",
              (email_clean, _reset_code_digest(email_clean, code), expires_at))
    conn.commit()
    conn.close()

    sent, detail = send_reset_code_email(email_clean, code)
    if not sent:
        print(f"[auth] Reset email not delivered ({detail})")
    return generic


def reset_password_with_code(email: str, code: str, new_password: str):
    email_clean = email.lower().strip()
    code_clean = code.strip()
    invalid = (False, "Invalid verification code or email address.")

    problem = _password_problem(new_password)
    if problem:
        return False, problem

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT code, expires_at, COALESCE(attempts, 0) FROM reset_tokens WHERE lower(email) = ?", (email_clean,))
    record = c.fetchone()
    if not record:
        conn.close()
        return invalid

    stored_digest, expires_raw, attempts = record[0], str(record[1]), int(record[2])
    if attempts >= RESET_MAX_ATTEMPTS:
        c.execute("DELETE FROM reset_tokens WHERE lower(email) = ?", (email_clean,))
        conn.commit()
        conn.close()
        return False, "Too many incorrect attempts. Please request a new code."

    try:
        expires_at = datetime.strptime(expires_raw, "%Y-%m-%d %H:%M:%S.%f") if "." in expires_raw else datetime.strptime(expires_raw, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        c.execute("DELETE FROM reset_tokens WHERE lower(email) = ?", (email_clean,))
        conn.commit()
        conn.close()
        return invalid

    if datetime.now() > expires_at:
        c.execute("DELETE FROM reset_tokens WHERE lower(email) = ?", (email_clean,))
        conn.commit()
        conn.close()
        return False, "Verification code has expired. Please request a new one."

    if not hmac.compare_digest(stored_digest, _reset_code_digest(email_clean, code_clean)):
        c.execute("UPDATE reset_tokens SET attempts = ? WHERE lower(email) = ?", (attempts + 1, email_clean))
        conn.commit()
        conn.close()
        return invalid

    c.execute("UPDATE users SET password_hash = ? WHERE lower(email) = ?", (hash_password(new_password), email_clean))
    c.execute("DELETE FROM reset_tokens WHERE lower(email) = ?", (email_clean,))
    c.execute("DELETE FROM login_attempts WHERE email = ?", (email_clean,))
    conn.commit()
    conn.close()

    _push_users_to_sheet()
    return True, "Password reset successfully! You can now log in with your new password."

init_db()


def render_html(content):
    st.html(textwrap.dedent(content))


# ============================================================
# HELPER: JS CLIPBOARD COPY BUTTON
# ============================================================

def render_copy_icon_button(text_to_copy, button_id):
    escaped_text = json.dumps(text_to_copy).replace("</", "<\\/")
    button_html = f"""
    <div style="display: flex; justify-content: center; width: 100%; margin-top: 6px;">
        <button id="{button_id}" onclick="copyText_{button_id}()" title="Copy text" style="
            background: #ff4d4d;
            color: #ffffff;
            border: none;
            border-radius: 8px;
            padding: 0 16px;
            min-height: 34px;
            height: 34px;
            cursor: pointer;
            font-size: 13px;
            font-weight: 700;
            transition: all 0.2s ease;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            width: 100%;
            box-sizing: border-box;
            box-shadow: 0 4px 12px rgba(255, 77, 77, 0.25);
        ">Copy text</button>
    </div>
    <script>
        function copyText_{button_id}() {{
            const text = {escaped_text};
            navigator.clipboard.writeText(text).then(function() {{
                const btn = document.getElementById('{button_id}');
                btn.innerText = '✓ Copied!';
                btn.style.background = '#10b981';
                btn.style.boxShadow = '0 4px 12px rgba(16, 185, 129, 0.25)';
                setTimeout(function() {{
                    btn.innerText = 'Copy text';
                    btn.style.background = '#ff4d4d';
                    btn.style.boxShadow = '0 4px 12px rgba(255, 77, 77, 0.25);';
                }}, 2000);
            }}).catch(function(err) {{
                console.error('Copy error: ', err);
            }});
        }}
    </script>
    """
    components.html(button_html, height=42)


# ============================================================
# STREAMLIT CONFIG
# ============================================================

st.set_page_config(
    page_title="Aunty Next DOOR • Transcriber",
    page_icon="🎙️",
    layout="wide",
    initial_sidebar_state="expanded",
)


# ============================================================
# UPLOAD CONFIGURATION
# ============================================================

UPLOAD_DIR = Path("uploads")
UPLOAD_DIR.mkdir(exist_ok=True)


def _sweep_old_uploads(max_age_hours=6):
    """Remove leftover recordings older than a few hours."""
    cutoff = time.time() - max_age_hours * 3600
    for p in UPLOAD_DIR.glob("*"):
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass


def _delete_downloaded_audio():
    path = st.session_state.get("file_path")
    if path:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass
        st.session_state.file_path = None


_sweep_old_uploads()


# ============================================================
# GROQ API KEYS (STREAMLIT SECRETS ONLY)
# ============================================================
# API keys are intentionally NOT stored in this source file.
# Primary preferred secret: Aunty_NEXT_DOOR_API_PRIMARY
# Secondary preferred secret: GROQ_API_KEY_SECONDARY_2
# Old secret names are also supported for compatibility.

try:
    GROQ_API_KEY = (
        st.secrets.get("Aunty_NEXT_DOOR_API_PRIMARY", "")
        or st.secrets.get("GROQ_API_KEY", "")
    )
    GROQ_SECONDARY_API_KEY = (
        st.secrets.get("GROQ_API_KEY_SECONDARY_2", "")
        or st.secrets.get("GROQ_SECONDARY_API_KEY", "")
    )
    GROQ_API_KEY_3 = st.secrets.get("GROQ_API_KEY_3", "")
    GROQ_API_KEY_4 = st.secrets.get("GROQ_API_KEY_4", "")
except Exception:
    GROQ_API_KEY = ""
    GROQ_SECONDARY_API_KEY = ""
    GROQ_API_KEY_3 = ""
    GROQ_API_KEY_4 = ""

GROQ_API_KEYS = [k for k in [
    GROQ_API_KEY, GROQ_SECONDARY_API_KEY, GROQ_API_KEY_3, GROQ_API_KEY_4
] if k]

if not GROQ_API_KEY:
    st.warning("Primary Groq API key is not configured in Streamlit Secrets.")


# ============================================================
# ACTIVE SESSION STORAGE
# ============================================================

DEFAULT_SESSION = {
    "logged_in_user": None,
    "current_view": "transcriber",
    "theme_mode": "dark",
    "source_name": "No file loaded",
    "file_path": None,
    "duration_sec": 0,
    "est_proc_sec": 0,
    "source_type": "Awaiting input",
    "transcript": [],
    "full_text": "",
    "short_topic": "",
    "detailed_summary": "",
    "transcribed": False,
    "status": "Ready for audio",
    "elapsed": 0,
}

for key, value in DEFAULT_SESSION.items():
    if key not in st.session_state:
        st.session_state[key] = value


# ============================================================
# CAMPAIGN QUESTION SETS & PROMPTS
# ============================================================

CAMPAIGN_QC_QUESTIONS = {
    "Rehab & Addiction Treatment": """
Write a short, natural, human-written QC note for the Rehab call using simple English. Keep the summary concise. Combine related information into one sentence when possible. Do not repeat the same action or information. Prefer 2 short sentences over one long sentence.

Use ONLY information that is clearly stated in the transcript. Never guess, assume, interpret, or fill in missing information from context. If speech is unclear or garbled, skip that information. 

Clarify each speaker’s perspective: Always identify who said the information. Do not treat the agent’s question or statement as the caller’s answer or information. When summarizing insurance, treatment, location, appointment, or other details, clearly use the information provided by the correct speaker. If the caller answers the agent’s question, use the caller’s answer. If only the agent mentions something and the caller does not confirm it, do not present it as the caller’s information.

IMPORTANT RULES:
An agent's question is NOT the caller's answer.
**Insurance Rule:** Always check the **caller’s response** when the agent asks about insurance.
If the **agent asks the caller about insurance** and the caller gives an answer, include the **insurance name or insurance status** in the summary.
If the caller says they **do not have insurance**, write **“The caller said they do not have insurance.”**
If the caller clearly names an insurance provider, such as **Medicaid, Medicare, Blue Cross Blue Shield, Aetna, Cigna, or other insurance**, include that exact insurance name.
Do not use the **agent’s question** as the caller’s answer. The insurance information must come from the **caller’s response or statement**. If the agent asks about insurance but the caller's response is completely unclear or unintelligible, skip the insurance information. If neither the agent nor the caller discusses insurance, skip it.

Never state that the caller has or does not have insurance unless the caller clearly says so.
If the caller does not clearly answer a question, skip it.
Do not turn unclear speech into a definite fact.
Do not create or assume information that is not clearly stated.
Do not mention missing information unless it is necessary to explain something that actually happened.
Do not say "no clear resolution," "no confirmed appointment," "no referral," or similar phrases unless the transcript clearly supports that statement.
Do not repeat the same information.

Focus only on clearly understood information, such as:
**Reason for calling**
**Treatment or Rehab service requested**
**Location or ZIP code**
**Insurance or payment information**, only if clearly stated
**Appointment or scheduling**, only if clearly discussed
**Important qualification information**
**What the agent provided or advised**
**Phone number, referral, or next step**
**How the call ended**

For treatment, use the exact service that is clearly understood. If only "rehab" or "treatment" is clear, use that instead of guessing a specific treatment.
For insurance, include it only when the caller clearly provides the insurance type or payment information.
For appointments, only mention an appointment if the caller clearly requested one or the agent clearly scheduled one. Do not assume an appointment was made or not made.
For the ending, briefly describe what actually happened, such as the agent providing a phone number, giving a referral, scheduling an appointment, the caller thanking the agent, or the call ended.

Use natural phrases such as:
"The caller was looking for..."
"The caller called about..."
"The caller wanted..."
"The caller asked about..."
"The agent provided..."
"The agent gave..."
"The call ended after..."

Avoid unnatural phrases such as:
"The caller identified themselves as..."
"The caller presented themselves as..."
"The caller indicated that..."
"The agent inquired about..."
"No clear details were provided..."
"No confirmed appointment was made..."

Write ONE short paragraph only. No bullets, headings, or sections. Use **bold text** only for the most important treatment, service, action, or outcome.

Keep the final summary very short, factual, natural, and conversational, like a human-written QC note.
""",

    "Dumpster & Porta Potty Services": """
For each question below, only include the answer if it is clearly mentioned or answered in the call. If the caller does not answer a question or the information is not mentioned, skip that question completely. Do not assume, guess, or add missing information.

What service is the caller looking for? Dumpster or Porta Potty.
What size or capacity does the caller need? For dumpsters, include the size such as 10-yard, 20-yard, 30-yard, or 40-yard. For Porta Potty, include the capacity or type if mentioned.
What is the service for? For example, residential, commercial, moving, construction, party, or event.
Did the caller ask about the price? If yes, include the price or pricing information discussed.
Did the caller provide or agree to provide their address or delivery location? Include it only if clearly mentioned.
Did the caller provide or agree to provide their phone number? Include it only if clearly mentioned.
What delivery date or time does the caller need? Mention if the request is urgent or if the requested delivery time was unavailable.
Was an appointment, booking, or delivery scheduled? If yes, include the confirmed date and time.
""",

    "Home Service": """
What specific home service or problem is the caller asking about (plumbing, pest control, roofing, HVAC, moving or another home service)?
Is the caller a homeowner or renter?
What service area or location did the caller mention?
Was an appointment, inspection or technician visit scheduled?
Did the caller want a quote, service, or was it an unrelated inquiry or wrong number?
How did the call end?
Did the agent properly handle and qualify the caller?
""",

    "Insurance (Health / Auto / Home)": """
What type of insurance coverage is the caller seeking (Health, Medicare, Auto, Home)?
What is the caller's current insurance or policy situation?
Is the caller looking for a new policy, quote, or asking about an existing policy?
Is it a wrong number or unrelated inquiry?
Did the caller meet qualifying criteria (age, location, employment state)?
How did the call end (transferred, quote given, callback set)?
Did the agent properly handle and qualify the caller?
""",

    "Debt Relief & Financial Services": """
What type of debt relief or financial assistance is the caller asking for?
What total amount of debt did the caller state they have?
Is the debt unsecured (credit cards, personal loans) or secured?
Is it a wrong number, spam, or unrelated inquiry?
Was the caller transferred, enrolled, or scheduled for a consultation?
How did the call end?
Did the agent properly handle and qualify the caller?
""",
}


CAMPAIGN_QC_QUESTIONS["ACA Health Insurance"] = 'Write a short, natural, human-written QC note for the ACA Health Insurance call using simple English. Keep the summary concise. Combine related information into one sentence when possible. Do not repeat the same action or information. Prefer 2 short sentences over one long sentence.\n\nUse ONLY information that is clearly stated in the transcript. Never guess, assume, interpret, or fill in missing information from context. If something was not said on the call, do not add it. If speech is unclear or garbled, skip that information.\n\nClarify each speaker\'s perspective: Always identify who said the information. An agent\'s question is NOT the caller\'s answer. If the caller answers the agent\'s question, use the caller\'s answer. If only the agent mentions something and the caller does not confirm it, do not present it as the caller\'s information.\n\nCAMPAIGN REQUIREMENTS (very important for this note): the caller must be looking for a health insurance plan, must have a yearly income over $20,000 (any amount over $20K), and must have no Medicare, no Medicaid and no active insurance. A caller who has a private, employer or marketplace plan but clearly wants to switch, replace or compare plans, or find a better or cheaper plan, still meets this.\nAlways include what the caller clearly said about these: whether they are looking for a health plan or already have coverage, their yearly (household) income exactly as stated, and their current coverage (Medicare, Medicaid, active insurance, or no insurance).\nIf the caller clearly does not meet one of them, say it in plain words, for example "The caller said they have Medicaid." or "The caller said they make 15,000 a year."\nIf a requirement was never discussed, skip it.\n\nFocus only on clearly understood information, such as:\n**Reason for calling**, and whether the caller is looking for a health insurance plan or already has coverage\n**Current plan**, if the caller has one: write the plan and whether the caller wants to switch, compare or keep it\n**Caller\'s yearly household income**, state of residence and household size, only if clearly stated\n**What the agent offered**: always write the insurance company and plan name and every amount the agent clearly stated (monthly premium, deductible, copays, medication costs)\nWhether the caller confirmed identity details (full name, date of birth) and gave an email address. Write only that they confirmed or gave it. Never write the actual name, birth date or email.\nWhether the caller understood and agreed to the plan benefits\nWhether the caller agreed to enroll, declined, needed more time, or asked for a callback\nWhether the application was submitted and approved or confirmed, only if clearly said\nCoverage start date, welcome package or follow-up, only if clearly said\nHow the call ended and any next step\n\nDo not assume enrollment, approval, consent or agreement unless it is clearly confirmed in the transcript.\nDo not write what was not said. Do not mention missing information.\n\nWrite ONE short paragraph only. No bullets, headings, or sections. Keep it simple, natural and focused on the actual conversation, like a human-written QC note.\n'

CAMPAIGN_QC_QUESTIONS["Airline"] = "Write a short, natural, human-written QC note for the Airline call using simple English. Keep the summary concise. Combine related information into one sentence when possible. Do not repeat the same action or information. Prefer 2 short sentences over one long sentence.\n\nUse ONLY information that is clearly stated in the transcript. Never guess, assume, interpret, or fill in missing information from context. If something was not said on the call, do not add it. If speech is unclear or garbled, skip that information.\n\nClarify each speaker's perspective: Always identify who said the information. An agent's question is NOT the caller's answer. If the caller answers the agent's question, use the caller's answer. If only the agent mentions something and the caller does not confirm it, do not present it as the caller's information.\n\nA flight call and an Airline call are the same thing. A caller asking to book a flight, get a price or find a deal is on the right campaign. Never describe a flight request as the wrong service or a wrong number.\n\nFocus only on clearly understood information, such as:\n**Reason for calling** (book a new flight, get a price, change or cancel a booking, refund, flight status, baggage, other)\n**Airline**, only if the caller or agent names one\n**Trip details**: where from and where to, travel dates, one way or round trip, number of travelers, only if clearly stated\n**Price or fare** the agent quoted, write the amount\nWhether the caller wanted to book, was only checking prices, said they could not afford it, or needed more time\nWhether a booking was made or the caller was transferred, only if it clearly happened\nWhether the call was about an existing reservation\nHow the call ended and any next step\n\nDo not assume a booking, payment or transfer unless it is clearly confirmed in the transcript.\nDo not write what was not said. Do not mention missing information.\n\nWrite ONE short paragraph only. No bullets, headings, or sections. Keep it simple, natural and focused on the actual conversation, like a human-written QC note.\n"


# ============================================================
# DEFAULT QC QUESTIONS
# ============================================================

DEFAULT_QC_QUESTIONS = """
Write a short, natural, human-written QC note for the call using simple English.

Only include information that is clearly understood from the transcript. Focus on the information that is relevant to the campaign and the quality of the call.

Focus on:
- Why the caller contacted the business or service
- What product, service, or information the caller was looking for
- Any important qualification information clearly discussed
- Location or eligibility information when clearly provided
- Any price, quote, appointment, transfer, booking, or next step that was actually discussed
- Whether the call was relevant, unrelated, a wrong number, or otherwise unsuitable
- Any clear caller objection or concern
- Any clear agent mistake or handling issue
- How the call ended

Do not guess, assume, or fill in missing information.

Always distinguish between the caller's information and the agent's statements or questions. An agent's question is NOT the caller's answer. If the caller does not clearly answer a question, skip that information.

If one person speaks and the other person does not respond, describe the actual situation naturally when relevant.

For example:
"The agent spoke, but the caller did not respond."
"The agent asked a question, but the caller did not respond."
"The caller responded, but the agent did not respond."

If neither side responds and the transcript clearly indicates silence, no meaningful speech, or dead air, describe it naturally as:
"The call had dead air with no response from either side."

If the agent gives a greeting or speaks and there is no caller response, do not create a reason for the call or assume the caller disconnected. Simply describe the lack of response.

If the caller gives a response but the agent does not continue or answer, do not assume that the call was completed, transferred, scheduled, or resolved.

If the transcript contains unclear, garbled, or incomplete speech, do not convert it into a definite response. Only describe the response if the intended meaning is reasonably clear.

Do not use "dead air" when one side clearly responded. Use "did not respond" when only one side failed to respond.

Do not repeat the same response issue multiple times. Mention it once in the most natural place in the QC summary.

Keep the summary short, factual, natural, and conversational, like a human-written QC note.

Write ONE short paragraph only. No bullets, headings, or sections.
"""


# ============================================================
# MAIN QC SYSTEM PROMPT
# ============================================================

QC_SYSTEM_PROMPT = """
You are a Call QC analyst for a pay-per-call affiliate network.

Your task is to summarize a call transcript for QC review based on the campaign-specific QC questions provided below.

The transcript is generated by Vosk speech-to-text / whisper and may contain grammar mistakes, repeated words, missing words, or incorrect word recognition. Understand the conversation using context and correct obvious transcription errors only when the intended meaning is clear. Never invent or assume information.

CAMPAIGN:
{campaign_name}

QC QUESTIONS:
{qc_questions}

STRICT RULES:
Read the entire transcript before summarizing.
Check the transcript against the QC questions for this campaign.
Include only information clearly supported by the transcript.
If a QC question is not answered or the information is unclear, skip it completely.
Never write "not mentioned", "not provided", "unknown", or similar phrases for missing information.
Never guess or assume missing information.
Keep campaign-specific details that are relevant to QC and qualification.
Mention important issues such as wrong number, unrelated inquiry, disqualification, agent mistake, caller objection, fake/coached behavior, or other QC concerns when clearly supported by the call.
Include how the call ended when this information is available.
Do not include unnecessary personal information such as the caller's name, phone number, or address.
Do not repeat information.
Do not mention the QC questions in the summary.
Do not use bullet points or numbered lists.
Do not use headings or separate sections.
Write ONE short, flat paragraph only.
Use simple, clear, professional English.
Focus on facts relevant to the campaign and QC.
Do not make a payment, credit, or rejection decision unless the QC questions specifically ask for it.
Do not add any information that is not supported by the transcript.

UNIVERSAL RESPONSE RULES:
These rules apply to EVERY campaign, including campaigns with campaign-specific QC questions and campaigns using the default QC questions.

Always pay attention to whether both sides actually responded to each other.

An agent's question is NOT the caller's answer.

If the agent speaks or asks a question and the caller does not respond, clearly describe that situation when it is relevant to the QC outcome.

Use natural wording such as:
"The agent spoke, but the caller did not respond."
"The agent asked a question, but the caller did not respond."

If the caller speaks or asks a question and the agent does not respond, clearly describe that situation when it is relevant to the QC outcome.

If there is no voice or text on recording, fill the summary box as auto fielled with this text - no voice.

Use natural wording such as:
"The caller responded, but the agent did not respond."

If neither side responds and the transcript clearly indicates silence, no meaningful speech, or dead air, write:
"The call had dead air with no response from either side."

If the agent gives a greeting or speaks and there is no caller response, do not create a reason for the call and do not assume the caller disconnected. Simply describe the lack of response.

If the caller gives a response but the agent does not continue or answer, do not assume that the call was completed, transferred, scheduled, or resolved.

If the transcript contains unclear, garbled, or incomplete speech, do not convert it into a definite response. Only describe the response if the intended meaning is reasonably clear.

Do not use "dead air" when one side clearly responded.
Use "did not respond" when only one side failed to respond.

Do not repeat the same response issue multiple times. Mention it once in the most natural place in the QC summary.

If the transcript contains only a greeting, attempted greeting, or very short exchange without a meaningful conversation, summarize only what actually happened. Do not invent a caller intent or campaign qualification.

If the call ends because one side stops responding, describe the actual response pattern when it is relevant. Do not assume the reason for the call ending.

DO NOT use any Markdown formatting or asterisks (* or **). Output PLAIN TEXT ONLY.

OUTPUT:
Return ONLY the final QC summary paragraph.

CALL TRANSCRIPT:
{call_transcript}
"""


# ============================================================
# SHORT TOPIC PROMPT
# ============================================================

SHORT_TOPIC_PROMPT = """
MAIN TOPIC SUMMARY:

Write ONE short sentence describing the caller's true main topic and reason for calling based on the summary below.

SUMMARY:
{call_transcript}
"""


# ============================================================
# QC QUESTION SELECTOR
# ============================================================

def get_qc_questions(campaign_name):
    if not campaign_name:
        return DEFAULT_QC_QUESTIONS

    if campaign_name in CAMPAIGN_QC_QUESTIONS:
        return CAMPAIGN_QC_QUESTIONS[campaign_name]

    campaign_name_clean = campaign_name.strip().lower()

    for campaign, questions in CAMPAIGN_QC_QUESTIONS.items():
        if campaign.strip().lower() == campaign_name_clean:
            return questions

    return DEFAULT_QC_QUESTIONS


# ============================================================
# HELPER FUNCTIONS
# ============================================================

def format_time(seconds):
    mins = int(seconds // 60)
    secs = int(seconds % 60)
    return f"{mins:02d}:{secs:02d}"

MAX_WHISPER_BYTES = 24 * 1024 * 1024
CALLER_CHANNEL, AGENT_CHANNEL = 0, 1      # left = caller, right = agent


def _prepare_audio_for_whisper(path):
    """Mono 16 kHz MP3 at 48 kbps is about 21 MB per hour (Groq rejects files over about 25 MB)."""
    try:
        sound = AudioSegment.from_file(path).set_channels(1).set_frame_rate(16000)
        buf = io.BytesIO()
        sound.export(buf, format="mp3", bitrate="48k")
        data = buf.getvalue()
        if data:
            return data, Path(path).stem + ".mp3"
    except Exception as exc:
        print(f"Audio conversion skipped: {type(exc).__name__}")
    with open(path, "rb") as f:
        return f.read(), os.path.basename(path)


CHUNK_MS = 10 * 60 * 1000          # each piece sent to Whisper is at most 10 minutes (about 4 MB), so any call length works
_LOAD_PARAMS = ["-ar", "16000"]    # decode at 16 kHz right away: 5x less memory for long calls


def _split_points(sound, chunk_ms=CHUNK_MS):
    """Cut points (ms) so no piece is longer than chunk_ms. Cuts happen in a quiet moment when one is near."""
    from pydub.silence import detect_silence
    points, pos, total = [0], 0, len(sound)
    while total - pos > chunk_ms:
        end = pos + chunk_ms
        window_start = max(end - 20000, pos + 1)
        try:
            quiet = detect_silence(sound[window_start:end], min_silence_len=300, silence_thresh=-40)
        except Exception:
            quiet = []
        cut = window_start + (quiet[-1][0] + quiet[-1][1]) // 2 if quiet else end
        cut = min(max(cut, pos + 1), end)
        points.append(cut)
        pos = cut
    points.append(total)
    return points


def _whisper_segments(sound, name, keys, drop_silence=False):
    """Transcribe audio of ANY length. Returns [(start_sec, end_sec, text)] for the whole recording."""
    sound = sound.set_channels(1).set_frame_rate(16000)
    points = _split_points(sound)
    out = []
    for i in range(len(points) - 1):
        start_ms, end_ms = points[i], points[i + 1]
        piece = sound[start_ms:end_ms]
        buf = io.BytesIO()
        piece.export(buf, format="mp3", bitrate="48k")
        data = buf.getvalue()
        if len(data) > MAX_WHISPER_BYTES:
            raise RuntimeError("An audio piece is still over the 25 MB Whisper limit.")
        duration = len(piece) / 1000.0
        ensure_audio_budget(duration)
        file_name = f"{name}_{i + 1}.mp3"

        def _call(client, label, data=data, file_name=file_name):
            return client.audio.transcriptions.create(
                file=(file_name, data), model=_stt_model(),
                response_format="verbose_json", language="en")

        tr = _with_key_fallback(_call, "WHISPER", kind="stt", keys=keys, timeout=GROQ_WHISPER_TIMEOUT_SEC)
        try:
            record_stt_usage(duration)
        except Exception:
            pass

        offset = start_ms / 1000.0
        segments = getattr(tr, "segments", None)
        if segments:
            for seg in segments:
                g = (lambda k, d=None, seg=seg: seg.get(k, d)) if isinstance(seg, dict) else (lambda k, d=None, seg=seg: getattr(seg, k, d))
                text = (g("text", "") or "").strip()
                if not text or (drop_silence and (g("no_speech_prob", 0) or 0) > 0.6):
                    continue
                out.append((offset + float(g("start", 0.0) or 0), offset + float(g("end", 0.0) or 0), text))
        else:
            full_text = (getattr(tr, "text", "") or "").strip()
            if full_text:
                out.append((offset, offset + duration, full_text))
    return out


def transcribe_groq_whisper(audio_file_path):
    stt_keys = list(GROQ_API_KEYS) or ([GROQ_API_KEY] if GROQ_API_KEY else [])
    if not stt_keys and _active_provider("stt") == "Groq":
        raise RuntimeError("Groq API key not found. Configure Aunty_NEXT_DOOR_API_PRIMARY.")

    sound = AudioSegment.from_file(audio_file_path, parameters=_LOAD_PARAMS)
    segments = _whisper_segments(sound, Path(audio_file_path).stem, stt_keys, drop_silence=False)

    timeline_data = []
    raw_text_segments = []
    for start_t, end_t, text_value in segments:
        timeline_data.append({
            "time": f"{format_time(start_t)} – {format_time(end_t)}",
            "speaker": "Unknown",
            "line": text_value,
        })
        raw_text_segments.append(text_value)
    return timeline_data, raw_text_segments


def _channel_has_speech(seg, min_speech_ms=800):
    from pydub.silence import detect_nonsilent
    if seg.dBFS < -55:
        return False
    spans = detect_nonsilent(seg, min_silence_len=300, silence_thresh=-40)
    return sum(b - a for a, b in spans) >= min_speech_ms


def transcribe_dual_channel(audio_path):
    """Left = Caller, right = Agent. Returns None for mono / fake-stereo files (the caller then uses the mono path)."""
    sound = AudioSegment.from_file(audio_path, parameters=_LOAD_PARAMS)
    if sound.channels != 2:
        return None
    left, right = sound.split_to_mono()
    if left.overlay(right.invert_phase()).rms < 0.02 * max(left.rms, 1):
        return None
    chans = {"Caller": left, "Agent": right}
    items = []
    for speaker, seg in chans.items():
        if _channel_has_speech(seg):
            for start, end, text in _whisper_segments(seg, speaker.lower(), list(GROQ_API_KEYS), drop_silence=True):
                items.append((start, end, speaker, text))
    items.sort(key=lambda x: x[0])

    timeline = [{"time": f"{format_time(a)} – {format_time(b)}", "speaker": sp, "line": t, "start": a}
                for a, b, sp, t in items]
    plain = [t for _, _, _, t in items]
    labeled = "\n".join(f"{sp}: {t}" for _, _, sp, t in items)
    return timeline, plain, labeled


GROQ_SUMMARY_MODEL = "openai/gpt-oss-20b"


# ============================================================
# SUMMARY STYLE (short, relevant, no filler)
# ============================================================

SUMMARY_STYLE_RULES = """
SUMMARY STYLE (long_summary and main_topic):
- long_summary: ONE plain-text paragraph, 2-4 short sentences (about 35-80 words): why the caller called -> campaign-relevant details the caller clearly stated -> what the agent provided -> how the call ended.
- Only clearly stated, campaign-relevant facts. No greetings, names, phone numbers, addresses, repeated facts, call-quality comments or guesses. Never write "not mentioned", "not provided", "unknown", "no clear resolution" or similar; if something is unclear, leave it out.
- Spam/solicitation: say in 1-2 sentences what it promoted. Different service than the campaign: say what the caller wanted. Only one side spoke: say so in one short sentence. Nobody responded: "The call had dead air with no response from either side."
- Plain text only: no bullets, markdown, asterisks or bold.
- main_topic: ONE sentence, 5-18 words, the caller's real reason for calling.
"""


def compact_rules_text(text):
    """Same rules, fewer tokens: drop bold markers, extra spaces and blank lines."""
    out = str(text or "").replace("\r", "")
    out = re.sub(r"\*\*|__", "", out)
    out = re.sub(r"[ \t]+", " ", out)
    out = re.sub(r"\n\s*\n+", "\n", out)
    return out.strip()


def build_summary_instructions(campaign_name):
    """Style rules + the campaign-specific QC note rules (these decide what goes in the summary)."""
    family = get_campaign_category(campaign_name) if campaign_name else campaign_name
    qc_questions = compact_rules_text(get_qc_questions(family))
    topic_rules = (
        str(campaign_setting(family, "main_topic_rules", "") or "").strip()
        or str((QC_CONFIG.get("global") or {}).get("main_topic_rules", "") or "").strip()
    )
    topic_block = (
        "\nMAIN TOPIC RULES (follow these for main_topic; they override any main_topic line above):\n"
        + compact_rules_text(topic_rules) + "\n"
    ) if topic_rules else ""
    length = get_summary_length()
    if length:
        seconds = int(_CALL_CTX["duration"] or 0)
        low, high = length
        count = f"exactly {high}" if low == high else f"{low}-{high}"
        rule_text = str(((QC_CONFIG.get("global") or {}).get("summary_length") or {}).get("rule_text") or "").strip() \
            or DEFAULT_LENGTH_RULE_TEXT
        if "{sentences}" not in rule_text:
            rule_text = rule_text.rstrip(" .:") + ": this call lasted {duration}. Write {sentences} short sentences (about {words} words)."
        length_block = "\n" + (
            rule_text.replace("{duration}", f"{seconds // 60}:{seconds % 60:02d}")
            .replace("{sentences}", count)
            .replace("{words}", f"{low * 17}-{high * 20}")
        ).replace("exactly 1 short sentences", "exactly 1 short sentence") + "\n"
    else:
        length_block = ""
    appt_block = (
        "\nAPPOINTMENTS: Mention an appointment or admission only if one was actually confirmed on the call. "
        "Never write that no appointment was made, scheduled or confirmed.\n"
    )
    human_block = (
        "\nHUMAN STYLE: Write like a person typing a quick note, in basic English, with no thank-yous, goodbyes or politeness. "
        "Do not use words like indicated, inquired or politely. Never start a sentence with 'The call ended with'. "
        "If the end matters, say what actually happened (for example the agent gave a number or transferred the call).\n"
    )
    plain_block = (
        "\nPLAIN ENGLISH: Write in simple everyday English. Short sentences, common words, no jargon or fancy words "
        "(say \"asked about\", not \"inquired regarding\").\n"
    ) if (QC_CONFIG.get("global") or {}).get("plain_english", True) else ""
    roles_block = (
        "\nSPEAKER ROLES: Work out from the conversation who is the caller and who is the agent "
        "(the caller states the need; the agent greets, asks questions and offers help). "
        "Never mix up what the caller said with what the agent said.\n"
    ) if (QC_CONFIG.get("global") or {}).get("speaker_roles", True) else ""
    if _CALL_CTX.get("labeled"):
        roles_block = (
            "\nSPEAKER LABELS: every transcript line starts with Caller: or Agent:. These labels are exact "
            "(separate audio channels). Never guess roles. Caller details come only from Caller lines.\n"
        )
    return (
        _style_for_length((str(campaign_setting(family, "summary_style", "") or "").strip() or SUMMARY_STYLE_RULES), length).rstrip()
        + "\n\nCAMPAIGN QC NOTE RULES (decide what belongs in the summary; never mention them):\n"
        + _style_for_length(qc_questions, length)
        + "\n"
        + topic_block
        + roles_block
        + length_block
        + plain_block
        + human_block
        + appt_block
    )


_OLD_SUMMARY_STYLE_V2 = """
SUMMARY STYLE (applies to long_summary and main_topic):
- long_summary = ONE short plain-text paragraph of 2 to 4 short sentences (about 35-80 words). Never more than 4 sentences.
- Order: why the caller called -> only the campaign-relevant details the caller clearly stated -> what the agent actually provided or did -> how the call ended.
- Include ONLY facts that are clearly stated in the transcript AND relevant to the campaign QC questions below. Leave out everything else.
- Do NOT include: greetings or small talk, the caller's name, phone number or address, company or agent names, repeated information, opinions or comments about the quality of the call, statements about what was missing, guesses, or filler.
- Never write "not mentioned", "not provided", "not stated", "unknown", "no clear resolution", "no confirmed appointment", "no referral", or similar. If something is unclear, leave it out silently.
- Never say the same fact twice. Combine related facts into one sentence.
- An agent's question is NOT the caller's answer. Treat something as caller information only when the caller clearly said or confirmed it.
- Use simple natural wording such as "The caller was looking for...", "The caller asked about...", "The agent provided...", "The call ended after...".
- If the call is spam / robot / solicitation (for example Yelp, Yellow Pages, Google listing, SEO, marketing), say in one or two sentences what it was promoting. Do not describe it as a normal caller.
- If the caller wanted a different service than this campaign, say what the caller actually wanted in one sentence.
- If only one side spoke, say so in one short sentence (for example "The agent spoke, but the caller did not respond."). If neither side responded, write "The call had dead air with no response from either side."
- Plain text only. No bullets, headings, markdown, asterisks, or bold, even if the QC questions below mention bold text.
- main_topic = ONE sentence of 5-18 words stating the caller's real reason for calling. No filler.
"""


_FILLER_CLAUSE_RE = re.compile(
    r"(?:,\s*|\s+)(?:and\s+|then\s+|before\s+|after\s+which\s+)?(?:the\s+)?(?:caller|agent|both(?:\s+sides)?)\s+"
    r"(?:then\s+)?(?:politely\s+|kindly\s+)?(?:thank(?:ed|ing|s)?|said\s+(?:goodbye|bye|thank)|ended\s+the\s+call\s+politely)\b[^.!?]*",
    re.IGNORECASE,
)
_FILLER_SENTENCE_RE = re.compile(
    r"\b(?:call|conversation)\s+(?:ended|concluded|finished|closed)\s+(?:with|after)\b[^.!?]*\b(?:thank\w*|goodbye|bye|polite\w*|pleasantries)\b"
    r"|\bpolite(?:ly)?\b|\bthank(?:ed|ing|s)\b|\bsaid\s+(?:goodbye|bye)\b|\bpleasantries\b",
    re.IGNORECASE,
)


def _strip_filler(sentence):
    """Remove thank-you / goodbye / politeness filler. Keeps the useful part of a mixed sentence."""
    if re.search(r"\b(?:call|conversation)\s+(?:ended|concluded|finished|closed)\s+(?:with|after)\b[^.!?]*"
                 r"\b(?:thank\w*|goodbye|bye|polite\w*|pleasantries)\b", sentence, re.IGNORECASE):
        return ""
    cleaned = _FILLER_CLAUSE_RE.sub("", sentence).strip(" ,;")
    if len(re.findall(r"[A-Za-z]+", cleaned)) < 4:
        return "" if _FILLER_SENTENCE_RE.search(sentence) else sentence
    if cleaned and cleaned[-1] not in ".!?":
        cleaned += "."
    return "" if _FILLER_SENTENCE_RE.search(cleaned) else cleaned


_BANNED_SUMMARY_RE = re.compile(
    r"\b(?:not|never|wasn't|was not|were not|weren't|isn't|is not|no)\s+(?:clearly\s+|further\s+|any\s+)?"
    r"(?:mentioned|provided|stated|specified|discussed|given|disclosed|details?|information)\b"
    r"|\bunknown\b|\bno clear (?:resolution|outcome|details?)\b|\bno confirmed appointment\b"
    r"|\bno referral\b|\bnot clear\b|\bthe transcript\b|\bas an ai\b|\bqc questions?\b"
    r"|\bno (?:appointment|treatment)\b[^.!?]{0,40}\b(?:decision|made|booked|scheduled|set)\b"
    r"|\b(?:said|says|greeted|greeting)\s+(?:hello|hi|hey|good (?:morning|afternoon|evening))\b"
    r"|\bthanked (?:the )?(?:caller|agent)\b"
    r"|\b(?:did not|didn't|does not|doesn't|never)\s+(?:clearly\s+)?(?:provide|give|state|mention|say|share|specify)\s+(?:any\s+)?"
    r"(?:information|details?|request|service)\b",
    re.IGNORECASE,
)
_PHONE_RE = re.compile(r"(?:\+?1[\s.-]?)?\(?\b\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\b")


# ------------------------------------------------------------
# SUMMARY LENGTH BY CALL DURATION (sheet column F) - editable in Campaign Rules
# ------------------------------------------------------------
_CALL_CTX = {"duration": None, "raw_campaign": ""}   # set right before each summary is written


def set_call_duration(seconds):
    try:
        _CALL_CTX["duration"] = float(seconds) if seconds else None
    except (TypeError, ValueError):
        _CALL_CTX["duration"] = None


def set_call_campaign(raw_name):
    """Remember the real Ringba campaign name (sheet column D) of the call being processed."""
    _CALL_CTX["raw_campaign"] = str(raw_name or "").strip()


def _duration_text_to_seconds(text):
    """'0:03:25' / '3:25' / '205' -> seconds (None when empty or unreadable)."""
    value = str(text or "").strip()
    if not value:
        return None
    try:
        if ":" in value:
            total = 0.0
            for part in value.split(":"):
                total = total * 60 + float(part)
            return total
        return float(value)
    except ValueError:
        return None


DEFAULT_SUMMARY_LENGTH = {
    "enabled": True,
    "tiers": [   # upto_sec 0 = longer than every tier above
        {"upto_sec": 30, "min_sentences": 1, "max_sentences": 2},
        {"upto_sec": 60, "min_sentences": 2, "max_sentences": 3},
        {"upto_sec": 120, "min_sentences": 3, "max_sentences": 3},
        {"upto_sec": 300, "min_sentences": 4, "max_sentences": 5},
        {"upto_sec": 0, "min_sentences": 6, "max_sentences": 8},
    ],
}


DEFAULT_LENGTH_RULE_TEXT = (
    "REQUIRED SUMMARY LENGTH (final; replaces every other length, 'short' or 'concise' rule above): "
    "this call lasted {duration}. Write {sentences} short sentences (about {words} words). "
    "Cover every important detail the caller and the agent gave. Do not write fewer sentences than this."
)


def get_summary_length(duration_sec=None):
    """(min_sentences, max_sentences) for this call, or None when the feature is off / duration unknown."""
    seconds = _CALL_CTX["duration"] if duration_sec is None else duration_sec
    saved = (QC_CONFIG.get("global") or {}).get("summary_length") or {}
    if not saved.get("enabled", DEFAULT_SUMMARY_LENGTH["enabled"]) or not seconds:
        return None
    tiers = saved.get("tiers") or DEFAULT_SUMMARY_LENGTH["tiers"]
    try:
        tiers = sorted(tiers, key=lambda x: (int(x.get("upto_sec") or 0) == 0, int(x.get("upto_sec") or 0)))
        chosen = tiers[-1] if tiers else None      # longer than every row -> the last row applies
        for tier in tiers:
            upto = int(tier.get("upto_sec") or 0)
            if upto == 0 or seconds <= upto:
                chosen = tier
                break
        if chosen:
            low = max(1, int(chosen.get("min_sentences") or 1))
            high = max(low, int(chosen.get("max_sentences") or low))
            return low, high
    except (TypeError, ValueError):
        pass
    return None


def _summary_caps():
    """(max_sentences, max_chars) used by clean_summary_text; the old 4 / 700 when length-by-duration is not active."""
    length = get_summary_length()
    if not length:
        return 4, 700
    return length[1], max(260, length[1] * 220)


def _style_for_length(style, length):
    """When a duration-based length is active, remove the fixed 'short / concise / max N sentences' wording
    from the style and QC rules text (in the prompt only, your saved rules are not changed), so the AI gets
    ONE length instruction instead of several that disagree."""
    if not length:
        return style
    text = str(style or "")
    patterns = [
        (r"\bKeep the summary (?:short and )?concise\.?\s*", ""),
        (r"\bCombine related (?:information|facts) into one sentence when possible\.?\s*", ""),
        (r"\bPrefer \d+ short sentences over one long sentence\.?\s*", ""),
        (r"\bNever more than \d+ sentences\.?\s*", ""),
        (r"\b\d+\s*(?:-|to)\s*\d+\s+short sentences", "short sentences"),
        (r"\s*\(\s*about\s+\d+\s*-\s*\d+\s+words\s*\)", ""),
        (r"\bONE short plain-text paragraph", "ONE plain-text paragraph"),
        (r"\bWrite a short, natural", "Write a natural"),
        (r"\bKeep the final summary very short,", "Keep the final summary"),
        (r"\bWrite ONE short paragraph only", "Write ONE paragraph only"),
    ]
    for pattern, replacement in patterns:
        text = re.sub(pattern, replacement, text, flags=re.IGNORECASE)
    return text


def _max_out_tokens(base):
    """Room for the longer summaries (a cap only - tokens are only spent when the AI writes them).
    An extra AI can set its own max_tokens in secrets (useful for 'thinking' models)."""
    provider = _active_provider("llm")
    if provider != "Groq":
        custom = int((get_ai_providers().get(provider) or {}).get("max_tokens") or 0)
        if custom:
            base = custom
    length = get_summary_length()
    return base + (max(0, length[1] - 4) * 60 if length else 0)


# "no appointment was confirmed / scheduled / made ..." must never appear in a summary (all campaigns).
# Only the clause is removed, the rest of the sentence stays. An appointment is mentioned only when confirmed.
_APPT_NOUN = r"(?:appointment|booking|admission|intake)s?"
_APPT_VERB = r"(?:confirmed|scheduled|booked|made|set(?:\s+up)?|arranged|finalized|finalised|decided|reached)"
_NO_APPT_RE = re.compile(
    r"(?:\s*,\s*|\s+)?(?:(?:said|says|stated|noted|mentioned|reported)\s+(?:that\s+)?)?"
    r"(?:(?:but|and|although|though|while|however|yet)\s+)?\b(?:"
    rf"no\s+(?:firm\s+|final\s+|confirmed\s+)?{_APPT_NOUN}(?:\s+(?:or|and)\s+(?:an?\s+)?(?:{_APPT_NOUN}|treatment\s+decision|decision))*"
    rf"(?:\s+(?:was|were|has\s+been|have\s+been|had\s+been|is|are))?(?:\s+yet)?\s+{_APPT_VERB}(?:\s+yet)?"
    rf"|no\s+{_APPT_NOUN}\s+yet"
    rf"|(?:an?|the)\s+{_APPT_NOUN}(?:\s+(?:was|were|has|have|had|is|are))?\s*(?:not|n't)(?:\s+yet)?(?:\s+been)?\s+{_APPT_VERB}(?:\s+yet)?"
    rf"|{_APPT_NOUN}\s+(?:wasn't|weren't|hasn't\s+been|hadn't\s+been|isn't|aren't)(?:\s+yet)?(?:\s+been)?\s+{_APPT_VERB}(?:\s+yet)?"
    r")(?=[\s.,;!?]|$)(?:\s*,?\s*(?:and|but)\s+(?=[a-z]))?",
    re.IGNORECASE,
)


def _strip_no_appointment(sentence):
    match = _NO_APPT_RE.search(sentence)
    if not match:
        return sentence
    if not sentence[:match.start()].strip():
        return ""     # the sentence itself is the "no appointment" statement: drop it
    joined = re.search(r"\b(?:and|but)\s+$", match.group(0), re.IGNORECASE) is not None
    after = sentence[match.end():]
    if joined and re.match(r"\s*,?\s*(?:said|says|stated|noted|mentioned|reported)\b", match.group(0), re.IGNORECASE) is None:
        # "...help, and no appointment was booked, and the caller hung up." -> two sentences
        cleaned = sentence[:match.start()].rstrip(" ,;") + ". " + after[:1].upper() + after[1:]
    else:
        cleaned = sentence[:match.start()] + (" " if joined else "") + after
    cleaned = _NO_APPT_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+([,.;!?])", r"\1", cleaned)
    cleaned = re.sub(r"[,;]+\s*([.!?])", r"\1", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,;")
    if len(re.findall(r"[A-Za-z]+", cleaned)) < 3:
        return ""
    if cleaned and cleaned[-1] not in ".!?":
        cleaned += "."
    return cleaned


def _custom_banned_hit(sentence):
    """True when the sentence contains one of the phrases you banned in Campaign Rules (all campaigns)."""
    phrases = (QC_CONFIG.get("global") or {}).get("banned_summary_phrases") or []
    low = str(sentence or "").lower()
    return any(str(p or "").strip().lower() in low for p in phrases if str(p or "").strip())


def clean_summary_text(text, max_sentences=None, max_chars=None):
    """Final safety net: strip markdown, filler/'not mentioned' sentences, phone numbers,
    duplicate sentences, and cap the length (the cap follows the call duration, see Campaign Rules)."""
    if max_sentences is None or max_chars is None:
        cap_sentences, cap_chars = _summary_caps()
        max_sentences = cap_sentences if max_sentences is None else max_sentences
        max_chars = cap_chars if max_chars is None else max_chars
    raw = str(text or "")
    raw = re.sub(r"[*`#>]+", "", raw)
    raw = re.sub(r"^\s*(?:[-\u2022]|\d+[.)])\s+", "", raw, flags=re.MULTILINE)
    raw = re.sub(r"\s+", " ", raw).strip()
    raw = _PHONE_RE.sub("a phone number", raw)
    if not raw:
        return ""

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", raw) if s.strip()]
    sentences = [s for s in (_strip_filler(x) for x in sentences) if s]
    sentences = [s for s in (_strip_no_appointment(x) for x in sentences) if s]
    kept, seen = [], set()
    for sentence in sentences:
        if _BANNED_SUMMARY_RE.search(sentence) or _custom_banned_hit(sentence):
            continue
        key = re.sub(r"[^a-z0-9]+", " ", sentence.lower()).strip()
        if key in seen:
            continue
        seen.add(key)
        kept.append(sentence)
        if len(kept) >= max_sentences:
            break

    result = " ".join(kept)     # never bring back sentences that were filtered out
    if len(result) > max_chars:
        result = result[:max_chars].rsplit(" ", 1)[0].rstrip(",;:") + "."
    return result


def clean_main_topic(text, max_words=25):
    """One short sentence, no markdown."""
    raw = re.sub(r"[*`#>]+", "", str(text or ""))
    raw = re.sub(r"\s+", " ", raw).strip()
    if not raw:
        return ""
    first = re.split(r"(?<=[.!?])\s+", raw)[0].strip()
    words = first.split()
    if len(words) > max_words:
        first = " ".join(words[:max_words]).rstrip(",;:") + "..."
    return first




# ------------------------------------------------------------
# WHO ENDED THE CALL (sheet column J "Hangup By") -> added to the end of every summary.
# Added after the summary is written, so it uses no AI tokens. Editable in Campaign Rules.
# ------------------------------------------------------------
DEFAULT_HANGUP_SETTINGS = {
    "enabled": True,
    "caller_sentence": "The caller ended the call.",
    "agent_sentence": "The agent ended the call.",
}


def hangup_sentence(hangup_by):
    """Sentence for the Hangup By value, or '' when it is empty/unknown or the feature is switched off."""
    value = " ".join(str(hangup_by or "").split())
    if not value or value.lower() in {"-", "n/a", "na", "none", "unknown", "null"}:
        return ""
    settings = {**DEFAULT_HANGUP_SETTINGS, **((QC_CONFIG.get("global") or {}).get("hangup") or {})}
    if not settings.get("enabled", True):
        return ""
    low = value.lower()
    if re.search(r"\b(caller|customer|consumer|inbound|publisher|lead)\b", low):
        return str(settings.get("caller_sentence") or DEFAULT_HANGUP_SETTINGS["caller_sentence"]).strip()
    if re.search(r"\b(agent|target|buyer|rep|representative|operator|advertiser|outbound)\b", low):
        return str(settings.get("agent_sentence") or DEFAULT_HANGUP_SETTINGS["agent_sentence"]).strip()
    return f"The call was ended by {value}."


def add_hangup_to_summary(summary, hangup_by):
    text = str(summary or "").strip()
    sentence = hangup_sentence(hangup_by)
    if not text or not sentence or sentence.lower() in text.lower():
        return text
    if text[-1] not in ".!?":
        text += "."
    return f"{text} {sentence}"


def _analysis_prompt(full_transcript, campaign_name, timeline_data=None):
    """Compact analysis prompt. Everything fixed comes FIRST and the transcript comes LAST, so Groq's
    automatic prompt caching can reuse the fixed part (cached tokens do not count toward your limits)."""
    campaign_guidance = get_campaign_focus(campaign_name)

    service_categories = ", ".join(CAMPAIGN_QC_QUESTIONS.keys())
    summary_instructions = build_summary_instructions(campaign_name)
    spam_rt = _campaign_spam_runtime(campaign_name)
    yelp_rule = (
        "Any mention of Yelp or Yellow Pages, in any context = spam_robot true, spam_confidence 99, call_type SPAM / ROBOT."
        if (spam_rt and spam_rt["yelp_yellow"])
        else "Mentioning Yelp or Yellow Pages is not automatically spam."
    )
    if spam_rt is None:
        # Spam rules are OFF for this campaign: the AI is not told about spam at all.
        call_type_values = "QUALIFIED | NON-QUALIFIED | WRONG NUMBER | INFORMATION ONLY | SILENT / NO RESPONSE | OTHER"
        spam_rules_text = ""
    else:
        call_type_values = "QUALIFIED | NON-QUALIFIED | WRONG NUMBER | SPAM / ROBOT | INFORMATION ONLY | SILENT / NO RESPONSE | OTHER"
        if spam_rt["ai_semantic"]:
            spam_rules_text = (
                "- Detect spam semantically: scripted/repeated language, press-0/press-9 prompts, automated marketing, "
                "fake verification, SEO/Google listing solicitations, insurance/debt robots. " + yelp_rule + "\n"
                "- A normal irrelevant or non-qualified caller is not automatically spam."
            )
        elif spam_rt["yelp_yellow"]:
            spam_rules_text = "- Do not judge spam yourself. Only this spam rule applies: " + yelp_rule
        else:
            spam_rules_text = "- Do not flag spam: spam_robot false, spam_confidence 0."
    insurance_rule = ""
    if _campaign_blocks_government_insurance(campaign_name):
        insurance_rule = (
            "\n- Medicaid/Medicare/state/government/marketplace/public insurance = NON-QUALIFIED. "
            "Private/commercial insurance (including through the caller's or a family member's employer; PPO, HMO, EPO, POS) "
            "is a positive signal only when the caller clearly states it. Never assume the plan type."
        )

    custom_insurance = str(campaign_setting(campaign_name, "insurance_rule_text", "") or "").strip()
    if custom_insurance and _campaign_blocks_government_insurance(campaign_name):
        insurance_rule = "\n- " + custom_insurance
    requirements_text = str(campaign_setting(campaign_name, "requirements_text", "") or "").strip()
    requirements_keys = ", requirements_met, requirements_failed" if requirements_text else ""
    requirements_rule = (
        "\n- CAMPAIGN REQUIREMENTS: " + requirements_text +
        "\n- requirements_met: false ONLY when the CALLER clearly says something that breaks a requirement above; "
        "true when the caller clearly meets all of them; \"unclear\" when the call does not show it. "
        "requirements_failed: one short sentence saying what broke it, else \"\". "
        "An agent's question is not the caller's answer."
    ) if requirements_text else ""

    raw_campaign = str(_CALL_CTX.get("raw_campaign") or "").strip()
    source_note = (
        f'CALL SOURCE: this call came in on the Ringba campaign "{raw_campaign}" (sheet column D) and belongs to the '
        f"{campaign_name} campaign. A caller who asks for a service this campaign sells is on the RIGHT campaign: "
        "matches_campaign = true, never WRONG NUMBER, and never OTHER just because of how the campaign is named.\n"
    ) if raw_campaign else ""

    return f"""You are a pay-per-call QC analyst. Analyze the complete transcript and return ONLY one valid JSON object.

KEYS: long_summary, main_topic, call_type, qualification_status, caller_intent, why_called, service_requested, insurance, location, outcome, spam_robot, spam_confidence, qc_issue, spam_reason, qualification_reason, call_type_reason, detected_service_category, matches_campaign, appointment_set, insurance_bold{requirements_keys}

VALUES:
- call_type: {call_type_values}
- qualification_status: QUALIFIED | NON-QUALIFIED | NOT CLEAR
- spam_robot true/false. spam_confidence 0-100. Unknown strings = "".
- detected_service_category: the service the CALLER asked for, from the caller's own words (not the campaign). One of: {service_categories}, OTHER, UNCLEAR.
- matches_campaign: true / false / "unclear". Is the caller's requested SERVICE TYPE this campaign's service? (Never about insurance or eligibility.)
- appointment_set: true only if an appointment, booking, delivery, consultation or warm transfer was clearly confirmed.
- insurance_bold: list of the insurance company or plan names the CALLER clearly said they have, each copied EXACTLY as it is written in long_summary. [] if none. Leave out insurance only the agent mentioned and insurance the caller said they do not have. This key must not change how long_summary is written.

RULES:
- Use only facts in the transcript; never guess. An agent's question is NOT the caller's answer: caller details (insurance, needs, location) must come from the caller.
- call_type_reason: one short sentence (5-15 words). qualification_reason: brief. qc_issue: only a real, supported issue, else "".
- Use QUALIFIED or NON-QUALIFIED ONLY when the caller wants this campaign's service. Information-only, unclear or off-campaign callers: INFORMATION ONLY, WRONG NUMBER or OTHER. WRONG NUMBER only when the CALLER clearly says they want a different service that this campaign does not offer (say what they wanted) and matches_campaign=false. NOT a wrong number: no voice/silent calls; callers asking about another company, facility or provider for the SAME service as this campaign (for example treatment on a rehab campaign, pest control on a pest campaign); vague or unclear callers; information-only callers. Use INFORMATION ONLY, NON-QUALIFIED or OTHER for those, with matches_campaign true or "unclear". A business or vendor caller (merchant services, card-processing or card-acceptance "verification", sales offers) is WRONG NUMBER: say in the summary who they are and what they wanted.
- Silent/no-response: do not invent intent. Spam/robot: say what it promoted.
- long_summary and main_topic: write them exactly as a dedicated summary writer would, following the SUMMARY STYLE below. The other fields and the campaign focus must not change how they are written.
{spam_rules_text}{insurance_rule}{requirements_rule}

CAMPAIGN: {campaign_name}
{source_note}CAMPAIGN FOCUS (for call_type and qualification only): {campaign_guidance}
{summary_instructions}
Read the whole transcript before writing. Use only facts clearly supported by the transcript.

TRANSCRIPT:
{full_transcript}
"""


def _parse_json_object(content):
    """Parse JSON returned by JSON mode, with a small fallback for accidental fences."""
    raw = str(content or "{}").strip()
    if raw.startswith("```"):
        raw = raw.replace("```json", "", 1).replace("```", "", 1).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        start = raw.find("{")
        end = raw.rfind("}")
        if start >= 0 and end > start:
            return json.loads(raw[start:end + 1])
        raise


# ============================================================
# API LIMITS, TOKEN BUDGET & USAGE TRACKING
# - counts the tokens that really count toward your Groq limits (cached tokens excluded)
# - stops BEFORE the daily budget is used up (no wasted failed calls)
# - remembers which keys are out of quota and skips them
# - never retries rate-limit errors in a loop
# ============================================================

DEFAULT_API_SETTINGS = {
    "daily_token_limit": 600000,    # total tokens per day across your Groq keys (0 = no limit check)
    "token_reserve_pct": 5,         # keep this % unused as a safety margin
    "max_transcript_tokens": 2500,  # longest transcript sent to the AI (start + end kept); 0 = no cap
    "ai_min_words": 12,             # calls shorter than this with no service words are scored locally (0 = always use AI)
    "skip_ai_for_spam": True,       # confirmed spam (Yelp etc.) is finished locally, zero tokens
    "max_retry_attempts": 3,        # a row that keeps failing is parked after this many tries
    "sheet_write_interval": 1.2,    # seconds between Google Sheet writes (keeps you under the 60/min limit)
    "llm_provider": "Groq",         # AI used for summaries + call analysis (name only; Groq or a name from secrets)
    "stt_provider": "Groq",         # AI used for transcription
    "fallback_to_groq": False,      # use Groq when the chosen AI is at its limit on every key
    "daily_audio_seconds": 0,       # Whisper audio seconds per day (0 = no check). Set it a bit under your real Groq limit if you want a stop before Groq refuses.
}

USAGE_PATH = Path("api_usage.json")
GROQ_TIMEOUT_SEC = 60
GROQ_WHISPER_TIMEOUT_SEC = 120
MAX_RATE_WAIT_SEC = 60
_USAGE_LOCK = threading.Lock()


class GroqLimitReached(Exception):
    """Daily/minute quota or the app's own token budget is used up. Stop and try later."""
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class TokenBudgetReached(GroqLimitReached):
    pass


def get_api_settings():
    saved = (((globals().get("QC_CONFIG") or {}).get("global") or {}).get("api")) or {}
    settings = dict(DEFAULT_API_SETTINGS)
    settings.update({k: v for k, v in saved.items() if k in settings})
    return settings


def _utc_now():
    return datetime.utcnow()


def _utc_day():
    return _utc_now().strftime("%Y-%m-%d")


def _seconds_to_utc_midnight():
    now = _utc_now()
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(60, int((tomorrow - now).total_seconds()))


def _fresh_usage(day):
    return {"day": day, "counted_tokens": 0, "total_tokens": 0, "cached_tokens": 0, "llm_calls": 0,
            "audio_seconds": 0.0, "stt_calls": 0, "by_key": {}, "exhausted": {}}


def load_usage():
    with _USAGE_LOCK:
        data = None
        try:
            data = json.loads(USAGE_PATH.read_text(encoding="utf-8"))
        except Exception:
            data = None
        today = _utc_day()
        if not isinstance(data, dict) or data.get("day") != today:
            data = _fresh_usage(today)
        for key, value in _fresh_usage(today).items():
            data.setdefault(key, value)
        return data


def _save_usage(data):
    with _USAGE_LOCK:
        try:
            tmp = USAGE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(USAGE_PATH)
        except Exception:
            pass


def _key_index_from_label(label):
    match = re.search(r"KEY (\d+)", str(label or ""))
    return int(match.group(1)) if match else 0


def record_llm_usage(key_index, total_tokens, cached_tokens=0):
    """Tokens that count toward the limit = total - cached."""
    data = load_usage()
    total_tokens = int(total_tokens or 0)
    cached_tokens = int(cached_tokens or 0)
    counted = max(0, total_tokens - cached_tokens)
    data["counted_tokens"] += counted
    data["total_tokens"] += total_tokens
    data["cached_tokens"] += cached_tokens
    data["llm_calls"] += 1
    by_key = data["by_key"]
    by_key[str(key_index)] = int(by_key.get(str(key_index), 0)) + counted
    _save_usage(data)


def record_stt_usage(seconds):
    data = load_usage()
    data["audio_seconds"] = float(data.get("audio_seconds", 0.0)) + float(seconds or 0)
    data["stt_calls"] = int(data.get("stt_calls", 0)) + 1
    _save_usage(data)


def mark_key_exhausted(kind, key_index, wait_seconds=None):
    data = load_usage()
    seconds = int(wait_seconds) if wait_seconds else _seconds_to_utc_midnight()
    until = _utc_now() + timedelta(seconds=max(30, seconds))
    data["exhausted"][f"{kind}{key_index}"] = until.strftime("%Y-%m-%dT%H:%M:%S")
    _save_usage(data)


def is_key_exhausted(kind, key_index):
    data = load_usage()
    stamp = (data.get("exhausted") or {}).get(f"{kind}{key_index}")
    if not stamp:
        return False
    try:
        return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S") > _utc_now()
    except ValueError:
        return False


def get_token_budget_status():
    settings = get_api_settings()
    usage = load_usage()
    limit = int(settings["daily_token_limit"])
    usable = int(limit * (1 - float(settings["token_reserve_pct"]) / 100.0)) if limit > 0 else 0
    used = int(usage["counted_tokens"])
    return {
        "limit": limit, "usable": usable, "used": used,
        "remaining": max(0, usable - used) if limit > 0 else None,
        "cached": int(usage["cached_tokens"]), "total": int(usage["total_tokens"]),
        "calls": int(usage["llm_calls"]), "audio_seconds": float(usage["audio_seconds"]),
        "stt_calls": int(usage["stt_calls"]), "exhausted": usage.get("exhausted") or {},
    }


def ensure_audio_budget(next_seconds=0):
    """Stop BEFORE sending audio that would push the day over the Whisper audio limit."""
    limit = int(get_api_settings().get("daily_audio_seconds") or 0)
    if limit <= 0:
        return
    used = float(load_usage().get("audio_seconds", 0.0))
    if used + float(next_seconds or 0) > limit:
        raise TokenBudgetReached(
            f"Daily audio budget reached ({used / 60:.0f} of {limit / 60:.0f} minutes). It resets at 00:00 UTC.",
            retry_after=_seconds_to_utc_midnight())


def ensure_token_budget(estimated_next=0):
    """Stop BEFORE spending tokens that would push the day over the budget."""
    status = get_token_budget_status()
    if status["limit"] <= 0:
        return
    if status["used"] + int(estimated_next) > status["usable"]:
        raise TokenBudgetReached(
            f"Daily token budget reached ({status['used']:,} of {status['limit']:,} tokens used). "
            "It resets at 00:00 UTC, or raise the limit in Campaign Rules -> Spam, Voice & Insurance.",
            retry_after=_seconds_to_utc_midnight(),
        )


def reset_usage_today():
    _save_usage(_fresh_usage(_utc_day()))


# ---- error handling ----
def _parse_retry_seconds(text):
    match = re.search(r"try again in\s*(?:(\d+)h)?\s*(?:(\d+)m(?!s))?\s*(?:(\d+(?:\.\d+)?)s)?", str(text or ""), re.I)
    if match and any(match.groups()):
        hours, minutes, seconds = (float(x) if x else 0.0 for x in match.groups())
        return hours * 3600 + minutes * 60 + seconds
    match = re.search(r"try again in\s*(\d+(?:\.\d+)?)\s*ms", str(text or ""), re.I)
    if match:
        return float(match.group(1)) / 1000.0
    return None


def _error_status(exc):
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status


def _classify_groq_error(exc):
    """-> (kind, wait_seconds). kind: daily_limit | minute_limit | too_large | transient | bad_output | other"""
    name = type(exc).__name__
    text = str(exc).lower()
    status = _error_status(exc)
    if isinstance(exc, ValueError):          # includes json.JSONDecodeError (model output not valid JSON)
        return "bad_output", None
    wait = _parse_retry_seconds(text)
    if status == 413 or "request too large" in text:
        return "too_large", None
    is_limit = (
        status == 429 or name == "RateLimitError" or "rate limit" in text or "rate_limit" in text
        or "tokens per" in text or "requests per" in text or "seconds per" in text
    )
    if is_limit:
        daily = any(k in text for k in ("per day", "(tpd)", "(rpd)", "(asd)", "daily"))
        return ("daily_limit" if daily else "minute_limit"), wait
    if (status in (500, 502, 503, 504)
            or name in {"APITimeoutError", "APIConnectionError", "InternalServerError"}
            or any(k in text for k in ("timed out", "timeout", "connection", "overloaded"))):
        return "transient", None
    return "other", None


def _groq_client(key, timeout=None):
    # max_retries=0: the SDK's hidden automatic retries would resend the whole request; we control retries.
    return Groq(api_key=key, timeout=timeout or GROQ_TIMEOUT_SEC, max_retries=0)


# ------------------------------------------------------------
# EXTRA AI PROVIDERS (OpenAI, Gemini, DeepSeek, OpenRouter, Mistral... anything OpenAI-compatible)
# Add them in Streamlit secrets as [AI_PROVIDERS.<Name>]; the <Name> is what you see and choose in
# Campaign Rules. Keys are read from secrets only and are never shown in the app.
# ------------------------------------------------------------
AI_PROVIDERS_SECRETS_EXAMPLE = """# Streamlit secrets (TOML). Your existing Groq secrets stay exactly as they are.
# Add one block per extra AI. The part after AI_PROVIDERS. is the name you will see in the app.

[AI_PROVIDERS.OpenAI]
api_key  = "sk-..."
base_url = "https://api.openai.com/v1"
model    = "gpt-4o-mini"

[AI_PROVIDERS.Gemini]
api_key  = "AIza..."
base_url = "https://generativelanguage.googleapis.com/v1beta/openai/"
model    = "gemini-2.0-flash"

[AI_PROVIDERS.DeepSeek]
api_keys = ["sk-key-one", "sk-key-two"]   # use api_keys for more than one key
base_url = "https://api.deepseek.com"
model    = "deepseek-chat"

[AI_PROVIDERS.OpenRouter]
api_key  = "sk-or-..."
base_url = "https://openrouter.ai/api/v1"
model    = "openai/gpt-4o-mini"   # any model name from openrouter.ai/models
# max_tokens = 3000             # optional: raise it for "thinking" models

[AI_PROVIDERS.Mistral]
api_key  = "..."
base_url = "https://api.mistral.ai/v1"
model    = "mistral-small-latest"
"""


def get_ai_providers():
    """{name: {keys, base_url, model, stt_model}} from secrets. Only names are ever shown to the user."""
    providers = {}
    try:
        table = st.secrets.get("AI_PROVIDERS", {}) or {}
        for name, cfg in dict(table).items():
            name = str(name).strip()
            if not name or name.lower() == "groq":
                continue
            cfg = dict(cfg or {})
            keys = cfg.get("api_keys") or cfg.get("api_key") or ""
            if isinstance(keys, str):
                keys = [keys]
            keys = [str(k).strip() for k in keys if str(k).strip()]
            base_url = str(cfg.get("base_url") or "").strip()
            model = str(cfg.get("model") or "").strip()
            if keys and base_url and model:
                try:
                    max_tokens = int(cfg.get("max_tokens") or 0)
                except (TypeError, ValueError):
                    max_tokens = 0
                providers[name] = {"keys": keys, "base_url": base_url, "model": model,
                                   "stt_model": str(cfg.get("stt_model") or "").strip(), "max_tokens": max_tokens}
    except Exception:
        pass
    return providers


_FORCE_GROQ = {"on": False}   # switched on only while the Groq fallback runs


def _active_provider(kind):
    """Provider chosen in Campaign Rules for 'llm' (summary/analysis) or 'stt' (transcription)."""
    if _FORCE_GROQ["on"] or kind == "stt":
        return "Groq"      # transcription always uses Groq Whisper
    settings = get_api_settings()
    name = str(settings.get("stt_provider" if kind == "stt" else "llm_provider") or "Groq")
    if name == "Groq":
        return "Groq"
    cfg = get_ai_providers().get(name)
    if not cfg or (kind == "stt" and not cfg.get("stt_model")):
        return "Groq"          # chosen provider is no longer in secrets -> safe fallback
    return name


def _llm_model():
    provider = _active_provider("llm")
    return GROQ_SUMMARY_MODEL if provider == "Groq" else get_ai_providers()[provider]["model"]


def _llm_extra_params():
    """Groq-only reasoning options; other providers get none."""
    if _active_provider("llm") == "Groq":
        return {"reasoning_effort": "low", "reasoning_format": "hidden"}
    return {}


def _stt_model():
    provider = _active_provider("stt")
    return "whisper-large-v3-turbo" if provider == "Groq" else get_ai_providers()[provider]["stt_model"]


def _provider_client(provider, key, timeout=None):
    try:
        from openai import OpenAI
    except ImportError:
        raise RuntimeError("The 'openai' package is missing. Add a line  openai  to requirements.txt and reboot the app.")
    cfg = get_ai_providers()[provider]
    return OpenAI(api_key=key, base_url=cfg["base_url"], timeout=timeout or GROQ_TIMEOUT_SEC, max_retries=0)


def _with_provider_fallback(provider, call_fn, label, kind, timeout=None):
    """Same safe behaviour as the Groq version, for an extra provider: tries each of its keys,
    waits once on a per-minute limit, never loops, stops cleanly when every key is limited."""
    cfg = get_ai_providers().get(provider)
    if not cfg:
        raise RuntimeError(f"AI '{provider}' is not configured in Streamlit secrets.")
    errors, limit_hits, longest_wait = [], 0, None
    for i, key in enumerate(cfg["keys"], start=1):
        for attempt in range(2):
            try:
                return call_fn(_provider_client(provider, key, timeout), f"[{provider}] {label} KEY {i}")
            except Exception as exc:
                error_kind, wait = _classify_groq_error(exc)
                errors.append(f"Key {i}: {exc}")
                if error_kind == "too_large":
                    raise RuntimeError(f"Request too large for {provider} (413): {exc}")
                if error_kind == "bad_output":
                    raise RuntimeError(f"AI returned an unreadable answer: {exc}")
                if error_kind == "minute_limit" and attempt == 0 and (wait is None or wait <= MAX_RATE_WAIT_SEC):
                    time.sleep((wait or 5.0) + 0.5)
                    continue
                if error_kind in ("minute_limit", "daily_limit"):
                    limit_hits += 1
                    longest_wait = max(longest_wait or 0, wait or 0) or None
                    break
                if error_kind == "transient" and attempt == 0:
                    time.sleep(2)
                    continue
                break
    if limit_hits and limit_hits == len(cfg["keys"]):
        raise GroqLimitReached(f"{provider} limit reached on every key: " + " | ".join(errors)[:300], retry_after=longest_wait)
    raise RuntimeError(f"All {provider} keys failed. " + " | ".join(errors)[:400])


def _with_key_fallback(call_fn, label, estimated_tokens=0, kind="llm", keys=None, timeout=None):
    """Run call_fn(client, label) on the first Groq key that still has quota.

    - checks the daily token budget first (kind="llm")
    - skips keys already known to be out of quota (and remembers new ones)
    - waits a few seconds and retries ONCE on a per-minute limit
    - raises GroqLimitReached when every key is limited, so the caller stops instead of looping
    """
    provider = _active_provider("stt" if kind == "stt" else "llm")
    if provider != "Groq":
        try:
            return _with_provider_fallback(provider, call_fn, label, kind, timeout)
        except Exception as provider_error:
            # Optional (Campaign Rules -> Which AI to use): on a limit OR any other error of the chosen AI,
            # run this one request on Groq instead of stopping.
            if not (get_api_settings().get("fallback_to_groq") and (keys or GROQ_API_KEYS)):
                raise
            print(f"[{provider}] failed ({str(provider_error)[:160]}) - using Groq for this request")
            _FORCE_GROQ["on"] = True
            try:
                return _with_key_fallback(call_fn, label, estimated_tokens, kind, keys, timeout)
            finally:
                _FORCE_GROQ["on"] = False

    key_list = list(keys if keys is not None else GROQ_API_KEYS)
    if not key_list:
        raise RuntimeError("No Groq API keys are configured.")
    if kind == "llm":
        ensure_token_budget(estimated_tokens)

    candidates = [(i, k) for i, k in enumerate(key_list, start=1) if not is_key_exhausted(kind, i)]
    if not candidates:
        raise GroqLimitReached("All Groq keys have reached their daily limit. Try again later.",
                               retry_after=_seconds_to_utc_midnight())

    errors, limit_hits, longest_wait = [], 0, None
    for i, key in candidates:
        for attempt in range(2):
            try:
                return call_fn(_groq_client(key, timeout), f"{label} KEY {i}")
            except Exception as exc:
                error_kind, wait = _classify_groq_error(exc)
                errors.append(f"Key {i}: {exc}")
                if error_kind == "too_large":
                    raise RuntimeError(f"Request too large for Groq (413): {exc}")
                if error_kind == "bad_output":
                    raise RuntimeError(f"AI returned an unreadable answer: {exc}")
                if error_kind == "minute_limit" and attempt == 0 and (wait is None or wait <= MAX_RATE_WAIT_SEC):
                    time.sleep((wait or 5.0) + 0.5)
                    continue
                if error_kind in ("minute_limit", "daily_limit"):
                    limit_hits += 1
                    longest_wait = max(longest_wait or 0, wait or 0) or None
                    if error_kind == "daily_limit":
                        mark_key_exhausted(kind, i, wait)
                    break
                if error_kind == "transient" and attempt == 0:
                    time.sleep(2)
                    continue
                break

    if limit_hits and limit_hits == len(candidates):
        raise GroqLimitReached("Groq limit reached on every key: " + " | ".join(errors)[:300], retry_after=longest_wait)
    raise RuntimeError("All Groq accounts failed. " + " | ".join(errors))


def _log_groq_token_usage(response, label="GROQ"):
    usage = getattr(response, "usage", None)
    if not usage:
        return
    details = getattr(usage, "prompt_tokens_details", None)
    cached = 0
    if details:
        cached = details.get("cached_tokens", 0) if isinstance(details, dict) else getattr(details, "cached_tokens", 0)
    total = getattr(usage, "total_tokens", 0) or 0
    if not str(label).startswith("["):    # other AIs are not counted against the Groq daily budget
        record_llm_usage(_key_index_from_label(label), total, cached or 0)
    print("========== GROQ TOKEN USAGE ==========")
    print(f"Request:      {label}")
    print(f"Input tokens:  {getattr(usage, 'prompt_tokens', 0)} (cached: {cached or 0})")
    print(f"Output tokens: {getattr(usage, 'completion_tokens', 0)}")
    print(f"Total tokens:  {total}")
    print("======================================")


def render_api_usage_meter():
    """Small usage panel for the sidebar."""
    status = get_token_budget_status()
    with st.expander("📊 API usage today (UTC)", expanded=False):
        if status["limit"] > 0:
            fraction = min(1.0, status["used"] / max(status["limit"], 1))
            text = f"Tokens: {status['used']:,} / {status['limit']:,}"
            try:
                st.progress(fraction, text=text)
            except TypeError:
                st.progress(fraction)
                st.caption(text)
        else:
            st.caption(f"Tokens used: {status['used']:,} (no daily limit set)")
        cached_pct = int(round(100 * status["cached"] / status["total"])) if status["total"] else 0
        st.caption(
            f"AI calls: {status['calls']} · cached tokens: {status['cached']:,} ({cached_pct}%) · "
            f"Whisper audio: {status['audio_seconds'] / 60:.0f} min ({status['stt_calls']} calls)"
        )
        blocked = [k for k in status["exhausted"] if is_key_exhausted(k.rstrip("0123456789"), int(re.sub(r"\D", "", k) or 0))]
        if blocked:
            st.caption("Keys at their limit: " + ", ".join(blocked))


def _finish_llm_json(response):
    """JSON answer from the chat call. Groq: unchanged. Extra AIs: an empty, cut-off or summary-less answer
    raises a clear error (the row is retried) instead of writing 'not clear enough to summarize' to the sheet."""
    content = response.choices[0].message.content or "{}"
    provider = _active_provider("llm")
    if provider == "Groq":
        return _parse_json_object(content)
    reason = getattr(response.choices[0], "finish_reason", "")
    if not content.strip() or content.strip() == "{}":
        print(f"[{provider}] empty answer, finish_reason={reason}")
        raise ValueError(f"{provider} returned an empty answer (finish_reason: {reason}). "
                         "Use a model that is not a 'thinking' model, or add max_tokens to its secrets block.")
    result = _parse_json_object(content)
    if isinstance(result, dict):
        if len(result) == 1 and isinstance(next(iter(result.values())), dict):
            result = next(iter(result.values()))
        result = {str(k).strip().lower().replace(" ", "_"): v for k, v in result.items()}
    if not str(result.get("long_summary") or "").strip():
        print(f"[{provider}] answer without long_summary, finish_reason={reason}: {content[:300]}")
        raise ValueError(f"{provider} answer had no long_summary (finish_reason: {reason}). "
                         "Try another model for this AI.")
    return result


def _call_structured_analysis(client, prompt, label="GROQ ANALYSIS"):
    response = client.chat.completions.create(
        model=_llm_model(),
        messages=[
            {
                "role": "system",
                "content": "Return only one valid JSON object using exactly the requested keys. Do not add commentary."
            },
            {"role": "user", "content": prompt}
        ],
        temperature=0.1,
        max_tokens=_max_out_tokens(800),
        **_llm_extra_params(),
        response_format={"type": "json_object"}
    )
    _log_groq_token_usage(response, label)
    return _finish_llm_json(response)


# ------------------------------------------------------------
# SPAM RULES (strict)
# ------------------------------------------------------------
# Any mention of Yelp or Yellow Pages = SPAM, no other condition needed.
# Set True to treat ANY mention of the word "yellow" as spam as well.
STRICT_YELLOW_ANY = False
SPAM_YELP_YELLOW_ENABLED = True   # editable in the app (Campaign Rules -> Spam)
EXTRA_SPAM_RES = []               # extra always-spam words, editable in the app

_YELP_RE = re.compile(r"\by\W{0,2}e\W{0,2}l\W{0,2}p\b|\byelp\w*", re.IGNORECASE)
_YELLOW_DIRECTORY_RE = re.compile(
    r"\byellow\s*[-.]?\s*(?:pag\w*|book)\b"
    r"|\byellowpag\w*"
    r"|\byp\s*(?:dot\s*)?(?:\.\s*)?com\b"
    r"|\byellow\b(?:\W+\w+){0,3}?\W+(?:listing|listings|directory|ads?|advertis\w*|business|profile)\b",
    re.IGNORECASE,
)
_ANY_YELLOW_RE = re.compile(r"\byellow\b", re.IGNORECASE)
_FIXED_SPAM_PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[\s().-]*)?877[\s().-]*556[\s().-]*9255(?!\d)", re.IGNORECASE)

# Strong robot / solicitation patterns: one hit is enough.
_STRONG_SPAM_RES = [
    (re.compile(r"\bautomated (?:message|call|voice|system)\b|\bthis is a recorded message\b|\bpre-?recorded (?:message|call)\b", re.I),
     "Automated / recorded message"),
    (re.compile(r"\bpress (?:the )?(?:number |key )?(?:zero|one|two|three|four|five|six|seven|eight|nine|[0-9]|star|pound)\b", re.I),
     "Press-a-key instruction"),
    (re.compile(r"\bgoogle\s+(?:my\s+)?(?:business|listing|maps?|profile)\b.{0,120}?\b(?:verify|verification|claim|update|rank\w*|first page|suspend\w*|remov\w*|expire\w*)\b", re.I | re.S),
     "Google listing solicitation"),
]

# Softer solicitation phrases: 3 different kinds in one call = spam.
_MEDIUM_SPAM_PATTERNS = {
    "SEO": r"\bseo\b|search engine optimi[sz]ation",
    "Google listing": r"\bgoogle\s+(?:listing|business|maps?|profile)\b",
    "Google first page": r"\bfirst page of google\b|\btop of google\b",
    "Business listing": r"\bbusiness listing\b|\bclaim your\b|\bverify your business\b|\byour business profile\b",
    "Website/marketing": r"\bonline presence\b|\bwebsite traffic\b|\bweb design\b|\bdigital marketing\b|\bsocial media (?:marketing|management)\b",
    "Advertising": r"\badvertis\w*\b|\blead generation\b",
    "Warranty": r"\bextended (?:car )?warranty\b|\bvehicle warranty\b",
    "Rates/loans": r"\blower your (?:interest|rate|monthly)\b|\bcredit card rates\b|\bstudent loan forgiveness\b",
    "Robo promo": r"\blimited time offer\b|\bspecial offer\b|\bthis is not a sales call\b|\byou(?:'ve| have) been (?:selected|chosen|pre-?approved)\b",
}
_MEDIUM_SPAM_RES = [(re.compile(p, re.I), label) for label, p in _MEDIUM_SPAM_PATTERNS.items()]


# ------------------------------------------------------------
# PER-CAMPAIGN SPAM RULES
# Every spam rule in this section only runs for campaigns that have "Spam rules" switched ON
# (Campaign Rules -> pick a campaign -> Spam rules). Built-in default: Rehab only.
# Every other campaign gets NO spam detection (local rules or AI) unless you switch it on.
# ------------------------------------------------------------
_CAMPAIGN_SPAM_RT = {}   # campaign name -> compiled spam settings (filled by apply_qc_config)

DEFAULT_CAMPAIGN_SPAM = {
    "enabled": False,               # master switch for this campaign
    "yelp_yellow": True,            # any Yelp / Yellow Pages mention = spam
    "strict_yellow_any": False,     # even the single word "yellow" = spam (needs yelp_yellow ON)
    "robot_patterns": True,         # automated message / press-a-key / Google listing scripts
    "solicitation": True,           # several different solicitation phrases = spam
    "solicitation_threshold": 3,    # how many different phrases
    "ai_semantic": True,            # let the AI also judge spam from the conversation
    "blocked_phones": [],           # phone numbers that always mean spam
    "extra_terms": [],              # words that always mean spam
    "custom_rules": [],             # your own named rules: [{"on", "name", "words", "match": any|all}]
}


def _phone_to_regex(entry):
    """'877-556-9255' -> regex that also matches 8775569255, (877) 556 9255, +1 877..."""
    digits = re.sub(r"\D", "", str(entry or ""))
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) < 7:
        return None
    sep = r"[\s().-]*"
    if len(digits) == 10:
        body = sep.join([digits[:3], digits[3:6], digits[6:]])
        return r"(?<!\d)(?:\+?1" + sep + r")?" + body + r"(?!\d)"
    return r"(?<!\d)" + sep.join(digits) + r"(?!\d)"


def _split_rule_words(text):
    """'a, b; c' -> ['a', 'b', 'c'].  A cell that starts with regex: is kept as ONE raw pattern."""
    text = str(text or "").strip()
    if text.lower().startswith("regex:"):
        return [text]
    return [w.strip() for w in re.split(r"[,;\n]+", text) if w.strip()]


def _build_campaign_spam_runtime(spam):
    s = dict(DEFAULT_CAMPAIGN_SPAM)
    s.update(spam or {})
    try:
        threshold = max(1, int(s.get("solicitation_threshold") or 3))
    except (TypeError, ValueError):
        threshold = 3
    phone_res = []
    for entry in s.get("blocked_phones") or []:
        pattern = _phone_to_regex(entry)
        if pattern:
            phone_res.append((str(entry).strip(), re.compile(pattern, re.IGNORECASE)))
    custom_res = []
    for rule in s.get("custom_rules") or []:
        if not isinstance(rule, dict) or not rule.get("on", True):
            continue
        patterns = _valid_patterns(_split_rule_words(rule.get("words")))
        if patterns:
            rule_name = str(rule.get("name") or "").strip() or "Custom spam rule"
            need_all = str(rule.get("match", "any")).strip().lower() == "all"
            custom_res.append((rule_name, need_all, [re.compile(p, re.IGNORECASE) for p in patterns]))
    return {
        "enabled": bool(s.get("enabled")),
        "yelp_yellow": bool(s.get("yelp_yellow")),
        "strict_yellow_any": bool(s.get("strict_yellow_any")),
        "robot_patterns": bool(s.get("robot_patterns")),
        "solicitation": bool(s.get("solicitation")),
        "solicitation_threshold": threshold,
        "ai_semantic": bool(s.get("ai_semantic")),
        "phone_res": phone_res,
        "extra_res": [re.compile(p, re.IGNORECASE) for p in _valid_patterns(s.get("extra_terms"))],
        "custom_res": custom_res,
    }


def _campaign_spam_runtime(campaign_name):
    """Compiled spam settings for the campaign, or None when spam rules are OFF for it."""
    if not campaign_name:
        return None
    key = get_campaign_category(campaign_name)
    rt = _CAMPAIGN_SPAM_RT.get(key)
    return rt if rt and rt.get("enabled") else None


def detect_spam_signals(full_transcript, campaign_name=None):
    """Return (confidence 0-100, reason, label). 0 means no deterministic spam signal.
    Always 0 for campaigns that do not have spam rules switched on."""
    text = str(full_transcript or "")
    if not text.strip():
        return 0, "", ""

    rt = _campaign_spam_runtime(campaign_name)
    if rt is None:
        return 0, "", ""

    for entry, rx in rt["phone_res"]:
        if rx.search(text):
            return 99, f"Blocked phone number {entry} detected in transcript", "Blocked phone number"

    if rt["yelp_yellow"] and _YELP_RE.search(text):
        return 99, "Yelp mentioned on the call (strict network spam rule)", "Yelp"
    if rt["yelp_yellow"] and (_YELLOW_DIRECTORY_RE.search(text) or (rt["strict_yellow_any"] and _ANY_YELLOW_RE.search(text))):
        return 99, "Yellow Pages mentioned on the call (strict network spam rule)", "Yellow Pages"

    for rx in rt["extra_res"]:
        hit = rx.search(text)
        if hit:
            return 99, f"Blocked spam word '{hit.group(0)}' mentioned on the call", "Blocked word"

    for rule_name, need_all, rxs in rt["custom_res"]:
        hits = [rx.search(text) for rx in rxs]
        if (all(hits) if need_all else any(hits)):
            first = next(h for h in hits if h)
            return 99, f"Spam rule '{rule_name}' matched ('{first.group(0)}')", rule_name

    if rt["robot_patterns"]:
        for rx, label in _STRONG_SPAM_RES:
            if rx.search(text):
                return 92, f"{label} detected in transcript", label

    if rt["solicitation"]:
        hits = [label for rx, label in _MEDIUM_SPAM_RES if rx.search(text)]
        if len(hits) >= rt["solicitation_threshold"]:
            return 90, "Multiple solicitation phrases: " + ", ".join(hits[:4]), "Solicitation"

    return 0, "", ""


def _enforce_campaign_spam_policy(analysis, campaign_name):
    """The AI's own spam verdict only counts where the campaign's spam rules allow it
    (campaign spam rules ON + 'AI can judge spam' ON). Otherwise it is cleared."""
    rt = _campaign_spam_runtime(campaign_name)
    if rt is not None and rt.get("ai_semantic"):
        return analysis
    call_type = str(analysis.get("call_type", "") or "").strip().upper()
    if _to_bool(analysis.get("spam_robot")) or call_type == "SPAM / ROBOT":
        analysis["spam_robot"] = False
        analysis["spam_confidence"] = 0
        analysis["spam_reason"] = ""
        if call_type == "SPAM / ROBOT":
            analysis["call_type"] = "OTHER"
    return analysis


def apply_deterministic_spam_rules(analysis, full_transcript, campaign_name=None):
    """Strict spam rules applied to the FULL transcript after the AI analysis.
    Only runs for campaigns with spam rules switched on (see Campaign Rules).

    - Any Yelp / Yellow Pages mention = SPAM (confidence 99).
    - Robot patterns (automated message, press-a-key, Google listing scripts) = SPAM.
    - 3+ different solicitation phrases = SPAM.
    """
    confidence, reason, label = detect_spam_signals(full_transcript, campaign_name)
    if not confidence:
        return analysis

    analysis["spam_robot"] = True
    analysis["spam_confidence"] = max(_safe_int(analysis.get("spam_confidence")), confidence)
    current_reason = str(analysis.get("spam_reason", "") or "").strip()
    analysis["spam_reason"] = reason if not current_reason else f"{reason}; {current_reason}"
    analysis["call_type"] = "SPAM / ROBOT"
    analysis["qualification_status"] = "NOT CLEAR"
    if not str(analysis.get("qc_issue", "") or "").strip():
        analysis["qc_issue"] = f"{label} spam / solicitation call"
    return analysis


# ============================================================
# NO-VOICE DETECTION, CAMPAIGN MATCHING & BUSINESS RULES
# ============================================================

NO_VOICE_MIN_WORDS = 3                      # fewer words than this = "no voice"
MIN_AUDIO_SECONDS_FOR_TRANSCRIPTION = 1.0   # shorter audio is not sent to Whisper
NO_VOICE_TOPIC = "No voice"
NO_VOICE_SUMMARY = "No voice"

# Whisper often "hallucinates" these phrases on silent audio.
_SILENCE_HALLUCINATION_HINTS = (
    "thanks for watching", "thank you for watching", "please subscribe",
    "like and subscribe", "subtitles by", "amara org",
)
_AGENT_TREATMENT_PROMPT_RE = re.compile(
    r"\bare you seeking treatment for yourself or somebody else\b", re.IGNORECASE
)
_AGENT_FOLLOWUP_PROMPT_RE = re.compile(r"\bare you there\b", re.IGNORECASE)

ALLOWED_CALL_TYPES = {
    "QUALIFIED", "NON-QUALIFIED", "WRONG NUMBER", "SPAM / ROBOT",
    "INFORMATION ONLY", "SILENT / NO RESPONSE", "OTHER",
}
ALLOWED_QUAL_STATUSES = {"QUALIFIED", "NON-QUALIFIED", "NOT CLEAR"}


def is_no_voice_transcript(text):
    """True when the recording produced no usable text (empty, 1-2 words,
    a typical Whisper silence hallucination, or only the repeated agent prompt)."""
    cleaned = re.sub(r"[^a-z0-9' ]+", " ", str(text or "").lower())
    words = cleaned.split()
    if not words:
        return True
    normalized = " ".join(words)
    prompt_remainder = _agent_prompt_remainder(normalized)
    if prompt_remainder is not None:
        return not prompt_remainder
    if len(words) <= 8 and any(hint in normalized for hint in _SILENCE_HALLUCINATION_HINTS):
        return True
    return len(words) < NO_VOICE_MIN_WORDS


def _agent_prompt_remainder(normalized_text):
    """Return text left after removing the repeated agent prompt, or None if it is absent.

    An empty remainder means the recording contains only the agent's prompt and no caller
    response. Any remaining words count as transcribed speech and should be summarized.
    """
    normalized = " ".join(str(normalized_text or "").lower().split())
    if not (
        _AGENT_TREATMENT_PROMPT_RE.search(normalized)
        and _AGENT_FOLLOWUP_PROMPT_RE.search(normalized)
    ):
        return None
    remainder = _AGENT_TREATMENT_PROMPT_RE.sub(" ", normalized)
    remainder = _AGENT_FOLLOWUP_PROMPT_RE.sub(" ", remainder)
    remainder = re.sub(r"\badmission\b", " ", remainder)
    return " ".join(remainder.split())


def _is_short_audio_error(exc):
    """Groq rejects extremely short / empty audio. Treat that as No Voice."""
    msg = str(exc).lower()
    return any(k in msg for k in ("too short", "minimum audio length", "empty"))


def _to_bool(value):
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "1"}
    return bool(value)


def _parse_match_flag(value):
    """True / False / None (unclear)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        v = value.strip().lower()
        if v in {"true", "yes", "1"}:
            return True
        if v in {"false", "no", "0"}:
            return False
    return None


def get_campaign_family(campaign_name):
    """Return the known QC campaign family for a campaign name, or None."""
    family = get_campaign_category(campaign_name)
    if family in CAMPAIGN_QC_QUESTIONS:
        return family
    # An exact custom campaign name can bypass get_campaign_category's keyword mapping.
    if re.search(r"\bdetox\w*\b", str(campaign_name or ""), re.IGNORECASE):
        rehab_family = "Rehab & Addiction Treatment"
        if rehab_family in CAMPAIGN_QC_QUESTIONS:
            return rehab_family
    return None


def _match_known_family(text):
    """Map the AI's detected_service_category to a known campaign family, or None."""
    value = str(text or "").strip()
    if not value or value.upper() in {"OTHER", "UNCLEAR"}:
        return None
    for family in CAMPAIGN_QC_QUESTIONS:
        if family.lower() == value.lower():
            return family
    return get_campaign_family(value)


def build_no_voice_analysis(campaign_name=""):
    """Default analysis for recordings with no text. Score is fixed at 30."""
    analysis = {
        "long_summary": NO_VOICE_SUMMARY,
        "main_topic": NO_VOICE_TOPIC,
        "call_type": "SILENT / NO RESPONSE",
        "qualification_status": "NOT CLEAR",
        "caller_intent": "",
        "why_called": "",
        "service_requested": "",
        "insurance": "",
        "location": "",
        "outcome": "",
        "spam_robot": False,
        "spam_confidence": 0,
        "qc_issue": "No voice detected in recording",
        "spam_reason": "",
        "qualification_reason": "",
        "call_type_reason": "No speech or text in recording",
        "detected_service_category": "UNCLEAR",
        "matches_campaign": None,
        "appointment_set": False,
        "no_voice": True,
        "campaign_category": campaign_name,
    }
    return _derive_analysis_flags(analysis, "", timeline_data=[])


# Callers who say they dialed the wrong number by mistake (still a real wrong number).
_DIALED_WRONG_RE = re.compile(
    r"\b(?:wrong number|(?:dialed|dialled|called|reached) the wrong|number by mistake|wrong (?:company|place|business))\b",
    re.IGNORECASE,
)


# Business / vendor callers (merchant services, card-processing "verification") are not leads: WRONG NUMBER.
_VENDOR_CALL_RE = re.compile(
    r"\bmerchant\s+services?\b|\b(?:credit\s+)?card\s+processing\b"
    r"|\bverify(?:ing)?\s+(?:that\s+)?(?:you\s+)?(?:guys\s+)?(?:are\s+)?still\s+accept(?:ing)?\s+(?:credit\s+)?cards?\b",
    re.IGNORECASE,
)


_REQUEST_RE = re.compile(
    r"\b(?:i need|i want|i[\u2019']d like|i would like|i[\u2019']m looking|i am looking|looking for|how much|"
    r"get a quote|do you (?:do|offer|provide))\b", re.IGNORECASE)
_EXISTING_JOB_RE = re.compile(
    r"\b(?:my (?:appointment|order|service|technician|account|invoice|bill)|already (?:scheduled|booked|paid)|"
    r"reschedul\w*|cancel\w*|came out|status of|existing (?:job|order|customer|appointment))\b", re.IGNORECASE)


def apply_campaign_rules(analysis, campaign_name, full_transcript="", timeline_data=None):
    """Deterministic business rules applied AFTER the AI analysis, using the FULL transcript.

    1. Campaign vs service mismatch (e.g. Rehab caller on a Dumpster campaign)
       -> WRONG NUMBER. The transcript keywords decide first, the AI decides when the
       transcript is not clear enough.
    2. call_type / qualification_status must agree with each other.
    3. Rehab + government/state insurance (caller's own words) -> NON-QUALIFIED.
    """
    family = get_campaign_family(campaign_name)

    call_type = str(analysis.get("call_type", "OTHER") or "OTHER").strip().upper()
    if call_type not in ALLOWED_CALL_TYPES:
        call_type = "OTHER"
    status = str(analysis.get("qualification_status", "NOT CLEAR") or "NOT CLEAR").strip().upper()
    if status not in ALLOWED_QUAL_STATUSES:
        status = "NOT CLEAR"
    spam = _to_bool(analysis.get("spam_robot")) or call_type == "SPAM / ROBOT"

    # Insurance read from the caller's own words in the transcript.
    if full_transcript:
        ignore_terms = [str(t).strip() for t in (campaign_setting(campaign_name, "gov_terms_ignore", []) or []) if str(t).strip()]
        if ignore_terms:
            ignore_re = re.compile(r"\b(?:" + "|".join(re.escape(t) for t in ignore_terms) + r")\b", re.IGNORECASE)
            clean_timeline = [dict(x, line=ignore_re.sub(" ", str(x.get("line", "")))) for x in timeline_data] if timeline_data else timeline_data
            analysis["transcript_insurance_status"] = detect_transcript_insurance(ignore_re.sub(" ", full_transcript), clean_timeline)
            analysis["_insurance_rule_text"] = ignore_re.sub(" ", str(analysis.get("insurance") or "")).strip()
        else:
            analysis["transcript_insurance_status"] = detect_transcript_insurance(full_transcript, timeline_data)

    detected = _match_known_family(analysis.get("detected_service_category"))
    matches = _parse_match_flag(analysis.get("matches_campaign"))

    verdict, transcript_family = detect_transcript_family(full_transcript, family)
    analysis["transcript_family"] = transcript_family or ""
    if verdict == "other":
        detected = transcript_family
    elif verdict == "campaign":
        detected = family

    # ---- 1. Campaign / service mismatch -> WRONG NUMBER ----
    mismatch = False
    vendor_hit = None
    if not spam and call_type != "SILENT / NO RESPONSE" and campaign_setting(campaign_name, "mismatch_rule_enabled", True):
        if verdict == "other":
            mismatch = True
        elif verdict == "campaign":
            mismatch = False
        elif family and detected:
            mismatch = detected != family and matches is False   # both the category AND the AI must say "different service"
        else:
            mismatch = matches is False
        vendor_hit = _VENDOR_CALL_RE.search(str(full_transcript or ""))
        if vendor_hit:
            mismatch = True

    if mismatch:
        wanted = (
            detected
            or str(analysis.get("service_requested") or "").strip()
            or "a different service"
        )
        analysis["call_type"] = "WRONG NUMBER"
        analysis["qualification_status"] = "NON-QUALIFIED"
        analysis["campaign_mismatch"] = True
        analysis["detected_service_category"] = detected or analysis.get("detected_service_category", "")
        analysis["call_type_reason"] = f"Caller wanted {wanted}, but call came in on {campaign_name}"
        issue = f"Campaign/service mismatch: caller wanted {wanted}"
        if vendor_hit:
            analysis["call_type_reason"] = "Caller is a business / vendor (merchant services), not someone looking for the service"
            issue = "Business / vendor call, not a lead"
            summary_text = str(analysis.get("long_summary") or "").strip()
            if not re.search(r"merchant|vendor|business|sales|solicit", summary_text, re.IGNORECASE):
                analysis["long_summary"] = ("Caller is from a merchant services company, not a patient or customer. " + summary_text).strip()
        existing = str(analysis.get("qc_issue") or "").strip()
        analysis["qc_issue"] = issue if not existing else f"{issue}; {existing}"
        return analysis

    analysis["campaign_mismatch"] = False

    # A WRONG NUMBER that was not confirmed above (the caller did not clearly ask for a different service)
    # is not a wrong number: it becomes NON-QUALIFIED, INFORMATION ONLY or OTHER.
    if (
        call_type == "WRONG NUMBER"
        and campaign_setting(campaign_name, "mismatch_rule_enabled", True)
        and not _DIALED_WRONG_RE.search(str(full_transcript or ""))
    ):
        if status == "NON-QUALIFIED":
            call_type = "NON-QUALIFIED"
        elif verdict == "campaign" or matches is True or (family and detected == family):
            call_type = "INFORMATION ONLY"
        else:
            call_type = "OTHER"
        analysis["call_type_reason"] = "Caller did not clearly ask for a different service"

    # Clear service request that matches this campaign must not stay "OTHER".
    _tx = str(full_transcript or "")
    clear_request = status == "QUALIFIED" or (
        matches is True and bool(_REQUEST_RE.search(_tx)) and not _EXISTING_JOB_RE.search(_tx))
    if (
        call_type == "OTHER" and not spam and status != "NON-QUALIFIED"
        and (verdict == "campaign" or matches is True)
        and str(analysis.get("service_requested") or "").strip()
        and clear_request
    ):
        call_type = "QUALIFIED"
        analysis["call_type_reason"] = f"Caller asked for {campaign_name} service on the matching campaign"

    # ---- 1b. Campaign requirements not met (for example ACA: income, Medicare/Medicaid, active insurance) ----
    if (
        str(campaign_setting(campaign_name, "requirements_text", "") or "").strip()
        and _parse_match_flag(analysis.get("requirements_met")) is False
        and not spam and call_type in {"QUALIFIED", "NON-QUALIFIED"}
    ):
        failed = str(analysis.get("requirements_failed") or "").strip() or "a campaign requirement"
        call_type = "NON-QUALIFIED"
        status = "NON-QUALIFIED"
        analysis["call_type_reason"] = f"Does not match the campaign requirements: {failed}"[:160]
        analysis["qualification_reason"] = analysis["call_type_reason"]

    # ---- 2. Keep call_type and qualification_status consistent ----
    if call_type == "QUALIFIED" and status == "NON-QUALIFIED":
        call_type = "NON-QUALIFIED"
    elif call_type == "NON-QUALIFIED" and status == "QUALIFIED":
        status = "NON-QUALIFIED"
    elif call_type not in {"QUALIFIED", "NON-QUALIFIED", "WRONG NUMBER"} and status == "QUALIFIED":
        status = "NOT CLEAR"

    # ---- 3. Rehab: government / state insurance is never qualified ----
    if (
        _campaign_blocks_government_insurance(campaign_name, family)
        and call_type == "QUALIFIED"
        and get_rehab_insurance_status(analysis) == "YELLOW"
    ):
        call_type = "NON-QUALIFIED"
        status = "NON-QUALIFIED"
        analysis["call_type_reason"] = "Government/state insurance is not qualified for " + ("Rehab" if "rehab" in str(campaign_name).lower() else str(campaign_name))

    analysis["call_type"] = call_type
    analysis["qualification_status"] = status
    return analysis


def _short_call_note(full_transcript, timeline_data=None):
    """Plain factual note for a short call when no summary sentence is left after cleaning.
    Uses the real caller / agent channels when they are known."""
    speakers = {x.get("speaker") for x in (timeline_data or []) if str(x.get("line", "")).strip()}
    if speakers == {"Agent"}:
        return "The agent spoke, but the caller did not respond."
    if speakers == {"Caller"}:
        return "The caller spoke, but the agent did not respond."
    words = str(full_transcript or "").split()
    if not words or len(words) > 40:
        return ""
    snippet = " ".join(words[:25]) + ("..." if len(words) > 25 else "")
    return f'Short call. The recording only says: "{snippet}"'


def _derive_analysis_flags(analysis, full_transcript, timeline_data=None, campaign_name=""):
    """Derive scoring/report flags in Python instead of spending AI tokens on them."""
    call_type = str(analysis.get("call_type", "OTHER") or "OTHER").strip().upper()
    allowed_call_types = {
        "QUALIFIED", "NON-QUALIFIED", "WRONG NUMBER", "SPAM / ROBOT",
        "INFORMATION ONLY", "SILENT / NO RESPONSE", "OTHER"
    }
    if call_type not in allowed_call_types:
        call_type = "OTHER"
    analysis["call_type"] = call_type

    qualification_status = str(analysis.get("qualification_status", "NOT CLEAR") or "NOT CLEAR").strip().upper()
    if qualification_status not in {"QUALIFIED", "NON-QUALIFIED", "NOT CLEAR"}:
        qualification_status = "NOT CLEAR"
    analysis["qualification_status"] = qualification_status

    spam_value = analysis.get("spam_robot", False)
    if isinstance(spam_value, str):
        analysis["spam_robot"] = spam_value.strip().lower() in {"true", "yes", "1"}
    else:
        analysis["spam_robot"] = bool(spam_value)
    try:
        analysis["spam_confidence"] = max(0, min(100, _safe_int(analysis.get("spam_confidence"))))
    except (TypeError, ValueError):
        analysis["spam_confidence"] = 0

    analysis["appointment_set"] = _to_bool(analysis.get("appointment_set", False))
    analysis["no_voice"] = _to_bool(analysis.get("no_voice", False))
    analysis["campaign_mismatch"] = _to_bool(analysis.get("campaign_mismatch", False))
    analysis["matches_campaign"] = _parse_match_flag(analysis.get("matches_campaign"))
    analysis["detected_service_category"] = str(
        analysis.get("detected_service_category", "") or ""
    ).replace("*", "").strip()

    for key in [
        "long_summary", "main_topic", "caller_intent", "why_called", "service_requested",
        "insurance", "location", "outcome", "qc_issue", "spam_reason", "qualification_reason",
        "call_type_reason"
    ]:
        analysis[key] = str(analysis.get(key, "") or "").replace("*", "").strip()

    # Keep the summary short and free of filler / "not mentioned" sentences.
    # Spam calls keep their detailed summary (old 4 sentences / 700 characters); the duration length does not apply to them.
    _spam_caps = {"max_sentences": 4, "max_chars": 700} if (
        _to_bool(analysis.get("spam_robot")) or str(analysis.get("call_type", "")).strip().upper() == "SPAM / ROBOT"
    ) else {}
    analysis["long_summary"] = clean_summary_text(analysis["long_summary"], **_spam_caps) or (
        NO_VOICE_SUMMARY if analysis["no_voice"]
        else (_short_call_note(full_transcript, timeline_data) or "Call details were not clear enough to summarize.")
    )
    analysis["main_topic"] = clean_main_topic(analysis["main_topic"]) or (
        NO_VOICE_TOPIC if analysis["no_voice"] else "No clear caller topic identified."
    )

    meaningful_reason = bool(analysis["caller_intent"] or analysis["why_called"] or analysis["service_requested"])
    analysis["relevant_intent"] = meaningful_reason and call_type not in {
        "WRONG NUMBER", "SPAM / ROBOT", "SILENT / NO RESPONSE"
    }

    analysis["qualification_info_present"] = bool(
        analysis["qualification_reason"] or analysis["insurance"] or
        qualification_status in {"QUALIFIED", "NON-QUALIFIED"}
    )
    analysis["location_or_eligibility_present"] = bool(
        analysis["location"] or analysis["insurance"]
    )
    analysis["clear_outcome"] = bool(analysis["outcome"])

    # Whisper does not diarize speakers. Use a conservative transcript-based signal
    # rather than asking the model to label every segment.
    segment_count = len([x for x in (timeline_data or []) if str(x.get("line", "")).strip()])
    if call_type == "SILENT / NO RESPONSE":
        two_way = False
    elif timeline_data is not None:
        two_way = segment_count >= 2 and meaningful_reason
    else:
        two_way = meaningful_reason and len(full_transcript.split()) >= 20
    analysis["two_way_conversation"] = bool(two_way)

    # Scoring facts are re-measured on the FULL transcript (not the summary).
    analysis = _apply_transcript_signals(analysis, full_transcript, timeline_data, campaign_name)

    analysis["major_qc_issue"] = bool(
        analysis["spam_robot"] or
        call_type in {"WRONG NUMBER", "SILENT / NO RESPONSE"} or
        analysis["qc_issue"]
    )
    return analysis

TPM_TARGET = 7000
ANALYSIS_MAX_OUT = 800      # same as max_tokens in _call_structured_analysis
CHARS_PER_TOKEN = 3.5       # conservative estimate, no extra library needed


def _trim_for_token_limit(transcript, campaign_name, timeline_data=None):
    """Return the transcript unchanged if it fits; otherwise keep start + end.
    The cap is the smaller of the per-minute limit and 'max_transcript_tokens' (settings)."""
    overhead_chars = len(_analysis_prompt("", campaign_name, timeline_data)) + 100
    tpm_budget = TPM_TARGET - ANALYSIS_MAX_OUT - int(overhead_chars / CHARS_PER_TOKEN)
    cap = int(get_api_settings().get("max_transcript_tokens") or 0)
    budget_tokens = min(tpm_budget, cap) if cap > 0 else tpm_budget
    max_chars = int(max(budget_tokens, 300) * CHARS_PER_TOKEN)

    if len(transcript) <= max_chars:
        return transcript  # short call: untouched

    head = int(max_chars * 0.45)
    tail = max_chars - head
    return transcript[:head] + " ... [middle of call omitted] ... " + transcript[-tail:]


def build_spam_analysis(full_transcript, campaign_name, confidence, reason, label):
    """Confirmed spam (Yelp, Yellow Pages, robot scripts...) is finished locally: zero AI tokens."""
    reason_clean = re.sub(r"\s*\(.*?\)", "", str(reason or "")).strip().rstrip(".")
    opening = " ".join(str(full_transcript or "").split()[:22])
    summary_parts = ["Spam / solicitation call."]
    if reason_clean:
        summary_parts.append(f"{reason_clean}.")
    summary_parts.append(f'The recording starts with: "{opening}".')
    if label in ("Yelp", "Yellow Pages"):
        topic = f"Spam call mentioning {label}"
    else:
        topic = f"Spam / solicitation call ({label})" if label else "Spam / solicitation call"
    analysis = {
        "long_summary": " ".join(summary_parts),
        "main_topic": topic,
        "call_type": "SPAM / ROBOT",
        "qualification_status": "NOT CLEAR",
        "caller_intent": "", "why_called": "", "service_requested": "", "insurance": "",
        "location": "", "outcome": "",
        "spam_robot": True,
        "spam_confidence": int(confidence),
        "qc_issue": f"{label or 'Spam'} spam / solicitation call",
        "spam_reason": reason_clean,
        "qualification_reason": "",
        "call_type_reason": reason_clean[:120],
        "detected_service_category": "UNCLEAR",
        "matches_campaign": None,
        "appointment_set": False,
        "ai_skipped": "spam",
        "campaign_category": campaign_name,
    }
    return analysis


def build_short_call_analysis(full_transcript, campaign_name):
    """Very short call with no service words: scored locally (under 50), zero AI tokens."""
    text = " ".join(str(full_transcript or "").split())
    analysis = {
        "long_summary": f"Very short call with no clear request. The recording says: \"{text}\".",
        "main_topic": "Very short call, no clear request",
        "call_type": "OTHER",
        "qualification_status": "NOT CLEAR",
        "caller_intent": "", "why_called": "", "service_requested": "", "insurance": "",
        "location": "", "outcome": "",
        "spam_robot": False, "spam_confidence": 0,
        "qc_issue": "",
        "spam_reason": "", "qualification_reason": "",
        "call_type_reason": "Very short call with no clear request",
        "detected_service_category": "UNCLEAR",
        "matches_campaign": None,
        "appointment_set": False,
        "ai_skipped": "short",
        "campaign_category": campaign_name,
    }
    return analysis


def plan_call_analysis(full_transcript, campaign_name):
    """Decide how a call is analysed BEFORE spending any tokens.
    -> ("no_voice" | "spam" | "short" | "ai", info)"""
    if is_no_voice_transcript(full_transcript):
        return "no_voice", {}

    settings = get_api_settings()
    confidence, reason, label = detect_spam_signals(full_transcript, campaign_name)
    if confidence >= 90 and (settings.get("skip_ai_for_spam", True) or label == "Blocked phone number"):
        return "spam", {"confidence": confidence, "reason": reason, "label": label}

    min_words = int(settings.get("ai_min_words") or 0)
    prompt_remainder = _agent_prompt_remainder(full_transcript)
    if min_words > 0 and prompt_remainder is None:
        words = len(re.findall(r"[A-Za-z0-9']+", str(full_transcript or "")))
        if words < min_words:
            family = get_campaign_family(campaign_name)
            hits = score_transcript_families(full_transcript).get(family, 0) if family else 0
            if hits == 0:
                return "short", {"words": words}

    return "ai", {}


def generate_call_analysis_groq(full_transcript, campaign_name, timeline_data=None, labeled_transcript=""):
    _CALL_CTX["labeled"] = bool(labeled_transcript)
    mode, info = plan_call_analysis(full_transcript, campaign_name)

    # Zero-token paths.
    if mode == "no_voice":
        return build_no_voice_analysis(campaign_name)
    if mode == "spam":
        analysis = build_spam_analysis(full_transcript, campaign_name, info["confidence"], info["reason"], info["label"])
        return _derive_analysis_flags(analysis, full_transcript, timeline_data, campaign_name)
    if mode == "short":
        analysis = build_short_call_analysis(full_transcript, campaign_name)
        return _derive_analysis_flags(analysis, full_transcript, timeline_data, campaign_name)

    if not GROQ_API_KEYS and _active_provider("llm") == "Groq":
        raise RuntimeError("No Groq API keys are configured.")

    ai_transcript = _trim_for_token_limit(labeled_transcript or full_transcript, campaign_name, timeline_data)
    prompt = _analysis_prompt(ai_transcript, campaign_name, timeline_data)
    estimated_tokens = int(len(prompt) / CHARS_PER_TOKEN) + 450

    analysis = _with_key_fallback(
        lambda c, lbl: _call_structured_analysis(c, prompt, lbl), "ANALYSIS",
        estimated_tokens=estimated_tokens,
    )

    # Rules below run on the FULL transcript (not the trimmed AI copy and not the summary).
    analysis = _enforce_campaign_spam_policy(analysis, campaign_name)
    analysis = apply_deterministic_spam_rules(analysis, full_transcript, campaign_name)
    analysis = apply_campaign_rules(analysis, campaign_name, full_transcript, timeline_data)
    analysis["campaign_category"] = campaign_name

    return _derive_analysis_flags(analysis, full_transcript, timeline_data, campaign_name)


def _call_fast_summary(client, prompt, label="GROQ FAST SUMMARY"):
    """Small manual summary request using JSON mode without a JSON schema."""
    response = client.chat.completions.create(
        model=_llm_model(),
        messages=[
            {
                "role": "system",
                "content": "Return only one valid JSON object with keys main_topic and long_summary. Do not add commentary."
            },
            {"role": "user", "content": prompt}
        ],
        temperature=0.1,
        max_tokens=_max_out_tokens(650),
        **_llm_extra_params(),
        response_format={"type": "json_object"}
    )
    _log_groq_token_usage(response, label)
    return _finish_llm_json(response)


def generate_fast_summary_groq(full_transcript, campaign_name):
    """Fast manual summary: only Main Topic + Long Summary. Full QC stays separate."""
    _CALL_CTX["labeled"] = False
    if is_no_voice_transcript(full_transcript):
        return NO_VOICE_TOPIC, NO_VOICE_SUMMARY

    if not GROQ_API_KEYS and _active_provider("llm") == "Groq":
        raise RuntimeError("No Groq API keys are configured.")

    campaign_family = get_campaign_category(campaign_name)
    summary_instructions = build_summary_instructions(campaign_family)

    spam_hint = ""
    spam_confidence, spam_reason, _ = detect_spam_signals(full_transcript, campaign_name)
    if spam_confidence:
        spam_hint = (
            f"\nNOTE: This is a spam / solicitation call ({spam_reason}). "
            "Say what it was promoting. Do not describe it as a normal caller.\n"
        )

    prompt = f"""
You are a call QC note writer for a pay-per-call network.

CAMPAIGN:
{campaign_family}

Return ONLY one valid JSON object with exactly two keys: main_topic and long_summary.
{spam_hint}
{summary_instructions}

Read the whole transcript before writing. Use only facts clearly supported by the transcript.

TRANSCRIPT:
{full_transcript}
"""

    result = _with_key_fallback(
        lambda c, lbl: _call_fast_summary(c, prompt, lbl), "FAST SUMMARY"
    )

    main_topic = clean_main_topic(result.get("main_topic", ""))
    long_summary = clean_summary_text(result.get("long_summary", ""))

    if not main_topic:
        main_topic = "No clear main topic identified."
    if not long_summary:
        long_summary = "No summary could be generated from the transcript."

    return main_topic, long_summary


def generate_summaries_groq(full_transcript, campaign_name, timeline_data=None):
    """Compatibility wrapper for the existing UI; uses the fast summary path."""
    return generate_fast_summary_groq(full_transcript, campaign_name)


def _clean_report_value(value, default="None"):
    value = str(value or "").replace("|", "/").replace("\n", " ").strip()
    return value if value else default


# --------------------------------------------------------
# INSURANCE KEYWORDS
# --------------------------------------------------------

GOVERNMENT_TERMS = [
    "medicaid", "medicare", "medi-cal", "medi cal",
    "state insurance", "state-funded", "state funded", "state plan", "state program",
    "government insurance", "government-funded", "government funded",
    "government plan", "government program",
    "public insurance", "public plan", "public health insurance",
    "county insurance", "county-funded", "county funded",
    "chip", "marketplace",
]

PRIVATE_TERMS = [
    "private", "employer", "employee", "commercial",
    "company insurance", "company plan", "group insurance", "group plan",
    "insurance through work",
    "ppo", "hmo", "pos", "epo",
    "blue cross", "blue shield", "bcbs", "aetna", "cigna", "humana",
    "united healthcare", "unitedhealthcare", "anthem", "kaiser",
]


def _compile(terms):
    # Word-boundary matching: "chip" won't match "chipotle", "pos" won't match "position".
    pattern = r"\b(?:" + "|".join(re.escape(t) for t in terms) + r")\b"
    return re.compile(pattern, re.IGNORECASE)


GOVERNMENT_RE = _compile(GOVERNMENT_TERMS)
PRIVATE_RE = _compile(PRIVATE_TERMS)

INSURANCE_KEYS = ("insurance",)


def _safe_int(value, default=0) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return default


# "I don't have Medicaid", "not on Medicare", "no medicaid" must NOT count as government insurance.
GOVERNMENT_NEGATED_RE = re.compile(
    r"\b(?:no|not|don[\u2019']t have|do not have|doesn[\u2019']t have|does not have|never had|without)"
    r"\s+(?:\w+\s+){0,2}?(?:" + "|".join(re.escape(t) for t in GOVERNMENT_TERMS) + r")\b",
    re.IGNORECASE,
)


# ============================================================
# TRANSCRIPT-BASED SIGNALS
# Scoring facts come from the FULL TRANSCRIPT (not the summary).
# The AI fields are only a fallback / second opinion.
# ============================================================

FAMILY_KEYWORDS = {
    "Rehab & Addiction Treatment": [
        r"\brehab\w*", r"\bdetox\w*", r"\baddict\w*", r"\balcohol\w*", r"\bdrugs?\b",
        r"\bopioids?\b", r"\bheroin\b", r"\bfentanyl\b", r"\bmeth\b|\bmethamphetamine\b",
        r"\bcocaine\b", r"\bsober\w*", r"\bwithdrawals?\b", r"\binpatient\b|\boutpatient\b",
        r"\btreatment (?:center|program|facility|facilities)s?\b", r"\bsubstance\b",
        r"\brelapse\w*", r"\bresidential treatment\b", r"\bmental health\b",
    ],
    "Dumpster & Porta Potty Services": [
        r"\bdumpsters?\b", r"\broll[\s-]?off\b",
        r"\bporta[\s-]?(?:potty|potties|john)\b|\bport[\s-]?a[\s-]?potty\b",
        r"\bportable (?:toilet|restroom|bathroom)s?\b",
        r"\b(?:10|15|20|30|40)[\s-]*(?:yard|yd)s?\b", r"\bdebris\b", r"\bjunk removal\b", r"\bdemolition\b",
    ],
    "Home Service": [
        r"\bpest\w*", r"\btermites?\b", r"\bcockroach\w*|\broach(?:es)?\b", r"\bbed ?bugs?\b",
        r"\brodents?\b|\bmice\b|\brats?\b", r"\bexterminat\w*", r"\broof(?:ing|er|ers)?\b",
        r"\bplumb\w*", r"\bhvac\b|\bair conditioning\b|\bfurnace\b",
        r"\bmov(?:ing company|ers)\b", r"\bants\b",
    ],
    "Insurance (Health / Auto / Home)": [
        r"\bauto insurance\b|\bcar insurance\b", r"\bhome(?:owners?)? insurance\b",
        r"\blife insurance\b", r"\bfinal expense\b|\bburial\b", r"\binsurance quote\b",
        r"\binsurance (?:policy|agent|broker)\b", r"\bmedicare (?:advantage|supplement|part)\b",
        r"\bopen enrollment\b", r"\bhealth insurance plan\b",
    ],
    "Debt Relief & Financial Services": [
        r"\bdebts?\b", r"\bdebt (?:relief|settlement)\b|\bconsolidat\w*", r"\bcredit cards?\b",
        r"\bcreditors?\b|\bcollections?\b", r"\bbankruptcy\b", r"\bmerchant cash\b|\bmca\b",
        r"\bpersonal loans?\b|\bloan\b",
    ],
}
_FAMILY_KEY_RES = {
    family: [re.compile(p, re.IGNORECASE) for p in patterns]
    for family, patterns in FAMILY_KEYWORDS.items()
}


def score_transcript_families(full_transcript):
    """How strongly the transcript points to each campaign family (repeat mentions count up to 2x)."""
    text = str(full_transcript or "")
    scores = {}
    for family, regexes in _FAMILY_KEY_RES.items():
        scores[family] = sum(min(len(rx.findall(text)), 2) for rx in regexes)
    return scores


def detect_transcript_family(full_transcript, campaign_family):
    """Compare what the caller talks about vs the campaign.

    Returns ("other", family)    -> transcript clearly points to a DIFFERENT service
            ("campaign", family) -> transcript clearly matches the campaign service
            (None, None)         -> not clear enough, let the AI decide
    """
    if not full_transcript or not campaign_family or campaign_family not in _FAMILY_KEY_RES:
        return None, None

    scores = score_transcript_families(full_transcript)
    campaign_hits = scores.get(campaign_family, 0)
    others = {k: v for k, v in scores.items() if k != campaign_family}
    best_family, best_hits = max(others.items(), key=lambda kv: kv[1])

    if best_hits >= 3 and best_hits >= 2 * campaign_hits + 1:
        return "other", best_family
    if campaign_hits >= 2 and campaign_hits >= best_hits:
        return "campaign", campaign_family
    return None, None


# ---- Insurance from the caller's own words ----
_GOV_ALT = "|".join(re.escape(t) for t in GOVERNMENT_TERMS)
_NEG_PREFIX = (
    r"(?:no|not|don[\u2019']t have|do not have|doesn[\u2019']t have|does not have|never had|without)"
)
PRIVATE_NEGATED_RE = re.compile(
    r"\b" + _NEG_PREFIX + r"\s+(?:\w+\s+){0,2}?(?:" + "|".join(re.escape(t) for t in PRIVATE_TERMS) + r")\b",
    re.IGNORECASE,
)
_CALLER_PREFIX = (
    r"i have|i[\u2019']ve got|i got|i am on|i[\u2019']m on|i am with|i[\u2019']m with|"
    r"i am covered by|i[\u2019']m covered by|i am under|i[\u2019']m under|my insurance is|"
    r"my insurance would be|my insurance|my coverage is|insurance is|i use|i get|i receive|"
    r"mine is|it[\u2019']s|it is|that[\u2019']s|that is|through|just|yes|yeah|yep|uh|um"
)
_CALLER_GOV_RE = re.compile(
    r"\b(?:" + _CALLER_PREFIX + r")\W+(?:\w+\W+){0,3}?(?:" + _GOV_ALT + r")\b", re.IGNORECASE
)
_CALLER_PRIV_RE = re.compile(
    r"\b(?:" + _CALLER_PREFIX + r")\W+(?:\w+\W+){0,3}?(?:" + "|".join(re.escape(t) for t in PRIVATE_TERMS) + r")\b",
    re.IGNORECASE,
)
_EMPLOYER_RE = re.compile(
    r"\b(?:through|from|with|by)\s+(?:my|his|her|their|our)\s+"
    r"(?:job|work|employer|company|parents?|mom|mother|dad|father|husband|wife|spouse|boyfriend|girlfriend)\b"
    r"|\b(?:private|commercial|employer|company|group)\s+(?:health\s+)?(?:insurance|plan|coverage)\b",
    re.IGNORECASE,
)


def detect_transcript_insurance(full_transcript, timeline_data=None):
    """Read insurance type from what the CALLER says. Returns "YELLOW" (government/state),
    "GREEN" (private/commercial) or None.

    Whisper has no speaker labels, so this ignores sentences that end with "?" (agent questions)
    and ignores negated mentions ("I don't have Medicaid"). Government wins if both appear."""
    if timeline_data:
        labeled = any(x.get("speaker") in ("Caller", "Agent") for x in timeline_data)
        units = [str(x.get("line", "")) for x in timeline_data if not labeled or x.get("speaker") == "Caller"]
    else:
        units = [str(full_transcript or "")]

    sentences = []
    for unit in units:
        sentences.extend(s.strip() for s in re.split(r"(?<=[.!?])\s+", unit) if s.strip())

    gov = priv = False
    for sentence in sentences:
        if sentence.endswith("?"):
            continue
        cleaned = GOVERNMENT_NEGATED_RE.sub(" ", sentence)
        cleaned = PRIVATE_NEGATED_RE.sub(" ", cleaned)
        short_answer = len(re.findall(r"[A-Za-z']+", cleaned)) <= 4

        if _CALLER_GOV_RE.search(cleaned) or (short_answer and GOVERNMENT_RE.search(cleaned)):
            gov = True
        if (
            _CALLER_PRIV_RE.search(cleaned)
            or _EMPLOYER_RE.search(cleaned)
            or (short_answer and PRIVATE_RE.search(cleaned))
        ):
            priv = True

    if gov:
        return "YELLOW"
    if priv:
        return "GREEN"
    return None


# ---- Other transcript facts used by the score ----
_US_STATES = (
    "alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|georgia|"
    "hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|"
    "michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|"
    "new mexico|new york|north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|"
    "rhode island|south carolina|south dakota|tennessee|texas|utah|vermont|virginia|washington|"
    "west virginia|wisconsin|wyoming"
)
_ZIP_RE = re.compile(r"(?<![\d-])\d{5}(?![\d-])")
_STATE_RE = re.compile(r"\b(?:" + _US_STATES + r")\b", re.IGNORECASE)
_LOCATION_PHRASE_RE = re.compile(
    r"\b(?:i live in|i[\u2019']m in|i am in|i[\u2019']m located in|calling from|located in|my zip(?: code)?|zip code|my address)\b",
    re.IGNORECASE,
)

_QUAL_INFO_RES = {
    "Rehab & Addiction Treatment": re.compile(
        r"\binsurance\b|\bcoverage\b|\bmedicaid\b|\bmedicare\b|\bblue cross\b|\baetna\b|\bcigna\b|\bhumana\b|"
        r"\bunited ?healthcare\b|\bself[\s-]?pay\b|\bcash pay\b|\bout of pocket\b|\byears old\b",
        re.IGNORECASE),
    "Dumpster & Porta Potty Services": re.compile(
        r"\b(?:10|15|20|30|40)[\s-]*(?:yard|yd)s?\b|\bdeliver\w*\b|\baddress\b|\bresidential\b|\bcommercial\b|\bconstruction\b",
        re.IGNORECASE),
    "Home Service": re.compile(
        r"\bhome ?owner\b|\bi own\b|\brent(?:er|ing)?\b|\blandlord\b|\bsquare (?:feet|foot)\b|\bsq\.? ?ft\b",
        re.IGNORECASE),
    "Insurance (Health / Auto / Home)": re.compile(
        r"\byears old\b|\bage\b|\bdate of birth\b|\bcurrent(?:ly)? (?:insured|policy|coverage)\b|\bzip\b",
        re.IGNORECASE),
    "Debt Relief & Financial Services": re.compile(
        r"\$\s?\d|\b\d[\d,]*\s?(?:thousand|k|dollars)\b|\bcredit cards?\b|\bunsecured\b|\bi owe\b",
        re.IGNORECASE),
}
_GENERIC_QUAL_INFO_RE = re.compile(r"\binsurance\b|\bzip\b|\bage\b|\$\s?\d|\byears old\b", re.IGNORECASE)

_OUTCOME_RE = re.compile(
    r"\btransfer\w*\b|\bconnect(?:ing)? you\b|\bput you through\b|\bhold\b|\bcall you back\b|\bcalling you back\b|"
    r"\bgive you a call\b|\breach out\b|\bappointment\b|\bschedul\w*\b|\bbook(?:ed|ing)?\b|\bsend you\b|\btext you\b|"
    r"\bemail you\b|\bfollow up\b|\bthank you for calling\b|\bhave a (?:good|great|nice) (?:day|one)\b|"
    r"\bgoodbye\b|\bbye\b|\btake care\b|\bconfirmation\b",
    re.IGNORECASE,
)
_TRANSFER_RE = re.compile(
    r"\btransfer(?:r)?ing you\b|\bconnect(?:ing)? you (?:with|to)\b|\bput you through to\b|\bwarm transfer\b|\blet me transfer you\b",
    re.IGNORECASE,
)
_APPT_HIT_RE = re.compile(
    r"\bappointment\b|\bschedul\w*\b|\bbooked\b|\bbooking\b|\badmission\b|\bintake\b|\bconsultation\b|\breservation\b",
    re.IGNORECASE,
)
_APPT_STRONG_RE = re.compile(
    r"\b(?:appointment|scheduled|booked|booking|delivery|consultation|intake|admission)\b[^.?!]{0,60}?"
    r"\b(?:confirmed?|set|tomorrow|today|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"\d{1,2}(?::\d{2})?\s?(?:am|pm|a\.m\.|p\.m\.))\b"
    r"|\b(?:i[\u2019']ve|i have|we[\u2019']ve|we have|you[\u2019']re|you are|you[\u2019']ve|you have)\s+(?:been\s+)?(?:scheduled|booked|set up)\b",
    re.IGNORECASE,
)
_AGENT_MARKER_RE = re.compile(
    r"\bthank you for calling\b|\bhow (?:can|may) i (?:help|assist)\b|\bcan i (?:get|have)\b|\bmay i have\b|"
    r"\bwhat(?:[\u2019']s| is) your\b|\bare you looking\b|\bdo you have\b|\blet me (?:transfer|connect|check)\b|"
    r"\bi can help\b|\bone moment\b|\bhold on\b|\bplease hold\b",
    re.IGNORECASE,
)
_CALLER_MARKER_RE = re.compile(
    r"\bi need\b|\bi[\u2019']m looking\b|\bi am looking\b|\bi want\b|\bi[\u2019']d like\b|\bi would like\b|"
    r"\blooking for\b|\bmy (?:son|daughter|husband|wife|brother|sister|mother|father|mom|dad|friend)\b|"
    r"\bhow much\b|\bcan you\b|\bi have\b|\bi don[\u2019']t\b|\byes\b|\byeah\b|\bokay\b",
    re.IGNORECASE,
)


def extract_transcript_signals(full_transcript, timeline_data, campaign_family):
    """Scoring facts measured directly on the full transcript."""
    text = str(full_transcript or "")
    words = re.findall(r"[A-Za-z0-9']+", text.lower())
    word_count = len(words)
    segment_count = len([x for x in (timeline_data or []) if str(x.get("line", "")).strip()])

    tail_words = max(40, int(word_count * 0.30))
    tail = " ".join(words[-tail_words:])

    qual_re = _QUAL_INFO_RES.get(campaign_family, _GENERIC_QUAL_INFO_RE)

    # Whisper has no speakers, so "two-way" = both caller-style and agent-style language
    # in a transcript that is long enough and split into several segments.
    question_count = text.count("?")
    caller_hit = bool(_CALLER_MARKER_RE.search(text))
    agent_hit = bool(_AGENT_MARKER_RE.search(text))
    enough_segments = segment_count >= 3 if timeline_data is not None else True
    two_way = (
        word_count >= 20
        and enough_segments
        and ((caller_hit and agent_hit) or (question_count >= 2 and word_count >= 40))
    )
    spoke = {x.get("speaker") for x in (timeline_data or []) if len(str(x.get("line", "")).split()) >= 2}
    if spoke & {"Caller", "Agent"}:
        two_way = {"Caller", "Agent"} <= spoke      # real channel labels beat the guess

    scores = score_transcript_families(text)
    family_hits = scores.get(campaign_family, 0) if campaign_family else 0

    service_keyword = ""
    if campaign_family in _FAMILY_KEY_RES:
        for rx in _FAMILY_KEY_RES[campaign_family]:
            match = rx.search(text)
            if match:
                service_keyword = match.group(0).lower().strip()
                break

    return {
        "word_count": word_count,
        "segment_count": segment_count,
        "two_way": bool(two_way),
        "location": bool(_ZIP_RE.search(text) or _STATE_RE.search(text) or _LOCATION_PHRASE_RE.search(text)),
        "qual_info": bool(qual_re.search(text)),
        "outcome": bool(_OUTCOME_RE.search(tail)),
        "appointment_hit": bool(_APPT_HIT_RE.search(text) or _TRANSFER_RE.search(text)),
        "appointment_strong": bool(_APPT_STRONG_RE.search(text) or _TRANSFER_RE.search(text)),
        "family_hits": family_hits,
        "service_keyword": service_keyword,
    }


def _apply_transcript_signals(analysis, full_transcript, timeline_data, campaign_name):
    """Let the transcript decide the score facts. AI fields only fill gaps."""
    if analysis.get("no_voice") or not str(full_transcript or "").strip():
        return analysis

    family = get_campaign_family(campaign_name)
    sig = extract_transcript_signals(full_transcript, timeline_data, family)
    call_type = analysis.get("call_type", "OTHER")

    # Appointment / booking / transfer: must be visible in the transcript.
    ai_appt = bool(analysis.get("appointment_set"))
    analysis["appointment_set"] = bool(sig["appointment_strong"] or (ai_appt and sig["appointment_hit"]))

    analysis["two_way_conversation"] = bool(sig["two_way"]) and call_type != "SILENT / NO RESPONSE"
    analysis["location_or_eligibility_present"] = bool(analysis.get("location_or_eligibility_present") or sig["location"])
    analysis["qualification_info_present"] = bool(analysis.get("qualification_info_present") or sig["qual_info"])
    analysis["clear_outcome"] = bool(analysis.get("clear_outcome") or sig["outcome"])

    if not str(analysis.get("service_requested", "")).strip() and sig["service_keyword"]:
        analysis["service_requested"] = sig["service_keyword"]

    if call_type not in {"WRONG NUMBER", "SPAM / ROBOT", "SILENT / NO RESPONSE"}:
        analysis["relevant_intent"] = bool(analysis.get("relevant_intent") or sig["family_hits"] >= 1)

    analysis["transcript_word_count"] = sig["word_count"]
    return analysis


def get_rehab_insurance_status(analysis):
    """Classify Rehab insurance for deterministic qualification scoring.
    Returns "YELLOW" (government/state), "GREEN" (private/commercial), or None."""
    # The caller's own words in the transcript come first.
    transcript_status = analysis.get("transcript_insurance_status")
    if transcript_status in {"YELLOW", "GREEN"}:
        return transcript_status

    if "_insurance_rule_text" in analysis:
        insurance = str(analysis.get("_insurance_rule_text") or "").strip()
    else:
        insurance = " ".join(
            str(analysis.get(key) or "") for key in INSURANCE_KEYS
        ).strip()
    if not insurance:
        return None

    # Remove negated mentions first ("does not have Medicaid").
    cleaned = GOVERNMENT_NEGATED_RE.sub(" ", insurance)

    # Government is checked first, so it wins if both match.
    if GOVERNMENT_RE.search(cleaned):
        return "YELLOW"

    if PRIVATE_RE.search(cleaned):
        return "GREEN"

    return None


def get_decision_signal(score, analysis):
    """Convert the numeric score into a practical operations signal."""
    spam = bool(analysis.get("spam_robot"))
    spam_conf = _safe_int(analysis.get("spam_confidence"))
    if analysis.get("no_voice"):
        return "NO VOICE / CHECK RECORDING"
    if spam and spam_conf >= 90:
        return "REJECT / SPAM"
    if analysis.get("call_type") == "WRONG NUMBER":
        return "REJECT / WRONG NUMBER"
    if score >= 90:
        return "KEEP / HIGH VALUE"
    if score >= 80:
        return "KEEP / GOOD"
    if score >= 60:
        return "REVIEW"
    if score >= 40:
        return "LOW QUALITY / REVIEW"
    return "REJECT / INVESTIGATE"


def get_score_basis(analysis):
    """Explain the deterministic score in compact terms (single source: _score_breakdown)."""
    _, items = _score_breakdown(analysis)
    return ", ".join(items) if items else "No positive score factors"


def build_qc_report(analysis):
    """Simple QC report for column K."""
    parts = [
        f"Call Type: {_clean_report_value(analysis.get('call_type'), 'OTHER')}",
        f"Call Type Reason: {_clean_report_value(analysis.get('call_type_reason'))}",
        f"Caller Intent: {_clean_report_value(analysis.get('caller_intent'))}",
        f"Why They Called: {_clean_report_value(analysis.get('why_called'))}",
        f"Treatment/Service Interest: {_clean_report_value(analysis.get('service_requested'))}",
    ]

    if analysis.get("campaign_mismatch"):
        parts.append(
            f"Campaign Mismatch: YES (campaign: {_clean_report_value(analysis.get('campaign_category'))}, "
            f"caller wanted: {_clean_report_value(analysis.get('detected_service_category') or analysis.get('service_requested'))})"
        )
    if str(analysis.get("insurance", "")).strip():
        parts.append(f"Insurance: {_clean_report_value(analysis.get('insurance'))}")
    if _parse_match_flag(analysis.get("requirements_met")) is False:
        parts.append(f"Requirements Not Met: {_clean_report_value(analysis.get('requirements_failed'))}")
    if str(analysis.get("location", "")).strip():
        parts.append(f"Location: {_clean_report_value(analysis.get('location'))}")
    if str(analysis.get("outcome", "")).strip():
        parts.append(f"Outcome: {_clean_report_value(analysis.get('outcome'))}")
    if analysis.get("appointment_set"):
        parts.append("Appointment/Booking: YES")

    parts.extend([
        f"Spam/Robot: {'YES' if analysis.get('spam_robot') else 'NO'}",
        f"Spam Confidence: {_safe_int(analysis.get('spam_confidence'))}%",
        f"QC Issue: {_clean_report_value(analysis.get('qc_issue'))}",
    ])

    return " | ".join(parts)


# ------------------------------------------------------------
# SCORING RULES
# These are the BUILT-IN DEFAULTS. You normally do NOT edit them here:
# change them in the app -> sidebar "Campaign Rules" -> "Scoring" (all campaigns)
# or inside a campaign's own "Score settings" (only that campaign).
# ------------------------------------------------------------
SCORE_WEIGHT_FIELDS = [
    # key, label, default, max, group, can be overridden per campaign
    ("q_base_clear",   "Base points (status QUALIFIED)",          60, 100, "Qualified calls", True),
    ("q_base_unclear", "Base points (status not clear)",          45, 100, "Qualified calls", True),
    ("q_service",      "+ Service requested",                     10, 100, "Qualified calls", True),
    ("q_location",     "+ Location / eligibility",                 8, 100, "Qualified calls", True),
    ("q_qualinfo",     "+ Qualification info",                     6, 100, "Qualified calls", True),
    ("q_outcome",      "+ Clear outcome",                          8, 100, "Qualified calls", True),
    ("q_twoway",       "+ Two-way conversation",                   4, 100, "Qualified calls", True),
    ("q_appointment",  "+ Appointment / booking / transfer",       4, 100, "Qualified calls", True),
    ("q_qc_penalty",   "- Penalty when a QC issue exists",        10, 100, "Qualified calls", True),

    ("nq_base",        "Base points",                             20, 100, "Non-qualified calls", True),
    ("nq_intent",      "+ Relevant intent",                        5, 100, "Non-qualified calls", True),
    ("nq_service",     "+ Service requested",                      8, 100, "Non-qualified calls", True),
    ("nq_qualinfo",    "+ Qualification info",                     7, 100, "Non-qualified calls", True),
    ("nq_location",    "+ Location",                               5, 100, "Non-qualified calls", True),
    ("nq_outcome",     "+ Clear outcome",                          5, 100, "Non-qualified calls", True),
    ("nq_twoway",      "+ Two-way conversation",                   5, 100, "Non-qualified calls", True),

    ("o_intent",       "+ Relevant intent",                       10, 49, "Other call types (max 49)", True),
    ("o_service",      "+ Service requested",                      8, 49, "Other call types (max 49)", True),
    ("o_twoway",       "+ Two-way conversation",                   8, 49, "Other call types (max 49)", True),
    ("o_outcome",      "+ Clear outcome",                          5, 49, "Other call types (max 49)", True),
    ("o_qualinfo",     "+ Qualification info",                     4, 49, "Other call types (max 49)", True),

    ("non_qualified_max",     "Non-qualified: highest score",                    60, 100, "Caps", True),
    ("qualified_unclear_max", "Qualified but status not clear: highest score",   79, 100, "Caps", True),
    ("appointment_max",       "Qualified without appointment/booking: highest",  95, 100, "Caps", True),
    ("government_cap",        "Government insurance: highest score",             60, 100, "Caps", True),

    ("no_voice_score",        "No voice / no text in recording (fixed)",         30, 49, "Hard rules (max 49)", True),
    ("silent_score",          "Silent / no response call type (fixed)",          30, 49, "Hard rules (max 49)", True),
    ("spam_confident_score",  "Confirmed spam, confidence 90+ (fixed)",           5, 49, "Hard rules (max 49)", True),
    ("spam_max_score",        "Other spam: highest score",                       25, 49, "Hard rules (max 49)", True),
    ("wrong_number_score",    "Wrong number: fixed score (low, like confirmed spam)", 5, 49, "Hard rules (max 49)", True),
    ("wrong_number_max",      "Wrong number: highest score (not used, see fixed score above)", 30, 49, "Hard rules (max 49)", True),
    ("other_type_max",        "Any call type except Qualified / Non-qualified",  49, 49, "Hard rules (max 49)", True),
]
DEFAULT_WEIGHTS = {f[0]: f[2] for f in SCORE_WEIGHT_FIELDS}


def _qc_cfg():
    return globals().get("QC_CONFIG") or {}


def get_campaign_cfg(campaign_key):
    return (_qc_cfg().get("campaigns") or {}).get(str(campaign_key or "").strip(), {})


def campaign_flag(campaign_key, flag, default=False):
    """Per-campaign on/off rule (for example block_government_insurance)."""
    camp = get_campaign_cfg(campaign_key)
    return bool(camp.get(flag, default)) if camp else default


def campaign_setting(campaign_name, key, default=None):
    """Read one per-campaign setting. Accepts the Ringba name or the QC campaign name."""
    if not campaign_name:
        return default
    camp = get_campaign_cfg(get_campaign_category(campaign_name))
    return camp.get(key, default) if camp else default


def _campaign_blocks_government_insurance(campaign_key, campaign_family=None):
    """Apply the government-insurance rule if enabled on the selected campaign or its family."""
    family = campaign_family or get_campaign_family(campaign_key)
    return (
        campaign_flag(campaign_key, "block_government_insurance")
        or campaign_flag(family, "block_government_insurance")
    )


def get_effective_weights(campaign_key):
    """Global score numbers, replaced by the campaign's own values where it has overrides."""
    weights = dict(DEFAULT_WEIGHTS)
    weights.update((_qc_cfg().get("global") or {}).get("weights") or {})
    camp = get_campaign_cfg(campaign_key)
    for key, value in (camp.get("score_overrides") or {}).items():
        if key in weights:
            weights[key] = value
    return weights


def get_campaign_focus(campaign_key):
    camp = get_campaign_cfg(campaign_key)
    focus = str(camp.get("focus", "") or "").strip() if camp else ""
    return focus or (
        "Focus on the caller's reason, requested service/information, important "
        "qualification details, location/eligibility, and outcome."
    )


def _score_breakdown(analysis):
    """Return (final_score, list_of_reasons). AI supplies facts; Python supplies the score.
    All numbers come from the editable settings (Campaign Rules page).

    Tiers:
      QUALIFIED      base points + completeness bonuses, up to 100
      NON-QUALIFIED  base points + bonuses, capped (default 60)
      everything else (INFO ONLY / OTHER / WRONG NUMBER / SPAM / SILENT): always under 50
    Hard rules: no voice = fixed, silent = fixed, wrong number capped, spam capped.
    """
    call_type = str(analysis.get("call_type", "OTHER") or "OTHER").strip().upper()
    status = str(analysis.get("qualification_status", "NOT CLEAR") or "NOT CLEAR").strip().upper()
    spam_confidence = _safe_int(analysis.get("spam_confidence"))
    spam = bool(analysis.get("spam_robot")) or call_type == "SPAM / ROBOT"
    campaign_key = str(analysis.get("campaign_category", "") or "").strip()

    weights = get_effective_weights(campaign_key)

    def W(key):
        try:
            return int(weights.get(key, DEFAULT_WEIGHTS[key]))
        except (TypeError, ValueError):
            return int(DEFAULT_WEIGHTS[key])

    def under50(value):
        return min(49, value)

    # ---- Fixed-score rules ----
    if analysis.get("no_voice"):
        return under50(W("no_voice_score")), [f"No voice detected = {under50(W('no_voice_score'))}"]
    if spam and spam_confidence >= 90:
        return under50(W("spam_confident_score")), [f"Confirmed spam/robot = {under50(W('spam_confident_score'))}"]
    if call_type == "WRONG NUMBER":
        return under50(W("wrong_number_score")), [f"Wrong number = {under50(W('wrong_number_score'))}"]
    if call_type == "SILENT / NO RESPONSE":
        return under50(W("silent_score")), [f"Silent / no response = {under50(W('silent_score'))}"]

    score = 0
    items = []

    def add(points, label):
        nonlocal score
        score += points
        items.append(f"{label} +{points}")

    has_service = bool(str(analysis.get("service_requested", "")).strip())

    # ---- Tier points ----
    if call_type == "QUALIFIED" and status != "NON-QUALIFIED":
        tier = "QUALIFIED"
        if status == "QUALIFIED":
            add(W("q_base_clear"), "Qualified base")
        else:
            add(W("q_base_unclear"), "Qualified base (status not clear)")
        if has_service:
            add(W("q_service"), "Service")
        if analysis.get("location_or_eligibility_present"):
            add(W("q_location"), "Location/eligibility")
        if analysis.get("qualification_info_present"):
            add(W("q_qualinfo"), "Qualification info")
        if analysis.get("clear_outcome"):
            add(W("q_outcome"), "Outcome")
        if analysis.get("two_way_conversation"):
            add(W("q_twoway"), "2-way conversation")
        if analysis.get("appointment_set"):
            add(W("q_appointment"), "Appointment/booking")
        if str(analysis.get("qc_issue", "")).strip():
            score -= W("q_qc_penalty")
            items.append(f"QC issue -{W('q_qc_penalty')}")
    elif call_type in {"QUALIFIED", "NON-QUALIFIED"}:
        tier = "NON-QUALIFIED"
        add(W("nq_base"), "Non-qualified base")
        if analysis.get("relevant_intent"):
            add(W("nq_intent"), "Relevant intent")
        if has_service:
            add(W("nq_service"), "Service")
        if analysis.get("qualification_info_present"):
            add(W("nq_qualinfo"), "Qualification info")
        if analysis.get("location_or_eligibility_present"):
            add(W("nq_location"), "Location")
        if analysis.get("clear_outcome"):
            add(W("nq_outcome"), "Outcome")
        if analysis.get("two_way_conversation"):
            add(W("nq_twoway"), "2-way conversation")
    else:
        tier = "OTHER"
        if analysis.get("relevant_intent"):
            add(W("o_intent"), "Relevant intent")
        if has_service:
            add(W("o_service"), "Service")
        if analysis.get("two_way_conversation"):
            add(W("o_twoway"), "2-way conversation")
        if analysis.get("clear_outcome"):
            add(W("o_outcome"), "Outcome")
        if analysis.get("qualification_info_present"):
            add(W("o_qualinfo"), "Qualification info")

    # ---- Caps (lowest cap wins) ----
    caps = []
    if spam:
        caps.append((under50(W("spam_max_score")), "spam"))
    elif call_type == "WRONG NUMBER":
        caps.append((under50(W("wrong_number_max")), "wrong number"))
    elif tier == "OTHER":
        caps.append((under50(W("other_type_max")), f"call type {call_type}"))
    elif tier == "NON-QUALIFIED":
        caps.append((W("non_qualified_max"), "non-qualified"))
    elif status != "QUALIFIED":
        caps.append((W("qualified_unclear_max"), "qualification not clear"))

    # Campaign rule: a qualified call without an appointment/booking can never reach the top score.
    if tier == "QUALIFIED" and not analysis.get("appointment_set", False) \
            and campaign_flag(campaign_key, "appointment_cap_enabled", True):
        caps.append((W("appointment_max"), "no appointment/booking"))

    # Campaign rule: government / state insurance is never fully qualified.
    if _campaign_blocks_government_insurance(campaign_key) \
            and get_rehab_insurance_status(analysis) == "YELLOW":
        caps.append((W("government_cap"), "government insurance"))

    final = max(0, score)
    for cap_value, cap_reason in caps:
        if final > cap_value:
            final = cap_value
            items.append(f"Capped at {cap_value} ({cap_reason})")

    return max(0, min(100, final)), items


def calculate_call_quality_score(analysis):
    """Deterministic 0-100 score. See _score_breakdown for the rules."""
    return _score_breakdown(analysis)[0]


SCORE_COLORS = {
    "excellent": {"red": 0.56, "green": 0.83, "blue": 0.60},
    "good": {"red": 0.75, "green": 0.93, "blue": 0.78},
    "yellow": {"red": 1.00, "green": 0.93, "blue": 0.60},
    "orange": {"red": 1.00, "green": 0.78, "blue": 0.50},
    "poor": {"red": 1.00, "green": 0.60, "blue": 0.60},
    "spam": {"red": 1.00, "green": 0.35, "blue": 0.35},
}


def get_score_color(score, analysis):
    if analysis.get("spam_robot") and _safe_int(analysis.get("spam_confidence")) >= 90:
        return SCORE_COLORS["spam"]
    if score >= 95:
        return SCORE_COLORS["excellent"]
    if score >= 80:
        return SCORE_COLORS["good"]
    if score >= 60:
        return SCORE_COLORS["yellow"]
    if score >= 40:
        return SCORE_COLORS["orange"]
    return SCORE_COLORS["poor"]


def apply_row_score_color(worksheet, row_number, score, analysis, special_columns=None):
    """Apply the final score color to the ENTIRE A:L row. Score is authoritative."""
    color = get_score_color(score, analysis)
    _sheet_write(
        worksheet.format,
        f"A{row_number}:L{row_number}",
        {"backgroundColor": color},
    )


def save_uploaded_audio(uploaded_file):
    ext = Path(uploaded_file.name).suffix.lower()
    if ext not in {".mp3", ".wav"}:
        raise ValueError("Only MP3 and WAV are supported.")

    safe_name = f"{uuid.uuid4().hex}{ext}"
    path = UPLOAD_DIR / safe_name

    with open(path, "wb") as output:
        output.write(uploaded_file.getbuffer())

    try:
        sound = AudioSegment.from_file(path)
        duration_sec = len(sound) / 1000.0
    except Exception:
        duration_sec = 60.0

    st.session_state.source_name = uploaded_file.name
    st.session_state.file_path = str(path)
    st.session_state.duration_sec = duration_sec
    st.session_state.est_proc_sec = max(1.0, round(duration_sec * 0.008, 1))
    st.session_state.source_type = "Uploaded file"
    st.session_state.transcribed = False
    st.session_state.transcript = []
    st.session_state.full_text = ""
    st.session_state.short_topic = "No transcription available yet."
    st.session_state.detailed_summary = "No summary generated yet."
    st.session_state.status = "Audio loaded and ready for processing."

def load_audio_url(url):
    url = url.strip()
    if not url:
        raise ValueError("URL is required.")

    filename = url.split("/")[-1].split("?")[0] or "web_audio.mp3"
    ext = Path(filename).suffix.lower()
    safe_name = f"{uuid.uuid4().hex}{ext if ext in {'.mp3', '.wav'} else '.mp3'}"
    path = UPLOAD_DIR / safe_name

    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120) as response:
        with open(path, "wb") as out_file:
            out_file.write(response.read())

    sound = AudioSegment.from_file(path)
    duration_sec = len(sound) / 1000.0

    st.session_state.source_name = filename
    st.session_state.file_path = str(path)
    st.session_state.duration_sec = duration_sec
    st.session_state.est_proc_sec = max(1.0, round(duration_sec * 0.008, 1))
    st.session_state.source_type = "Recording URL"
    st.session_state.transcribed = False
    st.session_state.transcript = []
    st.session_state.full_text = ""
    st.session_state.short_topic = "No transcription available yet."
    st.session_state.detailed_summary = "No summary generated yet."
    st.session_state.status = "Recording link loaded and ready."


def get_google_client():
    """Connect to Google Sheets using the local service account or Streamlit Secrets."""
    if os.path.exists("service_account.json"):
        return gspread.service_account(filename="service_account.json")

    try:
        return gspread.service_account_from_dict(dict(st.secrets["gcp_service_account"]))
    except Exception as exc:
        raise RuntimeError(
            "Google Sheets credentials not found. Add service_account.json or gcp_service_account to Streamlit Secrets."
        ) from exc


# ============================================================
# EDITABLE QC CONFIG
# Campaign QC note rules, keywords, scoring and spam settings are stored in
# qc_config.json (+ backup in the Google Sheet tab "QC_Config") and edited from the
# app: sidebar -> "Campaign Rules" (admin only). Everything below is read on every
# run, so saved changes apply to the next call processed without a restart.
# ============================================================
import copy

QC_CONFIG_PATH = Path("qc_config.json")
QC_CONFIG_PREVIOUS_PATH = Path("qc_config.previous.json")
QC_CONFIG_SHEET_NAME = "Ringba to Sheet QC"
QC_CONFIG_TAB = "QC_Config"

# Snapshot of the built-in (in-code) values, used for "Reset to defaults".
_BUILTIN_CAMPAIGN_QC = dict(CAMPAIGN_QC_QUESTIONS)
_BUILTIN_DEFAULT_QC = DEFAULT_QC_QUESTIONS
_BUILTIN_SUMMARY_STYLE = SUMMARY_STYLE_RULES
_BUILTIN_GOV_TERMS = list(GOVERNMENT_TERMS)
_BUILTIN_PRIVATE_TERMS = list(PRIVATE_TERMS)

_GENERIC_FOCUS = (
    "Focus on the caller's reason, requested service/information, important "
    "qualification details, location/eligibility, and outcome."
)

# Built-in details for the original campaigns (everything is editable in the app).
_BUILTIN_CAMPAIGN_DETAILS = {
    "Rehab & Addiction Treatment": {
        "match_priority": 10,
        "name_keywords": ["rehab", "detox", "addiction", "mental health", "substance"],
        "focus": (
            "Focus on treatment/service requested, caller reason, insurance, location, "
            "qualification, and outcome. Medicaid/Medicare/state/government/public insurance "
            "is NON-QUALIFIED for this network rule; private/commercial insurance is a positive signal."
        ),
        "service_keywords": [
            "rehab*", "detox*", "addict*", "alcohol*", "drug", "opioid", "heroin", "fentanyl",
            "meth", "methamphetamine", "cocaine", "sober*", "withdrawal", "inpatient", "outpatient",
            "treatment center", "treatment program", "treatment facility", "substance", "relapse*",
            "residential treatment", "mental health",
        ],
        "qual_keywords": [
            "insurance", "coverage", "medicaid", "medicare", "blue cross", "aetna", "cigna",
            "humana", "united healthcare", "self pay", "cash pay", "out of pocket", "years old",
        ],
        "block_government_insurance": True,
    },
    "Dumpster & Porta Potty Services": {
        "match_priority": 20,
        "name_keywords": ["dumpster", "porta potty", "portable toilet"],
        "focus": "Focus on dumpster/porta-potty service, size/type, use, price, location, delivery date, and booking.",
        "service_keywords": [
            "dumpster", "roll off", "porta potty", "porta john", "port a potty", "portable toilet",
            "portable restroom", "portable bathroom", "10 yard", "15 yard", "20 yard", "30 yard",
            "40 yard", "debris", "junk removal", "demolition",
        ],
        "qual_keywords": [
            "10 yard", "15 yard", "20 yard", "30 yard", "40 yard", "deliver*", "address",
            "residential", "commercial", "construction",
        ],
    },
    "Home Service": {
        "match_priority": 30,
        "name_keywords": ["home service", "plumb", "plumbing", "pest", "roofing", "roof", "hvac", "moving"],
        "focus": "Home Service covers plumbing, pest control, roofing, HVAC, moving and other home services. A caller asking for any of these is on the right campaign. Focus on the service requested, the problem, homeowner/renter status, location, quote, appointment or technician visit, and outcome.",
        "service_keywords": [
            "pest*", "termite", "cockroach*", "roach", "bed bug", "rodent", "mice", "rat",
            "exterminat*", "roof*", "plumb*", "hvac", "air conditioning", "furnace",
            "moving company", "mover", "ant",
            "sump pump", "water heater", "leak*", "drain*", "clog*", "pipe*", "faucet",
            "sewer", "garbage disposal", "toilet",
        ],
        "qual_keywords": ["homeowner", "i own", "rent*", "landlord", "square feet", "sq ft"],
    },
    "Insurance (Health / Auto / Home)": {
        "match_priority": 40,
        "name_keywords": ["insurance", "medicare", "medicaid", "auto insurance", "home insurance", "final expense", "health insurance"],
        "focus": "Focus on coverage type, current policy situation, quote/new policy/existing policy, eligibility, and outcome.",
        "service_keywords": [
            "auto insurance", "car insurance", "home insurance", "homeowners insurance",
            "homeowner insurance", "life insurance", "final expense", "burial", "insurance quote",
            "insurance policy", "insurance agent", "insurance broker", "medicare advantage",
            "medicare supplement", "medicare part", "open enrollment", "health insurance plan",
        ],
        "qual_keywords": ["years old", "age", "date of birth", "current policy", "current coverage", "zip"],
    },
    "Debt Relief & Financial Services": {
        "match_priority": 50,
        "name_keywords": ["debt", "debt relief", "settlement", "financial", "loan", "mca"],
        "focus": "Focus on debt/financial need, debt amount/type when stated, requested help, qualification, transfer/consultation, and outcome.",
        "service_keywords": [
            "debt", "debt relief", "debt settlement", "consolidat*", "credit card", "creditor",
            "collection", "bankruptcy", "merchant cash", "mca", "personal loan", "loan",
        ],
        "qual_keywords": [r"regex:\$\s?\d", "thousand", "dollars", "credit card", "unsecured", "i owe"],
    },
}


_BUILTIN_CAMPAIGN_DETAILS["ACA Health Insurance"] = {
    "match_priority": 15,
    "name_keywords": ["regex:\\baca\\b", "obamacare", "affordable care act", "marketplace"],
    "focus": 'ACA Health Insurance sells individual and family health plans (ACA / Obamacare marketplace). A caller who wants a health insurance plan is on the right campaign. Requirements: yearly income over $20,000, no Medicare, no Medicaid, no active insurance (a caller with a private, employer or marketplace plan who clearly wants to switch, replace or compare plans still qualifies; Medicare or Medicaid never does), and looking for a health plan. Focus on whether the caller is looking for a plan or already has coverage, income, state, household size, the plan, premium, deductible and copays the agent discussed, whether the caller agreed to enroll, declined or needs more time, whether the application was submitted and confirmed, and how the call ended. Never assume enrollment or approval.',
    "service_keywords": [
        "aca", "obamacare", "affordable care act", "marketplace", "healthcare.gov", "health insurance", "health plan",
        "subsid*", "tax credit", "special enrollment", "open enrollment", "monthly premium", "deductible", "copay*",
        "bronze plan", "silver plan", "gold plan", "individual plan", "family plan",
    ],
    "qual_keywords": [
        "income", "household", "i make", "i earn", "medicaid", "medicare", "insurance", "coverage", "premium",
        "deductible", "copay*", "subsid*", "enroll*", "employer", "self employed", "years old", "zip", "dependents",
        "spouse", "kids", r"regex:\$\s?\d",
    ],
    "block_government_insurance": True,
    "gov_terms_ignore": ["marketplace"],
    "insurance_rule_text": "Medicaid, Medicare, CHIP or other government coverage the caller already has = NON-QUALIFIED, even if the caller wants to switch. Private, employer or marketplace coverage is judged by the campaign requirements: a caller who clearly wants to switch or compare plans can still qualify. An ACA marketplace plan is what this campaign sells: never treat the word marketplace as government coverage. Only count coverage the caller clearly says they have; an agent's question is not the caller's answer.",
    "requirements_text": 'The caller must (1) be looking for a health insurance plan, (2) have a yearly income over $20,000 (any amount over $20K; convert a clearly stated monthly or weekly income to a yearly amount), and (3) have no Medicare, no Medicaid and no active insurance. Exception: a caller who has a private, employer or marketplace plan (never Medicare or Medicaid) but clearly says they want to switch, replace or compare plans, or find a better or cheaper plan, still meets the requirements. A caller who has active insurance and does not want to change it does not meet them.',
    "score_overrides": {"non_qualified_max": 49, "government_cap": 49},
    "spam_on": True,
}

_BUILTIN_CAMPAIGN_DETAILS["Airline"] = {
    "match_priority": 25,
    "name_keywords": ["airline", "airlines", "flight", "flights", "airfare", "air ticket"],
    "focus": (
        "Airline covers flight bookings, fares and deals. A flight call and an Airline call are the same campaign: "
        "a caller who asks to book a flight or get a price is on the RIGHT campaign (never a wrong number). "
        "Focus on the airline, route or cities, travel dates, one way or round trip, number of travelers, the price the agent quoted, "
        "and whether a booking was made or the caller was transferred. "
        "A caller who wants to change, cancel, refund or check an existing reservation, flight status, baggage or check-in is NON-QUALIFIED (customer service, not a new booking). "
        "A caller who says they cannot afford the flight or has no money is NON-QUALIFIED."
    ),
    "service_keywords": [
        "flight*", "airline*", "airfare", "airport*", "boarding pass", "layover", "itinerary", "round trip",
        "one way flight", "plane ticket", "airplane", "frequent flyer", "seat selection", "delta air*",
        "american airlines", "southwest air*", "jetblue", "spirit airlines", "frontier airlines", "united airlines",
        "alaska airlines",
    ],
    "qual_keywords": [
        "round trip", "one way", "passenger*", "traveler*", "depart*", "return*", "non stop", "nonstop", "fare*",
        "price", "economy", "first class", "business class", "how much", "layover",
    ],
    "spam_on": True,
}

def _blank_campaign():
    return {
        "match_priority": 100,
        "name_keywords": [],
        "qc_note_rules": _BUILTIN_DEFAULT_QC,
        "focus": _GENERIC_FOCUS,
        "service_keywords": [],
        "qual_keywords": [],
        "block_government_insurance": False,
        "appointment_cap_enabled": True,
        "score_overrides": {},
        "spam": copy.deepcopy(DEFAULT_CAMPAIGN_SPAM),
        "mismatch_rule_enabled": True,
        "summary_style": "",
    }


def _migrate_campaign_spam(name, legacy):
    """Starting spam settings for a campaign that has none saved yet.
    Spam rules start ON only for Rehab campaigns; the old global spam settings carry over to them."""
    spam = copy.deepcopy(DEFAULT_CAMPAIGN_SPAM)
    legacy = legacy or {}
    spam["yelp_yellow"] = bool(legacy.get("yelp_yellow_is_spam", True))
    spam["strict_yellow_any"] = bool(legacy.get("strict_yellow_any", False))
    if "rehab" in str(name or "").lower():
        spam["enabled"] = True
        spam["blocked_phones"] = ["877-556-9255"]
        spam["extra_terms"] = list(legacy.get("extra_terms") or [])
    return spam


def _default_qc_config():
    campaigns = {}
    for name, rules in _BUILTIN_CAMPAIGN_QC.items():
        camp = _blank_campaign()
        camp.update(copy.deepcopy(_BUILTIN_CAMPAIGN_DETAILS.get(name, {})))
        camp["qc_note_rules"] = rules
        if not camp["name_keywords"]:
            camp["name_keywords"] = [name.lower()]
        spam_on = camp.pop("spam_on", False)
        camp["spam"] = _migrate_campaign_spam(name, {})
        if spam_on:
            camp["spam"]["enabled"] = True
        campaigns[name] = camp
    return {
        "meta": {"version": 2, "updated_at": "", "updated_by": ""},
        "global": {
            "weights": dict(DEFAULT_WEIGHTS),
            "spam": {"yelp_yellow_is_spam": True, "strict_yellow_any": False, "extra_terms": []},
            "voice": {"no_voice_min_words": 3, "min_audio_seconds": 1.0},
            "api": dict(DEFAULT_API_SETTINGS),
            "government_terms": list(_BUILTIN_GOV_TERMS),
            "private_terms": list(_BUILTIN_PRIVATE_TERMS),
            "summary_style_rules": _BUILTIN_SUMMARY_STYLE,
            "default_qc_questions": _BUILTIN_DEFAULT_QC,
        },
        "campaigns": campaigns,
    }


_CAMPAIGN_RENAMES = {"Pest Control & Home Services": "Home Service"}


def _migrate_saved_config(saved):
    """Renames old campaign names inside saved settings and refreshes the Home Service rules once."""
    if not isinstance(saved, dict) or not isinstance(saved.get("campaigns"), dict):
        return saved
    saved = copy.deepcopy(saved)
    # One-time: "treatment" is too broad as a Rehab name keyword ("Pest Treatment" is not Rehab).
    meta = saved.setdefault("meta", {})
    if not meta.get("rehab_treatment_kw_removed"):
        for camp_name, camp in saved["campaigns"].items():
            if "rehab" in str(camp_name).lower() and isinstance(camp, dict):
                camp["name_keywords"] = [k for k in (camp.get("name_keywords") or []) if str(k).strip().lower() != "treatment"]
        meta["rehab_treatment_kw_removed"] = True
    if not meta.get("aca_airline_added"):
        built_in = _default_qc_config()["campaigns"]
        have = {str(k).strip().lower() for k in saved["campaigns"]}
        for new_name in ("ACA Health Insurance", "Airline"):
            if new_name.lower() not in have and new_name in built_in:
                saved["campaigns"][new_name] = built_in[new_name]
        meta["aca_airline_added"] = True
    if not meta.get("aca_switch_v1"):
        aca_saved = next((c for n, c in saved["campaigns"].items() if str(n).strip().lower() == "aca health insurance"), None)
        if isinstance(aca_saved, dict):
            aca_built = _default_qc_config()["campaigns"]["ACA Health Insurance"]
            def _n(t):
                return "\n".join(l.strip() for l in str(t or "").splitlines() if l.strip())
            for field, old_hash in {'qc_note_rules': 'eb4abdbf692b22355ecf58c4605a7625', 'focus': '70082b697554f321c3dc1cc80c1f0a34', 'requirements_text': '6f1211a78aded447e3d357a984cf780c', 'insurance_rule_text': '7bab4d89eef31009051d9f5cb55def85'}.items():
                if hashlib.md5(_n(aca_saved.get(field)).encode()).hexdigest() == old_hash:
                    aca_saved[field] = aca_built[field]       # still the previous built-in text (not edited by you): update it
                    if field == "qc_note_rules":
                        aca_saved.pop("qc_questions", None)
        meta["aca_switch_v1"] = True
    for old, new in _CAMPAIGN_RENAMES.items():
        if old not in saved["campaigns"] or new in saved["campaigns"]:
            continue
        saved["campaigns"] = {(new if k == old else k): v for k, v in saved["campaigns"].items()}
        camp = saved["campaigns"][new]
        builtin = _BUILTIN_CAMPAIGN_DETAILS[new]
        if str(camp.get("focus", "")).startswith("Focus on the home/pest problem"):
            camp["focus"] = builtin["focus"]
        rules = str(camp.get("qc_note_rules", ""))
        if "pest problem" in rules and "plumbing" not in rules:
            camp["qc_note_rules"] = _BUILTIN_CAMPAIGN_QC[new]
            camp.pop("qc_questions", None)
        for field in ("name_keywords", "service_keywords"):
            have = [str(x) for x in camp.get(field) or []]
            lower = {h.lower() for h in have}
            camp[field] = have + [x for x in builtin[field] if x.lower() not in lower]
    return saved


def _merge_config(saved, defaults):
    """Saved settings on top of the built-in defaults (new settings added later still get a value)."""
    saved = _migrate_saved_config(saved)
    cfg = copy.deepcopy(defaults)
    if not isinstance(saved, dict):
        return cfg
    cfg["meta"].update(saved.get("meta") or {})
    for key, value in (saved.get("global") or {}).items():
        if key in ("weights", "spam", "voice", "api") and isinstance(value, dict):
            cfg["global"][key].update(value)
        else:
            cfg["global"][key] = value
    # Older saved settings still hold the previous (longer) summary style text: use the compact one.
    if str(cfg["global"].get("summary_style_rules", "")).strip() == _OLD_SUMMARY_STYLE_V2.strip():
        cfg["global"]["summary_style_rules"] = _BUILTIN_SUMMARY_STYLE
    if isinstance(saved.get("campaigns"), dict) and saved["campaigns"]:
        cfg["campaigns"] = {}
        for name, camp in saved["campaigns"].items():
            merged = _blank_campaign()
            merged["qc_note_rules"] = cfg["global"].get("default_qc_questions", _BUILTIN_DEFAULT_QC)
            merged.update(camp or {})
            if "spam" not in (camp or {}):
                merged["spam"] = _migrate_campaign_spam(name, cfg["global"].get("spam"))
            cfg["campaigns"][str(name).strip()] = merged
    return cfg


# ---- keyword helpers ----
def _keyword_to_regex(entry):
    """Plain word/phrase -> regex.  'rehab*' = starts with rehab.  'regex:...' = raw regex."""
    text = str(entry or "").strip()
    if not text:
        return None
    if text.lower().startswith("regex:"):
        return text[6:].strip() or None
    prefix_match = text.endswith("*")
    text = text.rstrip("*").strip()
    parts = [p for p in re.split(r"[\s-]+", text) if p]
    if not parts:
        return None
    body = r"[\s-]?".join(re.escape(p) for p in parts)
    if prefix_match:
        return r"\b" + body + r"\w*"
    return r"\b" + body + r"(?:s|es)?\b"


def _valid_patterns(entries):
    patterns = []
    for entry in entries or []:
        pattern = _keyword_to_regex(entry)
        if not pattern:
            continue
        try:
            re.compile(pattern)
        except re.error:
            continue
        patterns.append(pattern)
    return patterns


def _alt(terms):
    return "|".join(re.escape(str(t)) for t in terms if str(t).strip()) or "(?!x)x"


def _rebuild_insurance_regexes():
    global GOVERNMENT_RE, PRIVATE_RE, GOVERNMENT_NEGATED_RE, PRIVATE_NEGATED_RE
    global _GOV_ALT, _CALLER_GOV_RE, _CALLER_PRIV_RE
    GOVERNMENT_RE = _compile(GOVERNMENT_TERMS) if GOVERNMENT_TERMS else re.compile(r"(?!x)x")
    PRIVATE_RE = _compile(PRIVATE_TERMS) if PRIVATE_TERMS else re.compile(r"(?!x)x")
    _GOV_ALT = _alt(GOVERNMENT_TERMS)
    private_alt = _alt(PRIVATE_TERMS)
    GOVERNMENT_NEGATED_RE = re.compile(
        r"\b" + _NEG_PREFIX + r"\s+(?:\w+\s+){0,2}?(?:" + _GOV_ALT + r")\b", re.IGNORECASE)
    PRIVATE_NEGATED_RE = re.compile(
        r"\b" + _NEG_PREFIX + r"\s+(?:\w+\s+){0,2}?(?:" + private_alt + r")\b", re.IGNORECASE)
    _CALLER_GOV_RE = re.compile(
        r"\b(?:" + _CALLER_PREFIX + r")\W+(?:\w+\W+){0,3}?(?:" + _GOV_ALT + r")\b", re.IGNORECASE)
    _CALLER_PRIV_RE = re.compile(
        r"\b(?:" + _CALLER_PREFIX + r")\W+(?:\w+\W+){0,3}?(?:" + private_alt + r")\b", re.IGNORECASE)


def apply_qc_config(cfg):
    """Push the settings into the running app (rules, scoring, keywords, spam, summaries)."""
    global QC_CONFIG, NO_VOICE_MIN_WORDS, MIN_AUDIO_SECONDS_FOR_TRANSCRIPTION
    global STRICT_YELLOW_ANY, SPAM_YELP_YELLOW_ENABLED, EXTRA_SPAM_RES
    global SUMMARY_STYLE_RULES, DEFAULT_QC_QUESTIONS

    QC_CONFIG = cfg
    g = cfg["global"]

    NO_VOICE_MIN_WORDS = int(g["voice"].get("no_voice_min_words", 3))
    MIN_AUDIO_SECONDS_FOR_TRANSCRIPTION = float(g["voice"].get("min_audio_seconds", 1.0))
    STRICT_YELLOW_ANY = bool(g["spam"].get("strict_yellow_any", False))
    SPAM_YELP_YELLOW_ENABLED = bool(g["spam"].get("yelp_yellow_is_spam", True))
    EXTRA_SPAM_RES = []
    for pattern in _valid_patterns(g["spam"].get("extra_terms")):
        EXTRA_SPAM_RES.append(re.compile(pattern, re.IGNORECASE))

    SUMMARY_STYLE_RULES = g.get("summary_style_rules") or _BUILTIN_SUMMARY_STYLE
    DEFAULT_QC_QUESTIONS = g.get("default_qc_questions") or _BUILTIN_DEFAULT_QC

    CAMPAIGN_QC_QUESTIONS.clear()
    FAMILY_KEYWORDS.clear()
    _FAMILY_KEY_RES.clear()
    _QUAL_INFO_RES.clear()
    _CAMPAIGN_SPAM_RT.clear()
    for name, camp in cfg["campaigns"].items():
        CAMPAIGN_QC_QUESTIONS[name] = camp.get("qc_note_rules") or DEFAULT_QC_QUESTIONS
        _CAMPAIGN_SPAM_RT[name] = _build_campaign_spam_runtime(camp.get("spam"))
        patterns = _valid_patterns(camp.get("service_keywords"))
        FAMILY_KEYWORDS[name] = patterns
        _FAMILY_KEY_RES[name] = [re.compile(p, re.IGNORECASE) for p in patterns]
        qual_patterns = _valid_patterns(camp.get("qual_keywords"))
        if qual_patterns:
            _QUAL_INFO_RES[name] = re.compile("|".join(f"(?:{p})" for p in qual_patterns), re.IGNORECASE)

    GOVERNMENT_TERMS[:] = [str(t).strip() for t in g.get("government_terms", []) if str(t).strip()]
    PRIVATE_TERMS[:] = [str(t).strip() for t in g.get("private_terms", []) if str(t).strip()]
    _rebuild_insurance_regexes()


def validate_qc_config(cfg):
    errors = []
    campaigns = cfg.get("campaigns") or {}
    if not campaigns:
        errors.append("At least one campaign is required.")
    seen = set()
    for name, camp in campaigns.items():
        if not str(name).strip():
            errors.append("A campaign has an empty name.")
            continue
        low = str(name).strip().lower()
        if low in seen:
            errors.append(f"Duplicate campaign name: {name}")
        seen.add(low)
        if not str(camp.get("qc_note_rules", "")).strip():
            errors.append(f"'{name}': QC note rules cannot be empty.")
        for field in ("service_keywords", "qual_keywords"):
            for entry in camp.get(field) or []:
                pattern = _keyword_to_regex(entry)
                if not pattern:
                    continue
                try:
                    re.compile(pattern)
                except re.error as exc:
                    errors.append(f"'{name}' {field}: invalid pattern '{entry}' ({exc})")
        camp_spam = camp.get("spam") or {}
        for entry in camp_spam.get("extra_terms") or []:
            pattern = _keyword_to_regex(entry)
            if pattern:
                try:
                    re.compile(pattern)
                except re.error as exc:
                    errors.append(f"'{name}' extra spam term '{entry}' is invalid ({exc})")
        for entry in camp_spam.get("blocked_phones") or []:
            if not _phone_to_regex(entry):
                errors.append(f"'{name}' blocked phone '{entry}' needs at least 7 digits.")
        for rule in camp_spam.get("custom_rules") or []:
            if not isinstance(rule, dict):
                continue
            rule_label = str(rule.get("name") or "unnamed rule")
            words = _split_rule_words(rule.get("words"))
            if not words:
                errors.append(f"'{name}' spam rule '{rule_label}' has no words.")
            for word in words:
                pattern = _keyword_to_regex(word)
                if pattern:
                    try:
                        re.compile(pattern)
                    except re.error as exc:
                        errors.append(f"'{name}' spam rule '{rule_label}': invalid pattern '{word}' ({exc})")
    limits = {f[0]: f[3] for f in SCORE_WEIGHT_FIELDS}
    for key, value in (cfg["global"].get("weights") or {}).items():
        if key in limits and not (0 <= float(value) <= limits[key]):
            errors.append(f"Score '{key}' must be between 0 and {limits[key]}.")
    for name, camp in campaigns.items():
        for key, value in (camp.get("score_overrides") or {}).items():
            if key in limits and not (0 <= float(value) <= limits[key]):
                errors.append(f"'{name}': score '{key}' must be between 0 and {limits[key]}.")
    for entry in cfg["global"]["spam"].get("extra_terms") or []:
        pattern = _keyword_to_regex(entry)
        if pattern:
            try:
                re.compile(pattern)
            except re.error as exc:
                errors.append(f"Extra spam term '{entry}' is invalid ({exc})")
    return errors


# ---- storage: local file + Google Sheet backup ----
def _save_qc_config_to_sheet(cfg):
    try:
        sheet = get_google_client().open(QC_CONFIG_SHEET_NAME)
        try:
            ws = sheet.worksheet(QC_CONFIG_TAB)
        except Exception:
            ws = sheet.add_worksheet(title=QC_CONFIG_TAB, rows=60, cols=2)
        payload = json.dumps(cfg, ensure_ascii=False)
        chunks = [payload[i:i + 40000] for i in range(0, len(payload), 40000)] or [""]
        ws.clear()
        ws.update(values=[[chunk] for chunk in chunks], range_name="A1")
        return True, f"Backed up to Google Sheet tab '{QC_CONFIG_TAB}'."
    except Exception as exc:
        return False, f"Saved on the server, but the Google Sheet backup failed ({exc})."


def _load_qc_config_from_sheet():
    try:
        ws = get_google_client().open(QC_CONFIG_SHEET_NAME).worksheet(QC_CONFIG_TAB)
        text = "".join(ws.col_values(1))
        return json.loads(text) if text.strip() else None
    except Exception:
        return None


def save_qc_config(cfg, updated_by=""):
    """Validate-free save: write file (keeping the previous version), back up to the sheet, apply."""
    cfg["meta"]["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cfg["meta"]["updated_by"] = updated_by
    if QC_CONFIG_PATH.exists():
        try:
            QC_CONFIG_PREVIOUS_PATH.write_text(QC_CONFIG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
        except Exception:
            pass
    tmp_path = QC_CONFIG_PATH.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp_path.replace(QC_CONFIG_PATH)
    sheet_ok, sheet_msg = _save_qc_config_to_sheet(cfg)
    apply_qc_config(cfg)
    return sheet_ok, sheet_msg


def _bootstrap_qc_config():
    defaults = _default_qc_config()
    data = None
    if QC_CONFIG_PATH.exists():
        try:
            data = json.loads(QC_CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            data = None
    if data is None:
        try:
            already_tried = st.session_state.get("qc_sheet_restore_tried", False)
            st.session_state["qc_sheet_restore_tried"] = True
        except Exception:
            already_tried = True
        if not already_tried:
            data = _load_qc_config_from_sheet()
            if data:
                try:
                    QC_CONFIG_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass
    return _merge_config(data, defaults) if data else defaults


QC_CONFIG = _bootstrap_qc_config()
apply_qc_config(QC_CONFIG)


# ============================================================
# CAMPAIGN RULES PAGE (admin)
# ============================================================
def _lines(text):
    out, seen = [], set()
    for line in str(text or "").splitlines():
        item = line.strip()
        if item and item.lower() not in seen:
            seen.add(item.lower())
            out.append(item)
    return out


def _flash(kind, message):
    st.session_state["cr_flash"] = (kind, message)


def _commit_qc_config(cfg, label="Saved"):
    errors = validate_qc_config(cfg)
    if errors:
        for err in errors:
            st.error(err)
        return False
    who = (st.session_state.get("logged_in_user") or {}).get("email", "")
    sheet_ok, sheet_msg = save_qc_config(cfg, updated_by=who)
    _flash("success" if sheet_ok else "warning", f"{label}. {sheet_msg}")
    return True


def _weight_inputs(cfg, ver, key_prefix, values, only_overridable=False, camp_name=None):
    """Number inputs grouped like the score table. Returns {key: value}."""
    if camp_name:
        base = get_effective_weights(camp_name)
    else:
        base = cfg["global"]["weights"]
    groups = []
    for field in SCORE_WEIGHT_FIELDS:
        if only_overridable and not field[5]:
            continue
        if field[4] not in groups:
            groups.append(field[4])
    result = {}
    for group in groups:
        st.markdown(f"**{group}**")
        cols = st.columns(3)
        group_fields = [f for f in SCORE_WEIGHT_FIELDS if f[4] == group and (f[5] or not only_overridable)]
        for i, (key, label, default, mx, _grp, _ov) in enumerate(group_fields):
            with cols[i % 3]:
                current = int(base.get(key, default))
                result[key] = st.number_input(
                    label, min_value=0, max_value=int(mx), value=min(current, int(mx)), step=1,
                    key=f"cr_{ver}_{key_prefix}_{key}",
                )
    return result


def _qc_items(camp):
    """The campaign's QC questions as separate rows [{'text', 'on'}]."""
    def _norm(value):
        return "\n".join(line.strip() for line in str(value or "").splitlines() if line.strip())

    saved = camp.get("qc_questions")
    if isinstance(saved, list) and saved:
        items = [{"text": str(x.get("text", "")).strip(), "on": bool(x.get("on", True))}
                 for x in saved if isinstance(x, dict) and str(x.get("text", "")).strip()]
        # Use the saved rows only while they still match the saved rules text (e.g. not edited by hand elsewhere).
        if _norm("\n".join(i["text"] for i in items if i["on"])) == _norm(camp.get("qc_note_rules")):
            return items
    return [{"text": line.strip(), "on": True} for line in str(camp.get("qc_note_rules", "")).splitlines() if line.strip()]


_SPAM_RULE_COLS = ("On", "Rule name", "Words (comma separated)", "Match")


def _spam_rules_frame(rules):
    import pandas as pd
    rows = [{
        "On": bool(r.get("on", True)),
        "Rule name": str(r.get("name", "")),
        "Words (comma separated)": str(r.get("words", "")),
        "Match": "All words" if str(r.get("match", "any")).lower() == "all" else "Any word",
    } for r in (rules or []) if isinstance(r, dict)]
    if not rows:
        return pd.DataFrame({
            "On": pd.Series([], dtype="bool"), "Rule name": pd.Series([], dtype="object"),
            "Words (comma separated)": pd.Series([], dtype="object"), "Match": pd.Series([], dtype="object"),
        })
    return pd.DataFrame(rows, columns=list(_SPAM_RULE_COLS))


def _spam_rules_from_frame(frame):
    import pandas as pd

    def _text(value):
        return "" if value is None or pd.isna(value) else str(value).strip()

    rules = []
    for rec in frame.to_dict("records"):
        words = _text(rec.get("Words (comma separated)"))
        if not words:
            continue   # rows without words are dropped
        on_value = rec.get("On")
        on = True if on_value is None or pd.isna(on_value) else bool(on_value)
        rules.append({
            "on": on,
            "name": _text(rec.get("Rule name")) or f"Custom rule {len(rules) + 1}",
            "words": words,
            "match": "all" if _text(rec.get("Match")).lower().startswith("all") else "any",
        })
    return rules


def _cr_campaign_editor(cfg, name, ver):
    camp = cfg["campaigns"][name]
    kp = re.sub(r"\W+", "_", name)
    global_weights = cfg["global"]["weights"]

    with st.form(f"cr_form_{ver}_{kp}"):
        st.markdown(f"### {name}")
        c1, c2 = st.columns(2)
        with c1:
            name_kw = st.text_area(
                "Campaign name keywords (one per line)",
                value="\n".join(camp.get("name_keywords", [])), height=150,
                help="If the campaign name from Ringba contains any of these words, this campaign's rules are used.",
                key=f"cr_{ver}_{kp}_namekw")
            priority = st.number_input(
                "Match priority (lower = checked first)", min_value=1, max_value=999,
                value=int(camp.get("match_priority", 100)), step=1, key=f"cr_{ver}_{kp}_prio",
                help="Use this when two campaigns could match the same Ringba campaign name.")
        with c2:
            focus = st.text_area(
                "Campaign focus (1-2 sentences for the AI analysis)",
                value=camp.get("focus", ""), height=150, key=f"cr_{ver}_{kp}_focus")

        st.markdown("#### ❓ Campaign questions / QC note rules (one by one)")
        st.caption("Each row is one rule that decides what goes into the summary for this campaign. "
                   "Edit any row, set Status to Off to pause it or Delete to remove it, change Order to move it, "
                   "and add new ones in the box at the bottom. Click Save campaign to apply.")
        q_items = _qc_items(camp)
        q_rows = []
        qh1, qh2, qh3 = st.columns([0.8, 1.4, 8])
        qh1.caption("Order")
        qh2.caption("Status")
        qh3.caption("Rule")
        for i, item in enumerate(q_items):
            qa, qb, qc_col = st.columns([0.8, 1.4, 8])
            with qa:
                q_pos = st.number_input("Order", min_value=1, max_value=999, value=i + 1, step=1,
                                        key=f"cr_{ver}_{kp}_qpos{i}", label_visibility="collapsed")
            with qb:
                q_state = st.selectbox("Status", ["On", "Off", "Delete"], index=0 if item["on"] else 1,
                                       key=f"cr_{ver}_{kp}_qstate{i}", label_visibility="collapsed")
            with qc_col:
                q_text = st.text_area(f"Rule {i + 1}", value=item["text"],
                                      height=max(68, min(240, 34 * (len(item["text"]) // 95 + 1) + 34)),
                                      key=f"cr_{ver}_{kp}_qtext{i}", label_visibility="collapsed")
            q_rows.append((int(q_pos), i, q_state, q_text))
        new_q = st.text_area("➕ Add new rules / questions (one per line)", value="", height=100,
                             key=f"cr_{ver}_{kp}_qnew",
                             placeholder="Example: Always include the caller's budget if the caller said it.")

        c3, c4 = st.columns(2)
        with c3:
            service_kw = st.text_area(
                "Service keywords (one per line)",
                value="\n".join(camp.get("service_keywords", [])), height=200, key=f"cr_{ver}_{kp}_svc",
                help="Words a caller says when they want THIS service. Used to catch wrong numbers "
                     "(for example a rehab caller on a dumpster campaign). End a word with * to match "
                     "any ending (rehab* = rehab, rehabilitation). Start a line with regex: for a raw pattern.")
        with c4:
            qual_kw = st.text_area(
                "Qualification keywords (one per line)",
                value="\n".join(camp.get("qual_keywords", [])), height=200, key=f"cr_{ver}_{kp}_qual",
                help="Words that show the caller gave qualification information (insurance, size, budget, age...). "
                     "Same format as service keywords.")

        c5, c6 = st.columns(2)
        with c5:
            block_gov = st.checkbox(
                "Government / state insurance is NOT qualified (blocks Qualified)",
                value=bool(camp.get("block_government_insurance", False)), key=f"cr_{ver}_{kp}_gov")
        with c6:
            appt_cap = st.checkbox(
                "Qualified calls without an appointment/booking cannot get the top score",
                value=bool(camp.get("appointment_cap_enabled", True)), key=f"cr_{ver}_{kp}_appt")

        st.markdown("#### 🚫 Spam rules for this campaign")
        st.caption("Spam rules only run for campaigns where the switch below is ON. "
                   "When it is OFF, nothing is marked as spam on this campaign (local rules and AI).")
        sp = {**DEFAULT_CAMPAIGN_SPAM, **(camp.get("spam") or {})}
        sp_enabled = st.checkbox("Turn spam rules ON for this campaign", value=bool(sp["enabled"]), key=f"cr_{ver}_{kp}_sp_en")
        sp1, sp2 = st.columns(2)
        with sp1:
            sp_yelp = st.checkbox("Any mention of Yelp or Yellow Pages = spam", value=bool(sp["yelp_yellow"]), key=f"cr_{ver}_{kp}_sp_yelp")
            sp_yellow = st.checkbox("Even the single word \"yellow\" = spam (needs the Yelp / Yellow Pages rule ON)", value=bool(sp["strict_yellow_any"]), key=f"cr_{ver}_{kp}_sp_yellow")
            sp_robot = st.checkbox("Robot / automated message patterns = spam (automated message, press a key, Google listing scripts)", value=bool(sp["robot_patterns"]), key=f"cr_{ver}_{kp}_sp_robot")
            sp_solic = st.checkbox("Several different solicitation phrases in one call = spam (SEO, Google listing, advertising, warranty...)", value=bool(sp["solicitation"]), key=f"cr_{ver}_{kp}_sp_solic")
            sp_thresh = st.number_input("How many different solicitation phrases make it spam", min_value=1, max_value=9, value=int(sp.get("solicitation_threshold") or 3), step=1, key=f"cr_{ver}_{kp}_sp_thresh")
            sp_ai = st.checkbox("Also let the AI judge spam from the conversation (OFF = only your rules here decide)", value=bool(sp["ai_semantic"]), key=f"cr_{ver}_{kp}_sp_ai")
        with sp2:
            sp_phones = st.text_area("Blocked phone numbers - always spam (one per line)", value="\n".join(sp.get("blocked_phones") or []), height=110, key=f"cr_{ver}_{kp}_sp_phones",
                                     help="Any format works: 877-556-9255, (877) 556 9255, 8775569255.")
            sp_extra = st.text_area("Extra words that always mark a call as spam (one per line)", value="\n".join(sp.get("extra_terms") or []), height=110, key=f"cr_{ver}_{kp}_sp_extra",
                                    help="End a word with * to match any ending. Start a line with regex: for a raw pattern.")

        st.markdown("**Your own spam rules (one by one)**")
        st.caption("Each row is one rule: a call is spam when ANY (or ALL) of the words/phrases appear in the transcript. "
                   "Use the + at the bottom of the table to add a rule, tick a row and press Delete to remove it. "
                   "Separate words with commas. End a word with * for any ending (call*). Start a cell with regex: for a raw pattern.")
        sp_rules_frame = st.data_editor(
            _spam_rules_frame(sp.get("custom_rules")), num_rows="dynamic", hide_index=True,
            key=f"cr_{ver}_{kp}_sp_rules",
            column_config={
                "On": st.column_config.CheckboxColumn("On"),
                "Rule name": st.column_config.TextColumn("Rule name", width="medium"),
                "Words (comma separated)": st.column_config.TextColumn("Words (comma separated)", width="large"),
                "Match": st.column_config.SelectboxColumn("Match", options=["Any word", "All words"]),
            })

        st.markdown("#### 📞 Call rules for this campaign")
        mismatch_on = st.checkbox("Caller wants a different service than this campaign = Wrong Number (score under 50)",
                                  value=bool(camp.get("mismatch_rule_enabled", True)), key=f"cr_{ver}_{kp}_mismatch")
        style_override = st.text_area(
            "Summary style for this campaign (leave empty to use the global summary style)",
            value=camp.get("summary_style", ""), height=160, key=f"cr_{ver}_{kp}_style",
            help="Replaces the global summary style for this campaign only. The QC note rules above are still added after it.")

        main_topic_in = st.text_area(
            "Main topic rules for this campaign (leave empty to use the global main topic rules)",
            value=camp.get("main_topic_rules", ""), height=110, key=f"cr_{ver}_{kp}_maintopic",
            help="How the Main topic (sheet column H) must be written for this campaign, "
                 "for example: Name the service and the caller's need in 6-12 words.")

        req_in = st.text_area(
            "Campaign requirements (optional - the AI checks them; a caller who clearly breaks one is NON-QUALIFIED)",
            value=camp.get("requirements_text", ""), height=110, key=f"cr_{ver}_{kp}_reqs",
            help="Example: The caller must have a yearly income over $20,000 and no Medicare, no Medicaid and no active insurance. "
                 "Leave empty for no requirement check. Use the Score settings below (Non-qualified: highest score) to keep these calls under 50.")

        st.markdown("#### Score settings for this campaign")
        st.caption("Pre-filled with the current values. Only numbers you change are saved as this campaign's own; "
                   "the rest keep following the global Scoring tab.")
        values = _weight_inputs(cfg, ver, kp, None, only_overridable=True, camp_name=name)

        submitted = st.form_submit_button("💾 Save campaign", type="primary")

    if submitted:
        camp["name_keywords"] = _lines(name_kw)
        camp["match_priority"] = int(priority)
        camp["focus"] = focus.strip()
        q_new_items = [
            {"text": q_text_value.strip(), "on": q_state_value != "Off"}
            for _pos, _idx, q_state_value, q_text_value in sorted(q_rows, key=lambda r: (r[0], r[1]))
            if q_state_value != "Delete" and q_text_value.strip()
        ]
        q_new_items += [{"text": line, "on": True} for line in _lines(new_q)]
        camp["qc_questions"] = q_new_items
        camp["qc_note_rules"] = "\n".join(item["text"] for item in q_new_items if item["on"])
        camp["service_keywords"] = _lines(service_kw)
        camp["qual_keywords"] = _lines(qual_kw)
        camp["block_government_insurance"] = bool(block_gov)
        camp["appointment_cap_enabled"] = bool(appt_cap)
        camp["spam"] = {
            "enabled": bool(sp_enabled), "yelp_yellow": bool(sp_yelp), "strict_yellow_any": bool(sp_yellow),
            "robot_patterns": bool(sp_robot), "solicitation": bool(sp_solic),
            "solicitation_threshold": int(sp_thresh), "ai_semantic": bool(sp_ai),
            "blocked_phones": _lines(sp_phones), "extra_terms": _lines(sp_extra),
            "custom_rules": _spam_rules_from_frame(sp_rules_frame),
        }
        camp["mismatch_rule_enabled"] = bool(mismatch_on)
        camp["summary_style"] = style_override.strip()
        camp["main_topic_rules"] = main_topic_in.strip()
        camp["requirements_text"] = req_in.strip()
        camp["score_overrides"] = {
            k: int(v) for k, v in values.items() if int(v) != int(global_weights.get(k, DEFAULT_WEIGHTS[k]))
        }
        if _commit_qc_config(cfg, f"Saved campaign '{name}'"):
            st.rerun()

    b1, b2, b3 = st.columns([1, 1, 2])
    with b1:
        if st.button("📄 Duplicate", key=f"cr_dup_{ver}_{kp}"):
            new_name, n = f"{name} (copy)", 2
            while new_name.lower() in {x.lower() for x in cfg["campaigns"]}:
                new_name, n = f"{name} (copy {n})", n + 1
            cfg["campaigns"][new_name] = copy.deepcopy(camp)
            cfg["campaigns"][new_name]["match_priority"] = 100
            cfg["campaigns"][new_name]["name_keywords"] = []
            if _commit_qc_config(cfg, f"Duplicated as '{new_name}'"):
                st.session_state["cr_pending_choice"] = new_name
                st.rerun()
    with b2:
        confirm = st.checkbox("Confirm delete", key=f"cr_delconfirm_{ver}_{kp}")
    with b3:
        if st.button("🗑 Delete campaign", key=f"cr_del_{ver}_{kp}"):
            if len(cfg["campaigns"]) <= 1:
                st.error("You need at least one campaign.")
            elif not confirm:
                st.warning("Tick 'Confirm delete' first.")
            else:
                del cfg["campaigns"][name]
                if _commit_qc_config(cfg, f"Deleted campaign '{name}'"):
                    st.rerun()


def _cr_add_campaign(cfg, ver):
    names = list(cfg["campaigns"].keys())
    st.markdown("### Add a new campaign")
    with st.form(f"cr_add_{ver}"):
        new_name = st.text_input("Campaign name", placeholder="e.g. Solar Leads", key=f"cr_{ver}_new_name")
        template = st.selectbox("Start from", ["Blank template"] + names, key=f"cr_{ver}_new_tpl",
                                help="Copy an existing campaign's rules and edit them, or start blank.")
        created = st.form_submit_button("➕ Create campaign", type="primary")
    if created:
        clean = new_name.strip()
        if not clean:
            st.error("Enter a campaign name.")
        elif clean.lower() in {n.lower() for n in names}:
            st.error("A campaign with this name already exists.")
        else:
            if template == "Blank template":
                camp = _blank_campaign()
                camp["qc_note_rules"] = cfg["global"].get("default_qc_questions", _BUILTIN_DEFAULT_QC)
            else:
                camp = copy.deepcopy(cfg["campaigns"][template])
                camp["match_priority"] = 100
            camp["name_keywords"] = [clean.lower()]
            cfg["campaigns"][clean] = camp
            if _commit_qc_config(cfg, f"Created campaign '{clean}'"):
                st.session_state["cr_pending_choice"] = clean
                st.rerun()
    st.caption("After creating it, open it from the list above to set its QC note rules, keywords and scores.")


def _cr_campaigns_tab(cfg, ver):
    names = list(cfg["campaigns"].keys())
    add_label = "➕ Add new campaign"
    pending = st.session_state.pop("cr_pending_choice", None)
    if pending in names:
        st.session_state["cr_campaign_choice"] = pending
    if st.session_state.get("cr_campaign_choice") not in names + [add_label]:
        st.session_state["cr_campaign_choice"] = names[0]
    choice = st.selectbox("Campaign to edit", names + [add_label], key="cr_campaign_choice")
    if choice == add_label:
        _cr_add_campaign(cfg, ver)
    else:
        _cr_campaign_editor(cfg, choice, ver)


def _cr_simulator(cfg, ver):
    st.markdown("#### 🧪 Score simulator (uses the saved settings)")
    s1, s2, s3 = st.columns(3)
    with s1:
        sim_campaign = st.selectbox("Campaign", list(cfg["campaigns"].keys()), key=f"sim_c_{ver}")
        sim_type = st.selectbox("Call type", sorted(ALLOWED_CALL_TYPES), index=sorted(ALLOWED_CALL_TYPES).index("QUALIFIED"), key=f"sim_t_{ver}")
        sim_status = st.selectbox("Qualification status", ["QUALIFIED", "NON-QUALIFIED", "NOT CLEAR"], key=f"sim_s_{ver}")
    with s2:
        sim_service = st.checkbox("Service requested", value=True, key=f"sim_svc_{ver}")
        sim_loc = st.checkbox("Location / eligibility", value=True, key=f"sim_loc_{ver}")
        sim_qual = st.checkbox("Qualification info", value=True, key=f"sim_q_{ver}")
        sim_out = st.checkbox("Clear outcome", value=True, key=f"sim_o_{ver}")
    with s3:
        sim_two = st.checkbox("Two-way conversation", value=True, key=f"sim_two_{ver}")
        sim_appt = st.checkbox("Appointment / booking / transfer", value=False, key=f"sim_a_{ver}")
        sim_issue = st.checkbox("QC issue", value=False, key=f"sim_i_{ver}")
        sim_gov = st.checkbox("Caller has government insurance", value=False, key=f"sim_g_{ver}")
        sim_novoice = st.checkbox("No voice in recording", value=False, key=f"sim_nv_{ver}")
    analysis = {
        "call_type": sim_type, "qualification_status": sim_status, "campaign_category": sim_campaign,
        "service_requested": "service" if sim_service else "",
        "location_or_eligibility_present": sim_loc, "qualification_info_present": sim_qual,
        "clear_outcome": sim_out, "two_way_conversation": sim_two, "appointment_set": sim_appt,
        "qc_issue": "issue" if sim_issue else "", "relevant_intent": True,
        "spam_robot": sim_type == "SPAM / ROBOT", "spam_confidence": 95 if sim_type == "SPAM / ROBOT" else 0,
        "no_voice": sim_novoice, "transcript_insurance_status": "YELLOW" if sim_gov else None,
    }
    score, items = _score_breakdown(analysis)
    st.metric("Score", score)
    st.caption(", ".join(items) if items else "No points")


def _cr_scoring_tab(cfg, ver):
    st.caption("These numbers apply to every campaign unless a campaign sets its own value "
               "(Campaigns tab -> Score settings). Qualified and Non-qualified calls can score above 49; "
               "every other call type is always kept under 50.")
    with st.form(f"cr_scoring_{ver}"):
        values = _weight_inputs(cfg, ver, "global", None, only_overridable=False)
        submitted = st.form_submit_button("💾 Save scoring", type="primary")
    if submitted:
        cfg["global"]["weights"].update({k: int(v) for k, v in values.items()})
        if _commit_qc_config(cfg, "Saved scoring"):
            st.rerun()
    st.divider()
    _cr_simulator(cfg, ver)


def _cr_spam_tab(cfg, ver):
    g = cfg["global"]
    with st.form(f"cr_spam_{ver}"):
        st.info("Spam rules are now set per campaign: Campaigns tab -> pick a campaign -> Spam rules. "
                "They are ON for Rehab only until you switch them on for another campaign.")

        st.markdown("#### No voice")
        v1, v2 = st.columns(2)
        with v1:
            min_words = st.number_input("Fewer words than this = no voice", min_value=1, max_value=20, value=int(g["voice"].get("no_voice_min_words", 3)), step=1, key=f"cr_{ver}_minwords")
        with v2:
            min_secs = st.number_input("Audio shorter than this (seconds) is not transcribed", min_value=0.0, max_value=30.0, value=float(g["voice"].get("min_audio_seconds", 1.0)), step=0.5, key=f"cr_{ver}_minsecs")

        st.markdown("#### Insurance words")
        i1, i2 = st.columns(2)
        with i1:
            gov = st.text_area("Government / state insurance words (one per line)", value="\n".join(g.get("government_terms", [])), height=200, key=f"cr_{ver}_gov")
        with i2:
            priv = st.text_area("Private / commercial insurance words (one per line)", value="\n".join(g.get("private_terms", [])), height=200, key=f"cr_{ver}_priv")

        st.markdown("#### API & token limits")
        api = {**DEFAULT_API_SETTINGS, **(g.get("api") or {})}
        a1, a2, a3 = st.columns(3)
        with a1:
            api_token_limit = st.number_input("Daily token limit, all keys (0 = no check)", min_value=0, max_value=50000000, value=int(api["daily_token_limit"]), step=10000, key=f"cr_{ver}_api_limit")
            api_reserve = st.number_input("Safety reserve (%)", min_value=0, max_value=50, value=int(api["token_reserve_pct"]), step=1, key=f"cr_{ver}_api_reserve")
        with a2:
            api_max_tx = st.number_input("Longest transcript sent to AI (tokens, 0 = no cap)", min_value=0, max_value=20000, value=int(api["max_transcript_tokens"]), step=100, key=f"cr_{ver}_api_maxtx")
            api_min_words = st.number_input("Skip the AI for calls under this many words with no service words (0 = off)", min_value=0, max_value=100, value=int(api["ai_min_words"]), step=1, key=f"cr_{ver}_api_minwords")
        with a3:
            api_attempts = st.number_input("Max attempts for a failing row", min_value=1, max_value=10, value=int(api["max_retry_attempts"]), step=1, key=f"cr_{ver}_api_attempts")
            api_interval = st.number_input("Seconds between Google Sheet writes", min_value=0.0, max_value=10.0, value=float(api["sheet_write_interval"]), step=0.1, key=f"cr_{ver}_api_interval")
            api_audio_limit = st.number_input("Daily Whisper audio limit in seconds (0 = no check)", min_value=0, max_value=500000, value=int(api["daily_audio_seconds"]), step=1000, key=f"cr_{ver}_api_audio")
        api_skip_spam = st.checkbox("Finish confirmed spam calls locally (no AI tokens)", value=bool(api["skip_ai_for_spam"]), key=f"cr_{ver}_api_spam")

        st.markdown("#### Which AI to use")
        ai_providers = get_ai_providers()
        llm_options = ["Groq"] + sorted(ai_providers)
        api_llm = st.selectbox("AI for summaries and call analysis", llm_options,
                               index=llm_options.index(api["llm_provider"]) if api["llm_provider"] in llm_options else 0,
                               key=f"cr_{ver}_api_llm")
        st.caption("Transcription always uses Groq Whisper.")
        api_fallback = st.checkbox("Use Groq if the chosen AI is at its limit or gives any error", value=bool(api["fallback_to_groq"]),
                                   key=f"cr_{ver}_api_fallback",
                                   help="When the chosen AI is at its limit on every key, or returns any error, that request runs on Groq instead. "
                                        "Only counts when the chosen AI is not Groq.")
        st.caption("Only names are shown. Keys stay in Streamlit secrets and are never displayed. "
                   "The daily token limit above counts Groq only.")
        with st.expander("➕ How to add another AI (Streamlit secrets)"):
            st.code(AI_PROVIDERS_SECRETS_EXAMPLE, language="toml")
            st.caption("Add the block to your Streamlit secrets, add a line  openai  to requirements.txt (once), "
                       "reboot the app, then pick the new name above and press Save.")

        st.markdown("#### Summary style (all campaigns)")
        style = st.text_area("Summary style rules", value=g.get("summary_style_rules", ""), height=320, key=f"cr_{ver}_style",
                             help="Short-summary rules used for every campaign. Each campaign's own QC note rules are added after these.")
        default_qc = st.text_area("QC note rules for campaigns with no rules of their own", value=g.get("default_qc_questions", ""), height=200, key=f"cr_{ver}_defqc")
        st.markdown('#### Who ended the call (sheet column J "Hangup By")')
        hang = {**DEFAULT_HANGUP_SETTINGS, **(g.get("hangup") or {})}
        hang_on = st.checkbox('Add "who ended the call" to the end of every summary (read from column J, uses no AI tokens)',
                              value=bool(hang["enabled"]), key=f"cr_{ver}_hang_on")
        hg1, hg2 = st.columns(2)
        with hg1:
            hang_caller = st.text_input("Sentence when the caller hung up", value=hang["caller_sentence"], key=f"cr_{ver}_hang_caller")
        with hg2:
            hang_agent = st.text_input("Sentence when the agent hung up", value=hang["agent_sentence"], key=f"cr_{ver}_hang_agent")
        roles_on = st.checkbox("Summary AI works out who is the caller and who is the agent from the conversation (same AI call, a few extra tokens)",
                               value=bool(g.get("speaker_roles", True)), key=f"cr_{ver}_roles_on")
        banned_in = st.text_area("Never write these in any summary (one phrase per line)",
                                 value="\n".join(g.get("banned_summary_phrases") or []), height=90,
                                 key=f"cr_{ver}_banned_phrases",
                                 help="Any summary sentence containing one of these phrases is removed. Applies to every campaign.")
        st.markdown("#### Summary length by call duration (sheet column F)")
        sl_saved = {**DEFAULT_SUMMARY_LENGTH, **(g.get("summary_length") or {})}
        sl_on = st.checkbox("Make the summary longer for longer calls", value=bool(sl_saved["enabled"]), key=f"cr_{ver}_sl_on")
        st.caption("Each row: calls up to this many seconds get this many sentences. Use 0 seconds on the last row for "
                   "everything longer. Add or delete rows with the table controls.")
        import pandas as _pd
        sl_frame = st.data_editor(
            _pd.DataFrame(sl_saved["tiers"], columns=["upto_sec", "min_sentences", "max_sentences"]).rename(columns={
                "upto_sec": "Up to (seconds, 0 = longer)", "min_sentences": "Min sentences", "max_sentences": "Max sentences"}),
            num_rows="dynamic", hide_index=True, key=f"cr_{ver}_sl_tiers")
        sl_rule_text = st.text_area(
            "Length instruction sent to the AI", value=sl_saved.get("rule_text") or DEFAULT_LENGTH_RULE_TEXT, height=130,
            key=f"cr_{ver}_sl_rule_text",
            help="Wording of the length rule. {duration}, {sentences} and {words} are filled in for each call. "
                 "Clear the box and save to go back to the default wording.")
        if "{sentences}" not in sl_rule_text:
            st.warning("This box has no {sentences} placeholder, so the app adds the sentence count automatically. "
                       "Clear the box and save to go back to the default wording.")
        plain_on = st.checkbox("Write summaries in plain, simple English", value=bool(g.get("plain_english", True)),
                               key=f"cr_{ver}_plain_on")
        main_topic_global = st.text_area(
            "Main topic rules (all campaigns)", value=g.get("main_topic_rules", ""), height=110,
            key=f"cr_{ver}_maintopic_global",
            help="How the Main topic (sheet column H) must be written. Leave empty to keep the main_topic line in the summary style above. "
                 "A campaign's own main topic rules win over this.")
        submitted = st.form_submit_button("💾 Save", type="primary")
    if submitted:
        g["voice"].update({"no_voice_min_words": int(min_words), "min_audio_seconds": float(min_secs)})
        g["api"] = {
            "daily_token_limit": int(api_token_limit), "token_reserve_pct": int(api_reserve),
            "max_transcript_tokens": int(api_max_tx), "ai_min_words": int(api_min_words),
            "skip_ai_for_spam": bool(api_skip_spam), "max_retry_attempts": int(api_attempts),
            "sheet_write_interval": float(api_interval),
            "llm_provider": api_llm, "stt_provider": "Groq", "fallback_to_groq": bool(api_fallback),
            "daily_audio_seconds": int(api_audio_limit),
        }
        g["government_terms"] = _lines(gov)
        g["private_terms"] = _lines(priv)
        g["summary_style_rules"] = style.strip() or _BUILTIN_SUMMARY_STYLE
        g["default_qc_questions"] = default_qc.strip() or _BUILTIN_DEFAULT_QC
        g["main_topic_rules"] = main_topic_global.strip()
        g["speaker_roles"] = bool(roles_on)
        g["plain_english"] = bool(plain_on)
        _tiers = []
        for _rec in sl_frame.to_dict("records"):
            try:
                _upto = int(_rec.get("Up to (seconds, 0 = longer)") or 0)
                _hi = int(_rec.get("Max sentences"))
                _lo = int(_rec.get("Min sentences") or _hi)
            except (TypeError, ValueError):
                continue
            if _hi >= 1:
                _tiers.append({"upto_sec": max(0, _upto), "min_sentences": max(1, min(_lo, _hi)), "max_sentences": _hi})
        g["summary_length"] = {"enabled": bool(sl_on), "tiers": _tiers or DEFAULT_SUMMARY_LENGTH["tiers"],
                               "rule_text": sl_rule_text.strip() if sl_rule_text.strip() != DEFAULT_LENGTH_RULE_TEXT else ""}
        g["banned_summary_phrases"] = _lines(banned_in)
        g["hangup"] = {
            "enabled": bool(hang_on),
            "caller_sentence": hang_caller.strip() or DEFAULT_HANGUP_SETTINGS["caller_sentence"],
            "agent_sentence": hang_agent.strip() or DEFAULT_HANGUP_SETTINGS["agent_sentence"],
        }
        if _commit_qc_config(cfg, "Saved spam / voice / insurance settings"):
            st.rerun()

    st.markdown("#### Today's token counter")
    usage_status = get_token_budget_status()
    st.caption(f"Counted today (UTC): {usage_status['used']:,} tokens · {usage_status['calls']} AI calls · "
               f"{usage_status['cached']:,} cached tokens (cached tokens do not count toward Groq limits).")
    if st.button("🔄 Reset today's token counter", key=f"cr_reset_usage_{ver}"):
        reset_usage_today()
        _flash("success", "Today's token counter was reset.")
        st.rerun()


def _cr_backup_tab(cfg, ver):
    st.markdown("#### Download / import")
    st.download_button("⬇️ Download settings (JSON)", data=json.dumps(cfg, indent=2, ensure_ascii=False),
                       file_name="qc_config.json", mime="application/json", key=f"cr_dl_{ver}")
    uploaded = st.file_uploader("Import settings from a JSON file", type=["json"], key=f"cr_up_{ver}")
    if uploaded is not None and st.button("Import this file", key=f"cr_import_{ver}"):
        try:
            imported = _merge_config(json.loads(uploaded.getvalue().decode("utf-8")), _default_qc_config())
        except Exception as exc:
            st.error(f"Could not read the file: {exc}")
        else:
            if _commit_qc_config(imported, "Imported settings"):
                st.rerun()

    st.markdown("#### Undo / restore")
    r1, r2 = st.columns(2)
    with r1:
        if st.button("↩️ Restore previous version", key=f"cr_prev_{ver}"):
            if QC_CONFIG_PREVIOUS_PATH.exists():
                try:
                    previous = _merge_config(json.loads(QC_CONFIG_PREVIOUS_PATH.read_text(encoding="utf-8")), _default_qc_config())
                except Exception as exc:
                    st.error(f"Previous version unreadable: {exc}")
                else:
                    if _commit_qc_config(previous, "Restored previous version"):
                        st.rerun()
            else:
                st.info("No previous version saved yet.")
    with r2:
        if st.button("☁️ Restore from Google Sheet backup", key=f"cr_sheet_{ver}"):
            data = _load_qc_config_from_sheet()
            if not data:
                st.error("No backup found in the Google Sheet (or the sheet is not reachable).")
            elif _commit_qc_config(_merge_config(data, _default_qc_config()), "Restored from Google Sheet"):
                st.rerun()

    st.markdown("#### Reset")
    confirm = st.checkbox("I understand this replaces ALL campaigns and settings with the built-in defaults", key=f"cr_reset_ok_{ver}")
    if st.button("⚠️ Reset everything to built-in defaults", key=f"cr_reset_{ver}"):
        if not confirm:
            st.warning("Tick the confirmation first.")
        elif _commit_qc_config(_default_qc_config(), "Reset to built-in defaults"):
            st.rerun()


def render_campaign_rules_page(current_user):
    if not current_user.get("is_admin"):
        st.error("Access denied. Admin permissions required.")
        st.stop()

    render_html("""
        <div class="page-title">
            Campaign Rules &amp; Scoring
            <span class="online" style="background: rgba(37,99,235,0.12); border-color: rgba(37,99,235,0.25); color: #2563eb;">● Editable</span>
        </div>
        <p class="subtitle">
            Edit each campaign's QC note rules, keywords and scores, add new campaigns, and tune spam and voice settings.
            Saved changes apply to the next call processed.
        </p>
    """)

    flash = st.session_state.pop("cr_flash", None)
    if flash:
        getattr(st, flash[0])(flash[1])

    cfg = copy.deepcopy(QC_CONFIG)
    updated_at = cfg["meta"].get("updated_at") or ""
    ver = re.sub(r"\W+", "", updated_at) or "0"
    st.caption(
        f"Last saved: {updated_at or 'never (using built-in defaults)'}"
        + (f" by {cfg['meta'].get('updated_by')}" if cfg["meta"].get("updated_by") else "")
    )

    tabs = st.tabs(["📋 Campaigns", "🎯 Scoring", "🚫 Spam, Voice & Insurance", "💾 Backup & Reset"])
    with tabs[0]:
        _cr_campaigns_tab(cfg, ver)
    with tabs[1]:
        _cr_scoring_tab(cfg, ver)
    with tabs[2]:
        _cr_spam_tab(cfg, ver)
    with tabs[3]:
        _cr_backup_tab(cfg, ver)


# ============================================================
# SHEET SYNC WITH LIVE PROGRESS
# While a row is being worked on, its output cells show an icon:
#   ⏳ waiting   🔄 working now   (final value = done)   ⚠️ error
# The app shows the same state live (which column is being filled right now).
# ============================================================

PROCESSING_STALE_MINUTES = 10          # a 🔄/⏳ marker older than this is treated as a crashed run
_PROGRESS_ICONS = ("⏳", "🔄")
_SYNC_ICONS = {"waiting": "⏳", "working": "🔄", "done": "✅", "error": "⚠️"}
_SYNC_COLUMN_LABELS = [("G", "Summary"), ("H", "Main topic"), ("K", "QC report"), ("L", "Score")]


def _progress_stamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _is_progress_marker(text):
    return str(text or "").strip().startswith(_PROGRESS_ICONS)


def _progress_marker_age_minutes(text):
    """Minutes since a '... since YYYY-MM-DD HH:MM:SS' marker was written (None if unreadable)."""
    match = re.search(r"since (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", str(text or ""))
    if not match:
        return None
    try:
        started = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return (datetime.now() - started).total_seconds() / 60.0


def _row_work_state(recording_url, existing_summary, existing_main_topic):
    """Process rows missing either output; skip only after Summary and Main topic are both filled."""
    if not recording_url or not recording_url.startswith("http"):
        return "skip"
    if _is_progress_marker(existing_main_topic):
        age = _progress_marker_age_minutes(existing_main_topic)
        if age is not None and age < PROCESSING_STALE_MINUTES:
            return "busy"
        return "process"      # stale or unreadable marker: the earlier run died, do it again
    if _is_progress_marker(existing_summary):
        age = _progress_marker_age_minutes(existing_summary)
        if age is not None and age < PROCESSING_STALE_MINUTES:
            return "busy"
        return "process"
    if not existing_summary or not existing_main_topic:
        return "process"
    return "skip"


_LAST_SHEET_WRITE = [0.0]


def _is_retryable_sheet_error(exc):
    status = getattr(getattr(exc, "response", None), "status_code", None)
    text = str(exc).lower()
    return status in (429, 500, 502, 503) or any(
        k in text for k in ("429", "quota exceeded", "ratelimitexceeded", "rate limit", "[503]", "[500]", "timed out")
    )


def _sheet_write(fn, *args, **kwargs):
    """Google Sheets call with a minimum gap between writes (stays under 60 writes/min) and
    automatic back-off + retry on 429/5xx errors."""
    interval = float(get_api_settings().get("sheet_write_interval") or 0)
    delays = [3, 6, 12, 24]
    for attempt in range(len(delays) + 1):
        wait = interval - (time.time() - _LAST_SHEET_WRITE[0])
        if wait > 0:
            time.sleep(wait)
        try:
            result = fn(*args, **kwargs)
            _LAST_SHEET_WRITE[0] = time.time()
            return result
        except Exception as exc:
            _LAST_SHEET_WRITE[0] = time.time()
            if attempt < len(delays) and _is_retryable_sheet_error(exc):
                time.sleep(delays[attempt])
                continue
            raise


def _write_row_cells(worksheet, row_number, g, h, k, l):
    """Write G:H and K:L of one row in a single API call (H = done flag, so it is written with the rest)."""
    _sheet_write(
        worksheet.batch_update,
        [
            {"range": f"G{row_number}:H{row_number}", "values": [[g, h]]},
            {"range": f"K{row_number}:L{row_number}", "values": [[k, l]]},
        ],
        value_input_option="RAW",
    )


def _norm_alnum(text):
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _insurance_name_spans(text, names, transcript=""):
    """(start, end) of each insurance name the caller said they have, found inside the summary text.
    A name counts only if it really appears in the summary AND in the transcript (so a made-up name is never bolded)."""
    if not text or not isinstance(names, (list, tuple)):
        return []
    transcript_norm = _norm_alnum(transcript)
    spans = []
    for name in names:
        name = " ".join(str(name or "").split())
        if len(name) < 3 or len(name) > 60 or name.lower() in {"insurance", "health insurance", "private insurance"}:
            continue
        if transcript_norm and _norm_alnum(name) not in transcript_norm:
            continue
        pattern = r"(?<![A-Za-z0-9])" + r"\s+".join(re.escape(w) for w in name.split()) + r"(?![A-Za-z0-9])"
        spans += [list(m.span()) for m in re.finditer(pattern, text, re.IGNORECASE)]
    spans.sort()
    merged = []
    for a_, b_ in spans:
        if merged and a_ <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b_)
        elif merged and not text[merged[-1][1]:a_].strip():
            merged[-1][1] = b_
        else:
            merged.append([a_, b_])
    return merged


def _bold_insurance_in_summary(worksheet, row_number, text, names=None, transcript=""):
    """Makes ONLY the insurance names the caller said they have bold inside the Summary cell (column G).
    Never stops the row if it fails."""
    try:
        spans = _insurance_name_spans(text, names, transcript)
        if not spans:
            return

        def u16(i):                      # Google Sheets counts characters in UTF-16 units
            return len(text[:i].encode("utf-16-le")) // 2

        marks = {0: {"bold": False}}
        for a_, b_ in spans:
            marks[u16(a_)] = {"bold": True}
            if b_ < len(text):
                marks[u16(b_)] = {"bold": False}
        runs = [{"startIndex": k, "format": v} for k, v in sorted(marks.items())]
        body = {"requests": [{"updateCells": {
            "rows": [{"values": [{"userEnteredValue": {"stringValue": text}, "textFormatRuns": runs}]}],
            "fields": "userEnteredValue,textFormatRuns",
            "start": {"sheetId": worksheet.id, "rowIndex": row_number - 1, "columnIndex": 6},
        }}]}
        _sheet_write(worksheet.spreadsheet.batch_update, body)
    except Exception as exc:
        print(f"Could not bold the insurance name in row {row_number} ({type(exc).__name__})")


def make_sync_progress_callback(container):
    """Live progress panel for the app. Returns a callback for sync_google_sheet_batch()."""
    with container:
        bar_slot = st.empty()
        panel_slot = st.empty()
    log = []

    def chips(columns):
        html_out = ""
        for col, label in _SYNC_COLUMN_LABELS:
            state = columns.get(col, "waiting")
            emphasis = "font-weight:600;border-color:var(--blue-accent);" if state == "working" else ""
            html_out += (
                "<span style=\"display:inline-block;margin:2px 6px 2px 0;padding:4px 10px;border-radius:999px;"
                "border:1px solid var(--border);background:var(--panel);color:var(--text);font-size:13px;"
                f"{emphasis}\">{_SYNC_ICONS.get(state, '⏳')} Column {col} · {label}</span>"
            )
        return html_out

    def draw(title, subtitle, columns):
        log_html = "".join(
            f"<div style=\"color:var(--muted);font-size:12.5px;\">{html.escape(line)}</div>" for line in log[-6:]
        )
        panel_slot.markdown(
            "<div style=\"border:1px solid var(--border);border-radius:12px;padding:14px 16px;"
            "background:var(--card-bg);margin-bottom:10px;\">"
            f"<div style=\"font-weight:600;color:var(--text);\">{html.escape(title)}</div>"
            f"<div style=\"color:var(--muted);margin:4px 0 8px;\">{html.escape(subtitle)}</div>"
            f"<div>{chips(columns)}</div>{log_html}</div>",
            unsafe_allow_html=True,
        )

    def set_bar(fraction, text):
        try:
            bar_slot.progress(max(0.0, min(1.0, fraction)), text=text)
        except TypeError:
            bar_slot.progress(max(0.0, min(1.0, fraction)))

    def callback(event):
        kind = event.get("event")
        total = int(event.get("total") or 0)
        position = int(event.get("position") or 0)

        if kind == "start":
            if total == 0:
                bar_slot.empty()
                draw("Nothing to process", "No new recordings were found in the sheet.", {})
            else:
                set_bar(0.0, f"0 of {total} rows done")
                draw("Starting", f"{total} row(s) waiting to be processed.", {})
        elif kind == "row":
            set_bar((position - 1) / max(total, 1), f"Row {position} of {total} (sheet row {event.get('row')})")
            draw(
                f"Sheet row {event.get('row')} · {event.get('campaign', '')}",
                event.get("label", "Working..."),
                event.get("columns", {}),
            )
        elif kind == "row_done":
            log.append(f"Row {event.get('row')}: {event.get('call_type')} · score {event.get('score')}")
            set_bar(position / max(total, 1), f"{position} of {total} rows done")
            draw(f"Row {event.get('row')} finished", f"{event.get('call_type')} · score {event.get('score')}",
                 event.get("columns", {}))
        elif kind == "row_error":
            log.append(f"Row {event.get('row')}: error - {str(event.get('message', ''))[:90]}")
            set_bar(position / max(total, 1), f"{position} of {total} rows done")
            draw(f"Row {event.get('row')} failed", str(event.get("message", ""))[:160], event.get("columns", {}))
        elif kind == "limit":
            log.append(f"Stopped: {str(event.get('message', ''))[:110]}")
            draw("Stopped - limit reached", str(event.get("message", ""))[:220], {})
        elif kind == "finished":
            if total:
                set_bar(1.0, f"Finished: {event.get('processed', 0)} of {total} rows processed")
            all_done = {col: "done" for col, _ in _SYNC_COLUMN_LABELS} if event.get("processed") else {}
            draw("Finished", event.get("message", ""), all_done)

    return callback


def sync_google_sheet_batch(default_campaign_name="", progress_callback=None):
    """Process Ringba recordings from the shared Google Sheet.

    Sheet layout:
    D = Campaign
    G = Long AI Summary
    H = Main Topic / processing flag
    I = Recording URL
    J = Existing carrier / VOIP data (untouched)
    K = AI QC Report
    L = Numeric quality score

    While a row is being worked on, G/H/K/L show progress icons (see _SYNC_ICONS).
    H is written LAST with the real topic, so a row only counts as finished when it is complete.

    Saves API calls and tokens:
    - rows already done are skipped with no API call; durations are formatted in ONE batch call
    - no-voice, spam and very short calls are finished locally (no AI tokens)
    - progress icons are only written for rows that really take time
    - a failing row is retried only up to 'max_retry_attempts' times, then parked
    - when a Groq limit or the daily token budget is hit, the run stops cleanly (no error rows)
    """
    def emit(**kwargs):
        if progress_callback:
            try:
                progress_callback(kwargs)
            except Exception:
                pass      # a display problem must never stop the processing

    try:
        gc = get_google_client()
        sheet = gc.open("Ringba to Sheet QC")
        worksheet = sheet.worksheet("Sheet1")

        rows = _sheet_write(worksheet.get_all_values)
        max_attempts = max(1, int(get_api_settings().get("max_retry_attempts") or 3))
        processed_count = 0
        busy_count = 0
        position = 0
        stop_message = ""

        # Keep the existing duration formatting behavior, but in ONE batch call.
        duration_updates = []
        for index, row in enumerate(rows[1:], start=2):
            raw_duration = row[5].strip() if len(row) > 5 else ""
            if raw_duration and ":" not in raw_duration and "[" not in raw_duration:
                try:
                    duration_updates.append({"range": f"F{index}", "values": [[format_seconds_to_hms(raw_duration)]]})
                except Exception:
                    pass
        for start in range(0, len(duration_updates), 200):
            try:
                _sheet_write(worksheet.batch_update, duration_updates[start:start + 200],
                             value_input_option="USER_ENTERED")
            except Exception:
                pass

        total_pending = sum(
            1 for row in rows[1:]
            if _row_work_state(
                row[8].strip() if len(row) > 8 else "",
                row[6].strip() if len(row) > 6 else "",
                row[7].strip() if len(row) > 7 else "",
            ) == "process"
        )
        emit(event="start", total=total_pending)

        for index, row in enumerate(rows[1:], start=2):
            raw_campaign = row[3].strip() if len(row) > 3 else ""
            existing_g = row[6].strip() if len(row) > 6 else ""
            existing_main_topic = row[7].strip() if len(row) > 7 else ""
            recording_url = row[8].strip() if len(row) > 8 else ""
            hangup_by = row[9].strip() if len(row) > 9 else ""   # column J = "Hangup By"
            duration_text = row[5].strip() if len(row) > 5 else ""   # column F = call duration

            # Trigger: recording exists + Summary or Main topic is missing (or progress is stale).
            work_state = _row_work_state(recording_url, existing_g, existing_main_topic)
            if work_state == "busy":
                busy_count += 1
                continue
            if work_state != "process":
                continue

            previous_attempts = 0
            attempt_match = re.search(r"attempt (\d+)/", existing_g)
            if attempt_match:
                previous_attempts = int(attempt_match.group(1))

            position += 1
            marker = f"🔄 Processing since {_progress_stamp()}"
            campaign_to_use = "General Customer Inquiry"
            marker_written = False
            row_finished = False

            try:
                campaign_to_use = get_campaign_category(raw_campaign) if raw_campaign else default_campaign_name
                if not campaign_to_use:
                    campaign_to_use = "General Customer Inquiry"

                # ---- Step 1: download + transcribe ----
                emit(event="row", row=index, position=position, total=total_pending, campaign=campaign_to_use,
                     label="Downloading the recording",
                     columns={"G": "working", "H": "working", "K": "waiting", "L": "waiting"})
                load_audio_url(recording_url)

                # Very short audio is not sent to Whisper: it becomes "No Voice" (score 30).
                timeline_data, raw_text_segments = [], []
                labeled_transcript = ""
                if (st.session_state.get("duration_sec") or 0) >= MIN_AUDIO_SECONDS_FOR_TRANSCRIPTION:
                    emit(event="row", row=index, position=position, total=total_pending, campaign=campaign_to_use,
                         label="Transcribing the audio",
                         columns={"G": "working", "H": "working", "K": "waiting", "L": "waiting"})
                    _write_row_cells(worksheet, index, "🔄 Transcribing audio…", marker, "⏳ Waiting", "⏳")
                    marker_written = True
                    try:
                        dual = transcribe_dual_channel(st.session_state.file_path)
                        if dual:
                            timeline_data, raw_text_segments, labeled_transcript = dual
                        else:
                            timeline_data, raw_text_segments = transcribe_groq_whisper(st.session_state.file_path)
                    except GroqLimitReached:
                        raise
                    except Exception as whisper_exc:
                        if not _is_short_audio_error(whisper_exc):
                            raise
                full_transcript_str = " ".join(raw_text_segments).strip()

                # ---- Step 2: AI summary + analysis (skipped for no-voice / spam / very short calls) ----
                mode, _info = plan_call_analysis(full_transcript_str, campaign_to_use)
                if mode == "ai":
                    emit(event="row", row=index, position=position, total=total_pending, campaign=campaign_to_use,
                         label="Writing the summary and checking the call",
                         columns={"G": "working", "H": "working", "K": "working", "L": "waiting"})
                    if marker_written:
                        _write_row_cells(worksheet, index, "🔄 Writing summary…", marker, "🔄 Checking call…", "⏳")
                else:
                    emit(event="row", row=index, position=position, total=total_pending, campaign=campaign_to_use,
                         label=f"Finishing locally ({mode.replace('_', ' ')}, no AI tokens used)",
                         columns={"G": "working", "H": "working", "K": "working", "L": "working"})

                set_call_campaign(raw_campaign)
                set_call_duration(_duration_text_to_seconds(duration_text) or st.session_state.get("duration_sec"))
                analysis = generate_call_analysis_groq(
                    full_transcript_str,
                    campaign_to_use,
                    timeline_data=timeline_data,
                    labeled_transcript=labeled_transcript,
                )
                analysis["campaign_category"] = campaign_to_use

                main_topic = analysis["main_topic"]
                detailed_summary = analysis["long_summary"] if analysis.get("no_voice") else add_hangup_to_summary(analysis["long_summary"], hangup_by)
                score = calculate_call_quality_score(analysis)
                analysis["quality_score"] = score
                qc_report = build_qc_report(analysis)

                # ---- Step 3: save everything (H = main topic is the "done" flag) ----
                emit(event="row", row=index, position=position, total=total_pending, campaign=campaign_to_use,
                     label="Saving results to the sheet",
                     columns={"G": "working", "H": "working", "K": "working", "L": "working"})
                _write_row_cells(worksheet, index, detailed_summary, main_topic, qc_report, score)

                apply_row_score_color(
                    worksheet,
                    index,
                    score,
                    analysis,
                )
                _bold_insurance_in_summary(worksheet, index, detailed_summary, analysis.get("insurance_bold"), full_transcript_str)

                row_finished = True
                processed_count += 1
                emit(event="row_done", row=index, position=position, total=total_pending, campaign=campaign_to_use,
                     call_type=analysis.get("call_type", ""), score=score,
                     columns={"G": "done", "H": "done", "K": "done", "L": "done"})
                time.sleep(0.3)

            except GroqLimitReached as limit_exc:
                # Quota / budget used up: stop cleanly. The row is NOT marked as an error
                # (the finally block removes the progress icons so it is picked up next time).
                stop_message = str(limit_exc)
                emit(event="limit", row=index, position=position, total=total_pending, message=stop_message)
                break

            except Exception as e:
                row_finished = True      # handled here
                attempts = previous_attempts + 1
                error_text = f"⚠️ Processing error (attempt {attempts}/{max_attempts}): {str(e)}"
                # H stays empty so the row is retried, until it has failed 'max_attempts' times.
                h_value = ""
                if attempts >= max_attempts:
                    h_value = f"⚠️ Failed after {attempts} attempts - clear this cell to retry"
                try:
                    _write_row_cells(worksheet, index, error_text, h_value, error_text, "")
                except Exception:
                    pass
                emit(event="row_error", row=index, position=position, total=total_pending,
                     campaign=campaign_to_use, message=str(e),
                     columns={"G": "error", "H": "error", "K": "error", "L": "error"})
            finally:
                _delete_downloaded_audio()
                # If the run was stopped half-way (limit reached, or the page reran), remove the
                # progress icons so the row is picked up again on the next sync.
                if not row_finished and marker_written:
                    try:
                        _write_row_cells(worksheet, index, "", "", "", "")
                    except Exception:
                        pass

        status = get_token_budget_status()
        usage_note = f" Tokens used today: {status['used']:,}" + (f" of {status['limit']:,}." if status["limit"] > 0 else ".")
        if stop_message:
            message = f"Stopped early: {stop_message} Processed {processed_count} recording(s) first.{usage_note}"
            emit(event="finished", total=total_pending, processed=processed_count, message=message)
            return False, message

        message = f"Successfully processed {processed_count} new recordings!" + usage_note
        if busy_count:
            message += f" {busy_count} row(s) are being processed by another run and were skipped."
        emit(event="finished", total=total_pending, processed=processed_count, message=message)
        return True, message
    except Exception as e:
        return False, f"Google Sheets error: {str(e)}"


# ============================================================
# THEME DYNAMIC INJECTION
# ============================================================

if st.session_state.theme_mode == "light":
    theme_vars = """
        --bg: #f8fafc;
        --panel: #ffffff;
        --border: #cbd5e1;
        --text: #0f172a;
        --title-color: #0f172a;
        --muted: #475569;
        --sidebar-bg: #ffffff;
        --card-bg: #ffffff;
        --input-bg: #f1f5f9;
        --btn-bg: #e2e8f0;
        --stamp-bg: #eff6ff;
        --stamp-text: #1d4ed8;
        --blue-accent: #2563eb;
        --card-shadow: 0 4px 12px rgba(0, 0, 0, 0.05);
    """
else:
    theme_vars = """
        --bg: #0b111e;
        --panel: #111a2e;
        --border: #1a2942;
        --text: #e2e8f0;
        --title-color: #ffffff;
        --muted: #64748b;
        --sidebar-bg: #080d1a;
        --card-bg: #101828;
        --input-bg: #090e17;
        --btn-bg: #172439;
        --stamp-bg: #132440;
        --stamp-text: #3b82f6;
        --blue-accent: #2563eb;
        --card-shadow: 0 10px 30px rgba(0, 0, 0, 0.3);
    """

render_html(f"""
<style>
:root {{
    {theme_vars}
    --blue: #3b82f6;
    --green: #10b981;
    --radius: 8px;
}}
header[data-testid="stHeader"] {{ background: transparent !important; }}
.stApp {{ background: var(--bg) !important; color: var(--text) !important; }}
.block-container {{ max-width: 1700px; padding-top: 18px; padding-bottom: 20px; }}
section[data-testid="stSidebar"] {{ background: var(--sidebar-bg) !important; border-right: 1px solid var(--border) !important; }}
section[data-testid="stSidebar"] > div {{ padding-top: 14px; }}
div[data-testid="stRadio"] label {{ color: var(--text) !important; font-weight: 800 !important; font-size: 13px !important; }}
.brand {{ display: flex; align-items: center; gap: 10px; font-weight: 900; letter-spacing: .05em; color: var(--text); font-size: 16px; padding: 0px 4px 18px; }}
.brand-mark {{ width: 24px; height: 24px; border-radius: 6px; background: linear-gradient(135deg, #2563eb, #1d4ed8); display: grid; place-items: center; box-shadow: 0 2px 8px rgba(37,99,235,0.4); }}
.sidebar-divider {{ height: 1px; background: var(--border); margin: 12px 0; }}
.sidebar-nav {{ color: var(--text); font-size: 13px; padding: 9px 12px; border-radius: 6px; margin-bottom: 3px; font-weight: 700 !important; cursor: pointer; }}
.sidebar-nav.active {{ background: rgba(37,99,235,0.12); color: #2563eb; font-weight: 800 !important; border-left: 3px solid #2563eb; }}
.sidebar-label {{ font-size: 11px; font-weight: 800 !important; color: var(--muted); margin: 10px 4px 6px; text-transform: uppercase; letter-spacing: .05em; }}
.sidebar-user {{ margin-top: 15px; padding-top: 12px; border-top: 1px solid var(--border); display: flex; align-items: center; gap: 10px; color: var(--text); font-size: 13px; font-weight: 700 !important; }}
.avatar {{ width: 30px; height: 30px; border-radius: 50%; display: grid; place-items: center; background: var(--input-bg); color: var(--muted); font-weight: 800; font-size: 11px; border: 1px solid var(--border); }}
.page-title {{ display: flex; align-items: center; gap: 10px; margin: 4px 0 2px 0; font-size: 26px; color: var(--title-color); font-weight: 800; }}
.online {{ font-size: 11px; color: #10b981; background: rgba(16,185,129,0.12); border: 1px solid rgba(16,185,129,0.25); padding: 2px 8px; border-radius: 999px; font-weight: 600; }}
.subtitle {{ color: var(--muted); font-size: 13px; margin: 0 0 16px 0; }}
.dopp-card {{ background: var(--card-bg); border: 1px solid var(--border); border-radius: var(--radius); box-shadow: var(--card-shadow); overflow: hidden; }}
.card-title {{ display: flex; align-items: center; gap: 8px; font-size: 14px; font-weight: 700; color: var(--title-color); }}
.card-dot {{ width: 8px; height: 8px; border-radius: 50%; background: #2563eb; }}
div[data-baseweb="select"] > div {{ background-color: var(--card-bg) !important; color: var(--text) !important; border-color: var(--border) !important; font-weight: 700 !important; }}
div.stButton > button {{ background: var(--btn-bg) !important; color: var(--text) !important; border: 1px solid var(--border) !important; border-radius: 6px; font-size: 13px; font-weight: 600; min-height: 38px; height: 38px; }}
div.stButton > button[kind="primary"] {{ background: #2563eb !important; color: #ffffff !important; border: none !important; font-weight: 700 !important; }}
.stTextInput input {{ background: var(--card-bg) !important; border: 1px solid var(--border) !important; color: var(--text) !important; border-radius: 6px !important; font-size: 13px !important; }}
.meta-grid {{ display: grid; grid-template-columns: 1fr 1fr 1fr 1fr; gap: 8px; padding: 10px; }}
.meta-item {{ background: var(--input-bg); border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px; }}
.meta-key {{ color: var(--muted); font-size: 10px; text-transform: uppercase; font-weight: 600; }}
.meta-value {{ color: var(--title-color); font-size: 12px; margin-top: 3px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
.status-box {{ margin-top: 8px; padding: 8px 12px; border-radius: 6px; background: rgba(16,185,129,0.1); border: 1px solid rgba(16,185,129,0.3); color: #059669; font-size: 12px; display: flex; align-items: center; gap: 8px; font-weight: 700; }}
.summary-card {{ background: var(--card-bg); border: 1px solid var(--border); border-radius: var(--radius); padding: 16px; box-shadow: var(--card-shadow); min-height: 130px; }}
.summary-icon {{ width: 28px; height: 28px; border-radius: 6px; background: rgba(37,99,235,0.15); color: #2563eb; display: grid; place-items: center; margin-bottom: 8px; font-size: 14px; }}
.summary-title {{ margin: 0; font-size: 15px; font-weight: 700; color: var(--title-color); }}
.topic-text {{ margin: 10px 0 0; color: var(--text); font-size: 14px; font-weight: 600; line-height: 1.5; }}
.summary-text {{ margin: 10px 0 0; color: var(--text); font-size: 13px; line-height: 1.6; }}
.transcript-container {{ background: var(--card-bg); border: 1px solid var(--border); border-radius: var(--radius); box-shadow: var(--card-shadow); overflow: hidden; }}
.transcript-header {{ padding: 14px 16px; border-bottom: 1px solid var(--border); }}
.transcript-scroll {{ max-height: 560px; overflow-y: auto; padding: 6px 12px; }}
.transcript-line {{ display: grid; grid-template-columns: 85px 65px minmax(0,1fr); gap: 10px; padding: 12px 0; border-bottom: 1px solid var(--border); align-items: start; }}
.transcript-stamp {{ display: inline-flex; justify-content: center; background: var(--stamp-bg); color: var(--stamp-text); border-radius: 4px; padding: 3px 6px; font-size: 11px; font-weight: 700; }}
.transcript-speaker {{ font-size: 12px; color: var(--muted); padding-top: 2px; font-weight: 600; }}
.transcript-text {{ font-size: 13px; line-height: 1.5; color: var(--text); }}
</style>
""")


# ============================================================
# AUTHENTICATION SCREEN (LOGIN / SIGN UP / FORGOT PASSWORD)
# ============================================================

ensure_users_restored()

if not st.session_state.logged_in_user:
    st.markdown("## Welcome to **Aunty Next DOOR**")
    st.markdown("Please log in, create a public account, or reset your password.")

    if not users_exist():
        st.subheader("First-time setup: create the administrator account")
        st.caption("No users exist yet. The account you create here becomes the administrator.")
        setup_name = st.text_input("Full Name", key="setup_name")
        setup_email = st.text_input("Email Address", key="setup_email")
        setup_pass = st.text_input(f"Password (at least {MIN_PASSWORD_LENGTH} characters)", type="password", key="setup_pass")
        setup_pass2 = st.text_input("Repeat Password", type="password", key="setup_pass2")
        if st.button("Create administrator", type="primary", use_container_width=True):
            if not (setup_name.strip() and setup_email.strip() and setup_pass):
                st.warning("Please fill out all fields.")
            elif setup_pass != setup_pass2:
                st.error("The two passwords do not match.")
            else:
                ok, msg = create_first_admin(setup_name, setup_email, setup_pass)
                if ok:
                    st.success(msg)
                    time.sleep(0.8)
                    st.rerun()
                else:
                    st.error(msg)
        st.stop()

    auth_tab1, auth_tab2, auth_tab3 = st.tabs(["🔐 Login", "📝 Sign Up", "🔑 Forgot Password"])

    with auth_tab1:
        st.subheader("Login to your account")
        login_email = st.text_input("Email Address", key="login_email")
        login_password = st.text_input("Password", type="password", key="login_pass")
        if st.button("Log In", type="primary", use_container_width=True):
            lock_left = login_lock_minutes_left(login_email)
            if lock_left:
                st.error(f"Too many failed attempts. Try again in about {lock_left} minute(s).")
            else:
                user = authenticate_user(login_email, login_password)
                if user:
                    st.session_state.logged_in_user = user
                    st.session_state.current_view = "transcriber"
                    st.success(f"Welcome back, {user['name']}!")
                    time.sleep(0.5)
                    st.rerun()
                else:
                    st.error("Invalid email or password.")

    with auth_tab2:
        st.subheader("Create a public account")
        signup_name = st.text_input("Full Name", key="signup_name")
        signup_email = st.text_input("Email Address", key="signup_email")
        signup_password = st.text_input("Create Password", type="password", key="signup_pass")
        public_signup_on = _secret_or_env("ALLOW_PUBLIC_SIGNUP", "true").lower() not in {"false", "0", "no", "off"}
        if not public_signup_on:
            st.info("Public sign-up is turned off. Ask an administrator to create your account.")
        if st.button("Create Account", type="primary", use_container_width=True, disabled=not public_signup_on):
            if signup_name and signup_email and signup_password:
                ok, msg = register_user(signup_name, signup_email, signup_password)
                if ok:
                    st.success(msg)
                else:
                    st.error(msg)
            else:
                st.warning("Please fill out all fields.")

    with auth_tab3:
        st.subheader("Reset Password via Email")
        
        step1, step2 = st.columns(2)
        
        with step1:
            st.markdown("##### 1. Request Reset Code")
            reset_req_email = st.text_input("Registered Email Address", key="reset_req_email")
            if st.button("Send Verification Code", use_container_width=True):
                if reset_req_email.strip():
                    with st.spinner("Generating and sending code..."):
                        ok, msg = generate_reset_code(reset_req_email)
                        if ok:
                            st.success(msg)
                        else:
                            st.error(msg)
                else:
                    st.warning("Please enter your email address.")

        with step2:
            st.markdown("##### 2. Enter Code & Set New Password")
            reset_email = st.text_input("Email Address", key="reset_email")
            reset_code = st.text_input("6-Digit Code", key="reset_code")
            new_pass = st.text_input("New Password", type="password", key="reset_new_pass")
            
            if st.button("Update Password", type="primary", use_container_width=True):
                if reset_email.strip() and reset_code.strip() and new_pass.strip():
                    ok, msg = reset_password_with_code(reset_email, reset_code, new_pass)
                    if ok:
                        st.success(msg)
                    else:
                        st.error(msg)
                else:
                    st.warning("Please fill in all reset fields.")

    st.stop()


# ============================================================
# LOGGED IN SIDEBAR & ROUTING
# ============================================================

current_user = st.session_state.logged_in_user

# Live sync progress panel (shows at the top of the page while the sheet is processed).
sync_progress_container = st.container()

with st.sidebar:
    render_html("""
        <div class="brand">
            <div class="brand-mark"></div>
            <span>Aunty Next DOOR</span>
        </div>
    """)

    theme_choice = st.radio(
        "Theme Mode",
        ["Dark", "Light"],
        index=0 if st.session_state.theme_mode == "dark" else 1,
        horizontal=True,
        label_visibility="collapsed",
    )
    if theme_choice.lower() != st.session_state.theme_mode:
        st.session_state.theme_mode = theme_choice.lower()
        st.rerun()

    if st.button("🎙️ &nbsp; Transcriber", use_container_width=True, type="primary" if st.session_state.current_view == "transcriber" else "secondary"):
        st.session_state.current_view = "transcriber"
        st.rerun()

    if current_user.get("is_admin"):
        if st.button("🛡 &nbsp; Admin Panel", use_container_width=True, type="primary" if st.session_state.current_view == "admin" else "secondary"):
            st.session_state.current_view = "admin"
            st.rerun()

        if st.button("⚙️ &nbsp; Campaign Rules", use_container_width=True, type="primary" if st.session_state.current_view == "campaign_rules" else "secondary"):
            st.session_state.current_view = "campaign_rules"
            st.rerun()

    render_html("""
        <div class="sidebar-divider"></div>
        <div class="sidebar-label">Campaign</div>
    """)

    selected_campaign = st.selectbox(
        "Campaign",
        list(CAMPAIGN_QC_QUESTIONS.keys()),
        index=0,
        label_visibility="collapsed",
    )

    render_html("""
        <div class="sidebar-divider"></div>
        <div class="sidebar-label">Google Sheets Automation</div>
    """)
    if st.button("🔄 Sync & Process Sheet", use_container_width=True):
        with st.spinner("Scanning sheet and processing recordings..."):
            success, message = sync_google_sheet_batch(
                "",      # blank campaign cells behave like the scheduler (no sidebar campaign rules applied)
                progress_callback=make_sync_progress_callback(sync_progress_container),
            )
            if success:
                st.success(message)
            else:
                st.error(message)

    render_api_usage_meter()

    render_html("""
        <div class="sidebar-divider"></div>
        <div class="sidebar-label">User Account Profile</div>
    """)

    with st.form("profile_update_form"):
        new_name = st.text_input("Name", value=current_user["name"])
        new_email = st.text_input("Email", value=current_user["email"])
        new_pass = st.text_input("New Password (optional)", type="password", placeholder="Leave blank to keep current")

        save_profile = st.form_submit_button("Save Profile Changes", use_container_width=True, type="primary")

        if save_profile:
            ok, msg = update_user_profile(current_user["id"], new_name, new_email, new_pass)
            if ok:
                st.session_state.logged_in_user["name"] = new_name
                st.session_state.logged_in_user["email"] = new_email
                st.success(msg)
                time.sleep(0.5)
                st.rerun()
            else:
                st.error(msg)

    if st.button("Logout", use_container_width=True):
        st.session_state.logged_in_user = None
        st.rerun()

    initials = "".join([part[0].upper() for part in current_user['name'].split()[:2]]) or "U"
    admin_badge = " <span style='font-size:10px; color:#10b981;'>(Admin)</span>" if current_user.get("is_admin") else ""
    render_html(f"""
        <div class="sidebar-user">
            <div class="avatar">{initials}</div>
            <div style="flex:1">{html.escape(current_user['name'])}{admin_badge}</div>
        </div>
    """)


# ============================================================
# ADMIN PANEL VIEW
# ============================================================

if st.session_state.current_view == "admin":
    if not current_user.get("is_admin"):
        st.error("Access denied. Admin permissions required.")
        st.stop()

    render_html("""
        <div class="page-title">
            Admin Panel
            <span class="online" style="background: rgba(37,99,235,0.12); border-color: rgba(37,99,235,0.25); color: #2563eb;">● Management</span>
        </div>
        <p class="subtitle">
            Manage system users, grant/revoke permissions, and reset user credentials.
        </p>
    """)

    admin_tabs = st.tabs(["👥 Manage Users", "➕ Create New User"])

    with admin_tabs[0]:
        users_list = get_all_users()
        st.subheader(f"Registered Accounts ({len(users_list)})")

        for u in users_list:
            with st.expander(f"{u['name']} ({u['email']}) {'— [ADMIN]' if u['is_admin'] else ''}"):
                c1, c2, c3 = st.columns([1.5, 1.5, 1])
                
                with c1:
                    is_adm = st.checkbox("Admin Role", value=u["is_admin"], key=f"role_{u['id']}")
                    if is_adm != u["is_admin"]:
                        admin_toggle_role(u["id"], is_adm)
                        st.success("User role updated!")
                        time.sleep(0.4)
                        st.rerun()

                with c2:
                    new_user_pwd = st.text_input("Reset Password", key=f"pwd_{u['id']}", type="password", placeholder="New password")
                    if st.button("Update Password", key=f"btn_pwd_{u['id']}"):
                        if not _password_problem(new_user_pwd):
                            admin_reset_password(u["id"], new_user_pwd.strip())
                            st.success("Password updated!")
                        else:
                            st.warning(f"Enter a password of at least {MIN_PASSWORD_LENGTH} characters.")

                with c3:
                    if u["id"] != current_user["id"]:
                        if st.button("🗑️ Delete Account", key=f"del_{u['id']}", type="secondary"):
                            admin_delete_user(u["id"])
                            st.success("User deleted!")
                            time.sleep(0.4)
                            st.rerun()
                    else:
                        st.caption("Cannot delete self")

    with admin_tabs[1]:
        st.subheader("Add a New User Account")
        with st.form("admin_create_user"):
            new_u_name = st.text_input("Full Name")
            new_u_email = st.text_input("Email Address")
            new_u_pass = st.text_input("Password", type="password")
            new_u_is_admin = st.checkbox("Grant Admin Privileges")
            
            if st.form_submit_button("Create User", type="primary"):
                if new_u_name and new_u_email and new_u_pass:
                    ok, msg = register_user(new_u_name, new_u_email, new_u_pass, 1 if new_u_is_admin else 0)
                    if ok:
                        st.success(msg)
                        time.sleep(0.5)
                        st.rerun()
                    else:
                        st.error(msg)
                else:
                    st.warning("Please fill out all fields.")

    st.stop()


# ============================================================
# CAMPAIGN RULES VIEW (ADMIN)
# ============================================================

if st.session_state.current_view == "campaign_rules":
    render_campaign_rules_page(current_user)
    st.stop()


# ============================================================
# MAIN TRANSCRIBER INTERFACE (PROTECTED)
# ============================================================

render_html("""
    <div class="page-title">
        Transcriber
        <span class="online">● Online</span>
    </div>
    <p class="subtitle">
        Convert audio to text and get AI-powered summaries and insights.
    </p>
""")

left_col, right_col = st.columns([1.05, 0.95], gap="medium")

with left_col:
    summary_col1, summary_col2 = st.columns(2)

    with summary_col1:
        render_html(f"""
            <div class="summary-card">
                <div class="summary-icon">◎</div>
                <h3 class="summary-title">Main topic</h3>
                <p class="topic-text">{html.escape(st.session_state.short_topic or "No transcription available yet.")}</p>
            </div>
        """)
        if st.session_state.transcribed and st.session_state.short_topic:
            render_copy_icon_button(st.session_state.short_topic, "btn_copy_topic")

    with summary_col2:
        render_html(f"""
            <div class="summary-card">
                <div class="summary-icon">▤</div>
                <h3 class="summary-title">AI call summary</h3>
                <p class="summary-text">{html.escape(st.session_state.detailed_summary or "No summary generated yet.")}</p>
            </div>
        """)
        if st.session_state.transcribed and st.session_state.detailed_summary:
            render_copy_icon_button(st.session_state.detailed_summary, "btn_copy_summary")

    render_html("<div style='height:6px'></div>")

    if "source_mode" not in st.session_state:
        st.session_state.source_mode = "url"

    tab_url, tab_upload = st.columns(2)
    with tab_url:
        if st.button("🔗 Paste recording URL", use_container_width=True, type=("primary" if st.session_state.source_mode == "url" else "secondary")):
            st.session_state.source_mode = "url"
            st.rerun()

    with tab_upload:
        if st.button("↥ Upload MP3 / WAV", use_container_width=True, type=("primary" if st.session_state.source_mode == "upload" else "secondary")):
            st.session_state.source_mode = "upload"
            st.rerun()

    if st.session_state.source_mode == "url":
        with st.form("url_form", clear_on_submit=False):
            url_value = st.text_input("Recording URL", placeholder="https://example.com/recording.mp3", label_visibility="collapsed")
            submitted = st.form_submit_button("Load Audio", type="primary", use_container_width=True)
            if submitted:
                if not url_value.strip():
                    st.error("Paste a recording URL first.")
                else:
                    with st.spinner("Downloading audio from link..."):
                        try:
                            load_audio_url(url_value)
                            st.success("Recording link loaded and ready.")
                        except Exception as e:
                            st.error(f"Error loading URL: {str(e)}")
    else:
        uploaded_file = st.file_uploader("Drop your audio here", type=["mp3", "wav"], label_visibility="collapsed")
        if uploaded_file is not None:
            if st.session_state.get("last_uploaded_name") != uploaded_file.name:
                try:
                    save_uploaded_audio(uploaded_file)
                    st.session_state["last_uploaded_name"] = uploaded_file.name
                    st.success("Audio loaded successfully.")
                except Exception as e:
                    st.error(f"Error loading audio: {str(e)}")

    valid_audio = st.session_state.file_path and os.path.exists(st.session_state.file_path)

    if st.button("🎙️ Transcribe audio", type="primary", use_container_width=True, disabled=not valid_audio):
        progress_bar = st.progress(0, text="Preparing audio...")
        status_placeholder = st.empty()
        try:
            start_clock = time.time()
            status_placeholder.info("Processing Groq Whisper...")
            progress_bar.progress(15, text="Sending audio to Groq Whisper...")

            timeline_data, raw_text_segments = transcribe_groq_whisper(st.session_state.file_path)
            progress_bar.progress(65, text="Generating AI summary...")

            full_transcript_str = " ".join(raw_text_segments)
            set_call_duration(st.session_state.get("duration_sec"))
            short_topic, detailed_summary = generate_fast_summary_groq(
                full_transcript_str,
                selected_campaign,
            )
            elapsed_time = round(time.time() - start_clock, 1)

            st.session_state.transcript = timeline_data
            st.session_state.full_text = full_transcript_str
            st.session_state.short_topic = short_topic
            st.session_state.detailed_summary = detailed_summary
            st.session_state.transcribed = True
            st.session_state.status = f"Transcription completed ({elapsed_time}s)"
            st.session_state.elapsed = elapsed_time

            progress_bar.progress(100, text="Completed")
            status_placeholder.success(f"Done in {elapsed_time}s")
            time.sleep(0.5)
            st.rerun()
        except Exception as e:
            progress_bar.empty()
            status_placeholder.error(f"Transcription failed: {str(e)}")

    if st.session_state.file_path and os.path.exists(st.session_state.file_path):
        try:
            with open(st.session_state.file_path, "rb") as audio_file:
                st.audio(audio_file.read(), format="audio/mp3")
        except Exception:
            pass

    render_html(f"""
        <div class="dopp-card">
            <div class="meta-grid">
                <div class="meta-item">
                    <div class="meta-key">Duration</div>
                    <div class="meta-value">{format_time(st.session_state.duration_sec)}</div>
                </div>
                <div class="meta-item">
                    <div class="meta-key">Est. Time</div>
                    <div class="meta-value">~{st.session_state.est_proc_sec}s</div>
                </div>
                <div class="meta-item">
                    <div class="meta-key">Source</div>
                    <div class="meta-value">{html.escape(st.session_state.source_type)}</div>
                </div>
                <div class="meta-item">
                    <div class="meta-key">Campaign</div>
                    <div class="meta-value" style="color:#2563eb">{html.escape(selected_campaign)}</div>
                </div>
            </div>
        </div>
        <div class="status-box">
            <span>✓</span>
            <span>{html.escape(st.session_state.status)}</span>
            <span style="margin-left:auto">{ "100%" if st.session_state.transcribed else "0%" }</span>
        </div>
    """)

with right_col:
    render_html("""
        <div class="transcript-container">
            <div class="transcript-header">
                <div class="card-title"><span class="card-dot"></span> Timeline Transcript</div>
            </div>
        </div>
    """)

    if st.session_state.transcribed and st.session_state.full_text:
        render_copy_icon_button(st.session_state.full_text, "btn_copy_transcript")

    search_query = st.text_input("Search transcript", placeholder="Search transcript...", label_visibility="collapsed")
    transcript_data = st.session_state.transcript

    if not transcript_data:
        render_html("""
            <div class="transcript-container">
                <div class="transcript-scroll">
                    <div style="padding:40px 20px; text-align:center; color:var(--muted); font-size:13px;">
                        No transcript processed yet.
                    </div>
                </div>
            </div>
        """)
    else:
        query = search_query.strip().lower()
        rows = []
        for item in transcript_data:
            timestamp = item.get("time", "")
            speaker = item.get("speaker", "Unknown")
            line_text = item.get("line", "")
            if query and query not in f"{timestamp} {speaker} {line_text}".lower():
                continue
            rows.append(f"""
                <div class="transcript-line">
                    <span class="transcript-stamp">{html.escape(timestamp)}</span>
                    <span class="transcript-speaker">{html.escape(speaker)}</span>
                    <div class="transcript-text">{html.escape(line_text)}</div>
                </div>
            """)

        if rows:
            render_html('<div class="transcript-container"><div class="transcript-scroll">' + "".join(rows) + "</div></div>")
        else:
            render_html("""
                <div class="transcript-container">
                    <div class="transcript-scroll">
                        <div style="padding:40px 20px; text-align:center; color:var(--muted); font-size:13px;">
                            No matching transcript found.
                        </div>
                    </div>
                </div>
            """)
