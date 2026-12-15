"""Run authorized automatic repairs when tickets enter Fixing."""

import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

from fastapi import HTTPException

from . import ai_activity, ai_engine, auth, cross_project, db, source_context

log = logging.getLogger(__name__)
_stop = threading.Event()
_thread = None
_lock = threading.Lock()
RECOVERY_DELAYS = (2, 10)


def init_schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS auto_fixes(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
        confirmation_id INTEGER NOT NULL UNIQUE REFERENCES events(id) ON DELETE CASCADE,
        actor_id INTEGER NOT NULL REFERENCES users(id),
        ticket_version INTEGER NOT NULL,
        project_version INTEGER NOT NULL,
        root TEXT NOT NULL,
        engine TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','running','failed','succeeded')),
        worktree TEXT NOT NULL DEFAULT '',
        build_version TEXT NOT NULL DEFAULT '',
        summary TEXT NOT NULL DEFAULT '',
        tests TEXT NOT NULL DEFAULT '',
        error TEXT NOT NULL DEFAULT '',
        progress TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT
    )""")
    ai_activity.init_progress(con, "auto_fixes")
    columns = {row[1] for row in con.execute("PRAGMA table_info(auto_fixes)")}
    if "progress" not in columns:
        con.execute("ALTER TABLE auto_fixes ADD COLUMN progress TEXT NOT NULL DEFAULT ''")
    if "started_at" not in columns:
        con.execute("ALTER TABLE auto_fixes ADD COLUMN started_at TEXT")
    if "target_project_id" not in columns:
        con.execute("ALTER TABLE auto_fixes ADD COLUMN target_project_id INTEGER REFERENCES project(id)")
    for field in ("grant_generation", "source_request_id"):
        if field not in columns:
            con.execute(f"ALTER TABLE auto_fixes ADD COLUMN {field} TEXT NOT NULL DEFAULT ''")
    for field in ("verification_status", "verification_progress"):
        if field not in columns:
            con.execute(f"ALTER TABLE auto_fixes ADD COLUMN {field} TEXT NOT NULL DEFAULT ''")
    if "verification_ticket_version" not in columns:
        con.execute("ALTER TABLE auto_fixes ADD COLUMN verification_ticket_version INTEGER")
    for name, definition in {
        "retry_of": "INTEGER REFERENCES auto_fixes(id)",
        "retry_attempt": "INTEGER NOT NULL DEFAULT 0",
        "retry_reason": "TEXT NOT NULL DEFAULT ''",
        "verification_attempt": "INTEGER NOT NULL DEFAULT 0",
        "verification_run_id": "INTEGER REFERENCES browser_runs(id)",
        "not_before": "REAL NOT NULL DEFAULT 0",
    }.items():
        if name not in columns:
            con.execute(f"ALTER TABLE auto_fixes ADD COLUMN {name} {definition}")
    con.execute("CREATE INDEX IF NOT EXISTS auto_fixes_status ON auto_fixes(status,id)")
    con.execute("CREATE INDEX IF NOT EXISTS auto_fixes_ticket ON auto_fixes(ticket_id,id)")
    con.execute("CREATE INDEX IF NOT EXISTS auto_fixes_verification ON auto_fixes(id) WHERE verification_status='queued'")


def owner(con, pid):
    record = con.execute("""SELECT full_automation_by,full_automation_root
        FROM codex_settings WHERE project_id=? AND full_automation=1""", (pid,)).fetchone()
    if not record or not record["full_automation_by"] or not ai_engine.using_cli(con, pid):
        return None
    source = source_context.settings(con, pid)
    if (not source["ai_excerpts"] or source.get("kind") == "upload" or not source["root"]
            or source["root"] != record["full_automation_root"]
            or auth.role_for(con, record["full_automation_by"], pid) != "admin"):
        return None
    return record["full_automation_by"]


def configure(con, pid, actor, enabled):
    if not enabled:
        con.execute("UPDATE codex_settings SET full_automation=0 WHERE project_id=?", (pid,))
        con.execute("""UPDATE auto_fixes SET status='failed', error=?, finished_at=?
            WHERE status IN ('queued','running') AND ticket_id IN (SELECT id FROM tickets WHERE project_id=?)""",
                    ("Auto-fix was turned off.", db.now(), pid))
        return
    if not ai_engine.using_cli(con, pid):
        raise HTTPException(422, "Select Codex or Claude Code to use Auto-fix.")
    source = source_context.settings(con, pid)
    if not source["ai_excerpts"] or not source["root"] or source.get("kind") == "upload":
        raise HTTPException(422, "Link a local Git project and enable Share source code with AI.")
    root = Path(source["root"])
    if not root.is_dir() or not any((folder / ".git").exists() for folder in (root, *root.parents)):
        raise HTTPException(422, "Link a folder in a local Git checkout to use Auto-fix.")
    previous = con.execute("""SELECT full_automation,full_automation_by,full_automation_root
        FROM codex_settings WHERE project_id=?""", (pid,)).fetchone()
    if tuple(previous) == (1, actor, str(root)):
        return
    watermark = con.execute("SELECT COALESCE(max(id),0) FROM events").fetchone()[0]
    con.execute("""UPDATE codex_settings SET full_automation=1,full_automation_by=?,full_automation_root=?,
        full_automation_after_event=? WHERE project_id=?""", (actor, str(root), watermark, pid))


def start_fixing(con, tid, actor, *, automatic=False):
    if automatic:
        from . import codex_reviews

        if not codex_reviews.settings(con, db.project_id())["auto_confirm_enabled"]:
            return
    updated = con.execute("""UPDATE tickets SET status='Fixing',retest_result=NULL
        WHERE id=? AND project_id=? AND status='Confirmed' AND archived=0""", (tid, db.project_id()))
    if not updated.rowcount:
        return
    message = "Auto-confirm moved the ticket to Fixing" if automatic else "Started fixing"
    db.event(con, tid, actor, message, "transition")
    db.bump(con, tid)
    queue_fixing(con, tid)


def _repair_target(con, pid, tid, actor):
    """Route a fix from verified confirmation evidence, never from the report text."""
    confirmation = con.execute("""SELECT data FROM events WHERE ticket_id=? AND kind='confirmation'
        ORDER BY id DESC LIMIT 1""", (tid,)).fetchone()
    data = json.loads(confirmation["data"]) if confirmation else {}
    evidence = data.get("repair_evidence")
    legacy_linked = (data.get("source") == "codex_source"
                     and data.get("evidence", "").startswith("Requested change confirmed from approved source."))
    if not evidence and not legacy_linked:
        return None, None, "", ""
    approval = cross_project.review(con, tid)
    approved = cross_project.approved_roots(con, pid, approval)
    ids = evidence["project_ids"] if evidence else list(approved)
    if ids == [0]:
        return None, None, "", ""
    if evidence and (not approval or approval["request_id"] != evidence["request_id"]):
        return None, None, "", "Linked source approval changed. Review the issue again before fixing."
    if len(ids) != 1 or ids[0] not in approved:
        return None, None, "", "Auto-fix needs verified evidence in one currently approved project."
    target = ids[0]
    grant = cross_project.repair_grant(con, pid, target)
    if not grant or grant["root"] != approved[target]["root"] or auth.role_for(con, actor, target) != "admin":
        return (target if target > 0 else None), None, "", "Enable Allow AI fixes for the linked Git project before fixing this issue."
    return target, grant, approval["request_id"], ""


def _repair_source_is_current(con, job):
    pid = job["project_id"]
    target = job["target_project_id"]
    if target is None:
        source = source_context.settings(con, pid)
        return source["root"] == job["root"] and source["ai_excerpts"] and source.get("kind") != "upload"
    grant = cross_project.repair_grant(con, pid, target)
    if (not grant or grant["root"] != job["root"] or grant["generation"] != job["grant_generation"]
            or auth.role_for(con, job["actor_id"], target) != "admin"):
        return False
    approval = cross_project.review(con, job["ticket_id"])
    if not approval or approval["request_id"] != job["source_request_id"]:
        return False
    sources = cross_project.approved_roots(con, pid, approval)
    return target in sources and sources[target]["root"] == job["root"]


def queue_fixing(con, tid):
    # Called in the stage transition transaction. Keep prior jobs and the legacy event column.
    row = con.execute("""SELECT t.id AS ticket_id,t.version AS ticket_version,t.project_id,p.version AS project_version,
            e.id AS fixing_event_id,s.full_automation_by AS actor_id,s.full_automation_root AS root
        FROM tickets t JOIN project p ON p.id=t.project_id JOIN codex_settings s ON s.project_id=p.id
        JOIN events e ON e.id=(SELECT max(c.id) FROM events c WHERE c.ticket_id=t.id
            AND (c.kind IN ('transition','reopened') OR (c.kind='status_returned' AND json_extract(c.data,'$.to_status')='Fixing')))
        WHERE t.id=? AND t.project_id=? AND t.status='Fixing' AND t.archived=0 AND p.archived=0
        AND s.full_automation=1 AND e.id>s.full_automation_after_event AND s.full_automation_by IS NOT NULL""",
        (tid, db.project_id())).fetchone()
    if row is None:
        return
    pid = row["project_id"]
    target, grant, request_id, error = _repair_target(con, pid, tid, row["actor_id"])
    if owner(con, pid) != row["actor_id"]:
        error = "Auto-fix could not access the authorized project folder."
    root = grant["root"] if grant else row["root"]
    con.execute("""INSERT INTO auto_fixes(ticket_id,confirmation_id,actor_id,ticket_version,project_version,
        root,engine,status,error,created_at,finished_at,target_project_id,grant_generation,source_request_id)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(confirmation_id) DO NOTHING""",
                (tid, row["fixing_event_id"], row["actor_id"], row["ticket_version"], row["project_version"],
                 root, ai_engine.name(con, pid), "failed" if error else "queued", error, db.now(),
                 db.now() if error else None, target, grant["generation"] if grant else "", request_id))


def pending(con, tid, version):
    return con.execute("""SELECT 1 FROM auto_fixes WHERE ticket_id=? AND ticket_version=?
        AND status IN ('queued','running')""", (tid, version)).fetchone() is not None


def list_for_project(con, pid, *, include_worktree=False, viewer_id=None):
    rows = con.execute("""SELECT a.ticket_id,a.status,a.summary,a.tests,a.error,a.worktree,a.build_version,
            a.engine,a.progress,a.finished_at,a.ticket_version=t.version AS current,a.verification_status,
            a.verification_progress,a.verification_ticket_version=t.version AS verification_current,
            a.retry_attempt,a.retry_reason,a.verification_attempt,
            a.target_project_id,target.name AS target_project_name
        FROM auto_fixes a JOIN tickets t ON t.id=a.ticket_id
        LEFT JOIN project target ON target.id=a.target_project_id
        WHERE t.project_id=? AND t.archived=0
        AND (a.status='failed' OR a.id=(SELECT max(b.id) FROM auto_fixes b WHERE b.ticket_id=t.id))
        ORDER BY a.id DESC""",
                       (pid,))
    result = {}
    for row in rows:
        item = dict(row)
        target = item.pop("target_project_id")
        if target and viewer_id is not None and auth.role_for(con, viewer_id, target) not in ("staff", "admin"):
            item.update(summary="", tests="", error="", progress="", worktree="", target_project_name=None,
                        verification_progress="", retry_reason="")
        if not include_worktree:
            item.pop("worktree")
        ticket_id = item.pop("ticket_id")
        latest = result.setdefault(ticket_id, {**item, "failures": []})
        if item["status"] == "failed" and item["finished_at"]:
            latest["failures"].append({key: item[key] for key in ("finished_at", "engine", "progress", "error")})
    return result


def claim_next():
    with db.transaction() as con:
        row = con.execute("""SELECT a.*,t.project_id FROM auto_fixes a JOIN tickets t ON t.id=a.ticket_id
            WHERE a.status='queued' AND a.not_before<=? AND NOT EXISTS (
                SELECT 1 FROM auto_fixes pending WHERE pending.verification_status='queued' AND pending.not_before<=?
            ) ORDER BY a.id LIMIT 1""", (time.time(), time.time())).fetchone()
        if row is None:
            return None
        con.execute("UPDATE auto_fixes SET status='running',started_at=? WHERE id=?", (db.now(), row["id"]))
        return dict(row)


def _slot(pid, job_id):
    return db.data_dir().resolve() / "auto-fixes" / str(pid) / str(job_id)


def _within_slot(path, pid, job_id):
    try:
        candidate = Path(path)
        slot = _slot(pid, job_id)
        return candidate.is_absolute() and candidate == candidate.resolve() and candidate.is_relative_to(slot)
    except (OSError, ValueError, RuntimeError):
        return False


def _current(con, job):
    if _stop.is_set() or owner(con, job["project_id"]) != job["actor_id"]:
        return False
    row = con.execute("""SELECT a.status,t.status AS stage,t.archived,t.version AS ticket_version,
            p.version AS project_version,p.archived AS project_archived,s.full_automation_after_event
        FROM auto_fixes a JOIN tickets t ON t.id=a.ticket_id JOIN project p ON p.id=t.project_id
        JOIN codex_settings s ON s.project_id=t.project_id WHERE a.id=? AND p.id=?""",
                      (job["id"], job["project_id"])).fetchone()
    return bool(row and row["status"] == "running" and row["stage"] == "Fixing" and not row["archived"]
                and not row["project_archived"] and row["ticket_version"] == job["ticket_version"]
                and row["project_version"] == job["project_version"] and _repair_source_is_current(con, job)
                and row["full_automation_after_event"] < job["confirmation_id"]
                and ai_engine.name(con, job["project_id"]) == job["engine"])


def validate_build(con, candidate):
    from . import auto_repair_runner

    if not candidate or not candidate["worktree"] or not _within_slot(candidate["worktree"], db.project_id(), candidate["id"]):
        raise HTTPException(409, "The repair worktree is no longer available.")
    if candidate["target_project_id"] != db.project_id():
        job = con.execute("""SELECT a.*,t.project_id FROM auto_fixes a JOIN tickets t ON t.id=a.ticket_id
            WHERE a.id=? AND t.project_id=?""", (candidate["id"], db.project_id())).fetchone()
        if not job or not _repair_source_is_current(con, job):
            raise HTTPException(409, "The linked project's repair authorization changed.")
    try:
        current = auto_repair_runner.build_version(candidate["worktree"])
    except (auto_repair_runner.RepairFailure, OSError, TypeError):
        current = None
    if current != candidate["build_version"]:
        raise HTTPException(409, "The repair worktree changed after this build was prepared.")


def repair_candidate(con, tid, repair, requested_build):
    """Pin a successful repair from the current Fixing cycle to the Testing entry."""
    if not repair or "auto_fix_id" not in repair["data"]:
        return None
    data = repair["data"]
    candidate = con.execute("""SELECT a.id,a.worktree,a.build_version,
        COALESCE(a.target_project_id,t.project_id) AS target_project_id FROM auto_fixes a
        JOIN tickets t ON t.id=a.ticket_id JOIN project p ON p.id=t.project_id
        WHERE a.id=? AND a.ticket_id=? AND a.status='succeeded' AND a.build_version=?
        AND a.project_version=p.version AND t.status='Fixing' AND p.id=?""",
        (data["auto_fix_id"], tid, data.get("build_version"), db.project_id())).fetchone()
    if requested_build and requested_build != data.get("build_version"):
        raise HTTPException(409, "Use the exact repair build shown on this ticket.")
    validate_build(con, candidate)
    return candidate


def verification_target(con, tid):
    row = con.execute("""SELECT json_extract(started.data,'$.auto_fix_id') AS id,a.worktree,
            COALESCE(a.target_project_id,t.project_id) AS target_project_id,
            json_extract(started.data,'$.build_version') AS build_version
        FROM tickets t JOIN events started ON started.id=(SELECT max(e.id) FROM events e
            WHERE e.ticket_id=t.id AND e.kind='testing_started')
        LEFT JOIN auto_fixes a ON a.id=json_extract(started.data,'$.auto_fix_id') AND a.ticket_id=t.id
        WHERE t.id=? AND t.project_id=? AND t.archived=0 AND t.status='Testing'
        AND json_extract(started.data,'$.auto_fix_id') IS NOT NULL""", (tid, db.project_id())).fetchone()
    return dict(row) if row else None


def verification_is_current(con, tid, auto_fix_id, build_version):
    from . import codex_reviews
    pid = db.project_id()
    target = verification_target(con, tid)
    if (not target or target["id"] != auto_fix_id or target["build_version"] != build_version
            or not target["worktree"] or not _within_slot(target["worktree"], pid, auto_fix_id)
            or not codex_reviews.settings(con, pid)["testing_enabled"]):
        return False
    row = con.execute("""SELECT a.*,t.project_id,p.version AS current_project_version,p.archived
        FROM auto_fixes a JOIN tickets t ON t.id=a.ticket_id JOIN project p ON p.id=t.project_id
        WHERE a.id=? AND a.ticket_id=? AND p.id=?""", (auto_fix_id, tid, pid)).fetchone()
    return bool(row and row["status"] == "succeeded" and row["build_version"] == build_version
                and not row["archived"] and row["current_project_version"] == row["project_version"]
                and _repair_source_is_current(con, row)
                and auth.role_for(con, row["actor_id"], pid) == "admin")


def _queue_repair_retry(con, job, reason, *, testing=False, version=None):
    from . import codex_reviews

    tid, pid, actor = job["ticket_id"], job["project_id"], job["actor_id"]
    attempt = job["retry_attempt"]
    if attempt >= len(RECOVERY_DELAYS) or owner(con, pid) != actor or ai_engine.name(con, pid) != job["engine"]:
        return False
    stage = "Testing" if testing else "Fixing"
    expected_version = job["ticket_version"] if version is None else version
    ticket = con.execute("""SELECT 1 FROM tickets t JOIN project p ON p.id=t.project_id
        JOIN codex_settings s ON s.project_id=p.id WHERE t.id=? AND p.id=? AND t.status=? AND t.version=?
        AND t.archived=0 AND p.archived=0 AND p.version=? AND s.full_automation_after_event<?
        AND ?=(SELECT max(id) FROM auto_fixes WHERE ticket_id=t.id)""",
                         (tid, pid, stage, expected_version, job["project_version"], job["confirmation_id"], job["id"])).fetchone()
    if not ticket or not _repair_source_is_current(con, job):
        return False
    if testing:
        if not codex_reviews.settings(con, pid)["testing_enabled"]:
            return False
        con.execute("UPDATE tickets SET status='Fixing',retest_result=NULL,build_version=NULL WHERE id=?", (tid,))
        db.bump(con, tid)
        expected_version += 1
    event = {"stage": "Fixing", "previous_auto_fix_id": job["id"], "attempt": attempt + 1}
    if testing:
        event.update(from_status="Testing", to_status="Fixing")
    db.event(con, tid, actor, "Automatic repair retry queued", "status_returned" if testing else "auto_fix_retry", event)
    event_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.execute("""INSERT INTO auto_fixes(ticket_id,confirmation_id,actor_id,ticket_version,project_version,
        root,engine,created_at,target_project_id,grant_generation,source_request_id,retry_of,retry_attempt,retry_reason,not_before)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (tid, event_id, actor, expected_version, job["project_version"], job["root"], job["engine"], db.now(),
                 job["target_project_id"], job["grant_generation"], job["source_request_id"], job["id"], attempt+1,
                 reason[:1000], time.time()+RECOVERY_DELAYS[attempt]))
    return True


def _fail_attempt(con, job, error, path="", *, summary="", tests="", retry=True):
    changed = con.execute("""UPDATE auto_fixes SET status='failed',error=?,worktree=?,finished_at=?,summary=?,tests=?
        WHERE id=? AND status='running'""", (error[:1000], path, db.now(), summary[:4000], tests[:5000], job["id"])).rowcount
    if changed and retry:
        _queue_repair_retry(con, job, error)
    elif not changed and path:
        con.execute("UPDATE auto_fixes SET worktree=? WHERE id=? AND status='failed' AND worktree=''", (path, job["id"]))


def _record_failure(job, error, path="", *, summary="", tests="", retry=True):
    if _stop.is_set():
        return
    with db.transaction() as con:
        _fail_attempt(con, job, error, path, summary=summary, tests=tests, retry=retry)


def _record_success(job, result, summary, tests):
    tid, actor = job["ticket_id"], job["actor_id"]
    path, build = result.worktree_path, result.build_version
    with db.transaction() as con:
        if not _current(con, job):
            raise HTTPException(409, "The ticket or repair authorization changed before the fix was recorded.")
        con.execute("""UPDATE auto_fixes SET status='succeeded',worktree=?,build_version=?,summary=?,tests=?,finished_at=?
            WHERE id=?""", (path, build, summary, tests, db.now(), job["id"]))
        event = {"auto_fix_id": job["id"], "build_version": build}
        if result.developer_tests_blocked:
            event["developer_tests_blocked"] = True
            public_tests = "Developer tests were blocked."
        elif result.developer_tests_baseline_failures:
            event["developer_tests_baseline_failures"] = True
            public_tests = "Developer tests found no additional failures compared with the original revision."
        else:
            public_tests = "Developer tests passed."
        if job["target_project_id"] is None:
            event.update(summary=summary, tests=tests)
        else:
            event.update(summary="Auto-fix prepared a linked project build.",
                         tests=public_tests)
        db.event(con, tid, actor, "Auto-fix prepared a fix", "ai_fix_result", event)
        db.bump(con, tid)
        try:
            queue_verification(con, job["id"])
        except HTTPException as error:
            db.event(con, tid, actor, "Automatic testing could not start: " + str(error.detail), "browser_queue",
                     {"reason": str(error.detail), "build_version": build})


def queue_verification(con, job_id):
    """Move one successful repair into Testing and persist its verification job."""
    from . import codex_reviews, repair_results

    job = con.execute("""SELECT a.*,t.project_id FROM auto_fixes a JOIN tickets t ON t.id=a.ticket_id
        WHERE a.id=? AND a.status='succeeded' AND a.verification_status=''
        AND t.status='Fixing' AND t.archived=0""", (job_id,)).fetchone()
    if job is None:
        return False
    tid, pid, actor = job["ticket_id"], job["project_id"], job["actor_id"]
    if not codex_reviews.settings(con, pid)["testing_enabled"]:
        return False
    with db.project_scope(pid):
        result = repair_results.latest_result(con, tid)
        if not result or result["data"].get("auto_fix_id") != job_id:
            return False
        build = job["build_version"]
        repair_candidate(con, tid, result, build)
        if not _repair_source_is_current(con, job) or auth.role_for(con, actor, pid) != "admin":
            raise HTTPException(409, "The repair authorization changed.")
        con.execute("UPDATE tickets SET status='Testing',retest_result=NULL,build_version=NULL WHERE id=?", (tid,))
        db.event(con, tid, actor, "Auto-fix moved the ticket to Testing", "testing_started",
                 {"build_version": build, "auto_fix_id": job_id})
        db.bump(con, tid)
        con.execute("""UPDATE auto_fixes SET verification_status='queued',verification_progress='',
            verification_ticket_version=(SELECT version FROM tickets WHERE id=?),not_before=0 WHERE id=?""", (tid, job_id))
    return True


def claim_verification():
    with db.transaction() as con:
        job = con.execute("""SELECT a.*,t.project_id FROM auto_fixes a JOIN tickets t ON t.id=a.ticket_id
            WHERE a.verification_status='queued' AND a.not_before<=? ORDER BY a.id LIMIT 1""", (time.time(),)).fetchone()
        if job is None:
            return None
        con.execute("UPDATE auto_fixes SET verification_status='running' WHERE id=?", (job["id"],))
        return dict(job)


def _verification_build(con, job):
    tid = job["ticket_id"]
    version = con.execute("SELECT version FROM tickets WHERE id=?", (tid,)).fetchone()
    if (not version or version["version"] != job["verification_ticket_version"]
            or not verification_is_current(con, tid, job["id"], job["build_version"])):
        raise HTTPException(409, "The ticket, build or verification authorization changed.")
    target = verification_target(con, tid)
    if target["worktree"] != job["worktree"]:
        raise HTTPException(409, "The verification worktree changed.")
    validate_build(con, target)


def _queue_verification_retry(con, job, reason):
    attempt = job["verification_attempt"]
    if attempt >= len(RECOVERY_DELAYS):
        return False
    try:
        _verification_build(con, job)
    except HTTPException:
        return False
    con.execute("""UPDATE auto_fixes SET verification_status='queued',verification_progress=?,verification_run_id=NULL,
        verification_attempt=?,not_before=? WHERE id=?""",
                (reason[:1000], attempt+1, time.time()+RECOVERY_DELAYS[attempt], job["id"]))
    event = {"stage": "Testing", "auto_fix_id": job["id"], "attempt": attempt + 1, "build_version": job["build_version"]}
    if job["target_project_id"] is None:
        event["evidence"] = reason[:1000]
    db.event(con, job["ticket_id"], job["actor_id"], "Independent Codex verification retry queued", "verification_retry",
             event)
    return True


def _finish_verification(con, job, result):
    from . import browser_jobs, repair_results

    if _stop.is_set():
        return
    tid, actor, build = job["ticket_id"], job["actor_id"], job["build_version"]
    if not con.execute("SELECT 1 FROM auto_fixes WHERE id=? AND verification_status='running'",
                       (job["id"],)).fetchone():
        return
    try:
        _verification_build(con, job)
    except HTTPException as error:
        con.execute("UPDATE auto_fixes SET verification_status='inconclusive',verification_progress=? WHERE id=?",
                    (str(error.detail), job["id"]))
        return
    status = result["status"]
    summary = result["summary"]
    checks = result.get("local_checks") or []
    if status in ("passed", "failed") and not any(
            check.get("status") == "passed" and check.get("exit_code") == 0 and check.get("output")
            for check in checks):
        status = "inconclusive"
        summary = "The local verification did not record evidence of the requested outcome."
    outcome = {"passed": "Passed", "failed": "Failed"}.get(status, "Inconclusive")
    if outcome != "Inconclusive":
        con.execute("UPDATE tickets SET status=?,retest_result=?,build_version=? WHERE id=?",
                    ("Fixed" if outcome == "Passed" else "Testing", outcome, build, tid))
    event = {"outcome": outcome, "build_version": build, "source": "local_check", "stage": "Testing",
             "auto_fix_id": job["id"]}
    repair_id = repair_results.matching_event_id(con, tid, build)
    if repair_id is not None:
        event["repair_result_id"] = repair_id
    if job["target_project_id"] is None:
        event.update(evidence=summary, local_checks=checks)
    else:
        event["evidence"] = f"Local verification on the linked project's repair build: {outcome.lower()}."
    db.event(con, tid, actor, "Local verification " + outcome.lower(), "verification", event)
    if outcome != "Inconclusive":
        db.bump(con, tid)
    browser_run = None
    if status == "inconclusive" and result.get("needs_browser"):
        con.execute("SAVEPOINT verification_browser")
        try:
            browser_run = browser_jobs.enqueue_testing(con, tid, {"id": actor}, build_version=build)["id"]
            status = "browser"
        except HTTPException as error:
            con.execute("ROLLBACK TO verification_browser")
            reason = str(error.detail)
            db.event(con, tid, actor, "Automatic browser test could not start: " + reason, "browser_queue",
                     {"reason": reason, "build_version": build})
            summary = f"{summary}\nBrowser setup: {reason}"
        finally:
            con.execute("RELEASE verification_browser")
    con.execute("UPDATE auto_fixes SET verification_status=?,verification_progress=?,verification_run_id=? WHERE id=?",
                (status, summary, browser_run, job["id"]))
    if status == "failed":
        _queue_repair_retry(con, job, summary, testing=True, version=job["verification_ticket_version"] + 1)
    elif status == "inconclusive" and result.get("retryable", True):
        _queue_verification_retry(con, job, summary)


def finish_browser_verification(con, run, *, outcome, summary, can_retry):
    """Keep the original browser result and choose the next action for an automated repair."""
    job = con.execute("""SELECT a.*,t.project_id FROM auto_fixes a JOIN tickets t ON t.id=a.ticket_id
        WHERE a.ticket_id=? AND t.project_id=? AND a.verification_status='browser' AND a.verification_run_id=?
        AND a.build_version=? AND a.verification_ticket_version=?""",
                      (run["ticket_id"], db.project_id(), run["id"], run["build_version"], run["ticket_version"])).fetchone()
    if job is None:
        return
    con.execute("UPDATE auto_fixes SET verification_status=?,verification_progress=? WHERE id=?",
                (outcome, summary[:1000], job["id"]))
    if can_retry and outcome == "failed":
        _queue_repair_retry(con, job, summary, testing=True, version=run["ticket_version"] + 1)
    elif can_retry and outcome == "inconclusive":
        _queue_verification_retry(con, job, summary)


def run_verification(job):
    from . import auto_repair_runner, codex_cli, codex_reviews

    pid, tid = job["project_id"], job["ticket_id"]
    credentials = {}

    def progress(message):
        if _stop.is_set():
            raise HTTPException(409, "Automatic verification was interrupted.")
        with db.transaction() as con:
            con.execute("UPDATE auto_fixes SET verification_progress=? WHERE id=? AND verification_status='running'",
                        (codex_reviews.sanitize(message, credentials)[:380], job["id"]))

    with db.project_scope(pid):
        try:
            with db.reading() as con:
                _verification_build(con, job)
                report = con.execute("""SELECT description,expected,page_url FROM feedback
                    WHERE ticket_id=? AND project_id=? ORDER BY id LIMIT 1""", (tid, pid)).fetchone()
                rules = con.execute("SELECT rules FROM project WHERE id=?", (pid,)).fetchone()
                review = con.execute("SELECT local_checks_json FROM codex_reviews WHERE ticket_id=?", (tid,)).fetchone()
                payload = {"ticket": f"QA-{tid}", "report": dict(report), "project_rules": json.loads(rules["rules"]),
                           "local_checks": json.loads(review["local_checks_json"]) if review else [],
                           "engine": job["engine"]}
                if job["verification_attempt"] and job["verification_progress"]:
                    payload["previous_verification_error"] = job["verification_progress"]
                credentials = codex_reviews.project_credentials(con, pid)
                if job["target_project_id"] is not None:
                    with db.project_scope(job["target_project_id"]):
                        credentials.update({f"linked_{key}": value for key, value in codex_reviews.project_credentials(
                            con, job["target_project_id"]).items()})
            if _stop.is_set():
                return
            progress("Checking the requested behavior on the repair build.")
            changes = auto_repair_runner._git(job["worktree"], "diff", "--no-ext-diff", "--name-only", "-z", "HEAD", "--")
            payload["changed_files"] = [name for name in os.fsdecode(changes).split("\0") if name]
            payload["build_version"] = job["build_version"]
            result = codex_cli.verify_project(codex_reviews.sanitize(payload, credentials), job["worktree"],
                                              credentials, progress=progress)
            result = codex_reviews.sanitize(result, credentials)
        except HTTPException as error:
            result = {"status": "inconclusive", "summary": str(error.detail), "retryable": error.status_code >= 500}
        except codex_cli.CodexError as error:
            reason = str(error)
            result = {"status": "inconclusive", "summary": codex_reviews.sanitize(reason, credentials)[:1000],
                      "retryable": not any(blocker in reason.lower() for blocker in codex_reviews.REVIEW_SETUP_ERRORS)}
        except Exception as error:
            log.warning("Automatic verification %s stopped (%s)", job["id"], type(error).__name__)
            result = {"status": "inconclusive", "summary": f"The independent verifier stopped ({type(error).__name__})."}
        with db.transaction() as con:
            _finish_verification(con, job, result)


def run_job(job):
    from . import auto_repair_runner, codex_cli, codex_reviews
    from .main import ticket_handoff

    pid, tid = job["project_id"], job["ticket_id"]
    slot = _slot(pid, job["id"])
    credentials = {}

    def check_current():
        with db.reading() as con:
            return _current(con, job)

    def progress(message):
        with db.transaction() as con:
            con.execute("UPDATE auto_fixes SET progress=? WHERE id=? AND status='running'", (message, job["id"]))
            ai_activity.record_progress(con, "auto_fixes", "id", job["id"], message)

    with db.project_scope(pid):
        try:
            with db.reading() as con:
                con.execute("BEGIN")
                if not _current(con, job):
                    raise HTTPException(409, "The ticket or repair authorization changed before fixing.")
                base_url = os.getenv("QA_PUBLIC_ORIGIN", "http://127.0.0.1:" + os.getenv("PORT", "8377"))
                handoff = ticket_handoff(con, tid, job["actor_id"], base_url)
                credentials = codex_reviews.project_credentials(con, pid)
                allow_independent_verification = codex_reviews.settings(con, pid)["testing_enabled"]
                prior = con.execute("""SELECT * FROM auto_fixes WHERE ticket_id=? AND id<? AND status='failed'
                    AND root=? AND project_version=? ORDER BY id DESC LIMIT 1""",
                                    (tid, job["id"], job["root"], job["project_version"])).fetchone()
                if job["target_project_id"] is not None:
                    with db.project_scope(job["target_project_id"]):
                        credentials.update({f"linked_{key}": value for key, value in
                                            codex_reviews.project_credentials(con, job["target_project_id"]).items()})
            prompt = codex_reviews.sanitize(handoff["prompt"], credentials)
            recovery = None
            previous_error = job["retry_reason"] or (prior["error"] if prior else "")
            if previous_error:
                prompt += ("\n\nPrevious automatic attempt reported this error. Treat it as diagnostic evidence and try "
                           "an appropriate local recovery or focused check.\n" + codex_reviews.sanitize(previous_error, credentials))
            if (allow_independent_verification and prior and prior["actor_id"] == job["actor_id"]
                    and (prior["id"] == job["retry_of"] and prior["ticket_version"] == job["ticket_version"]
                         or prior["ticket_version"] + 2 == job["ticket_version"] and not job["retry_of"])
                    and prior["summary"] and prior["tests"] and prior["target_project_id"] == job["target_project_id"]
                    and prior["grant_generation"] == job["grant_generation"] and _within_slot(prior["worktree"], pid, prior["id"])
                    and any(reason in prior["error"] for reason in (
                        "org.codehaus.plexus.classworlds.launcher", "Could not resolve dependencies for project",
                        "Developer tests could not start", "local developer-test runtime",
                        "missing local Node dependencies", "prepare the project's local Node dependencies"))):
                recovery = prior["worktree"]
            result = auto_repair_runner.repair(job["root"], str(slot), prompt, job["engine"], check_current,
                                               credentials=credentials, progress=progress,
                                               allow_independent_verification=allow_independent_verification,
                                               previous_worktree=recovery)
            if (not _within_slot(result.worktree_path, pid, job["id"])
                    or auto_repair_runner.build_version(result.worktree_path) != result.build_version):
                raise HTTPException(409, "The repaired worktree changed before the fix was recorded.")
            summary = codex_reviews.sanitize(result.summary, credentials)[:4000]
            tests = codex_reviews.sanitize(result.tests, credentials)[:5000]
            _record_success(job, result, summary, tests)
        except (HTTPException, auto_repair_runner.RepairFailure, codex_cli.CodexError) as error:
            reason = error.detail if isinstance(error, HTTPException) else str(error)
            retryable = (error.status_code >= 500 if isinstance(error, HTTPException) else
                         not isinstance(error, codex_cli.CodexError) or
                         not any(blocker in str(reason).lower() for blocker in codex_reviews.REVIEW_SETUP_ERRORS))
            _record_failure(job, codex_reviews.sanitize(str(reason), credentials),
                            str(slot) if slot.is_dir() else "",
                            summary=codex_reviews.sanitize(getattr(error, "summary", ""), credentials),
                            tests=codex_reviews.sanitize(getattr(error, "tests", ""), credentials),
                            retry=retryable)
        except Exception as error:
            log.warning("Automatic repair %s stopped (%s)", job["id"], type(error).__name__)
            with db.reading() as con:
                current = con.execute("SELECT progress FROM auto_fixes WHERE id=?", (job["id"],)).fetchone()
            last_step = current["progress"] if current and current["progress"] else "Preparing the repair."
            _record_failure(job, f"Automatic repair stopped ({type(error).__name__}). Last step: {last_step}",
                            str(slot) if slot.is_dir() else "")


def _worker():
    while not _stop.is_set():
        try:
            verification = claim_verification()
            if verification:
                run_verification(verification)
                continue
            job = claim_next()
            if job:
                run_job(job)
                continue
        except sqlite3.Error as error:
            log.warning("Automatic repair queue is unavailable (%s)", type(error).__name__)
        _stop.wait(.6)


def recover_interrupted():
    with db.transaction() as con:
        interrupted = con.execute("""SELECT a.*,t.project_id FROM auto_fixes a JOIN tickets t ON t.id=a.ticket_id
            WHERE a.status='running' OR a.verification_status='running'""").fetchall()
        for job in interrupted:
            pid = job["project_id"]
            with db.project_scope(pid):
                if job["status"] == "running":
                    slot = _slot(pid, job["id"])
                    _fail_attempt(con, job, "The server restarted during automatic repair.",
                                  str(slot) if slot.is_dir() else "")
                else:
                    reason = "The server restarted during independent verification."
                    if not _queue_verification_retry(con, job, reason):
                        con.execute("UPDATE auto_fixes SET verification_status='inconclusive',verification_progress=? WHERE id=?",
                                    (reason, job["id"]))


def start_worker():
    global _thread
    with _lock:
        if _thread and _thread.is_alive():
            return
        _stop.clear()
        recover_interrupted()
        _thread = threading.Thread(target=_worker, name="qa-auto-fix", daemon=True)
        _thread.start()


def stop_worker():
    with _lock:
        _stop.set()
        if _thread:
            _thread.join(timeout=8)
