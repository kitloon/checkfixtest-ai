"""Project-scoped saved connections for OpenAI-compatible model APIs."""
import os
import sqlite3
from dataclasses import dataclass, field, replace
from typing import Literal, Optional
from urllib.parse import urlsplit

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from . import ai_engine, browser_config, claude_cli, db


ProfileId = Literal["openai", "gemini", "custom"]
PRESETS = {
    "openai": ("OpenAI", "https://api.openai.com/v1"),
    "gemini": ("Gemini", "https://generativelanguage.googleapis.com/v1beta/openai"),
    "custom": ("", ""),
}


class ProfileInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    provider: str = Field(default="", max_length=120)
    base_url: str = Field(default="", max_length=2000)
    model: str = Field(default="", max_length=300)
    api_key: Optional[SecretStr] = None
    clear_api_key: bool = False


class AISettings(ProfileInput):
    """Original flat settings contract."""
    version: int = Field(default=1, ge=1)
    engine: Optional[ai_engine.Engine] = None


class ProfileSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    version: int = Field(ge=1)
    engine: Optional[ai_engine.Engine] = None
    active_profile: Literal["off", "openai", "gemini", "custom"]
    profiles: dict[ProfileId, ProfileInput] = Field(default_factory=dict)


def init_schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS ai_settings(
        project_id INTEGER PRIMARY KEY REFERENCES project(id),
        provider TEXT NOT NULL, base_url TEXT NOT NULL, model TEXT NOT NULL,
        key_ciphertext BLOB, version INTEGER NOT NULL, active_profile TEXT)""")
    if "active_profile" not in {r[1] for r in con.execute("PRAGMA table_info(ai_settings)")}:
        con.execute("ALTER TABLE ai_settings ADD COLUMN active_profile TEXT")
    con.execute("""CREATE TABLE IF NOT EXISTS ai_profiles(
        project_id INTEGER NOT NULL REFERENCES project(id),
        profile TEXT NOT NULL, provider TEXT NOT NULL, base_url TEXT NOT NULL, model TEXT NOT NULL,
        key_ciphertext BLOB, PRIMARY KEY(project_id,profile))""")


def _environment(pid, name):
    return os.getenv(name, "").strip() if pid == 1 else ""


def _valid_url(value):
    try:
        parsed = urlsplit(value)
        if not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
            return False
        if any(ord(c) < 33 for c in value) or "\\" in value:
            return False
        if parsed.port is not None and parsed.port < 1:
            return False
        return parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"})
    except ValueError:
        return False


@dataclass(frozen=True)
class Profile:
    provider: str = ""
    base_url: str = ""
    model: str = ""
    ciphertext: Optional[bytes] = field(default=None, repr=False)
    env_key: str = field(default="", repr=False)

    def public(self):
        has_key = bool(self.ciphertext or self.env_key)
        return {"provider": self.provider, "base_url": self.base_url, "model": self.model,
                "has_api_key": has_key, "configured": bool(has_key and self.model and _valid_url(self.base_url))}

    def read_key(self):
        try:
            return browser_config._fernet().decrypt(self.ciphertext).decode() if self.ciphertext else self.env_key
        except (InvalidToken, ValueError):
            raise HTTPException(503, "The project's saved AI key could not be read. Restore the server key or replace the API key.") from None


def _profile_id(base_url):
    for profile_id, (_, preset_url) in PRESETS.items():
        if preset_url and base_url.rstrip("/") == preset_url:
            return profile_id
    return "custom"


def _load(con, pid):
    profiles = {key: Profile(provider, base) for key, (provider, base) in PRESETS.items()}
    try:
        row = con.execute("SELECT * FROM ai_settings WHERE project_id=?", (pid,)).fetchone()
    except sqlite3.OperationalError as error:
        # Standalone model adapters can run before initialization.
        if str(error) != "no such table: ai_settings":
            raise
        row = None
    if row and "active_profile" in row.keys() and row["active_profile"] is not None:
        for saved in con.execute("SELECT * FROM ai_profiles WHERE project_id=?", (pid,)):
            profiles[saved["profile"]] = Profile(saved["provider"], saved["base_url"], saved["model"], saved["key_ciphertext"])
        return row["version"], row["active_profile"], profiles

    # Preserve the original row (or project 1 environment) until the first explicit change.
    if row:
        legacy = Profile(row["provider"], row["base_url"], row["model"], row["key_ciphertext"])
    else:
        base = _environment(pid, "QA_AI_BASE_URL")
        legacy = Profile("OpenAI-compatible" if base else "", base, _environment(pid, "QA_AI_MODEL"),
                         env_key=_environment(pid, "QA_AI_API_KEY"))
    active = "off"
    if legacy != Profile():
        active = _profile_id(legacy.base_url)
        profiles[active] = legacy
    return row["version"] if row else 1, active, profiles


def _public(version, active, profiles):
    selected = profiles.get(active, Profile())
    return {**selected.public(), "version": version, "active_profile": active,
            "profiles": {k: v.public() for k, v in profiles.items()},
            "claude_cli_available": claude_cli.installed()}


def public_settings(con, pid):
    return {**_public(*_load(con, pid)), "engine": ai_engine.name(con, pid)}


def admin_can_reveal(pid, workspace_admin):
    # Project 1 can inherit a deployment key, including copies persisted by older versions.
    return pid is not None and (pid != 1 or workspace_admin)


def reveal_key(con, pid, profile_id):
    _, _, profiles = _load(con, pid)
    key = profiles[profile_id].read_key()
    if not key:
        raise HTTPException(404, "No API key is saved for this connection.")
    return {"api_key": key}


def configuration():
    with db.reading() as con:
        con.execute("BEGIN")
        _, active, profiles = _load(con, db.project_id())
    profile = profiles.get(active)
    if not profile or not profile.public()["configured"]:
        return None
    return profile.base_url, profile.read_key(), profile.model


def _edit_profile(profile_id, current, data):
    provider, base, model = data.provider.strip(), data.base_url.strip().rstrip("/"), data.model.strip()
    key = data.api_key.get_secret_value().strip() if data.api_key else ""
    if len(key) > 8192:
        raise HTTPException(422, "The API key exceeds the supported length.")
    if base and not _valid_url(base):
        raise HTTPException(422, "Enter an HTTPS API base URL or a local HTTP URL without credentials, query or fragment.")
    if profile_id != "custom":
        name, preset_url = PRESETS[profile_id]
        if base and base != preset_url:
            raise HTTPException(422, "Use the Custom profile for a different API endpoint.")
        base, provider = preset_url, provider or name
    elif base.endswith("/chat/completions"):
        base = base[:-len("/chat/completions")]
    if data.clear_api_key and key:
        raise HTTPException(422, "Choose either a replacement key or clear the saved key.")
    if current.public()["has_api_key"] and not key and not data.clear_api_key:
        previous = urlsplit(current.base_url)
        replacement = urlsplit(base)
        if (previous.scheme, previous.netloc.lower()) != (replacement.scheme, replacement.netloc.lower()):
            raise HTTPException(422, "Re-enter the API key or clear it when changing the API host.")
    updated = replace(current, provider=provider, base_url=base, model=model)
    if data.clear_api_key:
        return replace(updated, ciphertext=None, env_key="")
    if key:
        return replace(updated, ciphertext=browser_config._fernet(create=True).encrypt(key.encode()), env_key="")
    return updated


def save_settings(con, pid, data):
    version, active, profiles = _load(con, pid)
    try:
        if isinstance(data, dict) and ("active_profile" in data or "profiles" in data):
            args = ProfileSettings.model_validate(data)
            selected, edits = args.active_profile, args.profiles
        else:
            args = AISettings.model_validate(data)
            selected = _profile_id(args.base_url.strip())
            edits = {selected: args}
            if not any((args.provider.strip(), args.base_url.strip(), args.model.strip(), args.api_key)):
                selected = "off"
                edits = {active: args} if active != "off" else {}
    except ValidationError as exc:
        errors = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors(include_input=False, include_context=False)]
        raise HTTPException(422, errors) from None
    if args.version != version:
        raise HTTPException(409, "AI connection changed. Reload the project and try again.")
    if isinstance(args, AISettings) and active != "off" and selected != active and selected != "off":
        if profiles[active].public()["has_api_key"] and not (args.api_key or args.clear_api_key):
            raise HTTPException(422, "Re-enter the API key or clear it when changing the API host.")
    updated = profiles.copy()
    for profile_id, edit in edits.items():
        updated[profile_id] = _edit_profile(profile_id, profiles[profile_id], edit)
    current_engine = ai_engine.name(con, pid)
    engine = args.engine or current_engine
    engine_changed = engine != current_engine
    if engine_changed and engine == "api" and not updated.get(selected, Profile()).public()["configured"]:
        raise HTTPException(422, "Select an API provider with a model and API key before using it.")
    if engine_changed and engine == "api":
        from . import codex_reviews
        if codex_reviews.settings(con, pid)["auto_fix_enabled"]:
            raise HTTPException(409, "Turn off Auto-fix before switching to an API provider.")
    if updated == profiles and selected == active and not engine_changed:
        return {**_public(version, active, profiles), "engine": engine}

    if engine_changed or selected != active or updated.get(active) != profiles.get(active):
        analysis = con.execute("""SELECT 1 FROM jobs j JOIN tickets t ON t.id=j.ticket_id
            WHERE t.project_id=? AND j.status IN ('queued','running') LIMIT 1""", (pid,)).fetchone()
        review = engine_changed and con.execute("""SELECT 1 FROM codex_reviews c
            JOIN tickets t ON t.id=c.ticket_id WHERE t.project_id=? AND c.status IN ('queued','running')
            LIMIT 1""", (pid,)).fetchone()
        if analysis or review or browser_config.active_runs(con, pid):
            raise HTTPException(409, "Wait for this project's active tasks before changing its AI connection.")

    if engine_changed:
        ai_engine.set_engine(con, pid, engine)
    con.execute("""INSERT INTO ai_settings(project_id,provider,base_url,model,key_ciphertext,version,active_profile)
        VALUES(?, '', '', '', NULL, ?, ?) ON CONFLICT(project_id) DO UPDATE SET provider='',base_url='',
        model='',key_ciphertext=NULL,version=excluded.version,active_profile=excluded.active_profile""",
        (pid, version + 1, selected))
    for profile_id, profile in updated.items():
        ciphertext = profile.ciphertext
        if profile.env_key:
            ciphertext = browser_config._fernet(create=True).encrypt(profile.env_key.encode())
        con.execute("""INSERT INTO ai_profiles(project_id,profile,provider,base_url,model,key_ciphertext)
            VALUES(?,?,?,?,?,?) ON CONFLICT(project_id,profile) DO UPDATE SET provider=excluded.provider,
            base_url=excluded.base_url,model=excluded.model,key_ciphertext=excluded.key_ciphertext""",
            (pid, profile_id, profile.provider, profile.base_url, profile.model, ciphertext))
    return {**_public(version + 1, selected, updated), "engine": engine}
