from contextlib import contextmanager
import hashlib
import hmac
import os
import secrets
import time

from fastapi import HTTPException, Request, Response
from . import db

COOKIE = "qa_session"


def password_hash(password):
    salt = secrets.token_bytes(16)
    value = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 300000)
    return salt.hex() + ":" + value.hex()


def password_matches(password, encoded):
    salt, value = encoded.split(":")
    actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 300000)
    return hmac.compare_digest(actual.hex(), value)


def public_user(row):
    return {k: row[k] for k in ("id", "email", "name", "role")}


def session_user(request: Request):
    token = request.cookies.get(COOKIE, "")
    hashed = hashlib.sha256(token.encode()).hexdigest()
    with db.reading() as con:
        row = con.execute("SELECT u.* FROM users u JOIN sessions s ON s.user_id=u.id WHERE s.token_hash=? AND s.expires_at>?",
                          (hashed, time.time())).fetchone()
    if row is None:
        raise HTTPException(401, "Please sign in.")
    return public_user(row)


def role_for(con, uid, pid):
    row = con.execute("""SELECT CASE WHEN u.role='admin' THEN 'admin' ELSE m.role END
        FROM project p JOIN users u ON u.id=? LEFT JOIN project_members m ON m.user_id=u.id AND m.project_id=p.id
        WHERE p.id=? AND p.archived=0""", (uid, pid)).fetchone()
    return row[0] if row else None


def current_user(request: Request):
    user = session_user(request)
    with db.reading() as con:
        role = role_for(con, user["id"], db.project_id())
    if role is None:
        raise HTTPException(403, "Project access required.")
    return {**user, "role": role}


@contextmanager
def project_write(user, roles):
    """Recheck membership under the write lock after validation or file upload."""
    with db.transaction() as con:
        if role_for(con,user["id"],db.project_id()) not in roles:
            raise HTTPException(403, "Project access changed. Reload your workspace.")
        yield con


def workspace_admin(request: Request):
    user = session_user(request)
    if user["role"] != "admin":
        raise HTTPException(403, "Workspace administrator access required.")
    return user


def staff(request: Request):
    user = current_user(request)
    if user["role"] not in ("staff", "admin"):
        raise HTTPException(403, "Team access required.")
    return user


def admin(request: Request):
    user = current_user(request)
    if user["role"] != "admin":
        raise HTTPException(403, "Administrator access required.")
    return user


def set_session(con, response: Response, user_id, previous_token=""):
    if previous_token:
        con.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(previous_token.encode()).hexdigest(),))
    con.execute("DELETE FROM sessions WHERE expires_at<=?", (time.time(),))
    token = secrets.token_urlsafe(32)
    con.execute("INSERT INTO sessions VALUES(?,?,?)",
                (hashlib.sha256(token.encode()).hexdigest(), user_id, time.time() + 7 * 86400))
    response.set_cookie(COOKIE, token, httponly=True, secure=os.getenv("QA_COOKIE_SECURE") == "1",
                        samesite="lax", max_age=7 * 86400, path="/")
