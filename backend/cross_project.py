"""Project links, per-ticket source reads, and opt-in linked repairs."""
import json
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StrictBool

from . import ai_engine, auth, db

router = APIRouter(prefix="/api")


def init_schema(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS project_source_links(
          project_id INTEGER NOT NULL REFERENCES project(id),
          linked_id INTEGER NOT NULL REFERENCES project(id),
          revision TEXT NOT NULL,
          PRIMARY KEY(project_id,linked_id), CHECK(project_id<>linked_id));
        CREATE TABLE IF NOT EXISTS linked_repair_grants(
          project_id INTEGER NOT NULL,
          linked_id INTEGER NOT NULL,
          root TEXT NOT NULL,
          revision TEXT NOT NULL,
          generation TEXT NOT NULL,
          actor_id INTEGER NOT NULL REFERENCES users(id),
          PRIMARY KEY(project_id,linked_id),
          FOREIGN KEY(project_id,linked_id) REFERENCES project_source_links(project_id,linked_id)
              ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS linked_source_uploads(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          project_id INTEGER NOT NULL REFERENCES project(id),
          root TEXT NOT NULL, name TEXT NOT NULL, file_count INTEGER NOT NULL, revision TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS linked_source_uploads_project ON linked_source_uploads(project_id);
        CREATE TABLE IF NOT EXISTS cross_project_reviews(
          ticket_id INTEGER PRIMARY KEY REFERENCES tickets(id) ON DELETE CASCADE,
          request_id TEXT NOT NULL,
          status TEXT NOT NULL CHECK(status IN ('pending','approved','denied')),
          plan_json TEXT NOT NULL,
          decided_by INTEGER REFERENCES users(id));
    """)
    columns = {row[1] for row in con.execute("PRAGMA table_info(cross_project_reviews)")}
    if "automatic" not in columns:
        con.execute("ALTER TABLE cross_project_reviews ADD COLUMN automatic INTEGER NOT NULL DEFAULT 0")
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='linked_auto_approvals'").fetchone():
        con.execute("SAVEPOINT linked_auto_approval")
        try:
            con.execute("""CREATE TABLE linked_auto_approvals(
                project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
                target_id INTEGER NOT NULL,
                revision TEXT NOT NULL,
                actor_id INTEGER NOT NULL REFERENCES users(id),
                PRIMARY KEY(project_id,target_id))""")
            for setting in con.execute("""SELECT project_id,auto_approve_by FROM codex_settings
                WHERE auto_approve_by IS NOT NULL""").fetchall():
                pid, actor = setting["project_id"], setting["auto_approve_by"]
                for target, row in targets(con, pid).items():
                    if row["revision"] and row["ready"] and _can_set_auto_approval(con, pid, target, actor):
                        _save_auto_approval(con, pid, target, row["revision"], actor)
        except Exception:
            con.execute("ROLLBACK TO linked_auto_approval")
            raise
        finally:
            con.execute("RELEASE linked_auto_approval")


def targets(con, pid):
    projects = {row["project_id"]: dict(row) for row in con.execute("""
        SELECT p.id AS project_id,p.name,l.revision,s.root,
               COALESCE(s.ai_excerpts=1 AND s.root<>'',0) AS ready
        FROM project p LEFT JOIN project_source s ON s.project_id=p.id
        LEFT JOIN project_source_links l ON l.linked_id=p.id AND l.project_id=?
        WHERE p.archived=0 AND p.id<>? ORDER BY p.name COLLATE NOCASE,p.id
    """, (pid, pid))}
    # Negative IDs identify project-owned folder references without colliding with project IDs.
    projects.update({row["project_id"]: dict(row) for row in con.execute("""
        SELECT -id AS project_id, root, name, file_count, revision, 1 AS ready, 'upload' AS kind
        FROM linked_source_uploads WHERE project_id=? ORDER BY id
    """, (pid,))})
    return projects


def links(con, pid):
    linked, available = [], []
    for row in targets(con, pid).values():
        entry = {"project_id": row["project_id"], "name": row["name"], "ready": bool(row["ready"])}
        if row.get("kind") == "upload":
            entry.update(kind="upload", file_count=row["file_count"])
        elif row["revision"]:
            target = _linked_repair_target(con, pid, row["project_id"])
            entry.update(repair_available=bool(target),
                         repair_enabled=bool(target and _valid_repair_grant(con, pid, row["project_id"], target)))
        if row["revision"]:
            entry.update(auto_approve_available=bool(row["ready"]),
                         auto_approve_enabled=bool(row["ready"] and _auto_approval_actor(con, pid, row)))
        (linked if row["revision"] else available).append(entry)
    return {"linked_projects": linked, "available_projects": available}


def source_changed(con, pid):
    con.execute("DELETE FROM linked_repair_grants WHERE linked_id=?", (pid,))
    con.execute("DELETE FROM linked_auto_approvals WHERE target_id=?", (pid,))
    con.execute("UPDATE project_source_links SET revision=? WHERE linked_id=?", (uuid4().hex, pid))


def add_upload(con, pid, root, name, count):
    con.execute("INSERT INTO linked_source_uploads(project_id,root,name,file_count,revision) VALUES(?,?,?,?,?)",
                (pid, root, name, count, uuid4().hex))
    return links(con, pid)


class LinkUpdate(BaseModel):
    project_id: int = Field(strict=True, ge=-(2**63 - 1), le=2**63 - 1)
    linked: StrictBool


class RepairUpdate(BaseModel):
    project_id: int = Field(strict=True, ge=1, le=2**63 - 1)
    enabled: StrictBool


class AutoApprovalUpdate(BaseModel):
    project_id: int = Field(strict=True, ge=-(2**63 - 1), le=2**63 - 1)
    enabled: StrictBool


def _can_set_auto_approval(con, pid, target, actor):
    return (workspace_admin(con, actor) and auth.role_for(con, actor, pid) == "admin"
            and (target < 0 or auth.role_for(con, actor, target) == "admin"))


def _save_auto_approval(con, pid, target, revision, actor):
    con.execute("""INSERT INTO linked_auto_approvals(project_id,target_id,revision,actor_id)
        VALUES(?,?,?,?) ON CONFLICT(project_id,target_id) DO UPDATE SET
        revision=excluded.revision,actor_id=excluded.actor_id""", (pid, target, revision, actor))


def _clear_auto_approval(con, pid, target):
    con.execute("DELETE FROM linked_auto_approvals WHERE project_id=? AND target_id=?", (pid, target))


def _auto_approval_actor(con, pid, item):
    target = item["project_id"]
    row = con.execute("""SELECT actor_id FROM linked_auto_approvals
        WHERE project_id=? AND target_id=? AND revision=?""", (pid, target, item["revision"])).fetchone()
    if row and _can_set_auto_approval(con, pid, target, row["actor_id"]):
        return row["actor_id"]
    return None


def _linked_repair_target(con, pid, target):
    row = con.execute("""SELECT s.root,l.revision FROM project_source_links l
        JOIN project p ON p.id=l.linked_id
        JOIN project_source s ON s.project_id=p.id
        WHERE l.project_id=? AND l.linked_id=? AND p.archived=0
          AND s.ai_excerpts=1 AND s.root<>'' AND s.upload_name=''""", (pid, target)).fetchone()
    if not row:
        return None
    try:
        root = Path(row["root"])
        if (not root.is_absolute() or root != root.resolve(strict=True) or not root.is_dir()
                or not any((folder / ".git").exists() for folder in (root, *root.parents))):
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    return row


def _valid_repair_grant(con, pid, target, source):
    grant = con.execute("""SELECT root,revision,generation,actor_id FROM linked_repair_grants
        WHERE project_id=? AND linked_id=? AND root=? AND revision=?""",
        (pid, target, source["root"], source["revision"])).fetchone()
    if not grant:
        return None
    actor = grant["actor_id"]
    if not workspace_admin(con, actor) or auth.role_for(con, actor, pid) != "admin" or auth.role_for(con, actor, target) != "admin":
        return None
    return dict(grant)


def repair_grant(con, pid, target):
    source = _linked_repair_target(con, pid, target)
    return _valid_repair_grant(con, pid, target, source) if source else None


@router.get("/project-source/links")
def get_links(user=Depends(auth.workspace_admin)):
    pid = db.project_id()
    with db.reading() as con:
        if auth.role_for(con, user["id"], pid) != "admin":
            raise HTTPException(404, "Project not found.")
        return links(con, pid)


@router.put("/project-source/links")
def update_link(payload: LinkUpdate, user=Depends(auth.workspace_admin)):
    pid = db.project_id()
    target = payload.project_id
    if target < 0 and not payload.linked:
        from .source_context import remove_upload

        with auth.project_write(user, ("admin",)) as con:
            row = con.execute("SELECT root FROM linked_source_uploads WHERE project_id=? AND id=?",
                              (pid, -target)).fetchone()
            if row:
                con.execute("DELETE FROM linked_source_uploads WHERE project_id=? AND id=?", (pid, -target))
                _clear_auto_approval(con, pid, target)
            updated = links(con, pid)
        if row:
            remove_upload(pid, row["root"])
        return updated
    with auth.project_write(user, ("admin",)) as con:
        if target <= 0 or target == pid or (payload.linked and auth.role_for(con, user["id"], target) != "admin"):
            raise HTTPException(422, "Choose another available project.")
        if payload.linked:
            con.execute("INSERT OR IGNORE INTO project_source_links VALUES(?,?,?)", (pid, target, uuid4().hex))
        else:
            con.execute("DELETE FROM project_source_links WHERE project_id=? AND linked_id=?", (pid, target))
            _clear_auto_approval(con, pid, target)
        return links(con, pid)


@router.put("/project-source/links/auto-approve")
def update_auto_approval(payload: AutoApprovalUpdate, user=Depends(auth.workspace_admin)):
    pid, target, actor = db.project_id(), payload.project_id, user["id"]
    with auth.project_write(user, ("admin",)) as con:
        row = targets(con, pid).get(target)
        if not row or not row["revision"]:
            raise HTTPException(404, "Link this project before setting automatic approval.")
        if payload.enabled:
            if not _can_set_auto_approval(con, pid, target, actor):
                raise HTTPException(403, "Administrator access to the linked project is required.")
            if not row["ready"]:
                raise HTTPException(422, "Share source code from the linked project first.")
            _save_auto_approval(con, pid, target, row["revision"], actor)
        else:
            _clear_auto_approval(con, pid, target)
        return links(con, pid)


@router.put("/project-source/links/repair")
def update_repair_grant(payload: RepairUpdate, user=Depends(auth.workspace_admin)):
    pid, target, actor = db.project_id(), payload.project_id, user["id"]
    with auth.project_write(user, ("admin",)) as con:
        if not workspace_admin(con, actor):
            raise HTTPException(403, "Workspace administrator access required.")
        if not con.execute("SELECT 1 FROM project_source_links WHERE project_id=? AND linked_id=?",
                           (pid, target)).fetchone():
            raise HTTPException(404, "Link this project before setting repair permissions.")
        if not payload.enabled:
            con.execute("DELETE FROM linked_repair_grants WHERE project_id=? AND linked_id=?", (pid, target))
        else:
            if auth.role_for(con, actor, target) != "admin":
                raise HTTPException(403, "Administrator access to the linked project is required.")
            source = _linked_repair_target(con, pid, target)
            if not source:
                raise HTTPException(422, "Share a local Git source folder from the linked project first.")
            if not _valid_repair_grant(con, pid, target, source):
                con.execute("""INSERT INTO linked_repair_grants(project_id,linked_id,root,revision,generation,actor_id)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(project_id,linked_id) DO UPDATE SET
                      root=excluded.root,revision=excluded.revision,generation=excluded.generation,actor_id=excluded.actor_id""",
                    (pid, target, source["root"], source["revision"], uuid4().hex, actor))
        return links(con, pid)


def review(con, tid):
    return con.execute("SELECT * FROM cross_project_reviews WHERE ticket_id=?", (tid,)).fetchone()


def plan(row):
    return json.loads(row["plan_json"])


def approved_roots(con, pid, row):
    """Return only the still-authorized roots for the exact approved plan."""
    if not row or row["status"] != "approved":
        return {}
    actor = row["decided_by"]
    if not actor or auth.role_for(con, actor, pid) != "admin" or (row["automatic"] and not workspace_admin(con, actor)):
        return {}
    return matched_roots(con, pid, plan(row), actor)


def matched_roots(con, pid, items, actor):
    current = targets(con, pid)
    result = {}
    for item in items:
        target = item["project_id"]
        candidate = current.get(target)
        if (not candidate or not candidate["ready"] or candidate["revision"] != item["revision"]
                or candidate["root"] != item["root"]
                or auth.role_for(con, actor, pid if target < 0 else target) != "admin"):
            return {}
        result[target] = candidate
    return result


def can_view(con, pid, row, uid):
    if not row:
        return True
    if row["status"] == "approved" and not approved_roots(con, pid, row):
        return False
    user = con.execute("SELECT role FROM users WHERE id=?", (uid,)).fetchone()
    if user and user["role"] == "admin":
        return True
    return all(auth.role_for(con, uid, pid if item["project_id"] < 0 else item["project_id"]) in ("staff", "admin")
               for item in plan(row))


def public_request(row, can_decide):
    return {"id": row["request_id"], "status": row["status"], "can_decide": row["status"] == "pending" and can_decide,
            "automatic": bool(row["automatic"]),
            "projects": [{key: item[key] for key in ("project_id", "name", "action", "reason")} for item in plan(row)]}


def workspace_admin(con, uid):
    return con.execute("SELECT 1 FROM users WHERE id=? AND role='admin'", (uid,)).fetchone() is not None


def request(con, task, requested, offered):
    """Accept one bounded plan using only the linked projects offered to this review."""
    if not isinstance(requested, list) or not 1 <= len(requested) <= 5 or review(con, task["ticket_id"]):
        return None
    pid = task["project_id"]
    current = targets(con, pid)
    items = []
    for item in requested:
        if not isinstance(item, dict):
            return None
        target, reason = item.get("project_id"), item.get("reason")
        if type(target) is not int or not isinstance(reason, str) or not reason.strip():
            return None
        row = current.get(target)
        if not row or not row["revision"] or not row["ready"] or offered.get(target) != row:
            return None
        if any(saved["project_id"] == target for saved in items):
            continue
        items.append({**row, "action": "read_source", "reason": reason.strip()[:600]})
    actors = [_auto_approval_actor(con, pid, item) for item in items]
    actor = None
    if all(actors) and ai_engine.using_cli(con, pid) and con.execute(
            "SELECT 1 FROM codex_settings WHERE project_id=? AND enabled=1", (pid,)).fetchone():
        actor = next((candidate for candidate in dict.fromkeys(actors)
                      if matched_roots(con, pid, items, candidate)), None)
    automatic = actor is not None
    status = "approved" if automatic else "pending"
    con.execute("""INSERT INTO cross_project_reviews(ticket_id,request_id,status,plan_json,decided_by,automatic)
                   VALUES(?,?,?,?,?,?)""",
                (task["ticket_id"], uuid4().hex, status, json.dumps(items, ensure_ascii=False),
                 actor if automatic else None, automatic))
    if automatic:
        db.event(con, task["ticket_id"], actor, "Linked source access automatically approved for this ticket",
                 "cross_project", {"decision": "approved", "automatic": True})
    return status


class Decision(BaseModel):
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    decision: Literal["approve", "deny"]


@router.post("/tickets/{tid}/cross-project/decision")
def decide(tid: int, payload: Decision, user=Depends(auth.workspace_admin)):
    from . import codex_reviews

    pid = db.project_id()
    with auth.project_write(user, ("admin",)) as con:
        row = con.execute("""
            SELECT r.* FROM cross_project_reviews r JOIN tickets t ON t.id=r.ticket_id
            JOIN codex_reviews c ON c.ticket_id=t.id
            WHERE r.ticket_id=? AND t.project_id=? AND t.archived=0 AND c.status='waiting_for_approval'
        """, (tid, pid)).fetchone()
        if not row or row["request_id"] != payload.request_id or row["status"] != "pending":
            raise HTTPException(409, "This request has changed. Refresh the ticket to see the current request.")
        approved = payload.decision == "approve"
        if approved and (not matched_roots(con, pid, plan(row), user["id"]) or not ai_engine.using_cli(con, pid)
                         or not codex_reviews.settings(con, pid)["enabled"]):
            raise HTTPException(409, "Linked source access changed. Decline this request before reviewing again.")
        status = "approved" if approved else "denied"
        con.execute("UPDATE cross_project_reviews SET status=?,decided_by=? WHERE ticket_id=?", (status, user["id"], tid))
        if approved:
            con.execute("""UPDATE codex_reviews SET status='queued',phase='queued',run_id=NULL,progress='',error='',
                assessment_json='',not_before=0 WHERE ticket_id=?""", (tid,))
        else:
            con.execute("""UPDATE codex_reviews SET status='succeeded',phase='source',progress='',
                browser_note='Linked source access was declined.' WHERE ticket_id=?""", (tid,))
        db.event(con, tid, user["id"], f"Linked source access {status} for this ticket", "cross_project", {"decision": status})
        return {"status": status}
