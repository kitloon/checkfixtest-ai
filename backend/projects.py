import json
from typing import Literal, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, ValidationError

from . import auth, db

router = APIRouter(prefix="/api/projects")


class ProjectFields(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    subject: Optional[str] = Field(default=None, max_length=160)
    website: str = Field(default="", max_length=2000)
    rules: list[str] = Field(default_factory=list, max_length=100)
    allowed_origins: list[str] = Field(default_factory=list, max_length=30)
    version: Optional[int] = Field(default=None, ge=1)


class Member(BaseModel):
    user_id: int = Field(ge=1)
    role: Literal["customer", "staff", "admin"]


class Setup(ProjectFields):
    browser_settings: Optional[dict] = None
    ai: Optional[dict] = None
    delivery: Optional[dict] = None
    members: Optional[list[Member]] = None


class Favorite(BaseModel):
    favorite: bool


def project_json(con, pid):
    row = con.execute("SELECT * FROM project WHERE id=? AND archived=0", (pid,)).fetchone()
    if not row:
        raise HTTPException(404, "Project not found.")
    project = dict(row)
    for key in ("rules", "allowed_origins"):
        project[key] = json.loads(project[key])
    return project


def team(con, pid, staff_only=False):
    rows = con.execute("""SELECT u.id,u.name,u.email,
        CASE WHEN u.role='admin' THEN 'admin' ELSE m.role END AS role
        FROM users u LEFT JOIN project_members m ON m.project_id=? AND m.user_id=u.id
        WHERE u.role='admin' OR m.user_id IS NOT NULL ORDER BY u.name,u.id""", (pid,))
    return [dict(u) for u in rows if not staff_only or u["role"] in ("staff","admin")]


def valid_url(value, origin_only=False):
    try:
        parsed = urlsplit(value)
        parsed.port  # Validate explicit ports as well as hostnames.
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or any(c.isspace() for c in value)):
            raise ValueError
        if origin_only and (parsed.query or parsed.fragment or parsed.path not in ("", "/")):
            raise ValueError
    except (ValueError, UnicodeError):
        raise HTTPException(422, "Enter an HTTP(S) origin without a path." if origin_only
                            else "Website must be an HTTP(S) URL without credentials.") from None
    return parsed.scheme + "://" + parsed.netloc if origin_only else value


def fields(payload):
    name = payload.name.strip()
    rules = [rule.strip() for rule in payload.rules]
    if not name or any(not rule or len(rule) > 1000 for rule in rules):
        raise HTTPException(422, "Provide a name and non-empty rules up to 1000 characters.")
    origins = list(dict.fromkeys(valid_url(value.strip(), True) for value in payload.allowed_origins))
    website = payload.website.strip()
    return name, valid_url(website) if website else "", json.dumps(rules), json.dumps(origins)


def save_fields(con, pid, payload):
    project = project_json(con, pid)
    if payload.version != project["version"]:
        raise HTTPException(409, "Project changed. Reload the settings before saving.")
    subject = project["subject"] if payload.subject is None else payload.subject.strip()
    name, website, rules, origins = fields(payload)
    if "website" not in payload.model_fields_set:
        website = project["website"]
    if "allowed_origins" not in payload.model_fields_set:
        origins = json.dumps(project["allowed_origins"])
    con.execute("""UPDATE project SET name=?,website=?,rules=?,allowed_origins=?,subject=?,version=version+1
                   WHERE id=?""", (name, website, rules, origins, subject, pid))


def change_membership(con, pid, uid, role, actor_id):
    if role is None:
        con.execute("DELETE FROM project_members WHERE project_id=? AND user_id=?", (pid, uid))
    else:
        con.execute("""INSERT INTO project_members(project_id,user_id,role) VALUES(?,?,?)
            ON CONFLICT(project_id,user_id) DO UPDATE SET role=excluded.role""", (pid, uid, role))
    if role not in ("staff", "admin"):
        tickets = con.execute("SELECT id FROM tickets WHERE project_id=? AND owner_id=?", (pid, uid)).fetchall()
        for ticket in tickets:
            con.execute("UPDATE tickets SET owner_id=NULL WHERE id=?", (ticket["id"],))
            db.event(con,ticket["id"],actor_id,"Owner unassigned after role change","assigned")
            db.bump(con,ticket["id"])


def save_members(con, pid, members, actor):
    new = {m.user_id: m.role for m in members}
    if len(new) != len(members):
        raise HTTPException(422, "Choose each team member only once.")
    existing = {r["user_id"]: r["role"] for r in con.execute(
        "SELECT user_id,role FROM project_members WHERE project_id=?", (pid,))}
    available = ({u[0] for u in con.execute("SELECT id FROM users WHERE role!='admin' AND id NOT IN (SELECT reporter_id FROM report_intake)")}
                 if actor["role"] == "admin" else existing.keys())
    if new.keys() - available:
        raise HTTPException(422, "Choose registered accounts. Workspace administrators already have access.")
    for uid in new.keys() | existing.keys():
        if new.get(uid) != existing.get(uid):
            change_membership(con,pid,uid,new.get(uid),actor["id"])


def settings(con, pid=None, global_admin=True):
    from . import ai_config, browser_config, jobs, report_delivery
    if pid is None:
        project = {"name": "", "subject": "", "website": "", "rules": [], "allowed_origins": [], "version": 1}
        members = []
    else:
        project = project_json(con,pid)
        members = [dict(m) for m in con.execute("""SELECT user_id,m.role FROM project_members m JOIN users u
            ON u.id=m.user_id WHERE project_id=? AND u.role!='admin' ORDER BY user_id""", (pid,))]
    # The unsaved form uses the same unconfigured defaults as an empty project.
    with db.project_scope(pid if pid is not None else 0):
        browser = browser_config.public_settings(con)
        ai = jobs.public_ai_settings(con,db.project_id())
        ai["can_reveal_key"] = ai_config.admin_can_reveal(pid, global_admin)
    if global_admin:
        options = con.execute("SELECT id,name,email,role FROM users WHERE id NOT IN (SELECT reporter_id FROM report_intake) ORDER BY name,id")
    else:
        options = con.execute("""SELECT id,name,email,role FROM users WHERE role='admin'
            OR id IN (SELECT user_id FROM project_members WHERE project_id=?) ORDER BY name,id""",(pid,))
    return {**project, "browser_settings": browser, "ai": ai, "delivery": report_delivery.public_settings(con,pid or 0), "members": members,
            "users": [auth.public_user(r) for r in options]}


@router.get("")
def directory(user=Depends(auth.session_user)):
    is_admin = user["role"] == "admin"
    with db.reading() as con:
        rows = con.execute("""SELECT p.id,p.name,p.subject,p.website,p.version,
            CASE WHEN :admin THEN 'admin' ELSE m.role END role,
            CASE WHEN :admin OR m.role IN ('staff','admin') THEN json_array_length(p.rules) ELSE 0 END rules_count,
            (SELECT COUNT(*) FROM feedback f WHERE f.project_id=p.id AND
                (:admin OR m.role IN ('admin','staff') OR f.user_id=:uid)) feedback_count,
            EXISTS(SELECT 1 FROM project_favorites pf WHERE pf.user_id=:uid AND pf.project_id=p.id) favorite
            FROM project p LEFT JOIN project_members m ON p.id=m.project_id AND m.user_id=:uid
            WHERE p.archived=0 AND (:admin OR m.user_id IS NOT NULL)
            ORDER BY p.name COLLATE NOCASE,p.id""", {"uid": user["id"], "admin": is_admin})
        return {"projects": [{**dict(row),"favorite":bool(row["favorite"])} for row in rows],
                "can_manage": is_admin, "user": user}


@router.get("/options")
def new_options(user=Depends(auth.workspace_admin)):
    with db.reading() as con:
        return settings(con)


@router.get("/{pid}/settings")
def get_settings(pid: int, user=Depends(auth.session_user)):
    with db.reading() as con:
        con.execute("BEGIN")
        if auth.role_for(con,user["id"],pid) != "admin":
            raise HTTPException(403, "Project administrator access required.")
        return settings(con,pid,global_admin=user["role"]=="admin")


async def parse_setup(request):
    body = await request.body()
    if len(body) > 512 * 1024:
        raise HTTPException(413, "Project settings exceed 512 KB.")
    try:
        return Setup.model_validate_json(body)
    except ValidationError as error:
        # Validation output must never echo the form's credentials.
        details = [{"loc": e["loc"], "msg": e["msg"]} for e in error.errors(include_input=False, include_context=False)]
        raise HTTPException(422, details) from None


def save_setup(con, pid, payload, user, server_url):
    from . import browser_config, jobs, report_delivery
    if pid is None:
        pid = con.execute("""INSERT INTO project(name,website,rules,allowed_origins,subject)
            VALUES(?,?,?,?,?)""", (*fields(payload),(payload.subject or "").strip())).lastrowid
    else:
        save_fields(con,pid,payload)
    with db.project_scope(pid):
        if payload.browser_settings is not None:
            browser_config.save_settings(con,pid,payload.browser_settings,user["id"],server_url,preserve_unconfigured=True)
        if payload.ai is not None:
            jobs.save_ai_settings(con,pid,payload.ai)
        if payload.delivery is not None:
            report_delivery.save_settings(con,pid,payload.delivery)
        if payload.members is not None:
            save_members(con,pid,payload.members,user)
    return project_json(con,pid)


@router.post("")
async def create_project(request: Request,user=Depends(auth.workspace_admin)):
    payload = await parse_setup(request)
    with db.transaction() as con:
        return save_setup(con,None,payload,user,str(request.base_url))


@router.put("/{pid}")
async def edit_project(pid: int, request: Request,user=Depends(auth.session_user)):
    payload = await parse_setup(request)
    with db.transaction() as con:
        if auth.role_for(con,user["id"],pid) != "admin":
            raise HTTPException(403, "Project administrator access required.")
        return save_setup(con,pid,payload,user,str(request.base_url))


@router.delete("/{pid}")
def remove_project(pid: int, version: int = Query(ge=1), user=Depends(auth.workspace_admin)):
    with db.transaction() as con:
        project = project_json(con,pid)
        if project["version"] != version:
            raise HTTPException(409, "Project changed. Refresh and try again.")
        if con.execute("""SELECT 1 FROM browser_runs r JOIN tickets t ON t.id=r.ticket_id
            WHERE t.project_id=? AND r.status IN ('queued','running')
            UNION ALL SELECT 1 FROM jobs j JOIN tickets t ON t.id=j.ticket_id
            WHERE t.project_id=? AND j.status IN ('queued','running') LIMIT 1""", (pid,pid)).fetchone():
            raise HTTPException(409, "Wait for this project's active jobs before removing it.")
        con.execute("UPDATE project SET archived=1,version=version+1 WHERE id=?", (pid,))
    from . import project_launch
    project_launch.stop_project(pid)
    return {"ok": True}


@router.put("/{pid}/favorite")
def favorite(pid: int, payload: Favorite, user=Depends(auth.session_user)):
    with db.transaction() as con:
        if not auth.role_for(con,user["id"],pid):
            raise HTTPException(404, "Project not found.")
        if payload.favorite:
            con.execute("INSERT OR IGNORE INTO project_favorites(project_id,user_id) VALUES(?,?)",(pid,user["id"]))
        else:
            con.execute("DELETE FROM project_favorites WHERE project_id=? AND user_id=?",(pid,user["id"]))
    return {"favorite": payload.favorite}
