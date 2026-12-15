"""Project-scoped AI reviews, with functional browser evidence on demand."""
import json
import logging
import re
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StrictBool, ValidationError

from . import ai_activity, ai_engine, auth, cross_project, db, source_context

router = APIRouter(prefix="/api")
_lock = threading.Lock()
_stop = threading.Event()
_thread = None
logger = logging.getLogger(__name__)
MAX_ANSWERS = 12
REVIEW_RETRY_DELAYS = (5, 15)
REVIEW_SETUP_ERRORS = (
    "cli was not found",
    "sign-in is required",
    "reached its usage limit",
    "does not support the required review settings",
    "version that supports the required review settings",
    "report image could not be read",
    "report image is too large",
    "requires the report image to be png or jpeg",
    "outside this evidence-only review",
    "source access changed",
    "was not approved for this report",
    "authorization changed",
    "browser credential key is unavailable",
    "saved test credentials cannot be decrypted",
    "saved ai key could not be read",
)
ACKNOWLEDGEMENTS = {"ok", "okay", "okey", "gotit", "understood", "好", "好的", "嗯", "明白", "收到", "了解"}


def init_schema(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS codex_settings(
          project_id INTEGER PRIMARY KEY REFERENCES project(id), enabled INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS codex_reviews(
          ticket_id INTEGER PRIMARY KEY REFERENCES tickets(id) ON DELETE CASCADE,
          run_id INTEGER REFERENCES browser_runs(id) ON DELETE SET NULL,
          status TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',
          correction_prompt TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS codex_review_status ON codex_reviews(status,ticket_id);
    """)
    ai_activity.init_progress(con, "codex_reviews")
    columns = {r[1] for r in con.execute("PRAGMA table_info(codex_reviews)")}
    if "source_root" not in columns:
        con.execute("ALTER TABLE codex_reviews ADD COLUMN source_root TEXT NOT NULL DEFAULT ''")
    if "restart_count" not in columns:
        con.execute("ALTER TABLE codex_reviews ADD COLUMN restart_count INTEGER NOT NULL DEFAULT 0")

    if "phase" not in columns:
        con.execute("ALTER TABLE codex_reviews ADD COLUMN phase TEXT NOT NULL DEFAULT 'queued'")
        con.execute("UPDATE codex_reviews SET phase='final' WHERE run_id IS NOT NULL")
    for name in ("progress", "assessment_json", "browser_note", "question", "question_id", "repair_note", "repair_patch"):
        if name not in columns:
            con.execute(f"ALTER TABLE codex_reviews ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
    if "answers_json" not in columns:
        con.execute("ALTER TABLE codex_reviews ADD COLUMN answers_json TEXT NOT NULL DEFAULT '[]'")
    if "reply_history_json" not in columns:
        con.execute("ALTER TABLE codex_reviews ADD COLUMN reply_history_json TEXT")
    if "inbox_checklist_json" not in columns:
        con.execute("ALTER TABLE codex_reviews ADD COLUMN inbox_checklist_json TEXT NOT NULL DEFAULT '{}'")
    if "repair_evidence_json" not in columns:
        con.execute("ALTER TABLE codex_reviews ADD COLUMN repair_evidence_json TEXT NOT NULL DEFAULT '{}'")
    if "local_checks_json" not in columns:
        con.execute("ALTER TABLE codex_reviews ADD COLUMN local_checks_json TEXT NOT NULL DEFAULT '[]'")
    if "recovery_count" not in columns:
        con.execute("ALTER TABLE codex_reviews ADD COLUMN recovery_count INTEGER NOT NULL DEFAULT 0")
    if "not_before" not in columns:
        con.execute("ALTER TABLE codex_reviews ADD COLUMN not_before REAL NOT NULL DEFAULT 0")
    if "retry_count" not in columns:
        con.execute("ALTER TABLE codex_reviews ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
    if "retry_context" not in columns:
        con.execute("ALTER TABLE codex_reviews ADD COLUMN retry_context TEXT NOT NULL DEFAULT ''")
    settings_columns = {r[1] for r in con.execute("PRAGMA table_info(codex_settings)")}
    if "updated_by" not in settings_columns:
        con.execute("ALTER TABLE codex_settings ADD COLUMN updated_by INTEGER REFERENCES users(id)")
    if "auto_approve_by" not in settings_columns:
        con.execute("ALTER TABLE codex_settings ADD COLUMN auto_approve_by INTEGER REFERENCES users(id)")
    if "auto_confirm_enabled" not in settings_columns:
        con.execute("ALTER TABLE codex_settings ADD COLUMN auto_confirm_enabled INTEGER NOT NULL DEFAULT 1")
    if "testing_enabled" not in settings_columns:
        con.execute("SAVEPOINT split_auto_check")
        try:
            con.execute("ALTER TABLE codex_settings ADD COLUMN testing_enabled INTEGER NOT NULL DEFAULT 0")
            con.execute("ALTER TABLE codex_settings ADD COLUMN testing_updated_by INTEGER REFERENCES users(id)")
            con.execute("UPDATE codex_settings SET testing_enabled=enabled,testing_updated_by=updated_by")
        except sqlite3.Error:
            con.execute("ROLLBACK TO split_auto_check")
            raise
        finally:
            con.execute("RELEASE split_auto_check")
    # Existing Full Automation grants now authorize only the Fixing stage.
    repair_columns = {
        "full_automation": "INTEGER NOT NULL DEFAULT 0",
        "full_automation_by": "INTEGER REFERENCES users(id)",
        "full_automation_root": "TEXT NOT NULL DEFAULT ''",
        "full_automation_after_event": "INTEGER NOT NULL DEFAULT 0",
    }
    for name, definition in repair_columns.items():
        if name not in settings_columns:
            con.execute(f"ALTER TABLE codex_settings ADD COLUMN {name} {definition}")


def settings(con, pid):
    row = con.execute("""SELECT enabled,auto_confirm_enabled,testing_enabled,full_automation
                         FROM codex_settings WHERE project_id=?""", (pid,)).fetchone()
    return {"enabled": bool(row and row["enabled"]),
            "auto_confirm_enabled": row is None or bool(row["auto_confirm_enabled"]),
            "testing_enabled": bool(row and row["testing_enabled"]),
            "auto_fix_enabled": bool(row and row["full_automation"])}


class SettingsUpdate(BaseModel):
    enabled: Optional[StrictBool] = None
    auto_confirm_enabled: Optional[StrictBool] = None
    testing_enabled: Optional[StrictBool] = None
    auto_fix_enabled: Optional[StrictBool] = None


@router.put("/codex-settings")
def configure(payload: SettingsUpdate, user=Depends(auth.workspace_admin)):
    pid = db.project_id()
    with auth.project_write(user, ("admin",)) as con:
        previous = settings(con, pid)
        if all(value is None for value in payload.model_dump().values()):
            raise HTTPException(422, "Choose an AI review setting to update.")
        enabled = previous["enabled"] if payload.enabled is None else payload.enabled
        auto_confirm = previous["auto_confirm_enabled"] if payload.auto_confirm_enabled is None else payload.auto_confirm_enabled
        testing_enabled = previous["testing_enabled"] if payload.testing_enabled is None else payload.testing_enabled
        new_owner = payload.enabled is not None
        testing_owner = payload.testing_enabled is not None
        con.execute("""INSERT INTO codex_settings(project_id,enabled,updated_by,testing_enabled,testing_updated_by,auto_confirm_enabled)
                       VALUES(?,?,?,?,?,?)
                       ON CONFLICT(project_id) DO UPDATE SET enabled=excluded.enabled,
                       auto_confirm_enabled=excluded.auto_confirm_enabled,
                       updated_by=CASE WHEN ? THEN excluded.updated_by ELSE codex_settings.updated_by END,
                       testing_enabled=excluded.testing_enabled,
                       testing_updated_by=CASE WHEN ? THEN excluded.testing_updated_by ELSE codex_settings.testing_updated_by END""",
                    (pid, enabled, user["id"] if new_owner else None,
                     testing_enabled, user["id"] if testing_owner else None, auto_confirm, new_owner, testing_owner))
        if payload.auto_fix_enabled is not None:
            from . import auto_fixes
            auto_fixes.configure(con, pid, user["id"], payload.auto_fix_enabled)
        current = settings(con, pid)
        if previous["enabled"] and not current["enabled"]:
            con.execute("""DELETE FROM codex_reviews WHERE status IN ('queued','running') AND ticket_id IN
                           (SELECT id FROM tickets WHERE project_id=?)""", (pid,))
    if (previous["enabled"] or previous["testing_enabled"]) and not (current["enabled"] or current["testing_enabled"]):
        from . import project_launch
        project_launch.stop_project(pid)
    return current


def automation_owner(con, pid, *, testing=False):
    query = ("SELECT testing_updated_by FROM codex_settings WHERE project_id=? AND testing_enabled=1"
             if testing else "SELECT updated_by FROM codex_settings WHERE project_id=? AND enabled=1")
    row = con.execute(query, (pid,)).fetchone()
    if row and row[0] and auth.role_for(con, row[0], pid) == "admin" and ai_engine.using_cli(con, pid):
        return row[0]
    return None


def startup_folder(con, pid, *, testing=False):
    if automation_owner(con, pid, testing=testing):
        return source_context.linked_folder(con, pid)
    return ""


def needs_startup(root, website):
    return bool(root and (not website or (Path(root) / "qa-pilot.json").is_file()))


def startup_step(root, pid, website, *, continuing=False):
    """Prepare the owner-approved web environment for analysis or verification."""
    from . import project_launch

    if root and (continuing or needs_startup(root, website)):
        return project_launch.ensure_started(root, pid)
    return None


@router.post("/tickets/{tid}/codex-review/retry", status_code=202)
def retry(tid: int, user=Depends(auth.staff)):
    pid = db.project_id()
    with auth.project_write(user, ("staff", "admin")) as con:
        row = con.execute("""SELECT c.status,c.browser_note,c.summary,c.question,c.answers_json,c.reply_history_json,
                                    r.outcome,r.input_json,t.status AS ticket_status
                             FROM codex_reviews c JOIN tickets t ON c.ticket_id=t.id
                             LEFT JOIN browser_runs r ON r.id=c.run_id
                             WHERE t.id=? AND t.project_id=? AND t.archived=0""", (tid, pid)).fetchone()
        if not row:
            raise HTTPException(404, "AI review not found.")
        if not ai_engine.using_cli(con, pid) or not settings(con, pid)["enabled"]:
            raise HTTPException(409, "Enable automatic AI analysis in Project setup first.")
        if row["status"] in ("running", "queued"):
            return {"status": row["status"]}
        approval = cross_project.review(con, tid)
        workspace_admin = con.execute("SELECT role FROM users WHERE id=?", (user["id"],)).fetchone()[0] == "admin"
        reset_approval = bool(approval and workspace_admin and
                              (approval["status"] == "denied" or
                               approval["status"] == "approved" and not cross_project.approved_roots(con, pid, approval)))
        if not reset_approval and not cross_project.can_view(con, pid, approval, user["id"]):
            raise HTTPException(403, "Access to the linked source review is required.")
        if can_resume(row, approval) or reset_approval:
            archive_review_message(con, tid, row, approval)
            if reset_approval:
                con.execute("DELETE FROM cross_project_reviews WHERE ticket_id=?", (tid,))
            source = source_context.settings(con, pid)
            con.execute("""UPDATE codex_reviews SET status='queued',phase='queued',run_id=NULL,
                question='',question_id='',assessment_json='',error='',progress='',browser_note='',summary='',correction_prompt='',
                progress_history='[]',local_checks_json='[]',restart_count=0,recovery_count=0,not_before=0,
                retry_count=0,retry_context='',source_root=? WHERE ticket_id=?""",
                (source["root"] if source["ai_excerpts"] else "", tid))
            return {"status": "queued"}
        if row["status"] != "failed":
            raise HTTPException(409, "This AI review has already finished.")
        con.execute("""UPDATE codex_reviews SET status='queued',phase=CASE WHEN run_id IS NULL THEN 'queued' ELSE 'final' END,
                       restart_count=0,retry_count=0,retry_context='',not_before=0,
                       error='',progress='',progress_history='[]',browser_note='' WHERE ticket_id=?""", (tid,))
        return {"status": "queued"}


def can_resume(row, approval=None):
    return row["status"] == "succeeded" and (
        (row["ticket_status"] == "New" and (not approval or approval["status"] == "approved")) or
        row["browser_note"].startswith("Browser check did not start.") or
        row["outcome"] == "inconclusive" and not json.loads(row["input_json"] or "{}").get("test_data_action"))


class ReviewAnswer(BaseModel):
    question_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    answer: str = Field(min_length=1, max_length=2000)


def saved_replies(row, approval):
    if row["reply_history_json"] is not None:
        return json.loads(row["reply_history_json"])
    request_id = approval["request_id"] if approval else None
    return [{**item, "linked_request_id": request_id} for item in json.loads(row["answers_json"])]


def archive_review_message(con, tid, row, approval):
    history = saved_replies(row, approval)
    if not history:
        return
    if row["status"] in ("succeeded", "waiting_for_input", "waiting_for_approval") and (row["summary"] or row["question"]):
        history.append({"summary": row["summary"], "question": row["question"],
                        "linked_request_id": approval["request_id"] if approval else None})
    con.execute("UPDATE codex_reviews SET reply_history_json=? WHERE ticket_id=?",
                (json.dumps(history, ensure_ascii=False), tid))


@router.post("/tickets/{tid}/codex-review/answer", status_code=202)
async def answer(tid: int, request: Request, user=Depends(auth.staff)):
    try:
        raw = await request.body()
        if len(raw) > 14000:
            raise ValueError()
        payload = ReviewAnswer.model_validate_json(raw)
    except (ValueError, ValidationError):
        raise HTTPException(422, "Enter a reply of up to 2000 characters.") from None
    reply = payload.answer.strip()
    if not reply:
        raise HTTPException(422, "Enter your reply.")
    pid = db.project_id()
    with auth.project_write(user, ("staff", "admin")) as con:
        row = con.execute("""SELECT c.status,c.summary,c.question,c.question_id,c.answers_json,c.reply_history_json
            FROM codex_reviews c
            JOIN tickets t ON t.id=c.ticket_id WHERE t.id=? AND t.project_id=? AND t.archived=0""", (tid, pid)).fetchone()
        if not row:
            raise HTTPException(404, "AI review not found.")
        if not ai_engine.using_cli(con, pid) or not settings(con, pid)["enabled"]:
            raise HTTPException(409, "Enable automatic AI analysis in Project setup first.")
        approval = cross_project.review(con, tid)
        if not cross_project.can_view(con, pid, approval, user["id"]):
            raise HTTPException(403, "Access to the linked source review is required.")
        if row["status"] != "waiting_for_input" or row["question_id"] != payload.question_id:
            raise HTTPException(409, "This question has changed. Refresh to see the current task.")
        if sanitize(reply, project_credentials(con, pid)) != reply:
            raise HTTPException(422, "Remove credentials or access codes from your reply.")
        answers = json.loads(row["answers_json"])
        if len(answers) >= MAX_ANSWERS:
            raise HTTPException(409, "This review has reached its follow-up limit.")
        exchange = {"question": row["question"], "answer": reply}
        answers.append(exchange)
        history = saved_replies(row, approval)
        history.append({**exchange, "summary": row["summary"], "author_id": user["id"], "answered_at": db.now(),
                        "linked_request_id": approval["request_id"] if approval else None})
        con.execute("""UPDATE codex_reviews SET status='queued',phase='queued',question='',question_id='',
            answers_json=?,reply_history_json=?,recovery_count=0,restart_count=0,retry_count=0,retry_context='',
            not_before=0,error='',progress='' WHERE ticket_id=?""",
            (json.dumps(answers, ensure_ascii=False), json.dumps(history, ensure_ascii=False), tid))
        return {"status": "queued"}


def list_for_project(con, pid, uid, workspace_admin=False):
    rows = con.execute("""SELECT c.ticket_id,c.run_id,c.status,c.phase,c.progress,c.summary,c.correction_prompt,c.error,c.browser_note,
                                 c.progress_history<>'[]' AS has_activity,
                                 c.question,c.question_id,c.answers_json,c.reply_history_json,c.inbox_checklist_json,c.repair_note,c.repair_patch,c.local_checks_json,
                                 r.outcome,r.stale,r.input_json,t.status AS ticket_status
                          FROM codex_reviews c JOIN tickets t ON c.ticket_id=t.id
                          LEFT JOIN browser_runs r ON r.id=c.run_id
                          WHERE t.project_id=? AND t.archived=0""", (pid,))
    result = {}
    for row in rows:
        approval = cross_project.review(con, row["ticket_id"])
        if not cross_project.can_view(con, pid, approval, uid):
            if workspace_admin:
                result[row["ticket_id"]] = {"status": "failed", "can_resume": True,
                    "error": "Linked source access changed. Continue the AI review to request access again."}
            continue
        view = dict(row)
        view["has_activity"] = bool(view["has_activity"])
        view["can_resume"] = can_resume(row, approval)
        if approval:
            view["cross_project"] = cross_project.public_request(approval, workspace_admin)
            view["can_resume"] |= workspace_admin and approval["status"] == "denied"
        view["verified"] = row["status"] == "succeeded" and not row["stale"] and row["outcome"] in ("passed", "reproduced")
        request_id = approval["request_id"] if approval else None
        view["reply_history"] = [{k: v for k, v in item.items() if k != "linked_request_id"}
                                 for item in saved_replies(row, approval)
                                 if item.get("linked_request_id") in (None, request_id)]
        view.pop("reply_history_json")
        view["answers"] = json.loads(view.pop("answers_json"))
        view["inbox_checklist"] = json.loads(view.pop("inbox_checklist_json"))
        view["local_checks"] = json.loads(view.pop("local_checks_json"))
        for key in ("input_json", "outcome", "stale", "ticket_status"):
            view.pop(key)
        result[row["ticket_id"]] = view
    return result


def record_inbox_checklist(con, tid, run_id, findings, question=None):
    """Attach checked facts to the current browser run and ask an optional follow-up."""
    row = con.execute("""SELECT c.status,c.run_id,c.question,c.question_id,r.outcome
        FROM codex_reviews c JOIN tickets t ON t.id=c.ticket_id
        JOIN browser_runs r ON r.id=c.run_id AND r.ticket_id=t.id
        WHERE t.id=? AND t.project_id=? AND t.archived=0 AND r.status='succeeded' AND r.stale=0""",
        (tid, db.project_id())).fetchone()
    if not row or row["run_id"] != run_id or row["status"] not in ("succeeded", "waiting_for_input"):
        raise ValueError("The review changed. Use its current completed browser run.")
    credentials = project_credentials(con, db.project_id())
    items = {key: sanitize(findings.get(key, "").strip(), credentials)[:600]
             for key in ("actual", "blocked", "isolated", "missing", "other_errors")}
    encoded = json.dumps({"run_id": run_id, **items}, ensure_ascii=False)
    if question is None:
        con.execute("UPDATE codex_reviews SET inbox_checklist_json=? WHERE ticket_id=?", (encoded, tid))
        return
    clean_question = sanitize(question.strip(), credentials)[:1000]
    if clean_question and row["outcome"] != "inconclusive":
        raise ValueError("Only an inconclusive check can require a reply.")
    question_id = (row["question_id"] if row["question"] == clean_question else uuid4().hex) if clean_question else ""
    con.execute("""UPDATE codex_reviews SET inbox_checklist_json=?,status=?,question=?,question_id=?
        WHERE ticket_id=?""", (encoded, "waiting_for_input" if clean_question else "succeeded",
                               clean_question, question_id, tid))


def enqueue(con, tid, rid=None, *, restart=False):
    config = settings(con, db.project_id())
    if not config["enabled"] or not ai_engine.using_cli(con, db.project_id()):
        return False
    source = source_context.settings(con, db.project_id())
    root = source["root"] if source["ai_excerpts"] else ""
    phase = "browser" if rid is not None else "queued"
    prior = con.execute("""SELECT status,summary,question,answers_json,reply_history_json FROM codex_reviews
                           WHERE ticket_id=?""", (tid,)).fetchone()
    changed = con.execute("""INSERT INTO codex_reviews(ticket_id,run_id,status,source_root,phase)
                   VALUES(?,?,'queued',?,?)
                   ON CONFLICT(ticket_id) DO UPDATE SET run_id=excluded.run_id,status='queued',
                   summary='',correction_prompt='',error='',restart_count=0,source_root=excluded.source_root,
                   phase=excluded.phase,progress='',progress_history='[]',assessment_json='',browser_note='',
                   question='',question_id='',answers_json='[]',repair_note='',repair_patch='',local_checks_json='[]',
                   recovery_count=0,not_before=0,retry_count=0,retry_context=''
                   WHERE ? OR (excluded.run_id IS NOT NULL AND excluded.run_id IS NOT codex_reviews.run_id
                   AND codex_reviews.status<>'waiting_for_approval')""",
                (tid, rid, root, phase, restart)).rowcount
    if changed and prior:
        archive_review_message(con, tid, prior, cross_project.review(con, tid))
    return True


def claim():
    with db.transaction() as con:
        while True:
            row = con.execute("""SELECT c.ticket_id,c.run_id,c.source_root,c.assessment_json,c.answers_json,c.inbox_checklist_json,
                       c.recovery_count,c.phase,c.retry_count,c.retry_context,c.error AS previous_retry_error,t.project_id,
                       t.version AS ticket_version,p.version AS project_version,COALESCE(e.engine,'codex') AS engine
                FROM codex_reviews c JOIN tickets t ON t.id=c.ticket_id JOIN project p ON p.id=t.project_id
                JOIN codex_settings s ON s.project_id=t.project_id LEFT JOIN browser_runs r ON c.run_id=r.id
                LEFT JOIN project_ai_engine e ON e.project_id=t.project_id
                WHERE c.status='queued' AND c.not_before<=? AND s.enabled=1
                AND t.archived=0 AND p.archived=0
                AND (COALESCE(e.engine,'codex') IN ('codex','claude') OR c.retry_context<>'')
                AND (r.id IS NULL OR r.status NOT IN ('queued','running')) ORDER BY c.ticket_id LIMIT 1""",
                (time.time(),)).fetchone()
            if not row:
                return None
            task = dict(row)
            task["current_retry_context"] = review_retry_context(con, task)
            if row["retry_context"] and row["retry_context"] != task["current_retry_context"]:
                con.execute("""UPDATE codex_reviews SET status='failed',progress='',retry_context='',not_before=0
                    WHERE ticket_id=?""", (row["ticket_id"],))
                continue
            phase = "launch" if row["phase"] == "launch" else ("final" if row["run_id"] is not None else "source")
            con.execute("UPDATE codex_reviews SET status='running',phase=?,progress='' WHERE ticket_id=?",
                        (phase, row["ticket_id"]))
            return task


def review_retry_context(con, task):
    """Return the current authorization and evidence versions for a retry in New."""
    from . import browser_config

    tid, pid = task["ticket_id"], task["project_id"]
    owner = automation_owner(con, pid)
    if not owner or ai_engine.name(con, pid) != task["engine"]:
        return ""
    if not con.execute("""SELECT 1 FROM tickets t JOIN project p ON p.id=t.project_id
        WHERE t.id=:ticket_id AND t.project_id=:project_id AND t.status='New' AND t.archived=0
        AND t.version=:ticket_version AND p.version=:project_version AND p.archived=0""", task).fetchone():
        return ""
    source = source_context.settings(con, pid)
    if task["source_root"] and permitted_root(con, task) != task["source_root"]:
        return ""
    approval = cross_project.review(con, tid)
    if approval and not cross_project.approved_roots(con, pid, approval):
        return ""
    if con.execute("""SELECT 1 FROM browser_runs WHERE ticket_id=:ticket_id AND (
        (id IS :run_id AND (stale=1 OR (approval_origin<>'' AND approval_decision='')))
        OR (json_extract(input_json,'$.test_data_action')=1 AND submit_attempted IS NOT 0
            AND (status<>'succeeded' OR stale=1 OR COALESCE(outcome,'') NOT IN ('passed','reproduced'))))
        LIMIT 1""", task).fetchone():
        return ""
    return json.dumps([task["ticket_version"], task["project_version"], owner, task["engine"], source,
                       browser_config.public_settings(con, pid)["version"], approval["request_id"] if approval else None])


def queue_review_retry(con, task, error):
    attempt = task["retry_count"]
    context = task["current_retry_context"]
    if attempt >= len(REVIEW_RETRY_DELAYS) or not context or context != review_retry_context(con, task):
        return False
    delay = REVIEW_RETRY_DELAYS[attempt]
    progress = f"Automatic retry {attempt + 1}/{len(REVIEW_RETRY_DELAYS)} in {delay} seconds. {error}"[:300]
    ai_activity.record_progress(con, "codex_reviews", "ticket_id", task["ticket_id"], progress)
    con.execute("""UPDATE codex_reviews SET status='queued',error=?,progress=?,retry_count=retry_count+1,
        retry_context=?,not_before=? WHERE ticket_id=?""",
        (error, progress, context, time.time() + delay, task["ticket_id"]))
    return True


def permitted_root(con, task):
    source = source_context.settings(con, task["project_id"])
    if source["ai_excerpts"] and source["root"] == task["source_root"]:
        return source["root"]
    return ""


def project_credentials(con, pid):
    """Read credentials only for in-process redaction of this project's report."""
    from . import ai_config, browser_config, report_delivery

    runtime = browser_config.runtime_settings(con)
    secrets = {**runtime["credentials"], **{f"alternate_{key}": value
                                         for key, value in runtime.get("alternate_credentials", {}).items()}}
    _, _, profiles = ai_config._load(con, pid)
    for name, profile in profiles.items():
        secrets["provider_" + name] = profile.read_key()
    delivery = report_delivery._settings(con, pid)
    for name in report_delivery.SECRET_FIELDS:
        secrets[name] = report_delivery._secret(delivery, name)
    secrets["webhook_url"] = report_delivery._webhook_url(delivery)
    return secrets


# Suppress credential assignments in snippets or pasted config, including camelCase
# keys and fallback expressions. Keep actual UI copy on neighboring lines.
CREDENTIAL_LINE = re.compile(
    r'''(?im)^.*?\b[\w.$-]*(?:api[_-]?key|token|password|passwd|secret|private[_-]?key|authorization)'''
    r'''[\w.-]*["']?[ \t]*(?:[:=]|\|\||\?\?)(?:[ \t]*\n[^\n]*|[^\n]*)$''')
COMMON_TOKEN = re.compile(
    r'(?<![\w-])(?:sk-[\w-]{16,}|AIza[\w-]{35}|(?:gh[pousr]_|github_pat_)[\w]{20,}|'
    r'ATTA[\w-]{16,}|qap_mcp_[A-Za-z0-9_-]{43}|eyJ[\w-]+\.[\w-]+\.[\w-]+)(?![\w-])')
PRIVATE_KEY = re.compile(r'-----BEGIN [\w ]*PRIVATE KEY-----.*?(?:-----END [\w ]*PRIVATE KEY-----|\Z)', re.S)
ACCESS_CODE = re.compile(r'(?i)\b(?:otp|(?:new|old|current|redemption)[ _-]?pin|pin|verification[ _-]?code)\b'
                         r'\s*(?:[:=]|is\b)\s*\d{4,10}\b')


def sanitize(value, credentials):
    from .generic_runner import redact

    def clean(item):
        if isinstance(item, dict):
            return {key: clean(val) for key, val in item.items()}
        if isinstance(item, list):
            return [clean(val) for val in item]
        if isinstance(item, str):
            text = PRIVATE_KEY.sub('[REDACTED]', item)
            return ACCESS_CODE.sub('[REDACTED]', COMMON_TOKEN.sub('[REDACTED]', CREDENTIAL_LINE.sub('[REDACTED]', text)))
        return item

    return redact(clean(value), credentials)


def evidence(task):
    from . import browser_config

    pid, tid = task["project_id"], task["ticket_id"]
    with db.project_scope(pid), db.reading() as con:
        con.execute("BEGIN")
        report = con.execute("""SELECT f.description,f.expected,f.page_url,p.content AS photo FROM feedback f
            LEFT JOIN photos p ON p.feedback_id=f.id WHERE f.ticket_id=? AND f.project_id=? ORDER BY f.id LIMIT 1""",
            (tid, pid)).fetchone()
        run = con.execute("""SELECT r.* FROM browser_runs r JOIN tickets t ON t.id=r.ticket_id
            WHERE r.id=? AND r.ticket_id=? AND t.project_id=?""", (task["run_id"], tid, pid)).fetchone()
        root = permitted_root(con, task)
        local_checks_available = bool(root and root == source_context.linked_folder(con, pid))
        access_mode = "full_project" if root else "read_only"
        credentials = project_credentials(con, pid)
        browser_settings = browser_config.public_settings(con, pid)
        rules = con.execute("SELECT rules FROM project WHERE id=?", (pid,)).fetchone()
        prior_runs = con.execute("""SELECT id,status,outcome,summary,error,stale,
            COALESCE(json_extract(input_json,'$.test_data_action'),0) AS submits_enabled FROM browser_runs
            WHERE ticket_id=? AND id IS NOT ? ORDER BY id DESC LIMIT 3""", (tid, task["run_id"])).fetchall()
    payload = {"ticket": f"QA-{tid}", "report": {k: report[k] for k in ("description","expected","page_url")},
               "project_rules": json.loads(rules["rules"]) if rules else []}
    if task.get("retry_count") and task.get("previous_retry_error"):
        payload["previous_retry_error"] = task["previous_retry_error"]
    answers = json.loads(task.get("answers_json", "[]"))
    if answers:
        payload["staff_answers"] = answers
    staff_findings = json.loads(task.get("inbox_checklist_json", "{}"))
    if staff_findings:
        payload["staff_verified_findings"] = staff_findings
    if prior_runs:
        payload["previous_browser_runs"] = [dict(row) for row in prior_runs]
    payload["test_setup"] = {"configured_login": browser_settings["auth_mode"] == "form" and browser_settings["has_credentials"],
                             "local_checks_available": local_checks_available,
                             "isolated_test_origin_configured": bool(browser_settings["isolated_test_origin"]),
                             "allow_test_writes": browser_settings["allow_writes"],
                             "has_alternate_test_account": browser_settings.get("has_alternate_credentials", False)}
    if payload["test_setup"]["has_alternate_test_account"]:
        payload["test_setup"]["alternate_test_account_label"] = browser_settings.get("alternate_label", "")
    if run:
        browser = {k: run[k] for k in ("id","mode","status","outcome","stale","summary","error")}
        run_input = json.loads(run["input_json"])
        previous_settings = run_input.get("browser_settings")
        if previous_settings:
            payload["test_setup"]["browser_settings_changed_since_run"] = browser_settings["version"] != run["environment_version"]
            payload["test_setup"]["saved_account_changed_since_run"] = (
                previous_settings.get("credential_revision", browser_settings["credential_revision"]) != browser_settings["credential_revision"])
        browser["guided"] = bool(run_input.get("guided_browser"))
        if browser["guided"]:
            browser["purpose"] = run_input.get("codex_browser_reason", "")
        browser["submits_enabled"] = bool(run_input.get("test_data_action"))
        browser["may_have_submitted"] = browser["submits_enabled"] and run["submit_attempted"] != 0
        browser["approval_pending"] = bool(run["approval_origin"] and not run["approval_decision"])
        for key in ("steps","http_errors","visible_alerts","page_search"):
            browser[key] = json.loads(run[key + "_json"])
        browser["has_account_comparison"] = any(
            step.get("action") in ("open_guest", "open_alternate_account") and step.get("completed")
            for step in browser["steps"] if isinstance(step, dict))
        if browser["outcome"] == "inconclusive" and browser["steps"] and isinstance(browser["steps"][-1], dict):
            if browser["steps"][-1].get("observation_complete"):
                browser["outcome"] = "observation_recorded"
        payload["browser"] = browser
        if task.get("assessment_json"):
            if not task["source_root"] or root:
                payload["initial_assessment"] = json.loads(task["assessment_json"])
        elif root:
            # Manual browser runs and reviews queued by earlier versions have no source assessment.
            candidates = source_context.locate(root, [payload["report"]], browser["http_errors"], browser["visible_alerts"])
            payload["source_excerpts"] = candidates
    return sanitize(payload, credentials), report["photo"], credentials, root, access_mode


def reply_key(text):
    return re.sub(r"[\W_]+", "", text.casefold())


class Superseded(Exception):
    pass


def active(con, task):
    return con.execute("""SELECT 1 FROM codex_reviews c JOIN tickets t ON t.id=c.ticket_id
        JOIN codex_settings s ON s.project_id=t.project_id JOIN project p ON p.id=t.project_id
        WHERE c.ticket_id=:ticket_id AND c.run_id IS :run_id AND c.status='running'
        AND t.project_id=:project_id AND t.archived=0 AND p.archived=0
        AND s.enabled=1""", task).fetchone()


def update_progress(task, root, message):
    with db.transaction() as con:
        if not active(con, task):
            raise Superseded()
        if root and permitted_root(con, task) != root:
            from .codex_cli import CodexError
            raise CodexError("Source access changed during this review. The source check stopped.")
        detail = message[:300]
        con.execute("UPDATE codex_reviews SET progress=? WHERE ticket_id=?", (detail, task["ticket_id"]))
        ai_activity.record_progress(con, "codex_reviews", "ticket_id", task["ticket_id"], detail)


def request_browser(task, result, *, answers=(), recovery=False):
    from . import browser_jobs, project_launch
    project_ready = False
    pid = task["project_id"]
    with db.project_scope(pid), db.reading() as con:
        if not active(con, task):
            raise Superseded()
        root = startup_folder(con, pid)
        website = browser_jobs.target_url(con) if root else None
    launch = startup_step(root, pid, website, continuing=task.get("phase") == "launch")
    if launch:
        with db.reading() as con:
            still_allowed = startup_folder(con, pid) == root
        if not still_allowed:
            project_launch.stop_project(task["project_id"])
            return None, "Local startup permission changed. Check Project setup."
        if launch.phase == "blocked":
            return None, launch.note
        if launch.phase == "starting":
            with db.transaction() as con:
                if not active(con, task):
                    raise Superseded()
                if startup_folder(con, pid) != root:
                    return None, "Local startup permission changed. Check Project setup."
                con.execute("""UPDATE codex_reviews SET status='queued',phase='launch',progress=?,assessment_json=?,not_before=?,retry_context=''
                    WHERE ticket_id=?""", (launch.note[:300], json.dumps({"launch_result": result, "recovery": recovery},
                                                                      ensure_ascii=False), time.time()+1, task["ticket_id"]))
            return None, ""
        project_ready = launch.phase == "ready"
    with db.project_scope(task["project_id"]), db.transaction() as con:
        if not active(con, task):
            raise Superseded()
        may_have_submitted = con.execute("""SELECT 1 FROM browser_runs WHERE ticket_id=?
            AND json_extract(input_json,'$.test_data_action')=1 AND submit_attempted IS NOT 0 LIMIT 1""",
            (task["ticket_id"],)).fetchone()
        if may_have_submitted:
            # Keep the original verification intent but prohibit repeating a possibly completed submit.
            result = {**result, "test_data_action": False, "requested_test_submit": bool(
                result.get("requested_test_submit", result.get("test_data_action")))}
        rid, explanation = browser_jobs.enqueue_codex_requested(
            con, task["ticket_id"], result["browser_reason"], test_data_action=result.get("test_data_action") is True,
            guided_browser=result.get("guided_browser") is True, staff_answers=answers,
            requested_test_submit=result.get("requested_test_submit"), project_ready=project_ready)
        if rid is not None:
            local_checks = json.dumps(result.get("local_checks", []), ensure_ascii=False)
            con.execute("""UPDATE codex_reviews SET status='queued',phase='browser',run_id=?,
                progress=?,assessment_json=?,recovery_count=recovery_count+?,not_before=0,retry_context='',
                local_checks_json=CASE WHEN ?='[]' THEN local_checks_json ELSE ? END WHERE ticket_id=?""",
                (rid, result["browser_reason"][:300], json.dumps(result, ensure_ascii=False), int(recovery),
                 local_checks, local_checks, task["ticket_id"]))
        return rid, explanation


def browser_result_note(browser, provider="Codex"):
    if browser["stale"]:
        return "This browser result is out of date. Run a new check to verify the current behavior."
    if browser["status"] == "failed":
        return "Browser check stopped. " + (browser["error"] or "No result was recorded.")[:350]
    if browser["outcome"] == "reproduced":
        return "The browser reproduced the reported issue."
    if browser["outcome"] == "passed":
        return "The browser verified the expected behavior."
    if browser["outcome"] == "observation_recorded":
        return f"The browser recorded what appeared before and after the click for {provider} to review."
    detail = browser["error"] or browser["summary"] or "The available evidence was inconclusive."
    return "Browser check inconclusive. " + detail[:350]


def current_repair_evidence(con, ticket):
    row = con.execute("""SELECT repair_evidence_json FROM codex_reviews
        WHERE ticket_id=? AND status='succeeded'""", (ticket["id"],)).fetchone()
    evidence = json.loads(row["repair_evidence_json"]) if row else {}
    return evidence if evidence.get("ticket_version") == ticket["version"] else {}


def confirm_from_source(con, task, root, references, *, linked=False, repair_evidence=None, local=None):
    pid = task["project_id"]
    if not settings(con, pid)["auto_confirm_enabled"] or not (references or local) or permitted_root(con, task) != root or not (root or linked):
        return
    actor_id = automation_owner(con, pid)
    if not actor_id:
        return
    # Ticket history can be visible to people without access to the linked project.
    evidence = ("Requested change confirmed from approved source. See AI check for source references."
                if linked else "Requested change confirmed from project source.\n" + "\n".join(references))
    if local:
        evidence = f"{local['label']}\nObserved: {local['actual']}\nExpected: {local['expected']}"
    updated = con.execute("""UPDATE tickets SET status='Confirmed',evidence=?
        WHERE id=? AND project_id=? AND status='New' AND archived=0 AND version=?
        AND EXISTS (SELECT 1 FROM project WHERE id=? AND version=? AND archived=0)""",
        (evidence, task["ticket_id"], pid, task["ticket_version"], pid, task["project_version"]))
    if updated.rowcount:
        engine = task.get("engine", "codex")
        data = {"source": "local_check" if local else "codex_source", "engine": engine, "evidence": evidence}
        if local:
            data["local_check_id"] = local['id']
        if repair_evidence:
            data["repair_evidence"] = repair_evidence
        method = "with a local check" if local else "from source"
        db.event(con, task["ticket_id"], actor_id, f"{ai_engine.cli_label(engine)} confirmed the issue {method}",
                 "confirmation", data)
        db.bump(con, task["ticket_id"])
        from . import auto_fixes

        with db.project_scope(pid):
            auto_fixes.start_fixing(con, task["ticket_id"], actor_id, automatic=True)


def linked_review_options(task):
    from .codex_cli import CodexError

    pid, tid = task["project_id"], task["ticket_id"]
    with db.reading() as con:
        approval = cross_project.review(con, tid)
        if not approval:
            available = {key: row for key, row in cross_project.targets(con, pid).items()
                         if row["revision"] and row["ready"]}
            return available, {}, []
        if approval["status"] != "approved":
            return {}, {}, []
        roots = cross_project.approved_roots(con, pid, approval)
        if not roots:
            raise CodexError("Linked source access changed. Continue the AI review to request access again.")
        sources = {}
        for linked_id, row in roots.items():
            uploaded = row.get("kind") == "upload"
            source_project = pid if uploaded else linked_id
            with db.project_scope(source_project):
                sources[linked_id] = {"root": row["root"], "name": row["name"],
                                      "credentials": project_credentials(con, source_project)}
        request_id = approval["request_id"]
        approved_plan = cross_project.public_request(approval, False)["projects"]

    def check_linked_source(linked_id):
        with db.reading() as con:
            current = cross_project.review(con, tid)
            if not active(con, task):
                raise Superseded()
            if (not current or current["request_id"] != request_id or not ai_engine.using_cli(con, pid)
                    or linked_id not in cross_project.approved_roots(con, pid, current)):
                raise CodexError("Linked source access changed during this review.")

    return {}, {"linked_sources": sources, "check_linked_source": check_linked_source}, approved_plan


def perform(task):
    from . import codex_cli
    engine = task.get("engine", "codex")
    runner = ai_engine.cli_runner(engine)
    provider = ai_engine.cli_label(engine)
    outcome = {"status":"failed", "summary":"", "correction_prompt":"", "error":"", "browser_note":"", "question":""}
    source_references, source_projects = [], []
    local_checks, local_confirmation = [], None
    offered, linked_options, cross_requests = {}, {}, []
    credentials = {}
    retryable_error = False
    try:
        payload, photo, credentials, root, mode = evidence(task)
        browser = payload.get("browser")
        answers = payload.get("staff_answers", [])
        if answers:
            payload["latest_reply_is_acknowledgement"] = reply_key(answers[-1]["answer"]) in ACKNOWLEDGEMENTS
        unchanged_acknowledgement = (payload.get("latest_reply_is_acknowledgement", False)
                                     and not payload["test_setup"].get("browser_settings_changed_since_run"))
        if browser:
            outcome["browser_note"] = browser_result_note(browser, provider)
        def progress(message):
            update_progress(task, root, sanitize(str(message), credentials))

        def try_alternative_check(result, reason, attachment):
            if not payload['test_setup'].get('local_checks_available') or result.get('local_checks'):
                return result
            progress('The browser could not start. Looking for another way to verify the report.')
            alternate = {**payload, 'browser_start_failure': sanitize(reason, credentials),
                         'previous_review_summary': result['summary']}
            try:
                alternative = runner.inspect_project(alternate, attachment, root, mode, credentials, progress=progress)
            except codex_cli.CodexError as error:
                result['correction_prompt'] += '\nLocal review could not continue. ' + str(error)
                return result
            if alternative.get('local_checks') or alternative.get('confirmed_source_refs'):
                return alternative
            return result

        progress("Starting the project's local services." if task.get("phase") == "launch" else (
            "Preparing the report and browser evidence." if task["run_id"] else "Reviewing the report."))
        with tempfile.TemporaryDirectory(prefix="qa-review-") as directory:
            image = Path(directory) / "report.jpg" if photo else None
            if image:
                image.write_bytes(photo)
            attachment = str(image) if image else None
            if task.get("phase") == "launch":
                pending = json.loads(task["assessment_json"])
                result = pending["launch_result"]
                rid, reason = request_browser(task, result, answers=answers, recovery=pending["recovery"])
                if rid is not None or not reason:
                    return
                outcome["browser_note"] = "Browser check did not start. " + sanitize(reason, credentials)
                result = try_alternative_check(result, reason, attachment)
                result["correction_prompt"] += "\nBrowser verification unavailable. " + reason
            elif task["run_id"] is None:
                offered, linked_options, approved_plan = linked_review_options(task)
                if offered:
                    linked_options["linked_projects"] = [{"project_id": key, "name": row["name"]} for key, row in offered.items()]
                if approved_plan:
                    payload["approved_linked_source_plan"] = approved_plan
                result = runner.inspect_project(payload, attachment, root, mode, credentials, progress=progress,
                                                **linked_options)
                result = sanitize(result, credentials)
                cross_requests = result.get("cross_project_requests", [])
                if linked_options.get("linked_sources"):
                    outcome["browser_note"] = f"{provider} reviewed the approved linked source."
                    source_references = result.get("confirmed_source_refs", [])
                    source_projects = result.get("confirmed_source_projects", [])
                    if source_references:
                        result["correction_prompt"] += "\n\nVerified source references\n" + "\n".join(source_references)
                elif cross_requests:
                    outcome["browser_note"] = f"{provider} is waiting for approval to review linked source."
                elif result["needs_browser"]:
                    rid, reason = request_browser(task, result, answers=answers)
                    if rid is not None or not reason:
                        return
                    limitation = "Browser verification unavailable. " + reason
                    outcome["browser_note"] = "Browser check did not start. " + sanitize(reason, credentials)
                    result = try_alternative_check(result, reason, attachment)
                    result["correction_prompt"] += "\n" + limitation
                else:
                    outcome["browser_note"] = ("See Local runtime checks for the observed results." if result.get("local_checks")
                                               else f"{provider} reviewed the report without running a browser test.")
            elif browser and browser["guided"] and (browser["status"] == "failed" or browser["outcome"] == "inconclusive"
                                                   or (root and browser["has_account_comparison"])):
                initial = payload.get("initial_assessment", {})
                incomplete = browser["status"] == "failed" or browser["outcome"] == "inconclusive"
                payload["can_retry_browser"] = (incomplete and not browser["stale"] and not browser["approval_pending"]
                                                and task["recovery_count"] < 1 and not unchanged_acknowledgement)
                if root:
                    result = runner.continue_review_with_source(payload, attachment, root, mode, credentials, progress=progress)
                else:
                    result = runner.continue_review(payload, attachment)
                result = sanitize(result, credentials)
                if result["next_action"] == "retry" and payload["can_retry_browser"]:
                    retry_setup = {**initial, **result, "guided_browser": True}
                    rid, reason = request_browser(task, retry_setup, answers=answers, recovery=True)
                    if rid is not None or not reason:
                        return
                    outcome["browser_note"] += " Retry could not start. " + sanitize(reason, credentials)
            else:
                result = runner.analyze(payload, attachment)
        result = sanitize(result, credentials)
        local_checks = result.get("local_checks", local_checks)
        if result.get("confirmed_local_check") and not result.get("needs_browser") and not result.get("question", "").strip():
            local_confirmation = result["confirmed_local_check"]
            outcome["browser_note"] = "A local check reproduced the reported issue."
        if not result.get("needs_browser") and not result.get("question", "").strip():
            source_references = result.get("confirmed_source_refs", source_references)
        outcome.update(status="succeeded", summary=result["summary"], correction_prompt=result["correction_prompt"])
        question = result.get("question", "").strip()
        asked_already = question and any(reply_key(question) == reply_key(answer["question"]) for answer in answers)
        if (question and result.get("next_action", "ask") == "ask" and len(answers) < MAX_ANSWERS
                and not (unchanged_acknowledgement and browser) and not asked_already):
            outcome.update(status="waiting_for_input", question=question[:1000])
    except Superseded:
        return
    except codex_cli.CodexError as error:
        if _stop.is_set():
            return  # Recover the interrupted, read-only review on the next startup.
        linked_credentials = {f"linked_{project}_{key}": value
                              for project, source in linked_options.get("linked_sources", {}).items()
                              for key, value in source["credentials"].items()}
        detail = str(error)
        outcome["error"] = sanitize(detail, {**credentials, **linked_credentials})[:1500]
        retryable_error = not any(reason in detail.lower() for reason in REVIEW_SETUP_ERRORS)
    except Exception as error:
        if _stop.is_set():
            return
        logger.warning("%s review QA-%s failed (%s)", provider, task["ticket_id"], type(error).__name__)
        outcome["error"] = f"QA Pilot could not prepare or read the {provider} review ({type(error).__name__})."
        setup_error = isinstance(error, HTTPException) and (
            error.status_code in (401, 403) or any(reason in str(error.detail).lower() for reason in REVIEW_SETUP_ERRORS))
        retryable_error = not (setup_error or isinstance(error, PermissionError))
    with db.transaction() as con:
        if not active(con, task):
            return
        if linked_options.get("linked_sources") and (
                not ai_engine.using_cli(con, task["project_id"]) or
                not cross_project.approved_roots(con, task["project_id"], cross_project.review(con, task["ticket_id"]))):
            outcome.update(status="failed", summary="", correction_prompt="", browser_note="", question="",
                           error="Linked source access changed during this review.")
            retryable_error = False
        if retryable_error and queue_review_retry(con, task, outcome["error"]):
            return
        if retryable_error:
            ai_activity.record_progress(con, "codex_reviews", "ticket_id", task["ticket_id"], outcome["error"][:300])
        if cross_requests and outcome["status"] in ("succeeded", "waiting_for_input"):
            decision = cross_project.request(con, task, cross_requests, offered)
            if decision == "approved":
                outcome.update(status="queued", question="", browser_note="Linked source access was approved automatically.")
            elif decision == "pending":
                outcome.update(status="waiting_for_approval", question="")
            else:
                outcome.update(status="failed", question="", browser_note="",
                               error="The requested linked sources changed. Continue the AI review to try again.")
        repair_evidence = {}
        if (source_references or local_confirmation) and outcome["status"] == "succeeded":
            if linked_options.get("linked_sources") and source_projects:
                approval = cross_project.review(con, task["ticket_id"])
                repair_evidence = {"ticket_version": task["ticket_version"], "request_id": approval["request_id"],
                                   "project_ids": source_projects}
            confirm_from_source(con, task, root, source_references, linked=bool(linked_options.get("linked_sources")),
                                repair_evidence=repair_evidence, local=local_confirmation)
        con.execute("""UPDATE codex_reviews SET status=:status,summary=:summary,correction_prompt=:correction_prompt,
            error=:error,browser_note=:browser_note,progress='',question=:question,question_id=:question_id,
                       repair_evidence_json=:repair_evidence_json,local_checks_json=CASE WHEN :local_checks_json='[]' THEN local_checks_json ELSE :local_checks_json END,
                       phase=CASE WHEN :status='queued' THEN 'queued' ELSE phase END,
                       assessment_json=CASE WHEN :status IN ('failed','waiting_for_input') THEN assessment_json ELSE '' END,
                       not_before=0,retry_context=''
            WHERE ticket_id=:ticket_id AND run_id IS :run_id AND status='running'""",
            {**task, **outcome, "repair_evidence_json": json.dumps(repair_evidence), "local_checks_json": json.dumps(local_checks, ensure_ascii=False),
             "question_id": uuid4().hex if outcome["question"] else ""})


def worker():
    while not _stop.is_set():
        try:
            task = claim()
            if task:
                perform(task)
                continue
        except sqlite3.Error:
            pass
        _stop.wait(0.8)


def start_worker():
    global _thread
    with _lock:
        if _thread and _thread.is_alive():
            return
        from . import codex_cli
        with db.transaction() as con:
            con.execute("""UPDATE codex_reviews SET status='failed',progress='',error='Auto-check in New is off.'
                           WHERE status IN ('queued','running') AND ticket_id IN (
                             SELECT t.id FROM tickets t JOIN codex_settings s ON s.project_id=t.project_id WHERE s.enabled=0)""")
            con.execute("""UPDATE codex_reviews SET status='failed',error='AI analysis was interrupted repeatedly.'
                           WHERE status='running' AND restart_count>=1""")
            con.execute("""UPDATE codex_reviews SET status='queued',restart_count=restart_count+1 WHERE status='running'""")
        codex_cli.resume()
        _stop.clear()
        _thread = threading.Thread(target=worker, name="qa-codex-review", daemon=True)
        _thread.start()


def stop_worker():
    from . import codex_cli
    with _lock:
        _stop.set()
        codex_cli.cancel_active()
        if _thread:
            _thread.join()
