import json
import uuid

from fastapi.testclient import TestClient

from backend import ai_activity, auto_fixes, browser_jobs, codex_reviews, db, jobs
from backend.main import app


def test_state_reports_only_running_tasks_in_the_current_project(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_DATA_DIR", str(tmp_path))
    for module in (auto_fixes, browser_jobs, codex_reviews, jobs):
        monkeypatch.setattr(module, "start_worker", lambda: None)
        monkeypatch.setattr(module, "stop_worker", lambda: None)

    with TestClient(app) as admin, TestClient(app) as reporter:
        admin.post("/api/auth/setup", json={
            "email": "admin@example.test", "name": "Admin", "password": "admin-password",
        }).raise_for_status()
        reporter.post("/api/auth/register", json={
            "email": "reporter@example.test", "name": "Reporter", "password": "reporter-password",
        }).raise_for_status()
        other_project = admin.post("/api/projects", json={"name": "Other project"}).raise_for_status().json()["id"]

        def report(project=1):
            response = admin.post("/api/feedback", params={"project_id": project}, data={
                "description": "Save button stays disabled.", "idempotency_key": uuid.uuid4().hex,
            })
            return response.raise_for_status().json()["ticket_id"]

        new, queued, waiting, testing, stale, other = (report(), report(), report(), report(), report(), report(other_project))
        actor = admin.get("/api/auth/me").raise_for_status().json()["id"]
        started = db.now()
        with db.transaction() as con:
            con.executemany("INSERT INTO codex_reviews(ticket_id,status,progress) VALUES(?,?,?)", [
                (new, "running", "Reading project source."),
                (queued, "queued", ""),
                (waiting, "waiting_for_input", ""),
                (other, "running", "Checking another project."),
            ])
            for detail in ("Reviewing the report.", "Reading project source.", "Reading project source."):
                ai_activity.record_progress(con, "codex_reviews", "ticket_id", new, detail)
            ai_activity.record_progress(con, "codex_reviews", "ticket_id", other, "Checking another project.")
            con.execute("UPDATE tickets SET status='Testing' WHERE id IN (?,?)", (testing, stale))
            con.executemany("""INSERT INTO browser_runs(ticket_id,actor_id,ticket_version,project_version,
                environment_version,mode,status,input_json,steps_json,created_at,started_at)
                VALUES(?,?,?,1,1,'retest','running','{}','[{},{}]',?,?)""",
                [(testing, actor, 1, started, started), (stale, actor, 0, started, started)])

        activities = admin.get("/api/state").raise_for_status().json()["ai_activity"]
        by_ticket = {activity["ticket_id"]: activity for activity in activities}
        assert set(by_ticket) == {new, testing}
        assert by_ticket[new]["stage"] == "New"
        assert by_ticket[new]["detail"] == "Reading project source."
        history = by_ticket[new]["history"]
        assert [step["detail"] for step in history] == ["Reviewing the report.", "Reading project source."]
        assert started <= history[0]["at"] <= history[1]["at"]
        assert by_ticket[testing]["stage"] == "Testing"
        assert by_ticket[testing]["started_at"] == started
        assert "2 steps" in by_ticket[testing]["detail"]
        assert reporter.get("/api/state").raise_for_status().json()["ai_activity"] == []

        with db.transaction() as con:
            con.execute("UPDATE tickets SET status='Fixing' WHERE id=?", (new,))
        activities = admin.get("/api/state").raise_for_status().json()["ai_activity"]
        assert {item["ticket_id"]: item["stage"] for item in activities} == {new: "New", testing: "Testing"}

        with db.transaction() as con:
            con.execute("UPDATE codex_reviews SET status='succeeded' WHERE ticket_id=?", (new,))
            con.execute("UPDATE browser_runs SET status='failed',progress_history=? WHERE ticket_id=?",
                        (json.dumps([{"detail": "Test browser opened.", "at": started}]), testing))
        assert admin.get("/api/state").raise_for_status().json()["ai_activity"] == []

        def completed(client, tid):
            return client.get("/api/state", params={"activity_ticket_id": tid}).raise_for_status().json()["ai_activity_history"]

        review, = completed(admin, new)
        assert (review["stage"], review["status"], review["history"]) == ("New", "succeeded", history)
        browser, = completed(admin, testing)
        assert (browser["stage"], browser["status"], browser["detail"]) == ("Testing", "failed", "Test browser opened.")
        assert completed(admin, other) == completed(reporter, new) == []
