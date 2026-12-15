"""Current AI work and its recorded progress."""

import json

from . import db


def init_progress(con, table):
    columns = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
    if "progress_history" not in columns:
        con.execute(f"ALTER TABLE {table} ADD COLUMN progress_history TEXT NOT NULL DEFAULT '[]'")


def record_progress(con, table, key, run_id, detail):
    row = con.execute(
        f"SELECT progress_history FROM {table} WHERE {key}=? AND status='running'", (run_id,),
    ).fetchone()
    if row is None:
        return
    history = json.loads(row["progress_history"])
    if history and history[-1]["detail"] == detail:
        return
    history.append({"detail": detail, "at": db.now()})
    con.execute(f"UPDATE {table} SET progress_history=? WHERE {key}=?",
                (json.dumps(history[-30:], ensure_ascii=False), run_id))


def browser_check_detail(mode, *, preparing=False, steps=0):
    if preparing:
        return "Preparing the local website for the browser check."
    if steps:
        return f"The browser check has recorded {steps} {'step' if steps == 1 else 'steps'} so far."
    if mode == "retest":
        return "Running the browser check against the test build."
    return "Checking whether the reported behavior can be reproduced in the browser."


def completed(con, pid, ticket_id, viewer_id, engine):
    """Latest stored progress for each stage, scoped to the requested ticket."""
    from . import auth, cross_project

    if not con.execute("SELECT 1 FROM tickets WHERE id=? AND project_id=? AND archived=0",
                       (ticket_id, pid)).fetchone():
        return []

    stages = {}

    def add(stage, row, worker):
        history = json.loads(row["progress_history"])
        if history:
            stages[stage] = {"stage": stage, "status": row["status"], "engine": worker,
                             "detail": history[-1]["detail"], "history": history}

    runs = con.execute("""SELECT mode,status,progress_history FROM browser_runs
        WHERE ticket_id=? AND status IN ('succeeded','failed') AND progress_history<>'[]'
        AND id IN (SELECT max(id) FROM browser_runs WHERE ticket_id=?
                   AND status IN ('succeeded','failed') AND progress_history<>'[]' GROUP BY mode)""",
                       (ticket_id, ticket_id))
    for row in runs:
        add("Testing" if row["mode"] == "retest" else "New", row, engine)

    review = con.execute("""SELECT status,progress_history FROM codex_reviews
        WHERE ticket_id=? AND status NOT IN ('running','queued')""", (ticket_id,)).fetchone()
    if review and cross_project.can_view(con, pid, cross_project.review(con, ticket_id), viewer_id):
        add("New", review, engine)

    fix = con.execute("""SELECT status,progress_history,engine,target_project_id FROM auto_fixes
        WHERE ticket_id=? AND status IN ('succeeded','failed') AND progress_history<>'[]'
        ORDER BY id DESC LIMIT 1""", (ticket_id,)).fetchone()
    if fix and (not fix["target_project_id"] or auth.role_for(con, viewer_id, fix["target_project_id"]) in ("staff", "admin")):
        add("Fixing", fix, fix["engine"])

    return list(stages.values())


def running(con, pid, tickets, reviews, jobs, engine):
    activities = {}

    def record(ticket_id, stage, title, detail, started_at=None, worker=engine, history="[]"):
        activities.setdefault((ticket_id, stage), {
            "ticket_id": ticket_id,
            "stage": stage,
            "title": title,
            "detail": detail,
            "engine": worker,
            "started_at": started_at,
            "history": json.loads(history),
        })

    for row in con.execute("""SELECT a.ticket_id,a.engine,a.progress,a.started_at,a.progress_history
        FROM auto_fixes a JOIN tickets t ON t.id=a.ticket_id
        WHERE a.status='running' AND t.project_id=? AND t.archived=0 AND t.status='Fixing'
        AND t.version=a.ticket_version""", (pid,)):
        record(row["ticket_id"], "Fixing", "AI is fixing the issue",
               row["progress"] or "Preparing an isolated worktree for this ticket.",
               row["started_at"], row["engine"], row["progress_history"])

    for row in con.execute("""SELECT r.ticket_id,t.status,r.started_at,r.mode,r.progress_history,
            json_extract(r.input_json,'$.prepare_project') AS preparing,
            json_array_length(r.steps_json) AS recorded_steps
        FROM browser_runs r JOIN tickets t ON t.id=r.ticket_id
        WHERE r.status='running' AND r.plan_json IS NULL AND t.project_id=? AND t.archived=0 AND t.version=r.ticket_version
        AND ((r.mode='reproduce' AND t.status='New') OR (r.mode='retest' AND t.status='Testing'))""", (pid,)):
        is_testing = row["status"] == "Testing"
        title = "AI is verifying the fix" if is_testing else "AI is checking the reported issue"
        detail = browser_check_detail(row["mode"], preparing=row["preparing"], steps=row["recorded_steps"])
        record(row["ticket_id"], row["status"], title, detail, row["started_at"], history=row["progress_history"])

    for row in con.execute("""SELECT c.ticket_id,c.progress_history FROM codex_reviews c
        JOIN tickets t ON t.id=c.ticket_id WHERE c.status='running' AND t.project_id=? AND t.archived=0""", (pid,)):
        tid = row["ticket_id"]
        review = reviews.get(tid, {})
        if review.get("status") == "running":
            detail = review.get("progress") or "Reviewing the report and its evidence."
            record(tid, "New", "AI is reviewing the issue", detail, history=row["progress_history"])

    stages = {ticket["id"]: ticket["status"] for ticket in tickets}
    for job in jobs:
        tid = job["ticket_id"]
        if job["status"] == "running" and not job["stale"] and tid in stages:
            record(tid, stages[tid], "AI is analyzing the issue",
                   "Reviewing the report, project rules, and possible duplicates.", job["started_at"])

    return list(activities.values())
