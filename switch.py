#!/usr/bin/env python3
"""
Antigravity Account Switcher - CLI Core Engine (v1.8.13)

Manages the authentication state shared by Antigravity IDE, Antigravity Desktop
and the Antigravity CLI:

- SQLite databases (state.vscdb)
- CLI OAuth token (antigravity-cli/antigravity-oauth-token)
- Antigravity CdeAuthService token (jetski-standalone-oauth-token)
- Google OAuth credentials (oauth_creds.json)
"""

import argparse
import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

VERSION = "1.8.13"
# Public OAuth client used by the Antigravity CLI. These are not user secrets:
# they identify the installed application to Google's token endpoint. They can
# be overridden with AGY_OAUTH_CLIENT_ID / AGY_OAUTH_CLIENT_SECRET if Google
# rotates the client.
ANTIGRAVITY_OAUTH_CLIENT_ID = os.environ.get(
    "AGY_OAUTH_CLIENT_ID",
    "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com",
)
ANTIGRAVITY_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
TOKEN_REFRESH_SKEW_SECONDS = 90
_OAUTH_CLIENT_SECRET_CACHE = None
_OAUTH_CLIENT_SECRETS_CACHE = None
EMAIL_REGEX = re.compile(r"^[A-Za-z0-9_.+-]+@[A-Za-z0-9-]+\.[A-Za-z0-9.-]+$")
FILE_CATEGORIES = ("standaloneToken", "cliToken", "oauthCreds", "t3Token")
FILE_KEY_ALIASES = {
    "cliToken": "cliToken",
    "cli_token": "cliToken",
    "standaloneToken": "standaloneToken",
    "standalone_token": "standaloneToken",
    "oauthCreds": "oauthCreds",
    "oauth_creds": "oauthCreds",
    "t3Token": "t3Token",
    "t3_token": "t3Token",
}
DB_AUTH_KEYS = [
    "antigravityUnifiedStateSync.oauthToken",
    "antigravityUnifiedStateSync.userStatus",
    "antigravityUnifiedStateSync.modelCredits",
    "antigravityAuthStatus",
    "google.google-antigravity",
]
DB_SESSION_KEYS = [key for key in DB_AUTH_KEYS if key != "google.google-antigravity"]
FILE_MODE = 0o600
SWITCH_STATE_FILE = "antigravity_switch_state.json"
SWITCH_LOCK_FILE = ".antigravity-switch.lock"
SWITCH_LOCK_STALE_SECONDS = 15
SWITCH_LOCK_ATTEMPTS = 3
SWITCH_LOCK_RETRY_SECONDS = 0.2
PROFILE_SCHEMA_VERSION = 2

_LAST_WARNINGS = []


def warn(message):
    _LAST_WARNINGS.append(message)
    sys.stderr.write(f"Warning: {message}\n")


def last_warnings():
    return list(_LAST_WARNINGS)


def is_valid_email(value):
    return bool(value and isinstance(value, str) and EMAIL_REGEX.match(value.strip()))


def normalize_email(value):
    return value.strip().lower() if is_valid_email(value) else ""


def canonical_email(value):
    email = normalize_email(value)
    if not email:
        return ""
    local, _, domain = email.partition("@")
    if domain in ("gmail.com", "googlemail.com"):
        return local.split("+", 1)[0].replace(".", "") + "@gmail.com"
    return email


def unique_strings(values):
    output = []
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        text = value.strip()
        if text not in output:
            output.append(text)
    return output


def token_fingerprint(token):
    payload = _token_payload(token)
    if not isinstance(payload, dict):
        return ""
    secret = payload.get("refresh_token") if _non_empty(payload.get("refresh_token")) else payload.get("access_token")
    if not _non_empty(secret):
        return ""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _dedupe(values):
    return list(dict.fromkeys(values))


def _is_windows_system_user(name):
    return name.lower() in {"public", "default", "default user", "all users", "desktop.ini"}


_WIN_HOME_CACHE = {"value": None, "at": 0.0}


def _resolve_current_windows_home():
    if os.name != "posix":
        return None
    now = time.monotonic()
    if _WIN_HOME_CACHE["value"] is not None and now - _WIN_HOME_CACHE["at"] < 60:
        return _WIN_HOME_CACHE["value"] or None

    _WIN_HOME_CACHE["at"] = now
    _WIN_HOME_CACHE["value"] = ""
    try:
        raw = subprocess.run(
            ["cmd.exe", "/c", "echo %USERPROFILE%"],
            capture_output=True, text=True, timeout=2,
        ).stdout.strip()
        if not raw:
            return None
        converted = subprocess.run(
            ["wslpath", "-u", raw],
            capture_output=True, text=True, timeout=2,
        ).stdout.strip()
        if converted and os.path.isdir(converted):
            _WIN_HOME_CACHE["value"] = converted
            return converted
    except Exception:
        pass
    return None


def _windows_home_dirs():
    if os.name == "nt":
        return []

    explicit = os.environ.get("ANTIGRAVITY_WIN_HOME")
    if explicit:
        return _dedupe(part for part in explicit.split(os.pathsep) if part)

    current = _resolve_current_windows_home()
    if current:
        return [current]

    roots = []
    if os.name == "posix":
        roots.append("/mnt/c/Users")
    try:
        parent = os.path.dirname(os.path.expanduser("~"))
        if os.path.basename(parent).lower() == "users":
            roots.append(parent)
    except Exception:
        pass

    homes = []
    for root in _dedupe(roots):
        try:
            entries = os.listdir(root)
        except OSError:
            continue
        for name in entries:
            if _is_windows_system_user(name):
                continue
            full = os.path.join(root, name)
            if not os.path.isdir(full):
                continue
            if any(os.path.exists(os.path.join(full, marker)) for marker in
                   (".gemini", ".antigravity-ide", ".antigravity")):
                homes.append(full)
    return _dedupe(homes)


def get_candidate_homes():
    explicit = os.environ.get("AGY_SWITCH_HOME")
    if explicit:
        return _dedupe(part.strip() for part in explicit.split(os.pathsep) if part.strip())

    homes = []
    for home in (os.path.expanduser("~"), os.environ.get("HOME"), os.environ.get("USERPROFILE")):
        if home:
            homes.append(home)
    homes.extend(_windows_home_dirs())

    valid = []
    for home in _dedupe(homes):
        try:
            if os.path.isdir(home):
                valid.append(os.path.abspath(home))
        except OSError:
            pass
    return _dedupe(valid)


def get_gemini_dirs():
    return _dedupe(os.path.join(home, ".gemini") for home in get_candidate_homes())


def get_t3_token_paths():
    """Token copies owned by T3 Code's Antigravity ACP provider.

    T3 keeps its own file under
    ~/.t3/userdata/providers/antigravity/<hash>/antigravity-acp/antigravity-oauth-token
    and does not read the global ~/.gemini token, so it must be switched too.
    """
    paths = []
    for home in get_candidate_homes():
        base = os.path.join(home, ".t3", "userdata", "providers", "antigravity")
        try:
            entries = os.listdir(base)
        except OSError:
            continue
        for name in entries:
            acp_dir = os.path.join(base, name, "antigravity-acp")
            if os.path.isdir(acp_dir):
                paths.append(os.path.join(acp_dir, "antigravity-oauth-token"))
    return _dedupe(paths)


def get_token_file_paths():
    gemini_dirs = get_gemini_dirs()
    return {
        "cliToken": _dedupe(os.path.join(d, "antigravity-cli", "antigravity-oauth-token") for d in gemini_dirs),
        "standaloneToken": _dedupe(os.path.join(d, "jetski-standalone-oauth-token") for d in gemini_dirs),
        "oauthCreds": _dedupe(os.path.join(d, "oauth_creds.json") for d in gemini_dirs),
        "t3Token": get_t3_token_paths(),
    }


def get_db_paths():
    explicit = os.environ.get("AGY_SWITCH_DB_PATHS")
    if explicit:
        return _dedupe(part.strip() for part in explicit.split(os.pathsep) if part.strip())

    candidates = []
    for home in get_candidate_homes():
        candidates.extend([
            os.path.join(home, "AppData", "Roaming", "Antigravity IDE", "User", "globalStorage", "state.vscdb"),
            os.path.join(home, "AppData", "Roaming", "Antigravity", "User", "globalStorage", "state.vscdb"),
            os.path.join(home, ".config", "Antigravity IDE", "User", "globalStorage", "state.vscdb"),
            os.path.join(home, ".config", "Antigravity", "User", "globalStorage", "state.vscdb"),
            os.path.join(home, "Library", "Application Support", "Antigravity IDE", "User", "globalStorage", "state.vscdb"),
            os.path.join(home, "Library", "Application Support", "Antigravity", "User", "globalStorage", "state.vscdb"),
        ])
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.extend([
            os.path.join(appdata, "Antigravity IDE", "User", "globalStorage", "state.vscdb"),
            os.path.join(appdata, "Antigravity", "User", "globalStorage", "state.vscdb"),
        ])

    return _dedupe(path for path in candidates if os.path.exists(path))


def get_profiles_file_paths():
    return _dedupe(os.path.join(d, "antigravity_profiles.json") for d in get_gemini_dirs())


def get_switch_state_paths():
    return _dedupe(os.path.join(d, SWITCH_STATE_FILE) for d in get_gemini_dirs())


def get_lock_paths():
    return _dedupe(os.path.join(d, SWITCH_LOCK_FILE) for d in get_gemini_dirs())


def _acquire_one_lock(lock_path):
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, FILE_MODE)
    except FileExistsError:
        try:
            stale = time.time() - os.path.getmtime(lock_path) > SWITCH_LOCK_STALE_SECONDS
        except OSError:
            stale = True
        if not stale:
            raise RuntimeError(f"Another account switch is in progress ({lock_path}).")
        try:
            os.unlink(lock_path)
        except OSError:
            pass
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"pid": os.getpid(), "at": time.time()}, handle)


@contextlib.contextmanager
def acquire_switch_lock():
    targets = sorted(get_lock_paths())
    acquired = []
    for attempt in range(SWITCH_LOCK_ATTEMPTS):
        try:
            for lock_path in targets:
                _acquire_one_lock(lock_path)
                acquired.append(lock_path)
            break
        except Exception:
            for lock_path in acquired:
                try:
                    os.unlink(lock_path)
                except OSError:
                    pass
            acquired = []
            if attempt >= SWITCH_LOCK_ATTEMPTS - 1:
                raise
            time.sleep(SWITCH_LOCK_RETRY_SECONDS)
    try:
        yield
    finally:
        for lock_path in reversed(acquired):
            try:
                os.unlink(lock_path)
            except OSError:
                pass


def decode_jwt_payload(jwt_str):
    if not jwt_str or not isinstance(jwt_str, str):
        return None
    parts = jwt_str.split(".")
    if len(parts) < 2:
        return None
    try:
        b64 = parts[1]
        b64 += "=" * (-len(b64) % 4)
        return json.loads(base64.urlsafe_b64decode(b64.encode("utf-8")))
    except Exception:
        return None


def _token_payload(content):
    if not isinstance(content, dict):
        return None
    token = content.get("token")
    return token if isinstance(token, dict) else content


def _non_empty(value):
    return isinstance(value, str) and bool(value.strip())


def _parse_expiry(value):
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        stamp = value / 1000 if value > 1e12 else value
        try:
            return datetime.fromtimestamp(stamp, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
            return _parse_expiry(number)
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _is_access_token_expired(content):
    payload = _token_payload(content)
    if not payload:
        return False
    expiry = _parse_expiry(payload.get("expiry") or payload.get("expires_at") or payload.get("expiresAt"))
    if expiry is None:
        return False
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return expiry <= datetime.now(timezone.utc)


def _has_token_strings(content):
    payload = _token_payload(content)
    if not payload:
        return False
    return _non_empty(payload.get("access_token")) or _non_empty(payload.get("refresh_token"))


def _has_usable_tokens(content):
    payload = _token_payload(content)
    if not payload:
        return False
    if _non_empty(payload.get("refresh_token")):
        return True
    if not _non_empty(payload.get("access_token")):
        return False
    return not _is_access_token_expired(content)


def _replace_token_payload(content, updated):
    if isinstance(content, dict) and isinstance(content.get("token"), dict):
        result = dict(content)
        result["token"] = updated
        return result
    return updated


def discover_oauth_client_secrets():
    """Find candidate Antigravity OAuth client secrets without committing them.

    Priority: AGY_OAUTH_CLIENT_SECRET, then the installed `agy` binary. The
    binary embeds several public installed-app clients; the caller tries them
    in order until one accepts the refresh token. If none is available the
    caller keeps the old token and the client refreshes it itself.
    """
    global _OAUTH_CLIENT_SECRETS_CACHE
    if _OAUTH_CLIENT_SECRET_CACHE:
        return [_OAUTH_CLIENT_SECRET_CACHE]
    if _OAUTH_CLIENT_SECRETS_CACHE is not None:
        return list(_OAUTH_CLIENT_SECRETS_CACHE)
    override = os.environ.get("AGY_OAUTH_CLIENT_SECRET", "").strip()
    if override:
        _OAUTH_CLIENT_SECRETS_CACHE = [override]
        return [override]
    candidates = [
        os.path.join(os.path.expanduser("~"), ".gemini", "bin", "agy"),
        shutil.which("agy") or "",
    ]
    secrets = []
    for candidate in candidates:
        if not candidate or not os.path.exists(candidate):
            continue
        try:
            with open(candidate, "rb") as handle:
                data = handle.read()
            for match in re.findall(rb"GOCSPX-[A-Za-z0-9_-]{20,}", data):
                value = match.decode("ascii")
                # Binary string tables concatenate adjacent literals, so the
                # regex can swallow the next string (e.g. "...ZtsXhttps").
                # Installed-app secrets are GOCSPX- plus 28 characters; try the
                # canonical prefix before the raw match.
                candidates_for_value = (value[:35], value) if len(value) > 35 else (value,)
                for candidate_value in candidates_for_value:
                    if candidate_value not in secrets:
                        secrets.append(candidate_value)
        except OSError:
            continue
        if secrets:
            break
    _OAUTH_CLIENT_SECRETS_CACHE = list(secrets)
    return list(secrets)


def refresh_oauth_payload(payload, force=False):
    """Return (payload, changed). Refreshes an expired access token using its
    refresh token. Network failures are warnings, never hard errors: the
    switch still works and the client can refresh the token itself."""
    if not isinstance(payload, dict):
        return payload, False
    refresh_token = payload.get("refresh_token")
    if not _non_empty(refresh_token):
        return payload, False
    expiry = _parse_expiry(
        payload.get("expiry") or payload.get("expires_at") or payload.get("expiresAt")
    )
    now = datetime.now(timezone.utc)
    if not force:
        if expiry is None:
            return payload, False
        if (expiry - now).total_seconds() > TOKEN_REFRESH_SKEW_SECONDS:
            return payload, False
    secrets = discover_oauth_client_secrets()
    if not secrets:
        warn(
            "Could not discover the Antigravity OAuth client secret; "
            "the client will refresh the token itself."
        )
        return payload, False
    result = None
    for client_secret in secrets:
        data = urllib.parse.urlencode({
            "client_id": ANTIGRAVITY_OAUTH_CLIENT_ID,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }).encode("utf-8")
        request = urllib.request.Request(
            ANTIGRAVITY_OAUTH_TOKEN_URL,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                result = json.loads(response.read().decode("utf-8"))
            _OAUTH_CLIENT_SECRET_CACHE = client_secret
            break
        except urllib.error.HTTPError as error:
            if error.code in (400, 401):
                continue
            warn(
                "Could not refresh an expired OAuth access token; the client will try on its own: "
                f"{error}"
            )
            return payload, False
        except Exception as error:
            warn(
                "Could not refresh an expired OAuth access token; the client will try on its own: "
                f"{error}"
            )
            return payload, False
    if result is None:
        warn(
            "No Antigravity OAuth client secret accepted the refresh token; "
            "the client will refresh the token itself."
        )
        return payload, False
    access_token = result.get("access_token")
    if not _non_empty(access_token):
        warn("The OAuth refresh response did not contain an access token; keeping the old token.")
        return payload, False
    updated = dict(payload)
    updated["access_token"] = access_token
    if _non_empty(result.get("token_type")):
        updated["token_type"] = result["token_type"]
    expires_in = result.get("expires_in")
    if isinstance(expires_in, (int, float)) and expires_in > 0:
        updated["expires_in"] = int(expires_in)
        updated["expiry"] = (now + timedelta(seconds=int(expires_in))).isoformat()
    if _non_empty(result.get("refresh_token")):
        updated["refresh_token"] = result["refresh_token"]
    if _non_empty(result.get("id_token")):
        updated["id_token"] = result["id_token"]
    return updated, True


def refresh_file_tokens_map(file_tokens, email=""):
    normalized = normalize_file_tokens(file_tokens)
    changed = False
    for category in FILE_CATEGORIES:
        content = normalized.get(category)
        if not content:
            continue
        payload = _token_payload(content)
        if not payload:
            continue
        updated, did_refresh = refresh_oauth_payload(payload)
        if not did_refresh:
            continue
        normalized[category] = _replace_token_payload(content, updated)
        changed = True
    if changed and email:
        _patch_token_email(normalized, email)
    return normalized, changed


def refresh_profile_tokens(entry):
    if not isinstance(entry, dict):
        return entry, False
    file_tokens, changed = refresh_file_tokens_map(
        entry.get("file_tokens") or {},
        entry.get("email") or "",
    )

    # A profile stores the same account in several token categories. If one
    # category still has a valid access token, use it to repair the expired
    # siblings instead of forcing a new login.
    valid_source = None
    for category in ("cliToken", "standaloneToken", "oauthCreds"):
        content = file_tokens.get(category)
        payload = _token_payload(content)
        if payload and _non_empty(payload.get("access_token")) and not _is_access_token_expired(payload):
            valid_source = (category, content, payload)
            break
    if valid_source:
        source_category, _source_content, source_payload = valid_source
        for category in ("standaloneToken", "cliToken", "oauthCreds"):
            if category == source_category:
                continue
            content = file_tokens.get(category)
            payload = _token_payload(content)
            if not payload:
                continue
            if _is_access_token_expired(payload):
                file_tokens[category] = _replace_token_payload(
                    content, json.loads(json.dumps(source_payload))
                )
                changed = True

    if not changed:
        return entry, False
    if entry.get("email"):
        _patch_token_email(file_tokens, entry["email"])
    refreshed = dict(entry)
    refreshed["file_tokens"] = file_tokens
    return refreshed, True


def _extract_email(content):
    if not isinstance(content, dict):
        return ""
    for key in ("id_token_email", "email"):
        if is_valid_email(content.get(key)):
            return normalize_email(content.get(key))

    payload = _token_payload(content)
    if payload and payload.get("id_token"):
        decoded = decode_jwt_payload(payload["id_token"])
        if decoded and is_valid_email(decoded.get("email")):
            return normalize_email(decoded["email"])
    if content.get("id_token"):
        decoded = decode_jwt_payload(content["id_token"])
        if decoded and is_valid_email(decoded.get("email")):
            return normalize_email(decoded["email"])
    return ""


def _to_text(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _safe_json(text):
    try:
        return json.loads(text)
    except Exception:
        return None


def _store_home_label(file_path):
    if file_path.startswith("/mnt/c/") or re.match(r"^[A-Za-z]:[\\/]", file_path):
        return "win"
    if os.name == "nt":
        return "win"
    return "wsl"


def _store_mtime_ms(file_path):
    try:
        return int(os.stat(file_path).st_mtime * 1000)
    except OSError:
        return 0


def read_db_store(db_path):
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1)
        try:
            tokens = {}
            for key in DB_AUTH_KEYS:
                row = conn.execute("SELECT value FROM ItemTable WHERE key = ?", (key,)).fetchone()
                if row:
                    text = _to_text(row[0])
                    if text is not None:
                        tokens[key] = text
        finally:
            conn.close()
    except sqlite3.Error:
        return None

    auth_status_email = ""
    status = _safe_json(tokens.get("antigravityAuthStatus") or "")
    if isinstance(status, dict) and is_valid_email(status.get("email")):
        auth_status_email = normalize_email(status["email"])

    onboarding_emails = []
    google = _safe_json(tokens.get("google.google-antigravity") or "")
    storage = google.get("antigravity-storage") if isinstance(google, dict) else None
    if isinstance(storage, dict):
        for key in (
            "agy.onboarding.lastLoginUsername",
            "jetski.onboarding.lastLoginUsername",
            "onboarding.lastLoginUsername",
            "lastLoginUsername",
        ):
            if is_valid_email(storage.get(key)):
                onboarding_emails.append(normalize_email(storage[key]))

    identity_emails = unique_strings([auth_status_email, *onboarding_emails])
    identity_conflict = len(identity_emails) > 1
    email = "" if identity_conflict else (identity_emails[0] if identity_emails else "")

    try:
        stat = os.stat(db_path)
        size = stat.st_size
    except OSError:
        size = 0
    raw_oauth = tokens.get("antigravityUnifiedStateSync.oauthToken")
    has_oauth = isinstance(raw_oauth, str) and raw_oauth.strip() not in ("", "{}", "null")
    has_identity = bool(tokens.get("antigravityAuthStatus") or tokens.get("google.google-antigravity"))
    return {
        "path": db_path,
        "kind": "database",
        "category": "database",
        "home": _store_home_label(db_path),
        "email": email,
        "authStatusEmail": auth_status_email,
        "identityEmails": identity_emails,
        "identityConflict": identity_conflict,
        "tokens": tokens,
        "mtimeMs": _store_mtime_ms(db_path),
        "size": size,
        "usable": True,
        "hasToken": has_oauth,
        "hasIdentity": has_identity,
        "hasOauthToken": has_oauth,
        "needsEmail": not bool(email),
    }


def read_db_stores():
    return [store for store in (read_db_store(path) for path in get_db_paths()) if store]


def _read_token_store(category, token_path):
    if not os.path.isfile(token_path):
        return None
    try:
        with open(token_path, "r", encoding="utf-8") as handle:
            content = json.load(handle)
    except (OSError, ValueError):
        return None
    if not _has_token_strings(content):
        return None
    email = _extract_email(content)
    return {
        "path": token_path,
        "kind": "file",
        "category": category,
        "home": _store_home_label(token_path),
        "email": email,
        "canonicalEmail": canonical_email(email),
        "fingerprint": token_fingerprint(content),
        "mtimeMs": _store_mtime_ms(token_path),
        "size": os.path.getsize(token_path),
        "usable": _has_usable_tokens(content),
        "hasToken": True,
        "needsEmail": not bool(email),
    }


def _read_file_stores():
    stores = []
    paths = get_token_file_paths()
    for category in FILE_CATEGORIES:
        # T3's copy is a mirror, not an independent identity store. Keeping it
        # out of identity/conflict checks lets a stale T3 token warn without
        # blocking the Antigravity IDE/Desktop/CLI switch.
        if category == "t3Token":
            continue
        for token_path in paths[category]:
            store = _read_token_store(category, token_path)
            if store:
                stores.append(store)
    return stores


def _select_primary_store(stores, target_email, preferred_store):
    if not stores:
        return None
    if target_email:
        wanted = canonical_email(target_email)
        for store in stores:
            if canonical_email(store["email"]) == wanted:
                return store
    order = ("cliToken", "standaloneToken", "oauthCreds") if preferred_store == "cliToken" else (
        "standaloneToken", "cliToken", "oauthCreds"
    )
    for category in order:
        for store in stores:
            if store["category"] == category and store["email"]:
                return store
    for store in stores:
        if store["email"]:
            return store
    return stores[0]


def detect_sessions(preferred_store="standaloneToken", include_keyring=False):
    db_stores = read_db_stores()
    db_identity_emails = unique_strings([
        email for store in db_stores for email in store.get("identityEmails", [])
    ])
    db_email = db_identity_emails[0] if len(db_identity_emails) == 1 else ""

    file_stores = []
    for store in _read_file_stores():
        if not store["email"] and db_email:
            store = dict(store)
            store["email"] = db_email
            store["canonicalEmail"] = canonical_email(db_email)
            store["needsEmail"] = False
        file_stores.append(store)

    keyring_store = None
    if include_keyring:
        provider = get_keyring_provider()
        if provider and getattr(provider, "available", False):
            record = get_keyring_credential({"refresh": False})
            if record:
                keyring_store = {
                    "path": f"keyring://{record['target']}",
                    "kind": "keyring",
                    "category": "keyring",
                    "home": "win",
                    "email": record["email"],
                    "canonicalEmail": canonical_email(record["email"]),
                    "fingerprint": record.get("refreshFingerprint", ""),
                    "mtimeMs": 0,
                    "size": record.get("blobLength", 0),
                    "usable": True,
                    "hasToken": True,
                    "hasIdentity": True,
                    "hasOauthToken": False,
                    "needsEmail": False,
                }
    stores = file_stores + db_stores + ([keyring_store] if keyring_store else [])
    usable = [
        store for store in stores
        if store["usable"] and store["hasToken"] and not store.get("identityConflict")
    ]

    identity_entries = []
    for store in stores:
        emails = store.get("identityEmails", []) if store["kind"] == "database" else (
            [store["email"]] if store["email"] else []
        )
        for email in emails:
            identity_entries.append({
                "path": store["path"],
                "category": store["category"],
                "home": store["home"],
                "email": email,
            })

    primary_entries = [entry for entry in identity_entries if entry["category"] != "keyring"]
    keyring_entries = [entry for entry in identity_entries if entry["category"] == "keyring"]

    state = read_switch_state()
    target_email = state.get("targetEmail", "") if isinstance(state, dict) else ""
    primary = _select_primary_store(usable, target_email, preferred_store)

    emails = sorted({entry["email"] for entry in primary_entries})
    conflicts = []
    if len(emails) > 1:
        conflicts.append({
            "type": "multiple-emails",
            "emails": emails,
            "stores": primary_entries,
        })
    for store in stores:
        if store.get("identityConflict"):
            conflicts.append({
                "type": "database-identity-mismatch",
                "path": store["path"],
                "home": store["home"],
                "emails": store.get("identityEmails", []),
            })
    if target_email and any(canonical_email(email) != canonical_email(target_email) for email in emails):
        conflicts.append({
            "type": "target-mismatch",
            "targetEmail": target_email,
            "emails": emails,
            "stores": [
                entry for entry in primary_entries
                if canonical_email(entry["email"]) != canonical_email(target_email)
            ],
        })
    expected_keyring_email = target_email or (primary["email"] if primary else "")
    keyring_entry = keyring_entries[0] if keyring_entries else None
    if (
        keyring_entry
        and expected_keyring_email
        and canonical_email(keyring_entry["email"]) != canonical_email(expected_keyring_email)
    ):
        conflicts.append({
            "type": "keyring-mismatch",
            "targetEmail": expected_keyring_email,
            "email": keyring_entry["email"],
            "emails": sorted({expected_keyring_email, keyring_entry["email"]}),
            "stores": keyring_entries,
        })

    return {
        "is_active": bool(primary and primary["usable"] and primary["email"]),
        "has_token": bool(primary and primary["hasToken"]),
        "needs_email": bool(primary and primary["needsEmail"]),
        "email": primary["email"] if primary else "",
        "canonical_email": canonical_email(primary["email"]) if primary else "",
        "source": primary["path"] if primary else None,
        "category": primary["category"] if primary else None,
        "fingerprint": primary.get("fingerprint", "") if primary else "",
        "mtime_ms": primary["mtimeMs"] if primary else 0,
        "target_email": target_email,
        "stores": [
            {
                "path": store["path"],
                "kind": store["kind"],
                "category": store["category"],
                "home": store["home"],
                "email": store["email"],
                "canonicalEmail": store.get("canonicalEmail", ""),
                "fingerprint": store.get("fingerprint", ""),
                "authStatusEmail": store.get("authStatusEmail", ""),
                "identityEmails": store.get("identityEmails", []),
                "identityConflict": bool(store.get("identityConflict")),
                "mtimeMs": store["mtimeMs"],
                "size": store["size"],
                "usable": store["usable"],
                "hasToken": store["hasToken"],
                "hasIdentity": bool(store.get("hasIdentity")),
                "hasOauthToken": bool(store.get("hasOauthToken")),
                "needsEmail": store["needsEmail"],
            }
            for store in stores
        ],
        "conflicts": conflicts,
    }


def _preferred_store():
    value = os.environ.get("AGY_SWITCH_PREFERRED_STORE", "standaloneToken")
    return "cliToken" if value in ("cliToken", "cli") else "standaloneToken"


def detect_active_session(preferred_store=None, include_keyring=False):
    return detect_sessions(preferred_store or _preferred_store(), include_keyring=include_keyring)


def detect_active_email():
    return detect_active_session()["email"]


def normalize_file_tokens(raw):
    output = {category: None for category in FILE_CATEGORIES}
    if not isinstance(raw, dict):
        return output

    for key, value in raw.items():
        canonical = FILE_KEY_ALIASES.get(key)
        if not canonical:
            continue
        token = value
        if isinstance(token, str):
            token = _safe_json(token)
        if not isinstance(token, dict) or not _has_token_strings(token):
            continue
        output[canonical] = json.loads(json.dumps(token))

    if not output["standaloneToken"] and output["cliToken"]:
        output["standaloneToken"] = json.loads(json.dumps(output["cliToken"]))
    if not output["cliToken"] and output["standaloneToken"]:
        output["cliToken"] = json.loads(json.dumps(output["standaloneToken"]))
    if not output["t3Token"] and output["cliToken"]:
        output["t3Token"] = json.loads(json.dumps(output["cliToken"]))
    if output["t3Token"]:
        # T3's ACP server writes this file without the CLI writer id.
        output["t3Token"].pop("writer_id", None)
    return output


def normalize_db_tokens(raw):
    output = {}
    if not isinstance(raw, dict):
        return output
    for key, value in raw.items():
        text = _to_text(value)
        if text is not None:
            output[key] = text
    return output


def normalize_profile_entry(raw, fallback_key=None):
    if not isinstance(raw, dict):
        return None
    email = normalize_email(raw.get("email") or fallback_key)
    if not email:
        return None

    db_tokens = normalize_db_tokens(raw.get("db_tokens") or raw.get("tokens") or {})
    file_tokens = normalize_file_tokens(raw.get("file_tokens") or {})
    label = raw.get("label") or raw.get("name") or email.split("@")[0]
    label = label.strip() if isinstance(label, str) and label.strip() else email.split("@")[0]

    aliases = [
        normalize_email(alias) for alias in raw.get("aliases", [])
        if is_valid_email(alias)
    ] if isinstance(raw.get("aliases"), list) else []
    keyring = normalize_keyring_record(raw.get("keyring"), email)
    fingerprints = {}
    if isinstance(raw.get("fingerprints"), dict):
        for key, value in raw["fingerprints"].items():
            if key == "keyring":
                if isinstance(value, str) and value.strip():
                    fingerprints["keyring"] = value.strip()
                continue
            canonical = FILE_KEY_ALIASES.get(key)
            if canonical and isinstance(value, str) and value.strip():
                fingerprints[canonical] = value.strip()
    if "keyring" not in fingerprints and keyring and keyring.get("refreshFingerprint"):
        fingerprints["keyring"] = keyring["refreshFingerprint"]

    entry = dict(raw)
    entry.update({
        "email": email,
        "label": label,
        "saved_at": raw.get("saved_at") if isinstance(raw.get("saved_at"), str) else "",
        "aliases": unique_strings(aliases),
        "fingerprints": fingerprints,
        "account_id": raw.get("account_id") if isinstance(raw.get("account_id"), str) else "",
        "db_tokens": db_tokens,
        "file_tokens": file_tokens,
        "tokens": db_tokens,
        "keyring": keyring,
    })
    return entry


def profile_identity_set(profile):
    identities = set()
    if profile.get("email"):
        identities.add("email:" + canonical_email(profile["email"]))
    for alias in profile.get("aliases", []):
        if is_valid_email(alias):
            identities.add("email:" + canonical_email(alias))
    for fingerprint in (profile.get("fingerprints") or {}).values():
        if fingerprint:
            identities.add("fp:" + fingerprint)
    if profile.get("account_id"):
        identities.add("id:" + profile["account_id"])
    return identities


def find_profile_by_identity(profiles, entry):
    wanted = profile_identity_set(entry)
    if not wanted:
        return None
    for profile in profiles.values():
        if wanted & profile_identity_set(profile):
            return profile
    return None


def merge_profile_entries(existing, incoming):
    newer = incoming if (incoming.get("saved_at") or "") >= (existing.get("saved_at") or "") else existing
    older = existing if newer is incoming else incoming
    aliases = unique_strings([
        *(existing.get("aliases") or []),
        *(incoming.get("aliases") or []),
        existing.get("email", ""),
        incoming.get("email", ""),
    ])
    primary_email = normalize_email(existing.get("email", ""))
    aliases = [
        alias for alias in aliases
        if normalize_email(alias) != primary_email
    ]
    merged = dict(older)
    merged.update(newer)
    merged.update({
        "email": existing.get("email", ""),
        "label": existing.get("label") or incoming.get("label"),
        "aliases": aliases,
        "fingerprints": {
            **(existing.get("fingerprints") or {}),
            **(incoming.get("fingerprints") or {}),
        },
        "account_id": existing.get("account_id") or incoming.get("account_id"),
        "db_tokens": newer.get("db_tokens") or older.get("db_tokens") or {},
        "db_tokens_by_path": newer.get("db_tokens_by_path") or older.get("db_tokens_by_path"),
        "file_tokens": newer.get("file_tokens") or older.get("file_tokens") or {},
        "tokens": newer.get("tokens") or older.get("tokens") or {},
        "keyring": newer.get("keyring") or older.get("keyring"),
        "complete": newer.get("complete") if "complete" in newer else older.get("complete"),
        "saved_at": newer.get("saved_at") or older.get("saved_at") or "",
    })
    return merged


def normalize_profiles_map(profiles):
    by_email = {}
    if not isinstance(profiles, dict):
        return by_email
    for key, value in profiles.items():
        entry = normalize_profile_entry(value, key)
        if not entry:
            continue
        previous = by_email.get(entry["email"])
        if previous is None or (entry["saved_at"] and (not previous["saved_at"] or entry["saved_at"] >= previous["saved_at"])):
            by_email[entry["email"]] = entry

    output = {}
    ordered = sorted(by_email.values(), key=lambda profile: profile.get("saved_at") or "", reverse=True)
    for profile in ordered:
        existing = find_profile_by_identity(output, profile)
        if existing and normalize_email(existing["email"]) != normalize_email(profile["email"]):
            output[existing["email"]] = merge_profile_entries(existing, profile)
        else:
            output[profile["email"]] = profile
    return output


def _atomic_write(file_path, content, mode=FILE_MODE):
    directory = os.path.dirname(file_path)
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        dir=directory,
        prefix=f".{os.path.basename(file_path)}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.chmod(temp_path, mode)
        os.replace(temp_path, file_path)
        try:
            os.chmod(file_path, mode)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def _backup_existing_vault(file_path, preserve_existing=False):
    if not os.path.exists(file_path):
        return
    try:
        with open(file_path, "r", encoding="utf-8") as handle:
            content = handle.read()
    except OSError:
        return

    valid = _safe_json(content) is not None
    if valid:
        backup_path = f"{file_path}.bak"
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S-%fZ")
        backup_path = f"{file_path}.corrupt-{stamp}.json"
    if preserve_existing and os.path.exists(backup_path):
        try:
            if os.path.getsize(backup_path) > 2:
                return
        except OSError:
            pass
    _atomic_write(backup_path, content, FILE_MODE)


def save_profiles(profiles):
    normalized = normalize_profiles_map(profiles)
    data = json.dumps(normalized, indent=2, ensure_ascii=False)
    targets = get_profiles_file_paths()
    if not targets:
        raise RuntimeError("No Antigravity vault path is available.")

    written = []
    failed = []
    for target in targets:
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            _backup_existing_vault(target, preserve_existing=not normalized)
            _atomic_write(target, data, FILE_MODE)
            written.append(target)
        except Exception as error:
            failed.append(f"{target}: {error}")

    if not written:
        raise RuntimeError("Could not write the profile vault. " + " | ".join(failed))
    if failed:
        raise RuntimeError("Profile vault was only partially written. " + " | ".join(failed))
    return written


def load_profiles():
    _LAST_WARNINGS.clear()
    for profile_path in get_profiles_file_paths():
        if not os.path.exists(profile_path):
            continue
        try:
            with open(profile_path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except (OSError, ValueError) as error:
            warn(f"Vault is not readable ({profile_path}): {error}")
            continue
        if not isinstance(raw, dict):
            warn(f"Vault has an unexpected format: {profile_path}")
            continue
        return repair_profiles_completeness(normalize_profiles_map(raw))
    return {}


def read_switch_state():
    for state_path in get_switch_state_paths():
        try:
            with open(state_path, "r", encoding="utf-8") as handle:
                parsed = json.load(handle)
            if isinstance(parsed, dict):
                return parsed
        except (OSError, ValueError):
            continue
    return {}


def write_switch_state(state):
    data = json.dumps(state, indent=2)
    written = []
    failed = []
    for state_path in get_switch_state_paths():
        try:
            _atomic_write(state_path, data, FILE_MODE)
            written.append(state_path)
        except Exception as error:
            failed.append(f"{state_path}: {error}")
    if failed:
        warn("Could not persist the switch state: " + " | ".join(failed))
    return {"written": written, "failed": failed}


def clear_switch_state():
    failed = []
    for state_path in get_switch_state_paths():
        try:
            if os.path.exists(state_path):
                os.unlink(state_path)
        except OSError as error:
            failed.append(f"{state_path}: {error}")
    return {"failed": failed}


def get_store_snapshot():
    files = []
    paths = get_token_file_paths()
    for category in FILE_CATEGORIES:
        for token_path in paths[category]:
            if not os.path.exists(token_path):
                files.append({
                    "path": token_path,
                    "category": category,
                    "exists": False,
                    "email": "",
                    "sha256": "",
                    "mtimeMs": 0,
                })
                continue
            try:
                with open(token_path, "r", encoding="utf-8") as handle:
                    content = handle.read()
            except OSError:
                content = ""
            parsed = _safe_json(content)
            files.append({
                "path": token_path,
                "category": category,
                "exists": True,
                "email": _extract_email(parsed) if isinstance(parsed, dict) else "",
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "mtimeMs": _store_mtime_ms(token_path),
            })
    databases = [
        {
            "path": store["path"],
            "email": store["email"],
            "identityEmails": store.get("identityEmails", []),
            "identityConflict": bool(store.get("identityConflict")),
            "hasOauthToken": bool(store.get("hasOauthToken")),
            "mtimeMs": store["mtimeMs"],
        }
        for store in read_db_stores()
    ]
    return {"files": files, "databases": databases}


def diff_against_switch_state(state):
    target_email = state.get("targetEmail", "") if isinstance(state, dict) else ""
    if not target_email:
        return {"targetEmail": "", "refreshes": [], "conflicts": [], "missing": []}

    snapshot = get_store_snapshot()
    expected = {file["path"]: file for file in state.get("files", []) if isinstance(file, dict)}
    refreshes = []
    conflicts = []
    missing = []

    target_canonical = canonical_email(target_email)

    for file in snapshot["files"]:
        if file.get("category") == "t3Token":
            continue
        previous = expected.get(file["path"])
        if not previous or not previous.get("exists"):
            if file["exists"] and file["email"] and canonical_email(file["email"]) != target_canonical:
                conflicts.append({
                    "kind": "file",
                    "path": file["path"],
                    "category": file["category"],
                    "email": file["email"],
                    "expectedEmail": target_email,
                })
            continue
        if not file["exists"]:
            missing.append({"kind": "file", "path": file["path"], "category": file["category"]})
            continue
        if file["email"] and canonical_email(file["email"]) != target_canonical:
            conflicts.append({
                "kind": "file",
                "path": file["path"],
                "category": file["category"],
                "email": file["email"],
                "expectedEmail": target_email,
            })
            continue
        if file["sha256"] != previous.get("sha256"):
            refreshes.append({
                "kind": "file",
                "path": file["path"],
                "category": file["category"],
                "email": file["email"],
                "expectedEmail": target_email,
            })

    for database in snapshot["databases"]:
        current_emails = database.get("identityEmails") or ([database["email"]] if database["email"] else [])
        if len(current_emails) > 1 or any(canonical_email(email) != target_canonical for email in current_emails):
            conflicts.append({
                "kind": "database",
                "path": database["path"],
                "email": ", ".join(current_emails),
                "emails": current_emails,
                "expectedEmail": target_email,
            })

    for expected_database in state.get("databases", []):
        if not any(database["path"] == expected_database["path"] for database in snapshot["databases"]):
            missing.append({"kind": "database", "path": expected_database["path"]})

    return {
        "targetEmail": target_email,
        "refreshes": refreshes,
        "conflicts": conflicts,
        "missing": missing,
    }


def build_switch_state(entry, verification, options=None):
    options = options or {}
    snapshot = get_store_snapshot()
    effective_keyring = options.get("keyring", entry.get("keyring"))
    return {
        "version": 1,
        "targetEmail": entry["email"],
        "targetLabel": entry.get("label") or entry["email"].split("@")[0],
        "appliedAt": datetime.now(timezone.utc).isoformat(),
        "pid": os.getpid(),
        "platform": sys.platform,
        "complete": bool(entry.get("complete")),
        "files": snapshot["files"],
        "databases": snapshot["databases"],
        "keyring": redacted_keyring_record(effective_keyring),
        "keyringStatus": options.get("keyringStatus") or ("written" if effective_keyring else "absent"),
        "keyringPolicy": options.get("keyringPolicy", ""),
        "keyringMustConverge": bool(options.get("mustConverge")),
        "verification": {
            "ok": bool(verification.get("ok")),
            "files": verification.get("files", []),
            "missingFiles": verification.get("missingFiles", []),
            "databases": verification.get("dbs", []),
            "keyring": verification.get("keyring"),
            "keyringExpected": bool(verification.get("keyringExpected")),
        },
    }


def read_current_db_tokens():
    tokens = {}
    for store in read_db_stores():
        for key in DB_AUTH_KEYS:
            if key in tokens:
                continue
            value = store["tokens"].get(key)
            if value is not None:
                tokens[key] = value
    return tokens


def read_current_file_tokens(active_email=None):
    paths = get_token_file_paths()
    result = {category: None for category in FILE_CATEGORIES}
    wanted_email = normalize_email(active_email) if active_email else ""

    for category in FILE_CATEGORIES:
        for token_path in paths[category]:
            if not os.path.exists(token_path):
                continue
            try:
                with open(token_path, "r", encoding="utf-8") as handle:
                    parsed = json.load(handle)
                if not isinstance(parsed, dict) or not _has_token_strings(parsed):
                    continue
                token_email = _extract_email(parsed)
                if wanted_email and token_email and token_email != wanted_email:
                    continue
                result[category] = parsed
                break
            except (OSError, ValueError):
                continue

    if not result["standaloneToken"] and result["cliToken"]:
        result["standaloneToken"] = json.loads(json.dumps(result["cliToken"]))
    if not result["cliToken"] and result["standaloneToken"]:
        result["cliToken"] = json.loads(json.dumps(result["standaloneToken"]))
    if not result["t3Token"] and result["cliToken"]:
        result["t3Token"] = json.loads(json.dumps(result["cliToken"]))
    if result["t3Token"]:
        result["t3Token"].pop("writer_id", None)
    return result


def _patch_token_email(file_tokens, email):
    for category in ("cliToken", "standaloneToken", "t3Token"):
        token = file_tokens.get(category)
        if isinstance(token, dict):
            token["id_token_email"] = email


def _patch_db_identity(db_tokens, email):
    if not email:
        return db_tokens

    ag_data = {}
    if db_tokens.get("google.google-antigravity"):
        parsed = _safe_json(db_tokens["google.google-antigravity"])
        if isinstance(parsed, dict):
            ag_data = parsed
    storage = ag_data.get("antigravity-storage")
    if not isinstance(storage, dict):
        storage = {}
        ag_data["antigravity-storage"] = storage
    storage["agy.onboarding.lastLoginUsername"] = email
    storage["jetski.onboarding.lastLoginUsername"] = email
    storage["agy.onboarding.lastLoginIsGcpTos"] = "false"
    storage["jetski.onboarding.lastLoginIsGcpTos"] = "false"
    db_tokens["google.google-antigravity"] = json.dumps(ag_data)

    status = {}
    if db_tokens.get("antigravityAuthStatus"):
        parsed = _safe_json(db_tokens["antigravityAuthStatus"])
        if isinstance(parsed, dict):
            status = parsed
    status["email"] = email
    if not isinstance(status.get("apiKey"), str):
        status["apiKey"] = ""
    db_tokens["antigravityAuthStatus"] = json.dumps(status)
    return db_tokens


def _build_db_tokens_for_restore(profile_tokens, current_tokens, email):
    output = dict(profile_tokens)

    ag_data = {}
    ag_raw = profile_tokens.get("google.google-antigravity", current_tokens.get("google.google-antigravity"))
    if ag_raw:
        parsed = _safe_json(ag_raw)
        if isinstance(parsed, dict):
            ag_data = parsed
    storage = ag_data.get("antigravity-storage")
    if not isinstance(storage, dict):
        storage = {}
        ag_data["antigravity-storage"] = storage
    storage["agy.onboarding.lastLoginUsername"] = email
    storage["jetski.onboarding.lastLoginUsername"] = email
    storage["agy.onboarding.lastLoginIsGcpTos"] = "false"
    storage["jetski.onboarding.lastLoginIsGcpTos"] = "false"
    output["google.google-antigravity"] = json.dumps(ag_data)

    status = {}
    if profile_tokens.get("antigravityAuthStatus"):
        parsed = _safe_json(profile_tokens["antigravityAuthStatus"])
        if isinstance(parsed, dict):
            status = parsed
    status["email"] = email
    if not isinstance(status.get("apiKey"), str):
        status["apiKey"] = ""
    output["antigravityAuthStatus"] = json.dumps(status)
    return output


def write_db_tokens(db_tokens, replace_session_keys=False, delete_keys=None, db_paths=None):
    paths = list(db_paths) if db_paths is not None else get_db_paths()
    if not paths:
        return {"skipped": True, "written": [], "failed": []}

    keys_to_delete = DB_SESSION_KEYS if replace_session_keys else [
        key for key in (delete_keys or []) if key in DB_SESSION_KEYS
    ]

    written = []
    failed = []
    skipped = []
    for db_path in paths:
        conn = None
        try:
            conn = sqlite3.connect(db_path, timeout=5)
            conn.execute("BEGIN IMMEDIATE")
            for key in keys_to_delete:
                conn.execute("DELETE FROM ItemTable WHERE key = ?", (key,))
            conn.executemany(
                "INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)",
                [(key, value) for key, value in db_tokens.items() if value is not None],
            )
            conn.commit()
            written.append(db_path)
        except sqlite3.Error as error:
            try:
                if conn:
                    conn.rollback()
            except sqlite3.Error:
                pass
            if "no such table" in str(error).lower() and "itemtable" in str(error).lower():
                skipped.append(f"{db_path}: missing ItemTable")
            else:
                failed.append(f"{db_path}: {error}")
        finally:
            if conn:
                conn.close()

    if not written and not failed:
        return {"skipped": True, "written": [], "failed": [], "skipped": skipped}
    if not written:
        raise RuntimeError("Could not write the Antigravity database. " + " | ".join(failed))
    if failed:
        raise RuntimeError("Antigravity database was only partially written. " + " | ".join(failed))
    return {"skipped": False, "written": written, "failed": failed, "skipped": skipped}


def write_db_snapshot(db_path, tokens):
    conn = sqlite3.connect(db_path, timeout=5)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for key in DB_AUTH_KEYS:
            value = tokens.get(key)
            if value is None:
                conn.execute("DELETE FROM ItemTable WHERE key = ?", (key,))
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)",
                    (key, value),
                )
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        raise
    finally:
        conn.close()


def write_file_tokens(file_tokens, email):
    normalized = normalize_file_tokens(file_tokens)
    if email:
        _patch_token_email(normalized, email)

    paths = get_token_file_paths()
    written = []
    removed = []
    failed = []
    t3_enabled = os.environ.get("AGY_SWITCH_T3", "1").strip().lower() not in ("0", "false", "no", "off")

    for category in FILE_CATEGORIES:
        if category == "t3Token" and not t3_enabled:
            continue
        token = normalized[category]
        targets = paths[category]

        if not token:
            # Never delete T3's copy as a side effect of a switch; T3 owns it.
            if category == "t3Token":
                continue
            for target in targets:
                try:
                    if os.path.exists(target):
                        os.unlink(target)
                        removed.append(target)
                except OSError as error:
                    failed.append(f"{target}: {error}")
            continue

        content = json.dumps(token, indent=2)
        for target in targets:
            try:
                _atomic_write(target, content, FILE_MODE)
                written.append(target)
            except Exception as error:
                if category == "t3Token":
                    warn(f"T3 token was not updated at {target}: {error}")
                else:
                    failed.append(f"{target}: {error}")

    if failed:
        raise RuntimeError("Could not update OAuth token files. " + " | ".join(failed))
    return {"written": written, "removed": removed}


def normalize_db_tokens_by_path(raw):
    output = {}
    if not isinstance(raw, dict):
        return output
    for db_path, tokens in raw.items():
        if not isinstance(tokens, dict):
            continue
        normalized = normalize_db_tokens(tokens)
        if normalized:
            output[db_path] = normalized
    return output


def merge_db_tokens_by_path(by_path):
    output = {}
    for tokens in by_path.values():
        for key, value in tokens.items():
            output.setdefault(key, value)
    return output


def capture_current_state(options=None):
    options = options or {}
    files = {}
    paths = get_token_file_paths()
    for category in FILE_CATEGORIES:
        for token_path in paths[category]:
            if not os.path.exists(token_path):
                files[token_path] = {"exists": False}
                continue
            try:
                with open(token_path, "r", encoding="utf-8") as handle:
                    content = handle.read()
                files[token_path] = {
                    "exists": True,
                    "content": content,
                    "mode": os.stat(token_path).st_mode & 0o777,
                }
            except OSError:
                files[token_path] = {"exists": None}

    databases = {
        store["path"]: {key: store["tokens"].get(key) for key in DB_AUTH_KEYS}
        for store in read_db_stores()
    }

    keyring = None
    if options.get("include_keyring"):
        provider = get_keyring_provider()
        if provider and getattr(provider, "available", False):
            record = get_keyring_credential({"refresh": True})
            keyring = dict(record) if record else {"absent": True, "target": KEYRING_TARGET}
    return {"files": files, "databases": databases, "keyring": keyring}


def restore_captured_state(captured):
    failed = []
    for file_path, value in captured.get("files", {}).items():
        try:
            if value.get("exists") is True:
                _atomic_write(file_path, value.get("content", ""), value.get("mode") or FILE_MODE)
            elif value.get("exists") is False and os.path.exists(file_path):
                os.unlink(file_path)
        except OSError as error:
            failed.append(f"{file_path}: {error}")
    for db_path, tokens in captured.get("databases", {}).items():
        try:
            write_db_snapshot(db_path, tokens)
        except sqlite3.Error as error:
            failed.append(f"{db_path}: {error}")

    if captured.get("keyring"):
        provider = get_keyring_provider()
        if provider and getattr(provider, "available", False):
            try:
                if captured["keyring"].get("absent"):
                    provider.delete(KEYRING_TARGET)
                else:
                    provider.write(captured["keyring"])
            except Exception as error:
                failed.append(f"keyring: {error}")

    if failed:
        warn("Rollback was incomplete: " + " | ".join(failed))
    return {"failed": failed}


def verify_restore(entry, options=None):
    options = options or {}
    email = entry["email"]
    wanted = canonical_email(email)
    files = [
        {
            "path": store["path"],
            "category": store["category"],
            "email": store["email"],
            "matches": canonical_email(store["email"]) == wanted,
        }
        for store in _read_file_stores()
    ]

    missing_files = []
    paths = get_token_file_paths()
    for category in FILE_CATEGORIES:
        if category == "t3Token":
            continue
        if not entry.get("file_tokens") or not entry["file_tokens"].get(category):
            continue
        for token_path in paths[category]:
            if not os.path.exists(token_path):
                missing_files.append({"path": token_path, "category": category})

    by_path = normalize_db_tokens_by_path(entry.get("db_tokens_by_path"))
    merged = normalize_db_tokens(entry.get("db_tokens") or {})
    claimed_db_paths = set(by_path)
    if not claimed_db_paths and merged:
        claimed_db_paths = set(get_db_paths())

    dbs = []
    for store in read_db_stores():
        identity_emails = store.get("identityEmails", [])
        claimed = store["path"] in claimed_db_paths
        has_auth_status = bool((store.get("tokens") or {}).get("antigravityAuthStatus"))
        if len(identity_emails) > 1:
            matches, reason = False, "identity-conflict"
        elif len(identity_emails) == 0:
            matches, reason = (not claimed), ("empty-identity" if claimed else "")
        else:
            matches = canonical_email(identity_emails[0]) == wanted
            reason = "" if matches else "identity-mismatch"
        if claimed and not has_auth_status:
            matches = False
            reason = reason or "missing-auth-status"
        dbs.append({
            "path": store["path"],
            "email": store["email"],
            "identityEmails": identity_emails,
            "claimed": claimed,
            "hasOauthToken": bool(store.get("hasOauthToken")),
            "hasAuthStatus": has_auth_status,
            "matches": matches,
            "reason": reason,
        })

    keyring_expected = options.get("keyringExpected")
    if keyring_expected is None:
        keyring_expected = bool(options.get("keyring"))
    keyring_expect_absent = bool(options.get("keyringExpectAbsent"))
    if keyring_expected:
        keyring = verify_keyring_record(options.get("keyring") or entry.get("keyring"))
    elif keyring_expect_absent:
        current = get_keyring_credential({"refresh": True})
        keyring = {
            "ok": not current,
            "matches": not current,
            "present": bool(current),
            "absent": not current,
            "expected": False,
            "email": current.get("email", "") if current else "",
            "target": KEYRING_TARGET,
        }
    else:
        keyring = {
            "ok": True,
            "matches": True,
            "present": False,
            "expected": False,
            "email": "",
            "target": KEYRING_TARGET,
        }
    files_ok = all((not file["email"]) or file["matches"] for file in files) and not missing_files
    dbs_ok = all(database["matches"] for database in dbs)
    keyring_ok = keyring["matches"] if keyring_expected else (
        (not keyring["present"]) if keyring_expect_absent else True
    )
    return {
        "ok": files_ok and dbs_ok and keyring_ok,
        "files": files,
        "missingFiles": missing_files,
        "dbs": dbs,
        "keyring": keyring,
        "keyringExpected": keyring_expected,
        "keyringExpectAbsent": keyring_expect_absent,
        "expectedDbPaths": sorted(claimed_db_paths),
    }


def write_profile_db_tokens(entry, email):
    db_paths = get_db_paths()
    if not db_paths:
        return {"skipped": True, "written": [], "failed": [], "reason": "no Antigravity database found"}

    by_path = normalize_db_tokens_by_path(entry.get("db_tokens_by_path") or {})
    merged = normalize_db_tokens(entry.get("db_tokens") or {})
    if not by_path and not merged:
        return {"skipped": True, "written": [], "failed": [], "reason": "profile has no database tokens"}

    written = []
    failed = []
    skipped_paths = []
    for db_path in db_paths:
        tokens = by_path.get(db_path, merged)
        if not tokens:
            continue
        current = read_db_store(db_path)
        if not current:
            skipped_paths.append(f"{db_path}: unreadable database or missing ItemTable")
            continue
        prepared = _build_db_tokens_for_restore(tokens, current["tokens"], email)
        try:
            result = write_db_tokens(prepared, db_paths=[db_path])
            written.extend(result["written"])
            skipped_paths.extend(result.get("skipped", []))
        except Exception as error:
            failed.append(str(error))

    if not written and failed:
        raise RuntimeError("Could not write the Antigravity database. " + " | ".join(failed))
    if failed:
        raise RuntimeError("Antigravity database was only partially written. " + " | ".join(failed))
    return {
        "skipped": not written and bool(skipped_paths),
        "written": written,
        "failed": failed,
        "skippedPaths": skipped_paths,
    }


def make_unique_label(profiles, email, requested_label):
    candidate = requested_label.strip() if isinstance(requested_label, str) and requested_label.strip() else email.split("@")[0]
    taken = {
        (profile.get("label") or "").strip().lower()
        for profile in profiles.values()
        if canonical_email(profile.get("email", "")) != canonical_email(email)
    }
    taken.discard("")
    if candidate.lower() not in taken:
        return candidate
    index = 2
    while f"{candidate} {index}".lower() in taken:
        index += 1
    return f"{candidate} {index}"


def snapshot_active_account(custom_label=None, manual_email=None):
    with acquire_switch_lock():
        session = detect_active_session(include_keyring=True)
        if not session["has_token"]:
            raise RuntimeError("No active Antigravity session was detected. Sign in first.")

        requested_email = normalize_email(manual_email) if manual_email else ""
        if manual_email and not requested_email:
            raise RuntimeError("The provided email address is not valid.")

        blocking = [
            conflict for conflict in session.get("conflicts", [])
            if conflict["type"] in ("multiple-emails", "database-identity-mismatch")
        ]
        if blocking:
            detail = " | ".join(
                f"{conflict.get('path')}: {' vs '.join(conflict.get('emails', []))}"
                if conflict["type"] == "database-identity-mismatch"
                else "emails: " + " vs ".join(conflict.get("emails", []))
                for conflict in blocking
            )
            raise RuntimeError(
                f"The Antigravity stores disagree about the active account ({detail}). "
                "Resolve the conflict before saving a profile."
            )

        evidence_emails = unique_strings([
            email
            for store in session.get("stores", [])
            for email in (store.get("identityEmails", []) if store["kind"] == "database" else [store.get("email")])
        ])
        email = requested_email or session["email"]
        if not email:
            raise RuntimeError(
                "An active session was found, but its email could not be determined. "
                "Sign in again or provide the email explicitly."
            )

        profiles = load_profiles()
        if requested_email:
            wanted = canonical_email(requested_email)
            evidence_match = any(canonical_email(candidate) == wanted for candidate in evidence_emails)
            existing_identity = find_profile_by_identity(profiles, {"email": requested_email})
            if not evidence_match and not existing_identity and evidence_emails:
                raise RuntimeError(
                    f"The active session belongs to {', '.join(evidence_emails)}, not {requested_email}."
                )

        db_stores = read_db_stores()
        conflicting_dbs = [store for store in db_stores if store.get("identityConflict")]
        if conflicting_dbs:
            detail = " | ".join(
                f"{store['path']}: {' vs '.join(store.get('identityEmails', []))}"
                for store in conflicting_dbs
            )
            raise RuntimeError(
                f"The Antigravity database contains conflicting identities ({detail}). "
                "Sign in again before saving a profile."
            )

        matching = [
            store for store in db_stores
            if any(canonical_email(candidate) == canonical_email(email) for candidate in store.get("identityEmails", []))
        ]
        empty_identity = [
            store for store in db_stores
            if not store.get("identityConflict") and not store.get("identityEmails")
        ]
        if db_stores and not matching and not empty_identity:
            warn("No database matched the active email; the profile was saved without database identity. Sign in live and save it again.")
        if empty_identity:
            warn(f"The profile will write the active identity to {len(empty_identity)} empty database(s).")
        selected = list(matching)
        for store in empty_identity:
            if store not in selected:
                selected.append(store)
        db_tokens_by_path = {}
        for store in selected:
            tokens = normalize_db_tokens(store["tokens"])
            _patch_db_identity(tokens, email)
            db_tokens_by_path[store["path"]] = tokens
        db_tokens = merge_db_tokens_by_path(db_tokens_by_path)
        has_db_identity = any(
            tokens.get("antigravityAuthStatus") or tokens.get("google.google-antigravity")
            for tokens in db_tokens_by_path.values()
        )
        if db_stores and not has_db_identity:
            warn("Profile saved without an Antigravity database identity (antigravityAuthStatus); sign in live and save it again before switching.")

        file_tokens = read_current_file_tokens(email)
        if not any(file_tokens.values()):
            raise RuntimeError("No OAuth token files were found for the active session.")
        _patch_token_email(file_tokens, email)
        file_tokens, tokens_refreshed = refresh_file_tokens_map(file_tokens, email)
        if tokens_refreshed:
            warn(
                f"Refreshed expired OAuth access token(s) for {email} before saving. "
                "The vault now carries a valid access token."
            )
        keyring_provider = get_keyring_provider()
        current_keyring = (
            get_keyring_credential({"refresh": True})
            if keyring_provider and getattr(keyring_provider, "available", False)
            else None
        )
        keyring_policy = get_keyring_policy({"credentialPresent": bool(current_keyring)})
        keyring = None
        if current_keyring and canonical_email(current_keyring["email"]) == canonical_email(email):
            keyring = current_keyring
        elif current_keyring and keyring_policy["required"]:
            raise RuntimeError(
                f"The Windows keyring belongs to {current_keyring['email']}, not {email}. "
                "Sign in again or resolve the keyring conflict before saving a profile."
            )
        elif current_keyring:
            warn(
                f"The Windows keyring belongs to {current_keyring['email']}; "
                "the profile was saved without it and the keyring was left untouched."
            )
        elif keyring_policy["required"]:
            warn("Profile saved without the required Windows keyring; capture one before switching Windows surfaces.")
        completeness = assess_profile_completeness(
            {
                "file_tokens": file_tokens,
                "db_tokens_by_path": db_tokens_by_path,
                "keyring": keyring,
            },
            keyring_policy,
        )
        complete = completeness["complete"]

        fingerprints = {}
        for category in FILE_CATEGORIES:
            token = file_tokens.get(category)
            if not token:
                continue
            fingerprint = token_fingerprint(token)
            if fingerprint:
                fingerprints[category] = fingerprint
        if keyring and keyring.get("refreshFingerprint"):
            fingerprints["keyring"] = keyring["refreshFingerprint"]
        account_id = (
            fingerprints.get("standaloneToken")
            or fingerprints.get("cliToken")
            or fingerprints.get("oauthCreds")
            or fingerprints.get("keyring")
            or canonical_email(email)
        )

        for category in FILE_CATEGORIES:
            for token_path in get_token_file_paths()[category]:
                try:
                    if os.path.exists(token_path):
                        os.chmod(token_path, FILE_MODE)
                except OSError:
                    pass

        previous = profiles.get(email, {})
        raw_label = custom_label.strip() if isinstance(custom_label, str) and custom_label.strip() else (
            previous.get("label") or email.split("@")[0]
        )
        aliases = [
            alias for alias in unique_strings([*(previous.get("aliases") or []), email])
            if normalize_email(alias) != normalize_email(email)
        ]
        entry = dict(previous)
        entry.update({
            "schema": PROFILE_SCHEMA_VERSION,
            "email": email,
            "label": make_unique_label(profiles, email, raw_label),
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "complete": complete,
            "completeness": completeness,
            "aliases": aliases,
            "account_id": previous.get("account_id") or account_id,
            "fingerprints": {**(previous.get("fingerprints") or {}), **fingerprints},
            "db_tokens": db_tokens,
            "db_tokens_by_path": db_tokens_by_path,
            "file_tokens": file_tokens,
            "tokens": db_tokens,
            "keyring": keyring,
        })

        existing = find_profile_by_identity(profiles, entry)
        if existing and normalize_email(existing["email"]) != normalize_email(email):
            entry = merge_profile_entries(existing, entry)
            profiles[existing["email"]] = entry
            profiles.pop(email, None)
            warn(f"Merged {email} into the existing profile {existing['email']} because they share the same identity.")
        else:
            profiles[email] = entry
        save_profiles(profiles)

        for db_path, tokens in db_tokens_by_path.items():
            try:
                write_db_tokens(tokens, db_paths=[db_path])
            except Exception as error:
                warn(f"Could not persist the database identity for {db_path}: {error}")

        return entry


def refresh_profile_metadata(entry, verification):
    if not verification.get("ok"):
        return None
    profiles = load_profiles()
    existing = find_profile_by_identity(profiles, {"email": entry["email"]})
    if not existing:
        return None

    email = entry["email"]
    wanted = canonical_email(email)
    file_tokens = read_current_file_tokens(email)
    if not any(file_tokens.values()):
        return None
    _patch_token_email(file_tokens, email)

    db_tokens_by_path = {}
    for store in read_db_stores():
        if not any(canonical_email(candidate) == wanted for candidate in store.get("identityEmails", [])):
            continue
        tokens = normalize_db_tokens(store["tokens"])
        _patch_db_identity(tokens, email)
        if tokens:
            db_tokens_by_path[store["path"]] = tokens
    db_tokens = merge_db_tokens_by_path(db_tokens_by_path)

    keyring = get_keyring_credential({"refresh": True})
    keyring_policy = get_keyring_policy({"credentialPresent": bool(keyring)})
    if keyring and canonical_email(keyring["email"]) != wanted:
        warn(f"The Windows keyring belongs to {keyring['email']}; the profile was not refreshed with it.")
    fingerprints = {}
    for category in FILE_CATEGORIES:
        token = file_tokens.get(category)
        if not token:
            continue
        fingerprint = token_fingerprint(token)
        if fingerprint:
            fingerprints[category] = fingerprint
    if keyring and canonical_email(keyring["email"]) == wanted and keyring.get("refreshFingerprint"):
        fingerprints["keyring"] = keyring["refreshFingerprint"]
    account_id = (
        fingerprints.get("standaloneToken")
        or fingerprints.get("cliToken")
        or fingerprints.get("oauthCreds")
        or fingerprints.get("keyring")
        or canonical_email(email)
    )
    completeness = assess_profile_completeness(
        {
            "file_tokens": file_tokens,
            "db_tokens_by_path": db_tokens_by_path,
            "keyring": keyring if keyring and canonical_email(keyring["email"]) == wanted else existing.get("keyring"),
        },
        keyring_policy,
    )
    complete = bool(existing.get("complete")) or completeness["complete"]

    refreshed = dict(existing)
    refreshed.update({
        "schema": PROFILE_SCHEMA_VERSION,
        "email": existing["email"],
        "complete": complete,
        "completeness": completeness,
        "fingerprints": {**(existing.get("fingerprints") or {}), **fingerprints},
        "account_id": existing.get("account_id") or account_id,
        "db_tokens": db_tokens,
        "db_tokens_by_path": db_tokens_by_path,
        "file_tokens": file_tokens,
        "tokens": db_tokens,
        "keyring": keyring if keyring and canonical_email(keyring["email"]) == wanted else existing.get("keyring"),
    })
    profiles[existing["email"]] = refreshed
    try:
        save_profiles(profiles)
    except Exception as error:
        warn(f"Could not refresh the profile metadata: {error}")
    return refreshed


def restore_profile(profile):
    entry = normalize_profile_entry(profile, profile.get("email") if isinstance(profile, dict) else None)
    if not entry:
        raise RuntimeError("Invalid or incomplete profile.")
    entry, tokens_refreshed = refresh_profile_tokens(entry)
    if tokens_refreshed:
        warn(
            f"Refreshed expired OAuth access token(s) for {entry['email']} before switching. "
            "This avoids a refresh storm across the IDE, Desktop and CLI."
        )

    keyring_provider = get_keyring_provider()
    current_keyring = (
        get_keyring_credential({"refresh": True})
        if keyring_provider and getattr(keyring_provider, "available", False)
        else None
    )
    keyring_policy = get_keyring_policy({"credentialPresent": bool(current_keyring)})
    keyring_plan = plan_keyring_restore(entry, keyring_policy, current_keyring)
    keyring = None
    keyring_status = keyring_plan["action"]
    if keyring_status == "write":
        keyring = normalize_keyring_record(entry.get("keyring"), entry["email"])
        if not keyring:
            keyring_status = "invalid"
            warn(f"Profile {entry['email']} carries an invalid keyring; it was not written.")
            if keyring_policy["required"]:
                raise RuntimeError(f"Profile {entry['email']} carries an invalid Windows keyring.")
            if (
                current_keyring
                and canonical_email(current_keyring["email"]) != canonical_email(entry["email"])
            ):
                keyring_status = "delete"
                warn(f"The foreign Windows keyring ({current_keyring['email']}) will be removed instead.")
    elif keyring_status == "derive":
        keyring = normalize_keyring_record(keyring_plan.get("record"), entry["email"])
        if not keyring:
            keyring_status = "invalid"
            warn(f"Could not derive a valid keyring for {entry['email']}; the Windows credential was left untouched.")
        else:
            warn(f"Derived the Windows keyring for {entry['email']} from its profile token.")
    elif keyring_status == "delete":
        warn(
            f"The Windows keyring belonged to {keyring_plan.get('currentEmail') or 'another account'}; "
            f"it will be removed so it cannot override {entry['email']}."
        )
    elif keyring_status == "missing":
        warn(f"Profile {entry['email']} has no captured keyring; Windows surfaces may need one live sign-in.")
    elif keyring_status == "unavailable":
        warn(f"Profile {entry['email']} carries a keyring, but the keyring provider is unavailable; it was not written.")

    with acquire_switch_lock():
        captured = capture_current_state({"include_keyring": True})
        try:
            file_result = write_file_tokens(entry["file_tokens"], entry["email"])
            db_result = write_profile_db_tokens(entry, entry["email"])
            if keyring:
                keyring_provider.write(keyring)
            elif keyring_status == "delete":
                keyring_provider.delete(KEYRING_TARGET)
            verification = verify_restore(entry, {
                "keyring": keyring,
                "keyringExpected": bool(keyring),
                "keyringExpectAbsent": keyring_status == "delete",
            })
            if not verification["ok"]:
                diverged = [
                    f"{file['path']}={file['email']}"
                    for file in verification["files"] if file["email"] and not file["matches"]
                ] + [
                    f"{database['path']}={' vs '.join(database.get('identityEmails', []))} ({database.get('reason') or 'mismatch'})"
                    for database in verification["dbs"] if not database["matches"]
                ] + [
                    f"{missing['path']}=missing"
                    for missing in verification["missingFiles"]
                ] + (
                    [f"keyring={verification['keyring'].get('email') or 'missing'} expected {entry['email']}"]
                    if verification.get("keyringExpected") and not verification["keyring"]["matches"]
                    else []
                ) + (
                    [f"keyring={verification['keyring'].get('email') or 'present'} expected absent"]
                    if verification.get("keyringExpectAbsent") and verification["keyring"].get("present")
                    else []
                )
                raise RuntimeError(
                    "Switch verification failed after writing. "
                    + (" | ".join(diverged) if diverged else "stores did not converge")
                )

            write_switch_state(build_switch_state(entry, verification, {
                "keyring": keyring,
                "keyringStatus": keyring_status,
                "keyringPolicy": keyring_policy["policy"],
                "mustConverge": keyring_policy.get("mustConverge"),
            }))
            t3_sync = os.environ.get("AGY_SWITCH_T3", "1").strip().lower() not in ("0", "false", "no", "off")
            t3_restart = {"found": 0, "restarted": [], "failed": [], "skipped": "disabled"}
            if t3_sync and os.environ.get("AGY_SWITCH_RESTART_T3", "1").strip().lower() not in ("0", "false", "no", "off"):
                t3_restart = restart_t3_acp()
                if t3_restart.get("restarted"):
                    warn(
                        f"T3 Antigravity provider restarted ({len(t3_restart['restarted'])} process(es)); "
                        "new T3 sessions will use the new account."
                    )
            refreshed_profile = refresh_profile_metadata(entry, verification)
            completeness = assess_profile_completeness(
                {**entry, "keyring": keyring},
                keyring_policy,
            )
            return {
                "email": entry["email"],
                "db": db_result,
                "files": file_result,
                "keyring": redacted_keyring_record(keyring) if keyring else None,
                "keyringStatus": keyring_status,
                "keyringPolicy": keyring_policy["policy"],
                "keyringRequired": bool(keyring_policy["required"]),
                "keyringMustConverge": bool(keyring_policy.get("mustConverge")),
                "verification": verification,
                "completeness": completeness,
                "complete": bool(entry.get("complete")) or completeness["complete"],
                "t3": t3_restart,
                "profile": refreshed_profile,
            }
        except Exception as error:
            rollback = restore_captured_state(captured)
            if rollback["failed"]:
                raise RuntimeError(f"{error} (rollback incomplete: {' | '.join(rollback['failed'])})")
            raise


def build_login_profile(email, label=None):
    wanted = canonical_email(email)
    stores = [
        store for store in _read_file_stores()
        if canonical_email(store.get("email", "")) == wanted
    ]
    if not stores:
        raise RuntimeError(f"No token file was found for {email}. Sign in first.")
    store = max(stores, key=lambda item: item.get("mtimeMs", 0))
    try:
        with open(store["path"], "r", encoding="utf-8") as handle:
            parsed = json.load(handle)
    except (OSError, ValueError) as error:
        raise RuntimeError(f"Could not read the fresh login token: {error}")
    if not _has_token_strings(parsed):
        raise RuntimeError("The fresh login token is not usable.")
    email = normalize_email(email) or _extract_email(parsed)
    if not email:
        raise RuntimeError("Could not determine the email of the fresh login.")

    file_tokens = normalize_file_tokens({store["category"]: parsed})
    _patch_token_email(file_tokens, email)

    profiles = load_profiles()
    db_tokens_by_path = {}
    for db_store in read_db_stores():
        tokens = normalize_db_tokens(db_store["tokens"])
        _patch_db_identity(tokens, email)
        db_tokens_by_path[db_store["path"]] = tokens
    db_tokens = merge_db_tokens_by_path(db_tokens_by_path)
    keyring_provider = get_keyring_provider()
    current_keyring = (
        get_keyring_credential({"refresh": True})
        if keyring_provider and getattr(keyring_provider, "available", False)
        else None
    )
    keyring_policy = get_keyring_policy({"credentialPresent": bool(current_keyring)})
    keyring = None
    if current_keyring and canonical_email(current_keyring["email"]) == canonical_email(email):
        keyring = current_keyring
    elif current_keyring and keyring_policy["required"]:
        raise RuntimeError(
            f"The Windows keyring belongs to {current_keyring['email']}, not {email}. "
            "Sign in again before adopting this login."
        )
    elif current_keyring:
        warn(
            f"The Windows keyring belongs to {current_keyring['email']}; "
            "the login profile was saved without it."
        )
    elif keyring_policy["required"]:
        warn("The fresh login has no required Windows keyring; Windows surfaces may need one live sign-in.")
    completeness = assess_profile_completeness(
        {
            "file_tokens": file_tokens,
            "db_tokens_by_path": db_tokens_by_path,
            "keyring": keyring,
        },
        keyring_policy,
    )
    complete = completeness["complete"]

    fingerprints = {}
    for category in FILE_CATEGORIES:
        token = file_tokens.get(category)
        if not token:
            continue
        fingerprint = token_fingerprint(token)
        if fingerprint:
            fingerprints[category] = fingerprint
    if keyring and keyring.get("refreshFingerprint"):
        fingerprints["keyring"] = keyring["refreshFingerprint"]
    account_id = (
        fingerprints.get("standaloneToken")
        or fingerprints.get("cliToken")
        or fingerprints.get("oauthCreds")
        or fingerprints.get("keyring")
        or canonical_email(email)
    )
    raw_label = label.strip() if isinstance(label, str) and label.strip() else email.split("@")[0]

    return {
        "schema": PROFILE_SCHEMA_VERSION,
        "email": email,
        "label": make_unique_label(profiles, email, raw_label),
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "complete": complete,
        "completeness": completeness,
        "aliases": [],
        "account_id": account_id,
        "fingerprints": fingerprints,
        "db_tokens": db_tokens,
        "db_tokens_by_path": db_tokens_by_path,
        "file_tokens": file_tokens,
        "tokens": db_tokens,
        "keyring": keyring,
    }


def adopt_login_session(email, label=None):
    entry = build_login_profile(email, label)
    result = restore_profile(entry)

    with acquire_switch_lock():
        profiles = load_profiles()
        existing = find_profile_by_identity(profiles, entry)
        if existing and normalize_email(existing["email"]) != normalize_email(entry["email"]):
            saved = merge_profile_entries(existing, entry)
            profiles[existing["email"]] = saved
            profiles.pop(entry["email"], None)
        else:
            saved = dict(entry)
            profiles[entry["email"]] = saved
        save_profiles(profiles)
    return {"entry": saved, "result": result}


def clear_session_tokens():
    with acquire_switch_lock():
        return _clear_session_tokens_unlocked()


def _clear_session_tokens_unlocked():
    failed = []

    for db_path in get_db_paths():
        conn = None
        try:
            conn = sqlite3.connect(db_path, timeout=5)
            conn.execute("BEGIN IMMEDIATE")
            for key in DB_SESSION_KEYS:
                conn.execute("DELETE FROM ItemTable WHERE key = ?", (key,))
            row = conn.execute(
                "SELECT value FROM ItemTable WHERE key = 'google.google-antigravity'"
            ).fetchone()
            if row and row[0]:
                parsed = _safe_json(_to_text(row[0]))
                if isinstance(parsed, dict) and isinstance(parsed.get("antigravity-storage"), dict):
                    storage = parsed["antigravity-storage"]
                    for key in (
                        "agy.onboarding.lastLoginUsername",
                        "jetski.onboarding.lastLoginUsername",
                        "onboarding.lastLoginUsername",
                        "lastLoginUsername",
                        "agy.onboarding.lastLoginIsGcpTos",
                        "jetski.onboarding.lastLoginIsGcpTos",
                    ):
                        storage.pop(key, None)
                    conn.execute(
                        "INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)",
                        ("google.google-antigravity", json.dumps(parsed)),
                    )
            conn.commit()
        except sqlite3.Error as error:
            try:
                if conn:
                    conn.rollback()
            except sqlite3.Error:
                pass
            failed.append(f"{db_path}: {error}")
        finally:
            if conn:
                conn.close()

    paths = get_token_file_paths()
    for category in FILE_CATEGORIES:
        for token_path in paths[category]:
            try:
                if os.path.exists(token_path):
                    os.unlink(token_path)
            except OSError as error:
                failed.append(f"{token_path}: {error}")

    provider = get_keyring_provider()
    if provider and getattr(provider, "available", False):
        credential = get_keyring_credential({"refresh": False})
        if credential:
            try:
                provider.delete(KEYRING_TARGET)
            except Exception as error:
                failed.append(f"keyring: {error}")

    for failure in clear_switch_state()["failed"]:
        failed.append(failure)

    if failed:
        raise RuntimeError("Could not clear every session store. " + " | ".join(failed))


def classify_surface_command(command):
    text = str(command or "")
    if not text:
        return None
    if re.search(r"Antigravity IDE\.exe", text, re.IGNORECASE):
        if "--type=" in text:
            return None
        return {"kind": "ide-win", "label": "Antigravity IDE (Windows UI)"}
    if re.search(r"(^|[\\/])Antigravity\.exe", text, re.IGNORECASE):
        if "--type=" in text:
            return None
        return {"kind": "desktop-win", "label": "Antigravity Desktop 2.0 (Windows UI)"}
    if re.search(r"language_server", text) and re.search(r"--app_data_dir\s+antigravity", text):
        return {"kind": "desktop-wsl", "label": "Antigravity Desktop 2.0 (WSL backend)"}
    if re.search(r"antigravity-ide-server|server-main\.js", text):
        if re.search(
            r"bootstrap-fork|--type=extensionHost|--type=fileWatcher|--type=ptyHost|"
            r"--type=renderer|--type=nodeService|--type=utility|--type=gpu-process",
            text,
        ):
            return None
        if re.search(r"server-main\.js", text) and re.search(r"--start-server", text):
            return {"kind": "ide-wsl", "label": "Antigravity IDE (WSL server)"}
        return None
    if re.search(r"(^|[\\/])antigravity\s+acp\b", text) and ".t3/" in text:
        return {"kind": "t3-acp", "label": "T3 Antigravity provider (ACP)"}
    if re.search(r"(^|[\\/])agy(?:\.exe)?\s+--hub", text, re.IGNORECASE):
        return {"kind": "agent-hub", "label": "Antigravity agent hub"}
    if re.search(r"(^|[\\/])agy(?:\.exe)?(?:\s|$)", text, re.IGNORECASE) and "--hub" not in text:
        return {"kind": "cli", "label": "Antigravity CLI (agy)"}
    return None


def _parse_proc_start_time(proc_root, pid, boot_time_ms, clock_ticks):
    with open(os.path.join(proc_root, str(pid), "stat"), "r", encoding="utf-8") as handle:
        stat_line = handle.read()
    close = stat_line.rfind(")")
    if close < 0:
        return 0
    fields = stat_line[close + 2:].split()
    try:
        start_ticks = float(fields[19])
    except (IndexError, ValueError):
        return 0
    if not boot_time_ms:
        return 0
    return boot_time_ms + (start_ticks / (clock_ticks or 100)) * 1000


def _linux_boot_time_ms():
    try:
        with open("/proc/stat", "r", encoding="utf-8") as handle:
            match = re.search(r"^btime\s+(\d+)", handle.read(), re.MULTILINE)
        return int(match.group(1)) * 1000 if match else 0
    except OSError:
        return 0


def _linux_clock_ticks():
    try:
        return os.sysconf("SC_CLK_TCK") or 100
    except (ValueError, OSError):
        return 100


def _list_linux_surfaces(proc_root="/proc", boot_time_ms=None, clock_ticks=None):
    boot = _linux_boot_time_ms() if boot_time_ms is None else boot_time_ms
    ticks = _linux_clock_ticks() if clock_ticks is None else clock_ticks
    surfaces = []
    try:
        pids = [name for name in os.listdir(proc_root) if name.isdigit()]
    except OSError:
        return surfaces

    for pid in pids:
        try:
            with open(os.path.join(proc_root, pid, "cmdline"), "r", encoding="utf-8", errors="replace") as handle:
                command = handle.read().replace("\0", " ").strip()
        except OSError:
            continue
        surface = classify_surface_command(command)
        if not surface:
            continue
        try:
            started_at_ms = _parse_proc_start_time(proc_root, pid, boot, ticks)
        except OSError:
            started_at_ms = 0
        ppid = 0
        try:
            with open(os.path.join(proc_root, pid, "status"), "r", encoding="utf-8", errors="replace") as handle:
                match = re.search(r"^PPid:\s*(\d+)", handle.read(), re.MULTILINE)
            if match:
                ppid = int(match.group(1))
        except OSError:
            ppid = 0
        surfaces.append({
            "pid": int(pid),
            "ppid": ppid,
            "kind": surface["kind"],
            "label": surface["label"],
            "command": command,
            "startedAtMs": started_at_ms,
            "startedAt": datetime.fromtimestamp(started_at_ms / 1000, timezone.utc).isoformat() if started_at_ms else "",
            "source": "linux",
        })
    return surfaces


def _parse_windows_date(value):
    if isinstance(value, (int, float)):
        return value * 1000 if value < 1e12 else value
    if isinstance(value, str):
        match = re.search(r"/Date\((\d+)\)/", value)
        if match:
            return int(match.group(1))
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000
        except ValueError:
            return 0
    return 0


def _list_windows_surfaces():
    script = (
        "@(Get-CimInstance Win32_Process -Filter \"Name='Antigravity.exe' OR Name='Antigravity IDE.exe'\" "
        "| Select-Object ProcessId,Name,CreationDate,CommandLine) | ConvertTo-Json -Compress"
    )
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return []
        parsed = json.loads(result.stdout)
        items = parsed if isinstance(parsed, list) else ([parsed] if parsed else [])
        surfaces = []
        for item in items:
            surface = classify_surface_command(item.get("CommandLine") or item.get("Name") or "")
            if not surface:
                continue
            started_at_ms = _parse_windows_date(item.get("CreationDate"))
            surfaces.append({
                "pid": int(item.get("ProcessId") or 0),
                "kind": surface["kind"],
                "label": surface["label"],
                "command": item.get("CommandLine") or item.get("Name") or "",
                "startedAtMs": started_at_ms,
                "startedAt": datetime.fromtimestamp(started_at_ms / 1000, timezone.utc).isoformat() if started_at_ms else "",
                "source": "windows",
            })
        return surfaces
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def _list_mac_surfaces():
    try:
        result = subprocess.run(
            ["ps", "-axo", "pid=,lstart=,command="],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if result.returncode != 0:
            return []
        surfaces = []
        for line in result.stdout.splitlines():
            match = re.match(
                r"^(\d+)\s+(\w{3}\s+\w{3}\s+\d+\s+\d{2}:\d{2}:\d{2}\s+\d{4})\s+(.*)$",
                line.strip(),
            )
            if not match:
                continue
            surface = classify_surface_command(match.group(3))
            if not surface:
                continue
            try:
                started_at_ms = datetime.strptime(match.group(2), "%a %b %d %H:%M:%S %Y").timestamp() * 1000
            except ValueError:
                started_at_ms = 0
            surfaces.append({
                "pid": int(match.group(1)),
                "kind": surface["kind"],
                "label": surface["label"],
                "command": match.group(3),
                "startedAtMs": started_at_ms,
                "startedAt": datetime.fromtimestamp(started_at_ms / 1000, timezone.utc).isoformat() if started_at_ms else "",
                "source": "mac",
            })
        return surfaces
    except (OSError, subprocess.SubprocessError):
        return []


_SURFACE_CACHE = {"at": 0.0, "value": []}


def get_running_surfaces(refresh=False):
    if not refresh and _SURFACE_CACHE["value"] and time.monotonic() - _SURFACE_CACHE["at"] < 30:
        return json.loads(json.dumps(_SURFACE_CACHE["value"]))
    surfaces = []
    if os.name == "posix":
        surfaces.extend(_list_linux_surfaces())
        surfaces.extend(_list_windows_surfaces())
    elif os.name == "nt":
        surfaces.extend(_list_windows_surfaces())
    if sys.platform == "darwin":
        surfaces.extend(_list_mac_surfaces())
    _SURFACE_CACHE["at"] = time.monotonic()
    _SURFACE_CACHE["value"] = surfaces
    return json.loads(json.dumps(surfaces))


def evaluate_surfaces(surfaces, applied_at):
    applied_at_ms = 0
    if applied_at:
        try:
            applied_at_ms = datetime.fromisoformat(applied_at.replace("Z", "+00:00")).timestamp() * 1000
        except ValueError:
            applied_at_ms = 0
    counts = {}
    enriched = []
    for surface in surfaces or []:
        try:
            started_at_ms = int(surface.get("startedAtMs") or 0)
        except (TypeError, ValueError):
            started_at_ms = 0
        if not started_at_ms and surface.get("startedAt"):
            try:
                started_at_ms = datetime.fromisoformat(surface["startedAt"].replace("Z", "+00:00")).timestamp() * 1000
            except ValueError:
                started_at_ms = 0
        kind = surface.get("kind", "unknown")
        counts[kind] = counts.get(kind, 0) + 1
        orphan = bool(
            kind == "agent-hub"
            and int(surface.get("ppid") or 0) == 1
        )
        enriched.append({
            **surface,
            "startedAtMs": started_at_ms,
            "startedAt": datetime.fromtimestamp(started_at_ms / 1000, timezone.utc).isoformat() if started_at_ms else surface.get("startedAt", ""),
            "orphan": orphan,
            "stale": bool(applied_at_ms and started_at_ms and started_at_ms < applied_at_ms),
        })
    main_surface_kinds = {"desktop-wsl", "ide-wsl", "desktop-win", "ide-win"}
    duplicates = [
        {"kind": kind, "count": count}
        for kind, count in counts.items()
        if count > 1 and kind in main_surface_kinds
    ]
    orphan_hubs = [surface for surface in enriched if surface["orphan"]]
    return {
        "appliedAt": applied_at or "",
        "surfaces": enriched,
        "stale": [surface for surface in enriched if surface["stale"]],
        "restartRequired": [
            surface for surface in enriched
            if surface["stale"] and not surface["orphan"]
        ],
        "orphanHubs": orphan_hubs,
        "duplicates": duplicates,
    }


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def restart_t3_acp(timeout=3.0):
    """Terminate T3's Antigravity ACP servers so they reload the token file."""
    if os.name != "posix":
        return {"found": 0, "restarted": [], "failed": [], "skipped": "unsupported-platform"}
    try:
        surfaces = [surface for surface in _list_linux_surfaces() if surface.get("kind") == "t3-acp"]
    except Exception as error:
        return {"found": 0, "restarted": [], "failed": [str(error)]}
    pids = [surface["pid"] for surface in surfaces]
    if not pids:
        return {"found": 0, "restarted": [], "failed": []}
    failed = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as error:
            failed.append(f"{pid}: {error}")
    deadline = time.time() + max(float(timeout), 0.0)
    while time.time() < deadline and any(_pid_alive(pid) for pid in pids):
        time.sleep(0.1)
    for pid in pids:
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError as error:
                failed.append(f"{pid}: {error}")
    return {"found": len(pids), "restarted": pids, "failed": failed}


def get_permission_warnings():
    if os.name == "nt":
        return []
    warnings = []
    targets = list(get_profiles_file_paths())
    for paths in get_token_file_paths().values():
        targets.extend(paths)
    for file_path in dict.fromkeys(targets):
        if file_path.startswith("/mnt/c/"):
            continue
        try:
            mode = os.stat(file_path).st_mode & 0o777
        except OSError:
            continue
        if mode & 0o077:
            warnings.append({
                "path": file_path,
                "mode": format(mode, "o"),
                "reason": "group/other permissions are set; expected 600",
            })
    return warnings


def _is_wsl_environment():
    if os.name != "posix" or sys.platform != "linux":
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        with open("/proc/version", "r", encoding="utf-8", errors="replace") as handle:
            return "microsoft" in handle.read().lower()
    except OSError:
        return False


_WINDOWS_KEYRING_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class AgyCredReader {
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    public struct CREDENTIAL {
        public uint Flags;
        public uint Type;
        public string TargetName;
        public string Comment;
        public System.Runtime.InteropServices.ComTypes.FILETIME LastWritten;
        public uint CredentialBlobSize;
        public IntPtr CredentialBlob;
        public uint Persist;
        public uint AttributeCount;
        public IntPtr Attributes;
        public string TargetAlias;
        public string UserName;
    }
    [DllImport("advapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    public static extern bool CredRead(string target, uint type, uint flags, out IntPtr credential);
    [DllImport("advapi32.dll", SetLastError = true)]
    public static extern void CredFree(IntPtr credential);
}
"@
$target = '__AGY_KEYRING_TARGET__'
$ptr = [IntPtr]::Zero
if (-not [AgyCredReader]::CredRead($target, 1, 0, [ref]$ptr)) {
    [pscustomobject]@{ Found = $false } | ConvertTo-Json -Compress
    exit 0
}
try {
    $cred = [Runtime.InteropServices.Marshal]::PtrToStructure($ptr, [type][AgyCredReader+CREDENTIAL])
    $bytes = New-Object byte[] $cred.CredentialBlobSize
    if ($cred.CredentialBlobSize -gt 0 -and $cred.CredentialBlob -ne [IntPtr]::Zero) {
        [Runtime.InteropServices.Marshal]::Copy($cred.CredentialBlob, $bytes, 0, $bytes.Length)
    }
    $utf8 = [Text.Encoding]::UTF8.GetString($bytes)
    $raw = $utf8
    $decoded = $null
    try { $decoded = $utf8 | ConvertFrom-Json } catch { }
    if (-not $decoded) {
        $unicode = [Text.Encoding]::Unicode.GetString($bytes)
        try {
            $decoded = $unicode | ConvertFrom-Json
            $raw = $unicode
        } catch { }
    }
    $email = ''
    if ($decoded) {
        if ($decoded.id_token_email) { $email = [string]$decoded.id_token_email }
        elseif ($decoded.email) { $email = [string]$decoded.email }
        elseif ($decoded.token -and $decoded.token.email) { $email = [string]$decoded.token.email }
    }
    if ($email) {
        $emails = @($email)
    } else {
        $emails = [regex]::Matches($raw, '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}') |
            ForEach-Object { $_.Value } | Sort-Object -Unique
    }
    [pscustomobject]@{
        Found = $true
        TargetName = $cred.TargetName
        UserName = $cred.UserName
        BlobLength = $cred.CredentialBlobSize
        Persist = $cred.Persist
        Raw = $raw
        Email = $email
        Emails = @($emails)
        HasRefresh = ($raw -match 'refresh_token')
        HasAccess = ($raw -match 'access_token')
        HasIdToken = ($raw -match 'id_token')
    } | ConvertTo-Json -Depth 4 -Compress
}
finally {
    [AgyCredReader]::CredFree($ptr)
}
'''


KEYRING_TARGET = "gemini:antigravity"
KEYRING_TEST_TARGET = "gemini:antigravity.test"


def parse_keyring_report(payload):
    found = bool(payload and payload.get("Found"))
    raw_emails = payload.get("Emails") if payload else None
    if isinstance(raw_emails, list):
        emails = raw_emails
    elif raw_emails:
        emails = [raw_emails]
    else:
        emails = []
    email = normalize_email(
        (payload.get("Email") if payload else "")
        or next((value for value in emails if isinstance(value, str) and "@" in value), "")
        or ""
    )
    return {
        "available": found,
        "provider": "windows-credential-manager",
        "target": KEYRING_TARGET,
        "username": str(payload.get("UserName") or "antigravity") if payload else "antigravity",
        "email": email,
        "emails": [email] if email else emails,
        "hasRefreshToken": bool(payload and payload.get("HasRefresh")),
        "hasAccessToken": bool(payload and payload.get("HasAccess")),
        "hasIdToken": bool(payload and payload.get("HasIdToken")),
        "blobLength": int(payload.get("BlobLength") or 0) if payload else 0,
        "managed": True,
    }


def parse_keyring_credential(payload):
    if not isinstance(payload, dict) or not payload.get("Found"):
        return None
    raw = payload.get("Raw")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    raw_emails = payload.get("Emails")
    if isinstance(raw_emails, list):
        emails = raw_emails
    elif raw_emails:
        emails = [raw_emails]
    else:
        emails = []
    email = normalize_email(
        _extract_email(parsed)
        or payload.get("Email")
        or next((value for value in emails if isinstance(value, str) and "@" in value), "")
        or ""
    )
    if not email:
        return None
    token_payload = _token_payload(parsed) or {}
    return {
        "provider": "windows-credential-manager",
        "target": str(payload.get("TargetName") or KEYRING_TARGET),
        "username": str(payload.get("UserName") or "antigravity"),
        "email": email,
        "hasRefreshToken": _non_empty(token_payload.get("refresh_token")),
        "hasAccessToken": _non_empty(token_payload.get("access_token")),
        "hasIdToken": bool(token_payload.get("id_token")),
        "blobLength": int(payload.get("BlobLength") or 0) or len(raw.encode("utf-8")),
        "persist": int(payload.get("Persist") or 0),
        "refreshFingerprint": token_fingerprint(parsed),
        "raw": raw,
    }


def read_windows_keyring_credential(options=None):
    options = options or {}
    target = options.get("target") or KEYRING_TARGET
    if target not in (KEYRING_TARGET, KEYRING_TEST_TARGET):
        return None
    if os.name != "nt" and not _is_wsl_environment():
        return None
    script = _WINDOWS_KEYRING_SCRIPT.replace("__AGY_KEYRING_TARGET__", target)
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None
        return parse_keyring_credential(json.loads(result.stdout))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


_WINDOWS_KEYRING_WRITE_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class AgyCredWriter {
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    public struct CREDENTIAL {
        public uint Flags;
        public uint Type;
        public string TargetName;
        public string Comment;
        public System.Runtime.InteropServices.ComTypes.FILETIME LastWritten;
        public uint CredentialBlobSize;
        public IntPtr CredentialBlob;
        public uint Persist;
        public uint AttributeCount;
        public IntPtr Attributes;
        public string TargetAlias;
        public string UserName;
    }
    [DllImport("advapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    public static extern bool CredWrite(ref CREDENTIAL credential, uint flags);
}
"@
$payloadText = [Console]::In.ReadToEnd()
if ([string]::IsNullOrWhiteSpace($payloadText)) { throw 'no payload' }
$payload = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($payloadText.Trim())) | ConvertFrom-Json
$bytes = [Convert]::FromBase64String($payload.blobBase64)
$blob = [Runtime.InteropServices.Marshal]::AllocHGlobal($bytes.Length)
try {
    [Runtime.InteropServices.Marshal]::Copy($bytes, 0, $blob, $bytes.Length)
    $cred = New-Object AgyCredWriter+CREDENTIAL
    $cred.Type = 1
    $cred.TargetName = [string]$payload.target
    $cred.UserName = [string]$payload.username
    $cred.Persist = [uint32]$payload.persist
    $cred.CredentialBlobSize = [uint32]$bytes.Length
    $cred.CredentialBlob = $blob
    if (-not [AgyCredWriter]::CredWrite([ref]$cred, 0)) {
        throw "CredWrite failed: $([Runtime.InteropServices.Marshal]::GetLastWin32Error())"
    }
    [pscustomobject]@{ Written = $true } | ConvertTo-Json -Compress
}
finally {
    [Runtime.InteropServices.Marshal]::FreeHGlobal($blob)
}
'''


def write_windows_keyring_credential(record):
    target = record.get("target") or KEYRING_TARGET
    if target not in (KEYRING_TARGET, KEYRING_TEST_TARGET):
        raise RuntimeError("Refusing to write an unknown keyring target.")
    raw = record.get("raw") if isinstance(record, dict) else ""
    if not isinstance(raw, str) or not raw.strip():
        raise RuntimeError("The keyring credential has no payload.")
    if len(raw.encode("utf-8")) > 65536:
        raise RuntimeError("The keyring credential is too large.")
    try:
        parsed = json.loads(raw)
    except ValueError as error:
        raise RuntimeError("The keyring credential is not valid JSON.") from error
    if not isinstance(parsed, dict):
        raise RuntimeError("The keyring credential is not a JSON object.")
    persist = record.get("persist")
    if persist not in (1, 2, 3):
        persist = 2
    payload = json.dumps({
        "target": target,
        "username": record.get("username") or "antigravity",
        "persist": persist,
        "blobBase64": base64.b64encode(raw.encode("utf-8")).decode("ascii"),
    }, separators=(",", ":")).encode("utf-8")
    result = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            _WINDOWS_KEYRING_WRITE_SCRIPT,
        ],
        input=base64.b64encode(payload).decode("ascii"),
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode != 0:
        raise RuntimeError("Could not write the Windows Credential Manager entry.")
    try:
        response = json.loads(result.stdout.strip() or "{}")
    except ValueError as error:
        raise RuntimeError("The Windows Credential Manager returned an invalid response.") from error
    if not response.get("Written"):
        raise RuntimeError("Could not write the Windows Credential Manager entry.")
    _KEYRING_CACHE["at"] = 0.0
    _KEYRING_CACHE["value"] = None
    return True


_WINDOWS_KEYRING_DELETE_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class AgyCredDeleter {
    [DllImport("advapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    public static extern bool CredDelete(string target, uint type, uint flags);
}
"@
$target = '__AGY_KEYRING_TARGET__'
if ([AgyCredDeleter]::CredDelete($target, 1, 0)) {
    [pscustomobject]@{ Deleted = $true } | ConvertTo-Json -Compress
} else {
    [pscustomobject]@{ Deleted = $false; ErrorCode = [Runtime.InteropServices.Marshal]::GetLastWin32Error() } | ConvertTo-Json -Compress
}
'''


def delete_windows_keyring_credential(target=KEYRING_TARGET):
    if target not in (KEYRING_TARGET, KEYRING_TEST_TARGET):
        raise RuntimeError("Refusing to delete an unknown keyring target.")
    script = _WINDOWS_KEYRING_DELETE_SCRIPT.replace("__AGY_KEYRING_TARGET__", target)
    result = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        capture_output=True,
        text=True,
        timeout=8,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError("Could not delete the Windows Credential Manager entry.")
    response = json.loads(result.stdout)
    _KEYRING_CACHE["at"] = 0.0
    _KEYRING_CACHE["value"] = None
    return bool(response.get("Deleted"))


_KEYRING_CACHE = {"at": 0.0, "value": None}
_KEYRING_PROVIDER_OVERRIDE = None


class _WindowsKeyringProvider:
    id = "windows-credential-manager"
    target = KEYRING_TARGET
    available = os.name == "nt" or _is_wsl_environment()

    def read(self, options=None):
        return read_windows_keyring_credential(options or {})

    def write(self, record):
        return write_windows_keyring_credential(record)

    def delete(self, target=KEYRING_TARGET):
        return delete_windows_keyring_credential(target)


def get_keyring_provider():
    return _KEYRING_PROVIDER_OVERRIDE or _WindowsKeyringProvider()


def set_keyring_provider_for_tests(provider):
    global _KEYRING_PROVIDER_OVERRIDE
    _KEYRING_PROVIDER_OVERRIDE = provider
    _KEYRING_CACHE["at"] = 0.0
    _KEYRING_CACHE["value"] = None


_KEYRING_POLICY_OVERRIDE = None


def set_keyring_policy_for_tests(policy):
    global _KEYRING_POLICY_OVERRIDE
    _KEYRING_POLICY_OVERRIDE = dict(policy) if policy else None
    _KEYRING_CACHE["at"] = 0.0
    _KEYRING_CACHE["value"] = None


def get_keyring_policy(options=None):
    options = options or {}
    if _KEYRING_POLICY_OVERRIDE:
        return dict(_KEYRING_POLICY_OVERRIDE)
    provider = get_keyring_provider()
    provider_available = bool(provider and getattr(provider, "available", False))
    file_storage = os.name != "nt"
    credential_present = options.get("credentialPresent")
    if not provider_available:
        return {
            "providerAvailable": False,
            "credentialPresent": False,
            "policy": "unsupported",
            "required": False,
            "mustConverge": False,
            "reason": "unsupported-platform",
            "wsl": file_storage,
        }
    if file_storage:
        if credential_present:
            return {
                "providerAvailable": True,
                "credentialPresent": True,
                "policy": "mirror",
                "required": False,
                "mustConverge": True,
                "reason": "windows-credential-present",
                "wsl": True,
            }
        return {
            "providerAvailable": True,
            "credentialPresent": bool(credential_present),
            "policy": "optional",
            "required": False,
            "mustConverge": False,
            "reason": "file-token-storage",
            "wsl": True,
        }
    return {
        "providerAvailable": True,
        "credentialPresent": bool(credential_present),
        "policy": "managed",
        "required": True,
        "mustConverge": True,
        "reason": "windows-credential-manager",
        "wsl": False,
    }


def derive_keyring_record(entry, fallback_email=None):
    if not isinstance(entry, dict):
        return None
    file_tokens = normalize_file_tokens(entry.get("file_tokens") or entry)
    source = None
    for category in FILE_CATEGORIES:
        candidate = file_tokens.get(category)
        if candidate and _has_token_strings(candidate):
            source = candidate
            break
    if not source:
        return None

    payload = _token_payload(source) or {}
    email = normalize_email(
        entry.get("email")
        or fallback_email
        or _extract_email(source)
        or ""
    )
    if not email:
        return None

    refresh_token = payload.get("refresh_token") if _non_empty(payload.get("refresh_token")) else ""
    access_token = payload.get("access_token") if _non_empty(payload.get("access_token")) else ""
    expiry = payload.get("expiry") or payload.get("expires_at") or payload.get("expiresAt") or ""
    if not refresh_token or not access_token or not expiry:
        return None

    raw = json.dumps({
        "token": {
            "access_token": access_token,
            "token_type": payload.get("token_type") or "Bearer",
            "refresh_token": refresh_token,
            "expiry": expiry,
            "expires_in": int(payload.get("expires_in") or 3600),
        },
        "auth_method": source.get("auth_method") or "consumer",
        "id_token_email": email,
    }, separators=(",", ":"))
    return normalize_keyring_record({
        "provider": "windows-credential-manager",
        "target": KEYRING_TARGET,
        "username": "antigravity",
        "email": email,
        "raw": raw,
        "refreshFingerprint": token_fingerprint(json.loads(raw)),
        "persist": 2,
    }, email)


def plan_keyring_restore(entry, policy=None, current_keyring=None):
    policy = policy or get_keyring_policy()
    if not policy["providerAvailable"]:
        return {
            "action": "unavailable",
            "required": bool(policy["required"]),
            "mustConverge": bool(policy.get("mustConverge")),
            "reason": "provider-unavailable",
        }

    current = (
        get_keyring_credential({"refresh": True})
        if current_keyring is None
        else current_keyring
    )
    entry = entry or {}
    email = entry.get("email", "")
    foreign = bool(
        current
        and email
        and canonical_email(current["email"]) != canonical_email(email)
    )

    if entry.get("keyring"):
        return {
            "action": "write",
            "required": bool(policy["required"]),
            "mustConverge": bool(policy.get("mustConverge")),
            "reason": "profile-keyring",
        }
    if foreign:
        derived = derive_keyring_record(entry, email)
        if derived:
            return {
                "action": "derive",
                "required": bool(policy["required"]),
                "mustConverge": True,
                "reason": "derived-from-profile-token",
                "record": derived,
                "currentEmail": current.get("email", ""),
            }
        return {
            "action": "delete",
            "required": bool(policy["required"]),
            "mustConverge": True,
            "reason": "foreign-keyring-without-token",
            "currentEmail": current.get("email", ""),
        }
    if policy["required"]:
        return {
            "action": "missing",
            "required": True,
            "mustConverge": True,
            "reason": "keyring-required-missing",
        }
    return {
        "action": "skip",
        "required": False,
        "mustConverge": bool(policy.get("mustConverge")),
        "reason": "keyring-optional",
    }


def assess_profile_completeness(entry, policy=None):
    policy = policy or get_keyring_policy()
    entry = entry if isinstance(entry, dict) else {}
    file_tokens = normalize_file_tokens(entry.get("file_tokens"))
    token_ok = any(file_tokens.get(category) for category in FILE_CATEGORIES)
    db_tokens_by_path = normalize_db_tokens_by_path(entry.get("db_tokens_by_path"))
    merged_db_tokens = normalize_db_tokens(entry.get("db_tokens") or {})
    claimed_db_paths = list(db_tokens_by_path.keys())
    db_claimed = bool(claimed_db_paths) or bool(merged_db_tokens)
    db_present = len(get_db_paths())
    db_ok = db_present == 0 or db_claimed or bool(policy.get("wsl"))
    keyring_ok = not policy["required"] or bool(entry.get("keyring"))
    complete = token_ok and db_ok and keyring_ok
    reasons = []
    if not token_ok:
        reasons.append("no-file-tokens")
    if not db_ok:
        reasons.append("no-db-identity")
    if not keyring_ok:
        reasons.append("keyring-required-missing")
    return {
        "complete": complete,
        "tokenOk": token_ok,
        "dbOk": db_ok,
        "keyringOk": keyring_ok,
        "keyringRequired": bool(policy["required"]),
        "dbPresent": db_present,
        "dbClaimed": db_claimed,
        "claimedDbPaths": claimed_db_paths,
        "policy": policy["policy"],
        "reasons": reasons,
    }


def repair_profiles_completeness(profiles):
    policy = get_keyring_policy()
    for entry in profiles.values():
        completeness = assess_profile_completeness(entry, policy)
        if entry.get("complete") is not True and completeness["complete"]:
            entry["complete"] = True
        entry["completeness"] = completeness
    return profiles


def normalize_keyring_record(raw, fallback_email=None):
    if not raw:
        return None
    if isinstance(raw, str):
        raw = {"raw": raw}
    if not isinstance(raw, dict):
        return None
    target = raw.get("target") or KEYRING_TARGET
    if target not in (KEYRING_TARGET, KEYRING_TEST_TARGET):
        return None
    raw_text = raw.get("raw")
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None
    if len(raw_text.encode("utf-8")) > 65536:
        return None
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    email = normalize_email(
        raw.get("email")
        or _extract_email(parsed)
        or fallback_email
        or ""
    )
    if not email:
        return None
    token_payload = _token_payload(parsed) or {}
    return {
        "provider": raw.get("provider") or "windows-credential-manager",
        "target": target,
        "username": raw.get("username") or "antigravity",
        "email": email,
        "hasRefreshToken": _non_empty(token_payload.get("refresh_token")),
        "hasAccessToken": _non_empty(token_payload.get("access_token")),
        "hasIdToken": bool(token_payload.get("id_token")),
        "blobLength": int(raw.get("blobLength") or 0) or len(raw_text.encode("utf-8")),
        "persist": int(raw.get("persist") or 0),
        "refreshFingerprint": raw.get("refreshFingerprint") or token_fingerprint(parsed),
        "raw": raw_text,
    }


def redacted_keyring_record(record):
    if not record:
        return None
    return {
        "available": True,
        "provider": record.get("provider") or "windows-credential-manager",
        "target": record.get("target") or KEYRING_TARGET,
        "username": record.get("username") or "antigravity",
        "email": record.get("email") or "",
        "emails": [record["email"]] if record.get("email") else [],
        "hasRefreshToken": bool(record.get("hasRefreshToken")),
        "hasAccessToken": bool(record.get("hasAccessToken")),
        "hasIdToken": bool(record.get("hasIdToken")),
        "blobLength": int(record.get("blobLength") or 0),
        "managed": True,
    }


def get_keyring_credential(options=None):
    options = options or {}
    provider = get_keyring_provider()
    if not provider or not getattr(provider, "available", False):
        return None
    target = options.get("target") or getattr(provider, "target", KEYRING_TARGET)
    record = provider.read({"target": target, "refresh": options.get("refresh", False)})
    return normalize_keyring_record(record, options.get("email"))


def verify_keyring_record(record):
    if not record:
        return {"ok": False, "matches": False, "present": False, "email": "", "target": KEYRING_TARGET}
    current = get_keyring_credential({
        "refresh": True,
        "target": record.get("target", KEYRING_TARGET),
        "email": record.get("email"),
    })
    if not current:
        return {
            "ok": False,
            "matches": False,
            "present": False,
            "email": "",
            "target": record.get("target", KEYRING_TARGET),
            "expectedEmail": record.get("email"),
        }
    email_matches = canonical_email(current["email"]) == canonical_email(record["email"])
    fingerprint_matches = not record.get("refreshFingerprint") or (
        current.get("refreshFingerprint") == record.get("refreshFingerprint")
    )
    return {
        "ok": email_matches and fingerprint_matches,
        "matches": email_matches and fingerprint_matches,
        "present": True,
        "email": current["email"],
        "expectedEmail": record.get("email"),
        "target": current.get("target", KEYRING_TARGET),
        "refreshFingerprint": current.get("refreshFingerprint", ""),
    }


def read_windows_keyring(options=None):
    credential = read_windows_keyring_credential(options or {})
    if not credential:
        return {
            "available": False,
            "provider": "windows-credential-manager",
            "target": (options or {}).get("target", KEYRING_TARGET),
            "managed": True,
            "reason": "not-found",
        }
    return redacted_keyring_record(credential)


def get_keyring_report(refresh=False):
    provider = get_keyring_provider()
    if not provider or not getattr(provider, "available", False):
        policy = get_keyring_policy({"credentialPresent": False})
        return {
            "available": False,
            "providerAvailable": False,
            "credentialPresent": False,
            "policy": policy["policy"],
            "required": bool(policy["required"]),
            "mustConverge": bool(policy.get("mustConverge")),
            "provider": getattr(provider, "id", "none"),
            "target": KEYRING_TARGET,
            "managed": False,
            "reason": "unsupported-platform",
        }
    if not refresh and _KEYRING_CACHE["value"] and time.monotonic() - _KEYRING_CACHE["at"] < 30:
        return json.loads(json.dumps(_KEYRING_CACHE["value"]))
    record = get_keyring_credential({"refresh": True})
    policy = get_keyring_policy({"credentialPresent": bool(record)})
    if record:
        report = {
            **redacted_keyring_record(record),
            "available": True,
            "providerAvailable": True,
            "credentialPresent": True,
            "email": record.get("email", ""),
            "policy": policy["policy"],
            "required": bool(policy["required"]),
            "mustConverge": bool(policy.get("mustConverge")),
        }
    else:
        report = {
            "available": False,
            "providerAvailable": True,
            "credentialPresent": False,
            "email": "",
            "policy": policy["policy"],
            "required": bool(policy["required"]),
            "mustConverge": bool(policy.get("mustConverge")),
            "provider": getattr(provider, "id", "windows-credential-manager"),
            "target": KEYRING_TARGET,
            "managed": True,
            "reason": "not-found",
        }
    _KEYRING_CACHE["at"] = time.monotonic()
    _KEYRING_CACHE["value"] = report
    return json.loads(json.dumps(report))


def parse_quota_date(value):
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        ms = value if value > 1e12 else value * 1000
        return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()
    if isinstance(value, str):
        text = value.strip()
        try:
            numeric = float(text)
            return parse_quota_date(numeric)
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return parsed.astimezone(timezone.utc).isoformat()
        except ValueError:
            return ""
    return ""


def _quota_number(value):
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:[.,]\d+)?", value)
        if match:
            return float(match.group(0).replace(",", "."))
    return None


def _quota_string(value):
    return value.strip() if isinstance(value, str) and value.strip() else ""


def parse_quota_model(raw, now=None):
    if not isinstance(raw, dict):
        return None
    now = now or time.time()
    label = (
        _quota_string(raw.get("label"))
        or _quota_string(raw.get("name"))
        or _quota_string(raw.get("model"))
        or _quota_string(raw.get("modelName"))
        or _quota_string(raw.get("id"))
    )
    if not label:
        return None
    remaining_raw = _quota_number(
        raw.get("remainingPercentage")
        if raw.get("remainingPercentage") is not None
        else raw.get("remaining_percentage")
        if raw.get("remaining_percentage") is not None
        else raw.get("remainingPct")
        if raw.get("remainingPct") is not None
        else raw.get("remaining_pct")
        if raw.get("remaining_pct") is not None
        else raw.get("remaining")
        if raw.get("remaining") is not None
        else raw.get("remainingFraction")
    )
    if remaining_raw is None:
        return None
    fraction = remaining_raw / 100 if remaining_raw > 1 else remaining_raw
    fraction = max(0.0, min(1.0, fraction))
    until_reset = _quota_number(
        raw.get("timeUntilResetMs")
        if raw.get("timeUntilResetMs") is not None
        else raw.get("time_until_reset_ms")
    )
    reset_at = parse_quota_date(
        raw.get("resetTime")
        if raw.get("resetTime") is not None
        else raw.get("reset_time")
        if raw.get("reset_time") is not None
        else raw.get("resetAt")
        if raw.get("resetAt") is not None
        else raw.get("reset_at")
        if raw.get("reset_at") is not None
        else raw.get("quotaResetTime")
    )
    if not reset_at and until_reset is not None:
        reset_at = datetime.fromtimestamp(now + until_reset / 1000, timezone.utc).isoformat()
    exhausted = bool(
        raw.get("isExhausted")
        or raw.get("exhausted")
        or raw.get("is_exhausted")
        or (isinstance(raw.get("status"), str) and raw["status"].lower() == "exhausted")
    ) or fraction <= 0
    return {
        "label": label,
        "remainingPercent": round(fraction * 1000) / 10,
        "exhausted": exhausted,
        "resetAt": reset_at,
    }


def parse_quota_payload(payload, now=None):
    if not payload:
        return []
    now = now or time.time()
    candidates = []
    if isinstance(payload, list):
        candidates = payload
    elif isinstance(payload, dict):
        if isinstance(payload.get("models"), list):
            candidates = payload["models"]
        elif isinstance(payload.get("quota"), dict) and isinstance(payload["quota"].get("models"), list):
            candidates = payload["quota"]["models"]
        elif isinstance(payload.get("data"), dict) and isinstance(payload["data"].get("models"), list):
            candidates = payload["data"]["models"]
        elif any(
            payload.get(key) is not None
            for key in ("remainingPercentage", "remaining_percentage", "remaining")
        ):
            candidates = [payload]
    models = []
    for item in candidates:
        model = parse_quota_model(item, now=now)
        if model:
            models.append(model)
    return models


def _discover_quota_paths():
    paths = []
    for gemini_dir in get_gemini_dirs():
        for sub in ("", "antigravity", "antigravity-cli", "antigravity-ide", "cache", "antigravity-cli/cache", "antigravity-ide/cache"):
            directory = os.path.join(gemini_dir, sub)
            try:
                entries = os.listdir(directory)
            except OSError:
                continue
            for name in entries:
                if re.search(r"(quota|usage).*\.json$", name, re.IGNORECASE):
                    candidate = os.path.join(directory, name)
                    if os.path.isfile(candidate):
                        paths.append(candidate)
    return _dedupe(paths)


def _read_quota_from_files(options=None):
    options = options or {}
    paths = options["quota_paths"] if "quota_paths" in options else _discover_quota_paths()
    candidates = []
    for file_path in paths:
        try:
            stat_result = os.stat(file_path)
        except OSError:
            continue
        candidates.append((file_path, stat_result))
    candidates.sort(key=lambda item: item[1].st_mtime, reverse=True)
    for file_path, stat_result in candidates[:8]:
        try:
            with open(file_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            continue
        models = parse_quota_payload(payload)
        if models:
            return {
                "models": models,
                "source": file_path,
                "updatedAt": datetime.fromtimestamp(stat_result.st_mtime, timezone.utc).isoformat(),
            }
    return {"models": [], "source": "", "updatedAt": ""}


def _read_file_tail(file_path, max_bytes=200000):
    try:
        stat_result = os.stat(file_path)
    except OSError:
        return ""
    length = min(stat_result.st_size, max_bytes)
    if length <= 0:
        return ""
    try:
        with open(file_path, "rb") as handle:
            handle.seek(stat_result.st_size - length)
            return handle.read(length).decode("utf-8", "replace")
    except OSError:
        return ""


def _discover_quota_log_dirs():
    dirs = []
    for gemini_dir in get_gemini_dirs():
        for sub in ("antigravity-cli/log", "antigravity/log", "antigravity-ide/log", "log"):
            dirs.append(os.path.join(gemini_dir, sub))
    return _dedupe(dirs)


def _read_quota_from_logs(options=None):
    options = options or {}
    directories = options["log_dirs"] if "log_dirs" in options else _discover_quota_log_dirs()
    files = []
    for directory in directories:
        try:
            entries = os.listdir(directory)
        except OSError:
            continue
        for name in entries:
            if not re.search(r"\.log$", name, re.IGNORECASE):
                continue
            file_path = os.path.join(directory, name)
            try:
                stat_result = os.stat(file_path)
            except OSError:
                continue
            if time.time() - stat_result.st_mtime < 24 * 60 * 60:
                files.append((file_path, stat_result))
    files.sort(key=lambda item: item[1].st_mtime, reverse=True)

    signals = []
    models = []
    source = ""
    for file_path, stat_result in files[:4]:
        text = _read_file_tail(file_path)
        if not text:
            continue
        for line in text.splitlines():
            if len(signals) < 5 and re.search(r"\b429\b|RESOURCE_EXHAUSTED|quota exhausted|rate limit", line, re.IGNORECASE):
                model_match = re.search(r"(?:model|models?)[=:\s\"']+([A-Za-z0-9._-]+)", line, re.IGNORECASE)
                signals.append({
                    "kind": "rate-limit",
                    "at": datetime.fromtimestamp(stat_result.st_mtime, timezone.utc).isoformat(),
                    "model": model_match.group(1) if model_match else "",
                })
            if re.search(r"remainingPercentage|remaining_percentage|remainingPct", line) and "{" in line:
                start = line.find("{")
                end = line.rfind("}")
                if start >= 0 and end > start:
                    payload = _safe_json(line[start:end + 1])
                    parsed = parse_quota_payload(payload)
                    if parsed:
                        models = parsed
                        source = file_path
                        break
        if models:
            break
    return {
        "models": models,
        "rateLimited": bool(signals),
        "signals": signals,
        "source": source,
        "updatedAt": datetime.fromtimestamp(files[0][1].st_mtime, timezone.utc).isoformat() if files else "",
    }


def parse_usage_text(text):
    models = []
    for line in str(text or "").splitlines():
        parts = [part.strip() for part in line.split("\t") if part.strip()]
        if len(parts) < 4:
            continue
        percent = _quota_number(parts[2])
        if percent is None:
            continue
        model = parse_quota_model({
            "label": f"{parts[0]} — {parts[1]}",
            "remainingPercentage": percent,
            "resetTime": parts[3],
        })
        if model:
            models.append(model)
    return models


def parse_usage_output(output):
    if not output:
        return {"models": [], "source": "agy /usage"}
    parsed = output
    if isinstance(output, str):
        try:
            parsed = json.loads(output)
        except ValueError:
            return {"models": parse_usage_text(output), "source": "agy /usage"}
    data = parsed
    if isinstance(parsed, dict):
        data = (parsed.get("command") or {}).get("data") or parsed.get("data") or parsed
    models = []
    if isinstance(data, dict) and isinstance(data.get("groups"), list):
        for group in data["groups"]:
            group_name = _quota_string(group.get("name")) or "Quota"
            for bucket in group.get("buckets", []):
                fraction = _quota_number(
                    bucket.get("remaining_fraction")
                    if bucket.get("remaining_fraction") is not None
                    else bucket.get("remainingFraction")
                    if bucket.get("remainingFraction") is not None
                    else bucket.get("remaining")
                )
                if fraction is None:
                    continue
                model = parse_quota_model({
                    "label": f"{group_name} — {_quota_string(bucket.get('name')) or _quota_string(bucket.get('window')) or 'limit'}",
                    "remainingPercentage": fraction,
                    "resetTime": bucket.get("reset_time", bucket.get("resetTime")),
                    "isExhausted": fraction <= 0,
                })
                if model:
                    models.append(model)
    if not models and isinstance(parsed, dict) and isinstance(parsed.get("response"), str):
        models.extend(parse_usage_text(parsed["response"]))
    return {"models": models, "source": "agy /usage"}


def run_usage_command(options=None):
    options = options or {}
    candidates = [
        options.get("cli_path"),
        os.environ.get("AGY_CLI_PATH"),
        os.path.join(os.path.expanduser("~"), ".gemini", "bin", "agy"),
        "agy",
    ]
    for candidate in candidates:
        if not candidate:
            continue
        if candidate != "agy" and not os.path.exists(candidate):
            continue
        try:
            result = subprocess.run(
                [candidate, "--print", "/usage", "--output-format", "json"],
                capture_output=True,
                text=True,
                timeout=options.get("usage_timeout", 20),
            )
            if result.returncode != 0 or not result.stdout.strip():
                continue
            parsed = parse_usage_output(result.stdout)
            if parsed["models"]:
                return parsed
        except (OSError, subprocess.SubprocessError):
            continue
    return {"models": [], "source": "agy /usage"}


_QUOTA_CACHE = {"at": 0.0, "value": None}


def get_quota_report(options=None, refresh=False):
    options = options or {}
    wants_live = bool(options.get("live") or options.get("usage_runner") or options.get("usage_output"))
    if (
        not refresh
        and _QUOTA_CACHE["value"]
        and time.monotonic() - _QUOTA_CACHE["at"] < 60
        and (not wants_live or _QUOTA_CACHE["value"].get("live"))
    ):
        return json.loads(json.dumps(_QUOTA_CACHE["value"]))
    files = _read_quota_from_files(options)
    logs = _read_quota_from_logs(options)
    live = None
    if options.get("usage_output"):
        live = parse_usage_output(options["usage_output"])
    elif callable(options.get("usage_runner")):
        live = options["usage_runner"](options)
    elif options.get("live"):
        live = run_usage_command(options)
    live_models = live["models"] if live and isinstance(live.get("models"), list) else []
    seen = set()
    models = []
    for model in [*live_models, *files["models"], *logs["models"]]:
        key = model["label"].lower()
        if not key or key in seen:
            continue
        seen.add(key)
        models.append(model)
    report = {
        "available": bool(models),
        "live": bool(live_models),
        "source": "agy /usage" if live_models else (files["source"] or logs["source"]),
        "updatedAt": datetime.now(timezone.utc).isoformat() if live_models else (files["updatedAt"] or logs["updatedAt"]),
        "models": models,
        "rateLimited": bool(logs["rateLimited"]),
        "signals": logs["signals"],
        "reason": "" if models else ("usage-unavailable" if wants_live else "no-local-quota-cache"),
    }
    _QUOTA_CACHE["at"] = time.monotonic()
    _QUOTA_CACHE["value"] = report
    return json.loads(json.dumps(report))


def get_doctor_report(surfaces=None, preferred_store=None, keyring=None, quota=None):
    session = detect_sessions(preferred_store or _preferred_store(), include_keyring=True)
    state = read_switch_state()
    surface_report = evaluate_surfaces(
        surfaces if surfaces is not None else get_running_surfaces(),
        state.get("appliedAt", "") if isinstance(state, dict) else "",
    )
    permissions = get_permission_warnings()
    keyring = get_keyring_report() if keyring is None else keyring
    quota = get_quota_report() if quota is None else quota
    warnings = []

    if (
        keyring
        and keyring.get("available")
        and keyring.get("email")
        and session.get("email")
        and canonical_email(keyring["email"]) != canonical_email(session["email"])
    ):
        warnings.append({
            "code": "keyring-mismatch",
            "severity": "error",
            "blocking": True,
            "message": f"Windows Credential Manager {keyring.get('target')} is {keyring['email']}, "
                       f"but the active account is {session['email']}; apply the target profile "
                       "to reconcile the keyring.",
        })

    if keyring and keyring.get("required"):
        profiles = load_profiles()
        missing_keyring = [
            profile.get("email", email)
            for email, profile in profiles.items()
            if profile.get("complete") and not profile.get("keyring")
        ]
        if missing_keyring:
            warnings.append({
                "code": "keyring-profile-missing",
                "severity": "warning",
                "blocking": False,
                "message": "Profiles without a captured keyring: "
                           + ", ".join(missing_keyring)
                           + ". Sign in to each account and run agy-switch save before switching.",
            })

    vault_profiles = load_profiles()
    expired_tokens = []
    for email, profile in vault_profiles.items():
        file_tokens = normalize_file_tokens(profile.get("file_tokens") or {})
        for category in ("standaloneToken", "cliToken", "oauthCreds"):
            payload = _token_payload(file_tokens.get(category))
            if not payload:
                continue
            if payload.get("refresh_token") and _is_access_token_expired(payload):
                expired_tokens.append(f"{email}:{category}")
    if expired_tokens:
        warnings.append({
            "code": "expired-access-token",
            "severity": "warning",
            "blocking": False,
            "message": "Expired access token(s) in the vault: "
                       + ", ".join(expired_tokens)
                       + ". Run 'agy-switch refresh' to renew them before switching.",
        })

    if quota and quota.get("rateLimited"):
        warnings.append({
            "code": "quota-rate-limit",
            "severity": "warning",
            "blocking": False,
            "message": "A recent 429 / RESOURCE_EXHAUSTED / quota signal was found in the local logs. "
                       "This is informational; the switcher will not change accounts automatically.",
        })
    exhausted_models = [
        model.get("label") for model in (quota or {}).get("models", []) if model.get("exhausted")
    ]
    if exhausted_models:
        warnings.append({
            "code": "quota-exhausted",
            "severity": "warning",
            "blocking": False,
            "message": "Local quota data marks these models as exhausted: "
                       + ", ".join(exhausted_models)
                       + ".",
        })

    for conflict in session.get("conflicts", []):
        if conflict["type"] == "multiple-emails":
            warnings.append({
                "code": "store-conflict",
                "severity": "error",
                "blocking": True,
                "message": "Multiple identities: " + ", ".join(conflict.get("emails", [])),
            })
        elif conflict["type"] == "database-identity-mismatch":
            warnings.append({
                "code": "store-conflict",
                "severity": "error",
                "blocking": True,
                "message": "Database identity mismatch: "
                + " vs ".join(conflict.get("emails", []))
                + f" ({conflict.get('path')})",
            })
        elif conflict["type"] == "target-mismatch":
            divergent = ", ".join(
                f"{store.get('category')}@{store.get('home')}={store.get('email')}"
                for store in conflict.get("stores", [])
            )
            warnings.append({
                "code": "store-conflict",
                "severity": "error",
                "blocking": True,
                "message": f"Expected {conflict.get('targetEmail')}; divergent: {divergent}",
            })

    restart_required = surface_report.get("restartRequired") or [
        surface for surface in surface_report["stale"] if not surface.get("orphan")
    ]
    if restart_required:
        detail = ", ".join(
            f"{surface['label']} (PID {surface.get('pid') or '?'})"
            for surface in restart_required
        )
        warnings.append({
            "code": "stale-surface",
            "severity": "warning",
            "blocking": False,
            "message": f"{len(restart_required)} surface(s) started before the last switch; "
                       f"restart them to reload the token: {detail}.",
            "surfaces": restart_required,
        })
    orphan_hubs = surface_report.get("orphanHubs") or []
    if orphan_hubs:
        detail = ", ".join(f"PID {surface.get('pid') or '?'}" for surface in orphan_hubs)
        warnings.append({
            "code": "orphan-hub",
            "severity": "warning",
            "blocking": False,
            "message": f"{len(orphan_hubs)} orphan agent hub(s) are still listening ({detail}); "
                       "close them to free resources.",
            "surfaces": orphan_hubs,
        })
    for duplicate in surface_report["duplicates"]:
        warnings.append({
            "code": "duplicate-surface",
            "severity": "warning",
            "blocking": False,
            "message": f"{duplicate['count']} {duplicate['kind']} processes are running; close the duplicates.",
            "duplicate": duplicate,
        })
    for permission in permissions:
        warnings.append({
            "code": "permissions",
            "severity": "warning",
            "blocking": False,
            "message": f"{permission['path']} has mode {permission['mode']}; expected 600.",
            "permission": permission,
        })
    for warning in last_warnings():
        warnings.append({"code": "vault", "severity": "warning", "blocking": False, "message": warning})

    return {
        "ok": not any(warning.get("blocking") for warning in warnings),
        "healthy": not warnings,
        "activeSession": {
            "email": session.get("email", ""),
            "targetEmail": session.get("target_email", ""),
            "conflicts": session.get("conflicts", []),
        },
        "switchState": {
            "appliedAt": state.get("appliedAt", "") if isinstance(state, dict) else "",
            "targetEmail": state.get("targetEmail", "") if isinstance(state, dict) else "",
        },
        "surfaces": surface_report,
        "restartRequired": restart_required,
        "orphanHubs": orphan_hubs,
        "permissions": permissions,
        "keyring": keyring,
        "quota": quota,
        "warnings": warnings,
    }


def cmd_doctor(as_json=False):
    report = get_doctor_report()
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Version: {VERSION}")
        print(f"Active account: {report['activeSession']['email'] or '(none)'}")
        print(f"Desired account: {report['activeSession']['targetEmail'] or '(none)'}")
        print(f"Switch applied at: {report['switchState']['appliedAt'] or '(none)'}")
        keyring = report.get("keyring") or {}
        if keyring.get("available"):
            print(
                f"Keyring: {keyring.get('target')} -> {keyring.get('email') or '(no email)'} "
                f"({keyring.get('policy') or 'managed'})"
            )
        else:
            print(f"Keyring: not available ({keyring.get('reason') or 'unknown'})")
        quota = report.get("quota") or {}
        if quota.get("available"):
            print("Quota: " + ", ".join(
                f"{model.get('label')}={model.get('remainingPercent')}%"
                + (" (exhausted)" if model.get("exhausted") else "")
                for model in quota.get("models", [])
            ))
        else:
            print("Quota: not available locally")
        if quota.get("rateLimited"):
            print("Quota: recent 429 / RESOURCE_EXHAUSTED signal in logs")
        print("Running surfaces:")
        if not report["surfaces"]["surfaces"]:
            print("  (none detected)")
        for surface in report["surfaces"]["surfaces"]:
            stale = " [STARTED BEFORE LAST SWITCH]" if surface.get("stale") else ""
            print(f"  * PID {surface.get('pid') or '?'} | {surface.get('label')} | {surface.get('startedAt') or 'unknown'}{stale}")
        print("Warnings:")
        if not report["warnings"]:
            print("  (none)")
        for warning in report["warnings"]:
            print(f"  [{warning['severity']}] {warning['message']}")
    return 0 if report["ok"] else 1


def get_diagnostics():
    profiles = load_profiles()
    warnings = last_warnings()
    session = detect_active_session(include_keyring=True)
    state = read_switch_state()
    keyring = get_keyring_report()
    return {
        "version": VERSION,
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "sqliteAvailable": True,
        "dbPaths": get_db_paths(),
        "tokenPaths": get_token_file_paths(),
        "profilePaths": get_profiles_file_paths(),
        "activeSession": session,
        "stores": session.get("stores", []),
        "conflicts": session.get("conflicts", []),
        "switchState": state,
        "storeDiff": diff_against_switch_state(state),
        "keyring": keyring,
        "keyringPolicy": get_keyring_policy(),
        "quota": get_quota_report(),
        "doctor": get_doctor_report(),
        "savedProfiles": sorted(profiles.keys()),
        "profileCompleteness": {
            email: {
                "complete": bool(profile.get("complete")) or assessment["complete"],
                **assessment,
                "saved_at": profile.get("saved_at", ""),
                "aliases": profile.get("aliases", []),
                "account_id": profile.get("account_id", ""),
                "fingerprints": sorted((profile.get("fingerprints") or {}).keys()),
                "dbPaths": sorted((profile.get("db_tokens_by_path") or {}).keys()),
                "keyring": bool(profile.get("keyring")),
                "keyringFingerprint": (profile.get("fingerprints") or {}).get("keyring", ""),
            }
            for email, profile in profiles.items()
            for assessment in [profile.get("completeness") or assess_profile_completeness(profile)]
        },
        "vaultWarnings": warnings,
    }


def find_profile(query, profiles):
    if not query:
        return None, None
    wanted = query.strip().lower()
    wanted_canonical = canonical_email(query)

    for email, data in profiles.items():
        if email.lower() == wanted or canonical_email(email) == wanted_canonical:
            return email, data
        for alias in data.get("aliases", []):
            if canonical_email(alias) == wanted_canonical:
                return email, data

    matches = [
        (email, data) for email, data in profiles.items()
        if str(data.get("label", "")).strip().lower() == wanted
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(
            f"Label '{query}' is ambiguous. Use the email instead: "
            + ", ".join(email for email, _ in matches)
        )
    return None, None


def cmd_save(label=None, manual_email=None):
    try:
        entry = snapshot_active_account(label, manual_email)
    except Exception as error:
        print(f"Error: {error}")
        return 1

    suffix = "" if entry.get("complete") else (
        " (incomplete: no database oauthToken captured; sign in live and save it again)"
    )
    print(f"Account '{entry['email']}' saved as '[{entry['label']}]' successfully!{suffix}")
    return 0


def cmd_reset(confirmed=False):
    if not confirmed:
        print("Refusing to reset the vault without --yes.")
        return 1
    with acquire_switch_lock():
        for profile_path in get_profiles_file_paths():
            if not os.path.exists(profile_path):
                continue
            backup_path = f"{profile_path}.pre-{VERSION}.bak"
            try:
                shutil.copy2(profile_path, backup_path)
            except OSError as error:
                warn(f"Could not back up {profile_path}: {error}")
        save_profiles({})
        clear_switch_state()
    print(f"Profile vault reset. Backups use the .pre-{VERSION}.bak suffix.")
    return 0


def cmd_adopt(query, label=None):
    profiles = load_profiles()
    email = normalize_email(query)
    if not email:
        try:
            matched_email, _ = find_profile(query, profiles)
        except ValueError as error:
            print(f"Error: {error}")
            return 1
        if matched_email:
            email = matched_email
    if not email:
        print(f"Error: No account matching '{query}' was found.")
        return 1

    try:
        result = adopt_login_session(email, label)
    except Exception as error:
        print(f"Error: {error}")
        return 1

    entry = result["entry"]
    print(f"Switched all surfaces to '[{entry['label']}]' ({entry['email']}). Reload the Antigravity IDE window.")
    return 0


def switch_risk_warnings():
    state = read_switch_state()
    applied_at = state.get("appliedAt", "") if isinstance(state, dict) else ""
    try:
        report = evaluate_surfaces(get_running_surfaces(), applied_at)
    except Exception:
        return []
    hubs = [
        surface for surface in report.get("surfaces", [])
        if surface.get("kind") == "agent-hub"
    ]
    active = [surface for surface in hubs if not surface.get("orphan")]
    orphans = report.get("orphanHubs") or []
    stale = [
        surface for surface in hubs
        if surface.get("stale") and not surface.get("orphan")
    ]
    warnings = []
    if len(active) > 1:
        warnings.append(f"{len(active)} agent hubs are running; close the extras first.")
    if orphans:
        warnings.append(f"{len(orphans)} orphan agent hub(s) are still listening.")
    if stale:
        warnings.append(f"{len(stale)} agent hub(s) started before the last switch.")
    t3 = [
        surface for surface in report.get("surfaces", [])
        if surface.get("kind") == "t3-acp"
    ]
    if t3:
        warnings.append(
            f"{len(t3)} T3 Antigravity provider(s) are running; switching restarts them "
            "and can interrupt an active T3 thread."
        )
    return warnings


def cmd_load(query, force=False):
    profiles = load_profiles()
    try:
        email, profile = find_profile(query, profiles)
    except ValueError as error:
        print(f"Error: {error}")
        return 1

    if not profile:
        print(f"Error: Account matching '{query}' not found. Saved: {list(profiles.keys())}")
        return 1
    if profile.get("complete") is False:
        print(
            "Error: this profile is incomplete (saved without the Antigravity database identity). "
            "Sign in live and run 'agy-switch save' again before switching."
        )
        return 1

    risks = switch_risk_warnings()
    if risks:
        print("Warning: " + " ".join(risks))
        print(
            "Switching while tasks are active can make the new account reprocess the full "
            "conversation context and burn quota in minutes."
        )
        if not force:
            print("Stop the tasks and close the hubs, or pass --force to switch anyway.")
            return 1

    try:
        target_quota, quota_changed, quota_entry = _quota_row_from_profile(email, profile)
        if quota_changed:
            profile = quota_entry
            profiles[email] = quota_entry
            save_profiles(profiles)
        five_hour = target_quota.get("fiveHour")
        if five_hour is not None and five_hour < 10:
            reset = target_quota.get("reset") or "unknown"
            print(
                f"Warning: {email} has only {five_hour:.1f}% of its 5-hour quota left "
                f"(reset {reset})."
            )
            print("A new task may fail with 429 immediately. Use --force to switch anyway.")
            if not force:
                return 1
    except Exception:
        pass

    try:
        result = restore_profile(profile)
    except Exception as error:
        print(f"Error: {error}")
        return 1

    label = profile.get("label") or email
    verified = result.get("verification", {}).get("ok", False)
    keyring_status = result.get("keyringStatus", "unknown")
    print(
        f"Switched to '[{label}]' ({email}); verified={str(verified).lower()}; "
        f"keyring={keyring_status}. Reload the Antigravity IDE window to apply it."
    )
    t3 = result.get("t3") or {}
    if t3.get("restarted"):
        print(
            f"T3 provider restarted ({len(t3['restarted'])} process(es)); "
            "new T3 sessions will use this account."
        )
    elif t3.get("failed"):
        print(f"T3 provider restart failed: {'; '.join(t3['failed'])}")
    return 0


def cmd_refresh(query=None):
    profiles = load_profiles()
    if query:
        try:
            email, profile = find_profile(query, profiles)
        except ValueError as error:
            print(f"Error: {error}")
            return 1
        if not profile:
            print(f"Error: Account matching '{query}' not found. Saved: {list(profiles.keys())}")
            return 1
        targets = [(email, profile)]
    else:
        targets = list(profiles.items())

    changed_count = 0
    failed_count = 0
    for email, profile in targets:
        entry, changed = refresh_profile_tokens(profile)
        if changed:
            profiles[email] = entry
            changed_count += 1
            print(f"Refreshed OAuth access token(s) for {email}.")
        else:
            file_tokens = normalize_file_tokens(entry.get("file_tokens") or {})
            payloads = [
                _token_payload(file_tokens.get(category))
                for category in ("standaloneToken", "cliToken", "oauthCreds")
            ]
            expired = any(
                payload and payload.get("access_token") and _is_access_token_expired(payload)
                for payload in payloads
            )
            if expired:
                print(
                    f"{email}: access token expired and the refresh token was rejected; "
                    "sign in again to renew this profile."
                )
                failed_count += 1
            else:
                print(f"{email}: access token is still valid or has no refresh token.")
        if last_warnings():
            failed_count += 1
    if changed_count:
        save_profiles(profiles)
    return 0 if not failed_count else 1


def cmd_cleanup(yes=False):
    report = get_doctor_report()
    orphans = report.get("orphanHubs") or []
    if not orphans:
        print("No orphan agent hubs found.")
        return 0
    detail = ", ".join(
        f"PID {surface.get('pid')} ({surface.get('label') or surface.get('kind')})"
        for surface in orphans
    )
    if not yes:
        print(f"{len(orphans)} orphan agent hub(s) found: {detail}")
        print("Run 'agy-switch cleanup --yes' to stop them.")
        return 0
    stopped = []
    failed = []
    for surface in orphans:
        pid = surface.get("pid")
        if not pid:
            continue
        try:
            os.kill(int(pid), signal.SIGTERM)
            stopped.append(str(pid))
        except OSError as error:
            failed.append(f"{pid}: {error}")
    print(f"Stopped {len(stopped)} orphan agent hub(s): {', '.join(stopped) or 'none'}.")
    if failed:
        print("Failed: " + " | ".join(failed))
    return 0 if not failed else 1


def cmd_list(as_json=False):
    profiles = load_profiles()
    session = detect_active_session()
    current_email = session["email"]

    accounts = []
    for email, data in profiles.items():
        is_active = bool(current_email and email.lower() == current_email.lower())
        accounts.append({
            "email": email,
            "label": data.get("label") or email.split("@")[0],
            "active": is_active,
            "complete": data.get("complete") is not False,
            "aliases": data.get("aliases", []),
            "saved_at": data.get("saved_at", ""),
        })

    if as_json:
        print(json.dumps({
            "accounts": accounts,
            "current_email": current_email,
            "current_active_found": any(account["active"] for account in accounts),
            "token_present": session["has_token"],
            "needs_email": session["needs_email"],
            "conflicts": session.get("conflicts", []),
        }))
    else:
        print("=== Antigravity Accounts Vault ===")
        if not accounts:
            print("  (No accounts saved yet. Sign in and run 'agy-switch save [label]')")
        for account in accounts:
            status = " [ACTIVE NOW]" if account["active"] else ""
            incomplete = " [INCOMPLETE]" if not account["complete"] else ""
            saved = account["saved_at"][:19].replace("T", " ")
            print(f"* [{account['label']}] {account['email']}{status}{incomplete} (Saved: {saved})")
        if session["has_token"] and session["needs_email"]:
            print("  ! An active session exists, but its email could not be determined.")
        if session.get("conflicts"):
            print("  ! Store conflict detected; run 'agy-switch diagnostics --json' for details.")
    return 0


def cmd_current(as_json=False):
    session = detect_active_session()
    email = session["email"]
    profiles = load_profiles()
    matched = profiles.get(email) if email else None
    label = matched.get("label") if matched else (
        email.split("@")[0] if email else ("Account" if session["has_token"] else "No Account")
    )

    if as_json:
        print(json.dumps({
            "is_active": session["is_active"],
            "email": email,
            "label": label,
            "is_saved": bool(matched),
            "needs_email": session["needs_email"],
            "source": session["source"],
            "conflicts": session.get("conflicts", []),
        }))
    else:
        if email:
            print(f"[{label}] {email}")
        elif session["has_token"]:
            print("[Account] Active session detected, but the email could not be determined.")
        else:
            print("[No Account] (Signed Out)")
    return 0


def cmd_delete(query):
    with acquire_switch_lock():
        profiles = load_profiles()
        try:
            email, _ = find_profile(query, profiles)
        except ValueError as error:
            print(f"Error: {error}")
            return 1

        if not email:
            print(f"Error: Account '{query}' not found.")
            return 1

        del profiles[email]
        try:
            save_profiles(profiles)
        except Exception as error:
            print(f"Error: {error}")
            return 1
    print(f"Account '{email}' removed from the saved vault.")
    return 0


def cmd_logout():
    try:
        clear_session_tokens()
    except Exception as error:
        print(f"Error: {error}")
        return 1
    print("Logged out of the Antigravity session. Tokens removed.")
    return 0


def cmd_clear():
    try:
        with acquire_switch_lock():
            save_profiles({})
        clear_session_tokens()
    except Exception as error:
        print(f"Error: {error}")
        return 1
    print("All profiles and active sessions were cleared successfully!")
    return 0


def _profile_project_id(profile):
    raw = (profile.get("db_tokens") or {}).get("google.google-antigravity", "")
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        storage = data.get("antigravity-storage", {}) if isinstance(data, dict) else {}
        order = storage.get("projectsOrder", [])
        if isinstance(order, str):
            order = json.loads(order)
        if isinstance(order, list) and order:
            return order[0]
    except Exception:
        pass
    return "7d301c87-0080-4fe0-9277-aa9a9ec51b08"


def _quota_request(endpoint, token, project):
    request = urllib.request.Request(
        "https://daily-cloudcode-pa.googleapis.com/v1internal:" + endpoint,
        data=json.dumps({"project": project}).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "User-Agent": "antigravity/2.37.0",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read().decode("utf-8"))


def _percent(value):
    try:
        return round(float(value) * 100, 1)
    except (TypeError, ValueError):
        return None


def _quota_row_from_profile(email, profile):
    entry, changed = refresh_profile_tokens(profile)
    if changed:
        profile = entry
    row = {
        "email": email,
        "label": profile.get("label") or email.split("@")[0],
        "weekly": None,
        "fiveHour": None,
        "reset": "",
        "thirdWeekly": None,
        "thirdFiveHour": None,
        "error": "",
    }
    file_tokens = normalize_file_tokens(profile.get("file_tokens") or {})
    token = ""
    token_is_valid = False
    for category in ("standaloneToken", "cliToken", "oauthCreds"):
        payload = _token_payload(file_tokens.get(category))
        if payload and _non_empty(payload.get("access_token")):
            token = payload["access_token"]
            if not _is_access_token_expired(payload):
                token_is_valid = True
                break
    if not token:
        row["error"] = "no access token"
        return row, changed, entry
    if not token_is_valid:
        row["error"] = "login required (refresh token expired)"
        return row, changed, entry
    project = _profile_project_id(profile)
    try:
        summary = _quota_request("retrieveUserQuotaSummary", token, project)
        for group in summary.get("groups", []):
            name = (group.get("displayName") or "").lower()
            buckets = {bucket.get("window"): bucket for bucket in group.get("buckets", [])}
            if "gemini" in name:
                if "weekly" in buckets:
                    row["weekly"] = _percent(buckets["weekly"].get("remainingFraction"))
                if "5h" in buckets:
                    row["fiveHour"] = _percent(buckets["5h"].get("remainingFraction"))
                    row["reset"] = buckets["5h"].get("resetTime", "")
            elif "claude" in name or "gpt" in name:
                if "weekly" in buckets:
                    row["thirdWeekly"] = _percent(buckets["weekly"].get("remainingFraction"))
                if "5h" in buckets:
                    row["thirdFiveHour"] = _percent(buckets["5h"].get("remainingFraction"))
    except Exception as error:
        row["error"] = str(error)
    if row["fiveHour"] is None:
        try:
            quota = _quota_request("retrieveUserQuota", token, project)
            for bucket in quota.get("buckets", []):
                if str(bucket.get("modelId", "")).startswith("gemini"):
                    row["fiveHour"] = _percent(bucket.get("remainingFraction"))
                    row["reset"] = bucket.get("resetTime", "")
                    break
        except Exception:
            pass
    return row, changed, entry


def get_all_quota_reports():
    profiles = load_profiles()
    changed_profiles = False
    reports = []
    for email, profile in profiles.items():
        row, changed, entry = _quota_row_from_profile(email, profile)
        if changed:
            profiles[email] = entry
            changed_profiles = True
        reports.append(row)
    if changed_profiles:
        try:
            save_profiles(profiles)
        except Exception as error:
            warn(f"Could not save refreshed access tokens: {error}")
    return reports


def cmd_quota(as_json=False, live=True, all_accounts=False):
    if all_accounts:
        reports = get_all_quota_reports()
        if as_json:
            print(json.dumps({"accounts": reports}, indent=2))
        else:
            print(f"{'Account':34s} {'Weekly':>8s} {'5h':>8s}  Reset 5h")
            for row in reports:
                weekly = f"{row['weekly']:.1f}%" if row["weekly"] is not None else "n/a"
                five = f"{row['fiveHour']:.1f}%" if row["fiveHour"] is not None else "n/a"
                reset = row["reset"][11:16] if len(row["reset"]) >= 16 else (row["reset"] or "-")
                error = f"  [{row['error']}]" if row["error"] else ""
                print(f"{row['label'][:34]:34s} {weekly:>8s} {five:>8s}  {reset}{error}")
                if row["thirdWeekly"] is not None or row["thirdFiveHour"] is not None:
                    third_weekly = f"{row['thirdWeekly']:.1f}%" if row["thirdWeekly"] is not None else "n/a"
                    third_five = f"{row['thirdFiveHour']:.1f}%" if row["thirdFiveHour"] is not None else "n/a"
                    print(f"  {'Claude/GPT':32s} {third_weekly:>8s} {third_five:>8s}")
        return 0

    report = get_quota_report({"live": live}, refresh=True)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        if report["available"]:
            print(f"Quota source: {report['source']} ({report['updatedAt']})")
            for model in report["models"]:
                status = "EXHAUSTED" if model.get("exhausted") else "ok"
                reset = f" reset={model['resetAt']}" if model.get("resetAt") else ""
                print(f"  {model['label']}: {model['remainingPercent']}% remaining [{status}]{reset}")
        else:
            print("Quota cache is not available locally.")
            print("Open Antigravity Settings > View Usage for the official quota panel.")
        if report["rateLimited"]:
            print("Recent 429 / RESOURCE_EXHAUSTED signal found in local logs.")
    return 0


def cmd_diagnostics(as_json=False):
    diagnostics = get_diagnostics()
    if as_json:
        print(json.dumps(diagnostics, indent=2))
    else:
        print(f"Version: {diagnostics['version']}")
        print(f"Platform: {diagnostics['platform']} | Python: {diagnostics['python']}")
        print("Database paths:")
        for path in diagnostics["dbPaths"] or ["  (none found)"]:
            print(f"  {path}")
        print("Profile paths:")
        for path in diagnostics["profilePaths"]:
            print(f"  {path}")
        print("Active session:")
        print(f"  {json.dumps(diagnostics['activeSession'])}")
        print(f"Saved profiles: {diagnostics['savedProfiles']}")
        if diagnostics["vaultWarnings"]:
            print("Warnings:")
            for warning in diagnostics["vaultWarnings"]:
                print(f"  - {warning}")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Antigravity Account Switcher")
    parser.add_argument("--version", action="version", version=f"agy-switch {VERSION}")
    subparsers = parser.add_subparsers(dest="command")

    save_parser = subparsers.add_parser("save", help="Snapshot the current active account")
    save_parser.add_argument("label", nargs="?", default=None, help="Friendly label")
    save_parser.add_argument("--email", default=None, help="Explicit Google email when auto-detection fails")

    load_parser = subparsers.add_parser("load", help="Switch to an account by email or label")
    load_parser.add_argument("query", help="Email or label to switch to")
    load_parser.add_argument(
        "--force",
        action="store_true",
        help="Switch even when agent hubs are still running",
    )

    refresh_parser = subparsers.add_parser(
        "refresh",
        help="Refresh expired OAuth access tokens stored in the vault",
    )
    refresh_parser.add_argument(
        "query",
        nargs="?",
        default=None,
        help="Email or label (default: all saved accounts)",
    )

    cleanup_parser = subparsers.add_parser(
        "cleanup",
        help="Stop orphan Antigravity agent hubs left behind by old sessions",
    )
    cleanup_parser.add_argument(
        "--yes",
        action="store_true",
        help="Actually stop the orphan hubs",
    )

    adopt_parser = subparsers.add_parser("adopt", help="Apply the newest token for an account to every store")
    adopt_parser.add_argument("query", help="Email or saved label of the account to adopt")
    adopt_parser.add_argument("--label", default=None, help="Friendly label for the adopted profile")

    list_parser = subparsers.add_parser("list", help="List all saved accounts")
    list_parser.add_argument("--json", action="store_true", help="Output JSON")

    current_parser = subparsers.add_parser("current", help="Show the currently active account")
    current_parser.add_argument("--json", action="store_true", help="Output JSON")

    delete_parser = subparsers.add_parser("delete", help="Remove an account from the vault")
    delete_parser.add_argument("query", help="Email or label to delete")

    subparsers.add_parser("logout", help="Log out the active session and clear tokens")
    subparsers.add_parser("clear", help="Clear all profiles and sessions")

    reset_parser = subparsers.add_parser("reset", help="Back up and empty the profile vault")
    reset_parser.add_argument("--yes", action="store_true", help="Confirm the vault reset")

    diagnostics_parser = subparsers.add_parser("diagnostics", help="Show token and database paths")
    diagnostics_parser.add_argument("--json", action="store_true", help="Output JSON")

    quota_parser = subparsers.add_parser("quota", help="Show quota from the official /usage and local 429 signals")
    quota_parser.add_argument("--json", action="store_true", help="Output JSON")
    quota_parser.add_argument("--local", action="store_true", help="Skip the official /usage call and use only local cache/logs")
    quota_parser.add_argument(
        "--all",
        action="store_true",
        help="Query every saved account without switching",
    )

    doctor_parser = subparsers.add_parser("doctor", help="Diagnose conflicts, stale surfaces and permissions")
    doctor_parser.add_argument("--json", action="store_true", help="Output JSON")

    args = parser.parse_args()

    if args.command == "save":
        sys.exit(cmd_save(args.label, args.email))
    if args.command == "load":
        sys.exit(cmd_load(args.query, force=args.force))
    if args.command == "refresh":
        sys.exit(cmd_refresh(args.query))
    if args.command == "cleanup":
        sys.exit(cmd_cleanup(args.yes))
    if args.command == "adopt":
        sys.exit(cmd_adopt(args.query, args.label))
    if args.command == "list":
        sys.exit(cmd_list(as_json=args.json))
    if args.command == "current":
        sys.exit(cmd_current(as_json=args.json))
    if args.command == "delete":
        sys.exit(cmd_delete(args.query))
    if args.command == "logout":
        sys.exit(cmd_logout())
    if args.command == "clear":
        sys.exit(cmd_clear())
    if args.command == "reset":
        sys.exit(cmd_reset(args.yes))
    if args.command == "diagnostics":
        sys.exit(cmd_diagnostics(as_json=args.json))
    if args.command == "quota":
        sys.exit(cmd_quota(as_json=args.json, live=not args.local, all_accounts=args.all))
    if args.command == "doctor":
        sys.exit(cmd_doctor(as_json=args.json))

    cmd_list()


if __name__ == "__main__":
    main()
