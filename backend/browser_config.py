"""Versioned browser settings; test-account credentials are write-only and encrypted."""
import ipaddress
import json
import os
import re
from contextlib import nullcontext
from typing import Literal, Optional
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit, urlencode

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from . import auth, db

router = APIRouter(prefix="/api")
MAX_ALLOWED_ORIGINS = 20
DEFAULTS = {
    "enabled": False, "target_url": "", "test_website_url": "", "allowed_origins": [], "auth_mode": "none",
    "login_url": "", "username_selector": "", "password_selector": "", "submit_selector": "",
    "login_success_text": "", "allow_writes": False, "isolated_test_origin": "", "auto_reproduce": False,
    "max_steps": 15, "timeout_seconds": 120, "alternate_label": "",
}


def _credential_parameters(component):
    # Hash routers may carry their own query string; OAuth fragments may be queries themselves.
    # Inspect the original too: a question mark in a value must not hide earlier sensitive keys.
    queries = [component]
    if "?" in component:
        queries.append(component.split("?", 1)[1])
    for query in queries:
        for key, _ in parse_qsl(query, keep_blank_values=True, max_num_fields=100):
            normalized = re.sub(r"[^a-z0-9]", "", unquote(unquote(key)).lower())
            if (any(part in normalized for part in ("password", "passwd", "token", "secret", "session")) or
                    normalized in {"auth", "authorization", "apikey", "code", "oauthcode", "authcode",
                                   "credential", "credentials", "pwd", "accesskey", "signature", "jwt"}):
                return True
    return False


def validate_url(value, origin_only=False):
    """Validate configured destinations without resolving or contacting them."""
    try:
        if not isinstance(value, str) or any(ord(c) < 33 for c in value) or "\\" in value:
            raise ValueError()
        p = urlsplit(value)
        host = (p.hostname or "").lower().rstrip(".")
        port = p.port
        if p.scheme not in ("http", "https") or not host or p.username is not None or p.password is not None:
            raise ValueError()
        if origin_only and ("?" in value or "#" in value):
            raise ValueError()
        if _credential_parameters(p.query) or _credential_parameters(p.fragment):
            raise ValueError()
        if port is not None and not 1 <= port <= 65535:
            raise ValueError()
        if host in {"metadata", "metadata.google.internal", "instance-data.ec2.internal"}:
            raise ValueError()
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            # Browsers interpret numeric/octal/hex IP spellings differently from urlsplit.
            if all(re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)", part) for part in host.split(".")):
                raise ValueError()
            if "%" in host or ":" in host:
                raise ValueError()
            host = host.encode("idna").decode("ascii")
            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host):
                raise ValueError()
        else:
            effective = getattr(address, "ipv4_mapped", None) or address
            if effective.is_link_local or effective.is_multicast or effective.is_unspecified or (effective.is_reserved and not effective.is_loopback):
                raise ValueError()
            host = "[" + host + "]" if address.version == 6 else host
        if origin_only and p.path not in ("", "/"):
            raise ValueError()
        default_port = 443 if p.scheme == "https" else 80
        netloc = host + (":" + str(port) if port is not None and port != default_port else "")
        return urlunsplit((p.scheme, netloc, "" if origin_only else p.path or "/", p.query, p.fragment))
    except (ValueError, UnicodeError, TypeError):
        raise HTTPException(422, "Use an HTTP(S) test URL without embedded credentials, credential-bearing parameters or metadata/link-local addresses. Allowed origins must not contain paths, queries or fragments.") from None


def origin(value):
    p = urlsplit(validate_url(value))
    return p.scheme + "://" + p.netloc


def migrate_singleton(con, table, definition):
    """Preserve the original project's settings while lifting the singleton constraint."""
    existing = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    if existing is None:
        con.execute(f"CREATE TABLE {table} ({definition})")
        return
    if "check(id=1)" not in "".join(existing[0].lower().split()):
        return
    columns = ",".join(row["name"] for row in con.execute(f"PRAGMA table_info({table})"))
    con.execute("SAVEPOINT migrate_settings")
    try:
        con.execute(f"CREATE TABLE {table}_new ({definition})")
        con.execute(f"INSERT INTO {table}_new ({columns}) SELECT {columns} FROM {table}")
        con.execute(f"DROP TABLE {table}")
        con.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
        con.execute("RELEASE migrate_settings")
    except BaseException:
        con.execute("ROLLBACK TO migrate_settings")
        con.execute("RELEASE migrate_settings")
        raise


def init_schema(con):
    migrate_singleton(con, "browser_settings", """
        id INTEGER PRIMARY KEY REFERENCES project(id),version INTEGER NOT NULL DEFAULT 1,
        settings_json TEXT NOT NULL,credentials_ciphertext BLOB,configured INTEGER NOT NULL DEFAULT 0,
        updated_by INTEGER REFERENCES users(id),credential_revision INTEGER NOT NULL DEFAULT 1,
        alternate_credentials_ciphertext BLOB""")
    if not any(row["name"] == "alternate_credentials_ciphertext" for row in con.execute("PRAGMA table_info(browser_settings)")):
        con.execute("ALTER TABLE browser_settings ADD COLUMN alternate_credentials_ciphertext BLOB")
    initial = dict(DEFAULTS)
    target = os.getenv("QA_BROWSER_TARGET_URL", "").strip()
    if target:
        try:
            initial["target_url"] = validate_url(target)
            initial["allowed_origins"] = [origin(target)]
            initial["enabled"] = os.getenv("QA_BROWSER_ENABLED") == "1"
        except HTTPException:
            pass
    con.execute("INSERT OR IGNORE INTO browser_settings(id,settings_json) VALUES(1,?)", (json.dumps(initial),))
    con.commit()


def _row(con, pid=None):
    row = con.execute("SELECT * FROM browser_settings WHERE id=?", (pid if pid is not None else db.project_id(),)).fetchone()
    if not row:
        return {"settings_json": "{}", "version": 1, "configured": 0, "credentials_ciphertext": None,
                "alternate_credentials_ciphertext": None,
                "credential_revision": 1, "updated_by": None}
    return row


def public_settings(con=None, pid=None):
    with nullcontext(con) if con is not None else db.reading() as active:
        row = _row(active, pid)
        return {**DEFAULTS, **json.loads(row["settings_json"]), "version": row["version"],
                "has_credentials": bool(row["credentials_ciphertext"]), "configured": bool(row["configured"]),
                "has_alternate_credentials": bool(row["alternate_credentials_ciphertext"]),
                "credential_revision": row["credential_revision"]}


def settings_revision(con=None):
    return public_settings(con)["version"]


def config_owner(con=None, pid=None):
    with nullcontext(con) if con is not None else db.reading() as active:
        return _row(active, pid)["updated_by"]


def _fernet(create=False):
    path = db.data_dir() / "browser-secret.key"
    try:
        if path.is_symlink():
            raise OSError("Invalid key location")
        if create and not path.exists():
            try:
                fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(Fernet.generate_key())
                    handle.flush()
                    os.fsync(handle.fileno())
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as handle:
            key = handle.read(100)
        os.chmod(path, 0o600)
        return Fernet(key)
    except (OSError, ValueError):
        raise HTTPException(503, "The local browser credential key is unavailable. Restore it or re-enter the test login credentials.") from None


def _decrypt(ciphertext):
    if not ciphertext:
        return {"username": "", "password": ""}
    try:
        return json.loads(_fernet().decrypt(ciphertext))
    except (InvalidToken, ValueError, TypeError):
        raise HTTPException(503, "Saved test credentials cannot be decrypted. Restore the local key or re-enter both credentials.") from None


def runtime_settings(con=None):
    with nullcontext(con) if con is not None else db.reading() as active:
        row = _row(active)
        result = public_settings(active)
        result["credentials"] = _decrypt(row["credentials_ciphertext"])
        alternate_cipher = row["alternate_credentials_ciphertext"]
        result["alternate_credentials"] = _decrypt(alternate_cipher) if alternate_cipher else {}
        return result


def primary_credentials(con, pid):
    return _decrypt(_row(con, pid)["credentials_ciphertext"])


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, strict=True)
    version: int = Field(ge=1)
    enabled: bool = False
    target_url: str = Field(default="", max_length=2000)
    test_website_url: str = Field(default="", max_length=2000)
    allowed_origins: list[str] = Field(default_factory=list, max_length=MAX_ALLOWED_ORIGINS)
    auth_mode: Literal["none", "form"] = "none"
    login_url: str = Field(default="", max_length=2000)
    username_selector: str = Field(default="", max_length=500)
    password_selector: str = Field(default="", max_length=500)
    submit_selector: str = Field(default="", max_length=500)
    login_success_text: str = Field(default="", max_length=500)
    allow_writes: bool = False
    isolated_test_origin: str = Field(default="", max_length=2000)
    auto_reproduce: bool = False
    max_steps: int = Field(default=15, ge=1, le=20)
    timeout_seconds: int = Field(default=120, ge=60, le=180)
    username: Optional[SecretStr] = None
    password: Optional[SecretStr] = None
    clear_credentials: bool = False
    alternate_label: str = Field(default="", max_length=80)
    alternate_username: Optional[SecretStr] = None
    alternate_password: Optional[SecretStr] = None
    clear_alternate_credentials: bool = False


@router.get("/browser-settings")
def get_settings(user=Depends(auth.staff)):
    return public_settings()


@router.put("/browser-settings")
async def update_settings(request: Request, user=Depends(auth.admin)):
    # Parse manually: default validation responses can echo a password's raw input.
    body = await request.body()
    if len(body) > 65536:
        raise HTTPException(413, "Browser settings exceed 64 KB.")
    with db.transaction() as con:
        return save_settings(con, db.project_id(), body, user["id"], str(request.base_url))


def save_settings(con, pid, raw, user_id, server_url, preserve_unconfigured=False):
    try:
        payload = SettingsUpdate.model_validate_json(raw) if isinstance(raw, bytes) else SettingsUpdate.model_validate(raw)
    except ValidationError as exc:
        safe = [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors(include_input=False, include_context=False)]
        raise HTTPException(422, safe) from None
    row = _row(con, pid)
    old = {**DEFAULTS, **json.loads(row["settings_json"])}
    data = payload.model_dump(exclude={"version", "username", "password", "clear_credentials",
                                       "alternate_username", "alternate_password", "clear_alternate_credentials"})
    for field in ("target_url", "test_website_url", "allowed_origins", "isolated_test_origin", "alternate_label"):
        if field not in payload.model_fields_set:
            data[field] = old[field]
    for field in ("target_url", "test_website_url", "login_url", "username_selector", "password_selector",
                  "submit_selector", "login_success_text", "isolated_test_origin"):
        data[field] = data[field].strip()
    for key in ("target_url", "test_website_url"):
        if data[key]:
            data[key] = validate_url(data[key])
    data["allowed_origins"] = list(dict.fromkeys(validate_url(v.strip(), origin_only=True) for v in data["allowed_origins"]))
    if data["target_url"]:
        target_origin = origin(data["target_url"])
        if target_origin not in data["allowed_origins"]:
            data["allowed_origins"].insert(0, target_origin)
    if data["auth_mode"] == "form":
        test_website = data["test_website_url"]
        data["login_url"] = validate_url(data["login_url"] or test_website or data["target_url"])
        login_origin = origin(data["login_url"])
        if test_website:
            permitted_login = {origin(test_website), *data["allowed_origins"]}
        else:
            permitted_login = (data["allowed_origins"] if "target_url" in payload.model_fields_set and data["target_url"]
                               else None)
        if permitted_login is not None and login_origin not in permitted_login:
            raise HTTPException(422, "Add the login origin to allowed origins before saving.")
    elif data["login_url"]:
        data["login_url"] = validate_url(data["login_url"])
    server_origin = origin(server_url)
    if data["isolated_test_origin"]:
        data["isolated_test_origin"] = validate_url(data["isolated_test_origin"], origin_only=True)
        if data["isolated_test_origin"] == server_origin:
            raise HTTPException(422, "Use the isolated test site's origin, outside the QA Pilot workspace.")
    for url in (data["target_url"], data["test_website_url"], data["login_url"]):
        if url and origin(url) == server_origin and not (urlsplit(url).path == "/demo" or (urlsplit(url).path == "/test-system" or urlsplit(url).path.startswith("/test-system/"))):
            raise HTTPException(422, "The agent cannot target the QA Pilot administration interface. Use your test system URL.")
    for key in ("target_url", "test_website_url", "login_url"):
        url = data[key]
        if url and origin(url) == server_origin and urlsplit(url).path == "/demo":
            parts = urlsplit(url)
            params = parse_qsl(parts.query, keep_blank_values=True)
            if pid != 1 or any(name == "project_id" for name, _ in params):
                params = [(name, value) for name, value in params if name != "project_id"]
                params.append(("project_id", str(pid)))
                data[key] = urlunsplit(parts._replace(query=urlencode(params)))
    username = payload.username.get_secret_value() if payload.username is not None else ""
    password = payload.password.get_secret_value() if payload.password is not None else ""
    if len(username) > 1000 or len(password) > 4000:
        raise HTTPException(422, "Test credentials exceed supported lengths.")
    if row["version"] != payload.version:
        raise HTTPException(409, "Browser settings changed. Refresh and try again.")
    if preserve_unconfigured and old == data and not (username or password or payload.clear_credentials
            or payload.alternate_username or payload.alternate_password or payload.clear_alternate_credentials):
        return public_settings(con, pid)
    if payload.clear_credentials:
        credentials = {"username": "", "password": ""}
    elif username and password:
        credentials = {"username": username, "password": password}
    else:
        credentials = _decrypt(row["credentials_ciphertext"])
        if username:
            credentials["username"] = username
        if password:
            credentials["password"] = password
    changed_login_origin = (old["auth_mode"] == "form" and data["auth_mode"] == "form" and old["login_url"] and
                            origin(old["login_url"]) != origin(data["login_url"]))
    if changed_login_origin and not payload.clear_credentials and not (username and password):
        raise HTTPException(422, "Re-enter both credentials when changing the login origin.")
    if data["enabled"] and data["auth_mode"] == "form" and not all(credentials.values()):
        raise HTTPException(422, "Form login requires both a test username and password.")
    cipher = row["credentials_ciphertext"]
    if payload.clear_credentials:
        credentials_changed = bool(cipher)
    elif username or password:
        try:
            previous = _decrypt(cipher)
        except HTTPException:
            previous = None  # Explicit replacement is allowed when the old key is lost.
        credentials_changed = credentials != previous
    else:
        credentials_changed = False
    if payload.clear_credentials:
        cipher = None
    elif credentials_changed:
        cipher = _fernet(create=True).encrypt(json.dumps(credentials).encode())
    alternate_cipher, alternate_changed, data["alternate_label"] = _update_alternate(
        payload, row, data, old, credentials, credentials_changed, changed_login_origin)
    credentials_changed |= alternate_changed
    changed = old != data or credentials_changed or not row["configured"] or row["updated_by"] != user_id
    if changed:
        if active_runs(con, pid):
            raise HTTPException(409, "Wait for this project's active browser runs before changing settings or credentials.")
        con.execute("INSERT OR IGNORE INTO browser_settings(id,settings_json) VALUES(?,?)", (pid, "{}"))
        con.execute("UPDATE browser_settings SET settings_json=?,credentials_ciphertext=?,alternate_credentials_ciphertext=?,configured=1,version=version+1,updated_by=?,credential_revision=credential_revision+? WHERE id=?",
                    (json.dumps(data), cipher, alternate_cipher, user_id, int(credentials_changed), pid))
    return public_settings(con, pid)


def _update_alternate(payload, row, data, old, primary, primary_changed, changed_login_origin):
    old_cipher = row["alternate_credentials_ciphertext"]
    username = payload.alternate_username.get_secret_value() if payload.alternate_username is not None else ""
    password = payload.alternate_password.get_secret_value() if payload.alternate_password is not None else ""
    replacing = bool(username and password)
    if bool(username) != bool(password) or len(username) > 1000 or len(password) > 4000:
        raise HTTPException(422, "Enter both alternate test credentials within the supported lengths.")
    clear = payload.clear_alternate_credentials or payload.clear_credentials or data["auth_mode"] != "form"
    if clear:
        if replacing:
            raise HTTPException(422, "An alternate test account requires a saved login form. Remove it or replace it in one save.")
        return None, bool(old_cipher), ""
    if changed_login_origin and old_cipher and not replacing:
        raise HTTPException(422, "Re-enter or remove the alternate test account when changing the login origin.")
    if not old_cipher and not replacing:
        return None, False, ""
    if not all(primary.values()):
        raise HTTPException(422, "Save the primary test login before adding an alternate account.")
    label = data["alternate_label"].strip() or "Alternate test account"
    if not re.fullmatch(r"[\w .()/\-]{1,80}", label):
        raise HTTPException(422, "Use a short alternate account label without credentials.")
    if not replacing and label == old["alternate_label"] and not primary_changed:
        return old_cipher, False, label
    try:
        previous = _decrypt(old_cipher)
    except HTTPException:
        if not replacing:
            raise
        previous = None
    alternate = {"username": username, "password": password} if replacing else previous
    if alternate["username"].strip().casefold() == primary["username"].strip().casefold():
        raise HTTPException(422, "Use a different username for the alternate test account.")
    folded_label = label.casefold()
    if any(value and (value == folded_label or len(value) >= 4 and value in folded_label)
           for value in (v.casefold() for account in (primary, alternate) for v in account.values())):
        raise HTTPException(422, "Use a label that does not contain test credentials.")
    if alternate != previous:
        return _fernet(create=True).encrypt(json.dumps(alternate).encode()), True, label
    return old_cipher, False, label


def active_runs(con, pid):
    columns = {r[1] for r in con.execute("PRAGMA table_info(browser_runs)")}
    if not columns:
        return False
    if "ticket_id" not in columns:
        # A pre-project run table belongs entirely to the original project.
        return pid == 1 and con.execute("SELECT 1 FROM browser_runs WHERE status IN ('queued','running') LIMIT 1").fetchone()
    return con.execute("""SELECT 1 FROM browser_runs r JOIN tickets t ON t.id=r.ticket_id
        WHERE t.project_id=? AND r.status IN ('queued','running') LIMIT 1""", (pid,)).fetchone()


def add_allowed_origin(con, pid, site):
    """Append an approved site without changing the test account or automation owner."""
    site = validate_url(site, origin_only=True)
    settings = json.loads(_row(con, pid)["settings_json"])
    origins = settings.setdefault("allowed_origins", [])
    if site in origins:
        return
    primary = origin(settings["target_url"]) if settings.get("target_url") else ""
    if sum(allowed != primary for allowed in origins) >= MAX_ALLOWED_ORIGINS:
        raise HTTPException(422, "Remove an unused website in Browser testing before adding another.")
    if active_runs(con, pid):
        raise HTTPException(409, "Wait for this project's active browser tests before saving website access.")
    origins.append(site)
    con.execute("UPDATE browser_settings SET settings_json=?,version=version+1 WHERE id=?",
                (json.dumps(settings), pid))
