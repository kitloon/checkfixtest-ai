"""Project-scoped, submit-only keys for external report sources."""
import hashlib
import hmac
import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from . import auth, db

router = APIRouter()


def init_schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS report_intake(
        project_id INTEGER PRIMARY KEY REFERENCES project(id),
        reporter_id INTEGER NOT NULL UNIQUE REFERENCES users(id),
        token_hash TEXT, version INTEGER NOT NULL)""")


def settings(con, pid):
    row = con.execute("SELECT token_hash,version FROM report_intake WHERE project_id=?", (pid,)).fetchone()
    return {"enabled": bool(row and row["token_hash"]), "version": row["version"] if row else 1}


class Change(BaseModel):
    version: int = Field(ge=1)


@router.post("/api/report-connections/intake-key")
def issue_key(change: Change, user=Depends(auth.admin)):
    pid = db.project_id()
    with auth.project_write(user, ("admin",)) as con:
        current = settings(con, pid)
        if current["version"] != change.version or current["enabled"]:
            raise HTTPException(409, "Reload settings. Revoke the current key before issuing another.")
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        row = con.execute("SELECT reporter_id FROM report_intake WHERE project_id=?", (pid,)).fetchone()
        if row:
            con.execute("UPDATE report_intake SET token_hash=?,version=version+1 WHERE project_id=?", (digest,pid))
        else:
            # This identity has no email login or project membership.
            uid = con.execute("INSERT INTO users(email,name,password_hash,role,created_at) VALUES(?,?,?,'customer',?)",
                              (f"project-api:{pid}", "Project API", "disabled", db.now())).lastrowid
            con.execute("INSERT INTO report_intake VALUES(?,?,?,2)", (pid,uid,digest))
        return {**settings(con,pid), "token": token}


@router.delete("/api/report-connections/intake-key")
def revoke_key(version: int, user=Depends(auth.admin)):
    pid = db.project_id()
    with auth.project_write(user, ("admin",)) as con:
        if version != settings(con,pid)["version"]:
            raise HTTPException(409, "Reload settings before changing the API key.")
        con.execute("UPDATE report_intake SET token_hash=NULL,version=version+1 WHERE project_id=? AND token_hash IS NOT NULL", (pid,))
        return settings(con,pid)


def reporter(con, pid, request: Request):
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    row = con.execute("""SELECT i.reporter_id,i.token_hash FROM report_intake i
        JOIN project p ON p.id=i.project_id WHERE i.project_id=? AND p.archived=0""",(pid,)).fetchone()
    if scheme.lower() != "bearer" or not row or not row["token_hash"] or not hmac.compare_digest(
            hashlib.sha256(token.encode()).hexdigest(), row["token_hash"]):
        raise HTTPException(401, "Valid project intake key required.")
    return row["reporter_id"]


@router.get("/api/report-connections")
def get_connections(user=Depends(auth.admin)):
    from . import report_delivery
    with db.reading() as con:
        pid = db.project_id()
        return {"delivery": report_delivery.public_settings(con,pid), "intake": settings(con,pid)}


@router.put("/api/report-connections")
async def update_delivery(request: Request,user=Depends(auth.admin)):
    from . import report_delivery
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(422, "Invalid settings JSON.") from None
    if not isinstance(body,dict):
        raise HTTPException(422, "Invalid connection settings.")
    with auth.project_write(user, ("admin",)) as con:
        pid = db.project_id()
        report_delivery.save_settings(con,pid,body)
        return report_delivery.public_settings(con,pid)
