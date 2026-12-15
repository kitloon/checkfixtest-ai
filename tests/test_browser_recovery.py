import json
import threading

import pytest

from backend import auto_fixes, browser_jobs, db
from test_browser_jobs import workspace


@pytest.fixture
def bridge(workspace, monkeypatch):
    calls = []

    def report(con, run, **outcome):
        persisted = con.execute("SELECT status,outcome FROM browser_runs WHERE id=?", (run["id"],)).fetchone()
        ticket = con.execute("SELECT status,version FROM tickets WHERE id=?", (run["ticket_id"],)).fetchone()
        calls.append({**outcome, "status": persisted["status"], "ticket_status": ticket["status"],
                      "ticket_version": ticket["version"]})

    monkeypatch.setattr(auto_fixes, "finish_browser_verification", report)
    monkeypatch.setattr(browser_jobs, "repair_build_current", lambda *_: True)
    monkeypatch.setattr(browser_jobs, "_stop", threading.Event())
    return calls


def browser_attempt(tid, *, repair=True, status="running", submit_attempted=None):
    with db.transaction() as con:
        con.execute("UPDATE tickets SET status='Testing' WHERE id=?", (tid,))
        version = con.execute("SELECT version FROM tickets WHERE id=?", (tid,)).fetchone()[0]
        project_version = con.execute("SELECT version FROM project WHERE id=1").fetchone()[0]
        from backend import browser_config

        settings = browser_config.public_settings(con)
        snapshot = {"target_url": "http://127.0.0.1:8781/", "browser_settings": settings}
        if repair:
            snapshot.update(auto_fix_id=21, source_folder="/tmp/repair")
        rid = con.execute("""INSERT INTO browser_runs(ticket_id,actor_id,ticket_version,project_version,environment_version,
            mode,status,build_version,input_json,created_at,submit_attempted) VALUES(?,1,?,?,?,'retest',?,'test-build',?,?,?)""",
                          (tid, version, project_version, settings["version"], status, json.dumps(snapshot), db.now(),
                           submit_attempted)).lastrowid
        run = dict(con.execute("SELECT * FROM browser_runs WHERE id=?", (rid,)).fetchone())
    return run


@pytest.mark.parametrize(("error_type", "can_retry"), [
    ("startup", True), ("stale", False), ("submit", False), ("shutdown", False),
])
def test_browser_error_records_original_failure_before_recovery(workspace, bridge, error_type, can_retry):
    _, _, tid = workspace
    run = browser_attempt(tid)
    if error_type == "submit":
        with db.transaction() as con:
            con.execute("UPDATE browser_runs SET submit_attempted=1 WHERE id=?", (run["id"],))
    if error_type == "shutdown":
        browser_jobs._stop.set()

    browser_jobs.finish(run, error="Could not launch browser.", stale_error=error_type == "stale")

    assert bridge == [{"outcome": "inconclusive", "summary": "Could not launch browser.", "can_retry": can_retry,
                       "status": "failed", "ticket_status": "Testing", "ticket_version": run["ticket_version"]}]
    assert browser_jobs.claim_next() is None


@pytest.mark.parametrize(("outcome", "approval", "next_outcome", "can_retry"), [
    ("passed", "", "passed", False),
    ("reproduced", "", "failed", True),
    ("inconclusive", "", "inconclusive", True),
    ("inconclusive", "https://example.test", "inconclusive", False),
])
def test_repair_browser_result_is_bridged_after_ticket_result(workspace, bridge, monkeypatch, outcome, approval,
                                                            next_outcome, can_retry):
    _, _, tid = workspace
    run = browser_attempt(tid)
    monkeypatch.setattr(browser_jobs, "current_run_target", lambda con, run, saved: saved["target_url"])

    browser_jobs.finish(run, result={"outcome": outcome, "summary": "Observed browser outcome.",
                                     "approval_origin": approval})

    call, = bridge
    assert call["outcome"] == next_outcome and call["can_retry"] is can_retry
    assert call["status"] == "succeeded"
    assert call["ticket_status"] == ("Fixed" if outcome == "passed" else "Testing")
    assert call["ticket_version"] == run["ticket_version"] + (outcome != "inconclusive")


@pytest.mark.parametrize(("repair", "submit_attempted", "can_retry"), [(True, None, True), (True, 1, False), (False, None, False)])
def test_browser_restart_replans_safe_repair_only(workspace, bridge, repair, submit_attempted, can_retry):
    admin, _, tid = workspace
    run = browser_attempt(tid, repair=repair, submit_attempted=submit_attempted)

    browser_jobs.recover_interrupted()

    result = admin.get(f"/api/browser-runs/{run['id']}").raise_for_status().json()
    assert result["status"] == "failed" and "Server restarted" in result["error"]
    assert browser_jobs.claim_next() is None
    if repair:
        call, = bridge
        assert call["outcome"] == "inconclusive" and call["can_retry"] is can_retry
    else:
        assert not bridge
