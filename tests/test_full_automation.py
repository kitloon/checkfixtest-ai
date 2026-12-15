"""Each ticket stage controls its own automation and verification evidence."""
import json
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from playwright.async_api import async_playwright

from backend import auto_fixes, auto_repair_runner, browser_jobs, browser_runner, codex_cli, codex_reviews, db, jobs
from backend.main import app


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_DATA_DIR", str(tmp_path / "qa-data"))
    monkeypatch.delenv("QA_BROWSER_TARGET_URL", raising=False)
    monkeypatch.delenv("QA_BROWSER_ENABLED", raising=False)
    for module in (jobs, browser_jobs, codex_reviews, auto_fixes):
        monkeypatch.setattr(module, "start_worker", lambda: None)
        monkeypatch.setattr(module, "stop_worker", lambda: None)
        if hasattr(module, "_stop"):
            monkeypatch.setattr(module, "_stop", threading.Event())
    monkeypatch.setattr(browser_jobs, "_runtime", True)
    monkeypatch.setattr(codex_cli, "cli_path", lambda: "test-codex")
    with TestClient(app) as admin:
        admin.post("/api/auth/setup", json={
            "email": "admin@example.test", "name": "Admin", "password": "fixture-local-password",
        }).raise_for_status()
        yield admin, tmp_path


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def project(directory):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    directory.mkdir()
    website = f"http://127.0.0.1:{port}/"
    files = {
        ".gitignore": "__pycache__/\n",
        "page.py": 'title = "Old"\n',
        "check.py": 'from page import title\nassert title == "New"\n',
        "serve.py": """import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from page import title

class Handler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()

    def do_GET(self):
        self.do_HEAD()
        self.wfile.write(f"<h1>{title}</h1>".encode())

ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
""",
        "qa-pilot.json": json.dumps({
            "website": website, "tests": [sys.executable, "check.py"], "services": [{
                "name": "Site", "cwd": ".", "argv": [sys.executable, "serve.py", str(port)], "ready": website,
            }],
        }),
    }
    for name, content in files.items():
        (directory / name).write_text(content)
    git(directory, "init", "-q")
    git(directory, "add", ".")
    git(directory, "-c", "user.name=QA", "-c", "user.email=qa@example.test", "commit", "-qm", "Test project")
    return directory


def report(client):
    return client.post("/api/feedback", data={
        "description": "Change the visible title from Old to New.",
        "expected": "The page shows a heading reading New.",
        "idempotency_key": uuid.uuid4().hex,
    }).raise_for_status().json()["ticket_id"]


def state(client):
    return client.get("/api/state").raise_for_status().json()


def ticket(client, tid):
    return next(item for item in state(client)["tickets"] if item["id"] == tid)


def confirm(client, tid):
    return client.post(f"/api/tickets/{tid}/transition", json={
        "status":"Confirmed", "version":ticket(client, tid)["version"], "evidence":"The Old title is present.",
    }).raise_for_status().json()


def move(client, tid, stage, **payload):
    return client.post(f"/api/tickets/{tid}/transition", json={
        "status":stage, "version":ticket(client, tid)["version"], **payload,
    })


def share(client, root):
    client.put("/api/project-source", json={"root":str(root), "ai_excerpts":True}).raise_for_status()


def set_auto_fix(client, value):
    return client.put("/api/codex-settings", json={"auto_fix_enabled":value})


def test_auto_fix_starts_only_on_entry_to_fixing_and_preserves_other_switches(workspace):
    admin, tmp_path = workspace
    assert set_auto_fix(admin, True).status_code == 422
    root = project(tmp_path / "repo")
    share(admin, root)
    admin.put("/api/codex-settings", json={"auto_confirm_enabled":False}).raise_for_status()
    old = report(admin)
    assert confirm(admin, old)["status"] == "Confirmed"
    already_fixing = report(admin)
    confirm(admin, already_fixing)
    assert move(admin, already_fixing, "Fixing").raise_for_status().json()["status"] == "Fixing"
    assert set_auto_fix(admin, True).raise_for_status().json()["auto_fix_enabled"]
    config = state(admin)
    assert not config["codex_settings"]["enabled"]
    assert not config["codex_settings"]["testing_enabled"]
    assert not config["browser_config"]["codex_managed"] and not config["browser_config"]["ai_auto_check"]
    assert config["browser_config"]["auto_fix_enabled"]
    assert auto_fixes.claim_next() is None

    tid = report(admin)
    assert codex_reviews.claim() is None
    assert confirm(admin, tid)["status"] == "Confirmed"
    assert auto_fixes.claim_next() is None
    assert move(admin, tid, "Fixing").raise_for_status().json()["status"] == "Fixing"
    assert state(admin)["auto_fixes"][str(tid)]["status"] == "queued"
    assert move(admin, tid, "Testing").status_code == 409
    admin.put("/api/codex-settings", json={"testing_enabled":True}).raise_for_status()
    assert not set_auto_fix(admin, False).raise_for_status().json()["auto_fix_enabled"]
    current = state(admin)
    assert current["auto_fixes"][str(tid)]["status"] == "failed"
    assert current["browser_config"]["ai_auto_check"] and not current["browser_config"]["codex_managed"]
    assert auto_fixes.claim_next() is None
    assert ticket(admin, old)["status"] == "Confirmed"
    assert ticket(admin, already_fixing)["status"] == "Fixing"


def test_auto_confirm_can_start_fixing_without_an_ai_repair(workspace):
    admin, _ = workspace
    tid = report(admin)
    confirmed = confirm(admin, tid)
    assert confirmed["status"] == "Fixing"
    assert [event["kind"] for event in confirmed["history"][:2]] == ["transition", "confirmation"]
    assert state(admin)["auto_fixes"] == {}
    assert move(admin, tid, "Confirmed").raise_for_status().json()["status"] == "Confirmed"


def test_auto_fix_records_actionable_provider_errors(workspace, monkeypatch):
    admin, tmp_path = workspace
    share(admin, project(tmp_path / "repo"))
    set_auto_fix(admin, True).raise_for_status()
    tid = report(admin)
    assert confirm(admin, tid)["status"] == "Fixing"
    sensitive = "fixture-sensitive-provider-secret"
    monkeypatch.setattr(codex_reviews, "project_credentials", lambda con, pid: {"provider": sensitive})

    def fail(*args, **kwargs):
        raise codex_cli.CodexError(f"Codex returned an invalid repair plan. Ref {sensitive}")

    monkeypatch.setattr(auto_repair_runner, "repair", fail)
    auto_fixes.run_job(auto_fixes.claim_next())
    retry = state(admin)["auto_fixes"][str(tid)]
    assert retry["status"] == "queued" and retry["retry_attempt"] == 1
    assert retry["retry_reason"] == retry["failures"][0]["error"] == "Codex returned an invalid repair plan. Ref [REDACTED]"
    assert auto_fixes.claim_next() is None
    assert ticket(admin, tid)["status"] == "Fixing"
    assert browser_jobs.claim_next() is None


@pytest.mark.parametrize("permission", ["off", "enabled", "revoked"])
def test_linked_source_confirmation_routes_to_the_authorized_worktree(workspace, monkeypatch, permission):
    admin, tmp_path = workspace
    primary = project(tmp_path / "primary")
    linked = project(tmp_path / "linked")
    share(admin, primary)
    pid = admin.post("/api/projects", json={"name": "Linked web"}).raise_for_status().json()["id"]
    admin.put("/api/project-source", params={"project_id": pid},
              json={"root": str(linked), "ai_excerpts": True}).raise_for_status()
    admin.put("/api/project-source/links", json={"project_id": pid, "linked": True}).raise_for_status()
    admin.put("/api/project-source/links/auto-approve", json={"project_id": pid, "enabled": True}).raise_for_status()
    admin.put("/api/codex-settings", json={
        "enabled": True, "auto_fix_enabled": True,
    }).raise_for_status()

    def set_permission(enabled):
        return admin.put("/api/project-source/links/repair", json={"project_id": pid, "enabled": enabled}).raise_for_status()

    if permission != "off":
        set_permission(True)

    def review(payload, image, instructions, schema, timeout):
        result = {"summary": "Linked web shows the old title.", "correction_prompt": "Change the title in page.py.",
                  "needs_browser": False, "browser_reason": "", "question": "", "test_data_action": False,
                  "guided_browser": False, "source_confirmation": [], "requests": []}
        if "approved_linked_sources" not in payload:
            result["cross_project_requests"] = [{"project_id": pid, "reason": "Check the web title."}]
        elif len(payload["source_results"]) < 2:
            search = not payload["source_results"]
            result["requests"] = [{"project_id": pid, "op": "read", "path": "page.py", "query": "",
                                  "start_line": 1, "end_line": 1, "offset": 0}]
            if search:
                result["requests"] = [{"project_id": pid, "op": "search", "path": "", "query": 'title = "Old"',
                                      "start_line": 0, "end_line": 0, "offset": 0}]
        else:
            result["source_confirmation"] = [{"project_id": pid, "path": "page.py", "line": 1}]
        return result

    def propose(path, prompt, check_current, env):
        if permission == "revoked":
            set_permission(False)
            set_permission(True)
        if check_current():
            (path / "page.py").write_text('title = "New"\n')

    monkeypatch.setattr(codex_cli, "structured_call", review)
    monkeypatch.setattr(codex_cli, "repair_worktree", propose)
    tid = report(admin)
    for _ in range(2):
        task = codex_reviews.claim()
        assert task["ticket_id"] == tid
        codex_reviews.perform(task)
    assert ticket(admin, tid)["status"] == "Fixing"
    job = auto_fixes.claim_next()
    if permission == "off":
        assert job is None
        result = state(admin)["auto_fixes"][str(tid)]
        assert "Enable Allow AI fixes" in result["error"]
        assert result["failures"][0]["error"] == result["error"]
        assert result["failures"][0]["finished_at"]
        return
    assert job["target_project_id"] == pid and job["root"] == str(linked)
    auto_fixes.run_job(job)
    result = state(admin)["auto_fixes"][str(tid)]
    assert result["target_project_name"] == "Linked web"
    assert (primary / "page.py").read_text() == (linked / "page.py").read_text() == 'title = "Old"\n'
    if permission == "enabled":
        assert result["status"] == "succeeded", result
        assert (Path(result["worktree"]) / "page.py").read_text() == 'title = "New"\n'
        assert result["tests"].startswith("Passed:")
        testing = move(admin, tid, "Testing").raise_for_status().json()
        with db.reading() as con:
            candidate = auto_fixes.verification_target(con, tid)
        assert candidate["target_project_id"] == pid and candidate["build_version"] == result["build_version"]
        set_permission(False)
        verification = admin.post(f"/api/tickets/{tid}/verify", json={
            "version": testing["version"], "outcome": "Passed", "build_version": result["build_version"],
            "evidence": "Heading shown in the linked fixture.",
        })
        assert verification.status_code == 409
        assert ticket(admin, tid)["status"] == "Testing"
    else:
        assert result["status"] == "failed"
        assert result["failures"] == [{
            "finished_at": result["finished_at"], "engine": "codex",
            "progress": result["progress"], "error": result["error"],
        }]
        assert (Path(result["worktree"]) / "page.py").read_text() == 'title = "Old"\n'


@pytest.mark.parametrize("test_result", [
    "pass", "changed", "inconclusive", "manual", "changed-before-testing", "disabled-testing",
])
def test_source_confirmation_repairs_and_tests_the_same_build(workspace, monkeypatch, test_result):
    admin, tmp_path = workspace
    pid = admin.post("/api/projects", json={"name":"Secondary project"}).raise_for_status().json()["id"]
    admin.headers["X-Project-Id"] = str(pid)
    root = project(tmp_path / "repo")
    share(admin, root)
    check_enabled = test_result != "manual"
    auto_test = check_enabled and test_result != "changed-before-testing"
    admin.put("/api/codex-settings", json={"enabled":check_enabled, "testing_enabled":auto_test}).raise_for_status()
    assert set_auto_fix(admin, True).raise_for_status().json()["auto_fix_enabled"]

    def review(payload, image, instructions, schema, timeout):
        result = {"summary":"Located the Old title.", "correction_prompt":"Change the title to New in page.py.",
                  "needs_browser":False, "browser_reason":"", "question":"", "test_data_action":False,
                  "guided_browser":False, "source_confirmation":[], "requests":[]}
        if not payload["source_results"]:
            result["requests"] = [{"op":"read", "path":"page.py", "query":"",
                                   "start_line":1, "end_line":1, "offset":0}]
        else:
            result["source_confirmation"] = [{"path":"page.py", "line":1}]
        return result

    def fix(path, prompt, check_current, env):
        expected = "Change the title to New" if check_enabled else "Change the visible title from Old to New."
        assert expected in prompt
        assert state(admin)["ai_activity"][0]["detail"] == "Codex is working directly in the repair worktree with Full Access."
        assert check_current()
        (path / "page.py").write_text('title = "New"\n')

    monkeypatch.setattr(codex_cli, "structured_call", review)
    monkeypatch.setattr(codex_cli, "repair_worktree", fix)
    tid = report(admin)
    assert ticket(admin, tid)["status"] == "New"
    if check_enabled:
        codex_reviews.perform(codex_reviews.claim())
    else:
        assert codex_reviews.claim() is None
        confirm(admin, tid)
    assert ticket(admin, tid)["status"] == "Fixing"
    assert state(admin)["auto_fixes"][str(tid)]["status"] == "queued"
    assert state(admin)["ai_activity"] == []
    job = auto_fixes.claim_next()
    assert job["ticket_id"] == tid
    assert job["project_id"] == pid
    fixing, = state(admin)["ai_activity"]
    assert (fixing["ticket_id"], fixing["stage"], fixing["engine"]) == (tid, "Fixing", "codex")
    assert fixing["started_at"]
    auto_fixes.run_job(job)
    current = ticket(admin, tid)
    assert current["status"] == ("Testing" if auto_test else "Fixing"), state(admin)["auto_fixes"][str(tid)]
    assert state(admin)["ai_activity"] == []
    assert browser_jobs.claim_next() is None
    job_state = state(admin)["auto_fixes"][str(tid)]
    worktree = Path(job_state["worktree"])
    assert job_state["tests"].startswith("Passed:")
    assert (root / "page.py").read_text() == 'title = "Old"\n'
    assert (worktree / "page.py").read_text() == 'title = "New"\n'
    assert job_state["build_version"] == auto_repair_runner.build_version(worktree)
    if not auto_test:
        assert move(admin, tid, "Testing", build_version="unrelated").status_code == 409
    if test_result == "changed-before-testing":
        (worktree / "page.py").write_text('title = "Changed after developer tests"\n')
        assert move(admin, tid, "Testing").status_code == 409
        assert ticket(admin, tid)["status"] == "Fixing"
        return
    if test_result == "manual":
        assert not set_auto_fix(admin, False).raise_for_status().json()["auto_fix_enabled"]
        current = move(admin, tid, "Testing").raise_for_status().json()
    else:
        def verify_locally(payload, fix_root, credentials, progress):
            assert fix_root == str(worktree)
            assert payload["report"]["expected"] == "The page shows a heading reading New."
            return {"status": "inconclusive", "summary": "Open the repaired website to verify the heading.",
                    "local_checks": [], "needs_browser": True}

        monkeypatch.setattr(codex_cli, "verify_project", verify_locally)
        verification = auto_fixes.claim_verification()
        assert verification and verification["id"] == job["id"]
        auto_fixes.run_verification(verification)
        current = ticket(admin, tid)
    assert current["status"] == "Testing"
    assert admin.post(f"/api/tickets/{tid}/browser-runs", json={
        "version":current["version"], "mode":"retest", "goal_test":True, "build_version":"unrelated",
    }).status_code == 409
    assert admin.post(f"/api/tickets/{tid}/verify", json={
        "version":current["version"], "outcome":"Passed", "build_version":"unrelated", "evidence":"Wrong build.",
    }).status_code == 409
    if test_result == "manual":
        assert browser_jobs.claim_next() is None
        verified = admin.post(f"/api/tickets/{tid}/verify", json={
            "version":current["version"], "outcome":"Passed", "build_version":job_state["build_version"],
            "evidence":"The heading shows New in the retained worktree.",
        }).raise_for_status().json()
        assert verified["status"] == "Fixed"
        return

    async def verify(payload, stored_plan=None):
        assert payload["source_folder"] == str(worktree) and payload["goal_test"]
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            page = await browser.new_page()
            await page.goto(payload["target_url"])
            assert await page.get_by_role("heading").inner_text() == "New"
            await browser.close()
        if test_result == "disabled-testing":
            admin.put("/api/codex-settings", json={"testing_enabled":False}).raise_for_status()
        return {"outcome":"inconclusive" if test_result == "inconclusive" else "passed",
                "summary":"Observed the repaired title.", "steps":[], "screenshots":[], "model_used":False}

    monkeypatch.setattr(browser_runner, "execute_run", verify)
    if test_result == "changed":
        (worktree / "page.py").write_text('title = "Changed after developer tests"\n')
    browser_job=browser_jobs.claim_next()
    assert browser_job and browser_job["mode"] == "retest"
    testing, = state(admin)["ai_activity"]
    assert (testing["ticket_id"], testing["stage"]) == (tid, "Testing")
    assert testing["started_at"]
    browser_jobs.run_job(browser_job)
    assert state(admin)["ai_activity"] == []
    result=admin.get(f"/api/browser-runs/{browser_job['id']}").raise_for_status().json()
    if test_result == "pass":
        assert result["outcome"] == "passed", result
        assert ticket(admin,tid)["status"] == "Fixed"
        assert ticket(admin,tid)["build_version"] == job_state["build_version"]
    elif test_result == "inconclusive":
        assert result["outcome"] == "inconclusive", result
        assert ticket(admin,tid)["status"] == "Testing"
    elif test_result == "disabled-testing":
        assert result["status"] == "failed" and "turned off" in result["error"]
        assert ticket(admin,tid)["status"] == "Testing"
    else:
        assert result["status"] == "failed" and result["stale"]
        assert ticket(admin,tid)["status"] == "Testing"
        assert admin.post(f"/api/tickets/{tid}/verify", json={
            "version":current["version"], "outcome":"Passed", "build_version":job_state["build_version"],
            "evidence":"This no longer matches the tested worktree.",
        }).status_code == 409


@pytest.mark.parametrize("verdict", ["passed", "failed", "unproved", "changed", "disabled"])
def test_local_verification_pins_repair_and_requires_observed_outcome(workspace, monkeypatch, verdict):
    admin, tmp_path = workspace
    root = project(tmp_path / "repo")
    share(admin, root)
    set_auto_fix(admin, True).raise_for_status()
    monkeypatch.setattr(codex_cli, "repair_worktree",
                        lambda path, *_: (path / "page.py").write_text('title = "New"\n'))
    tid = report(admin)
    assert confirm(admin, tid)["status"] == "Fixing"
    repair = auto_fixes.claim_next()
    auto_fixes.run_job(repair)
    assert ticket(admin, tid)["status"] == "Fixing"
    assert auto_fixes.claim_verification() is None

    admin.put("/api/codex-settings", json={"testing_enabled": True}).raise_for_status()
    with db.transaction() as con:
        assert auto_fixes.queue_verification(con, repair["id"])
        assert not auto_fixes.queue_verification(con, repair["id"])
    assert ticket(admin, tid)["status"] == "Testing"
    verification = auto_fixes.claim_verification()
    assert verification and verification["id"] == repair["id"]
    assert auto_fixes.claim_verification() is None

    def verify_locally(payload, candidate, credentials, progress):
        assert payload["report"]["expected"] == "The page shows a heading reading New."
        assert candidate == verification["worktree"] and candidate != str(root)
        assert auto_repair_runner.build_version(candidate) == verification["build_version"]
        progress("Comparing heading output.")
        if verdict == "changed":
            (Path(candidate) / "page.py").write_text('title = "Changed"\n')
        if verdict == "disabled":
            admin.put("/api/codex-settings", json={"testing_enabled": False}).raise_for_status()
        checks = [{"label": "Heading", "status": "passed", "output": "heading: New", "exit_code": 0}]
        return {"status": "failed" if verdict == "failed" else "passed",
                "summary": "Observed the heading.", "local_checks": [] if verdict == "unproved" else checks}

    monkeypatch.setattr(codex_cli, "verify_project", verify_locally)
    auto_fixes.run_verification(verification)
    final = ticket(admin, tid)
    assert final["status"] == {"passed": "Fixed", "failed": "Fixing"}.get(verdict, "Testing")
    assert auto_fixes.claim_verification() is None and browser_jobs.claim_next() is None
    events = [event for event in final["history"] if event["kind"] == "verification"]
    latest = state(admin)["auto_fixes"][str(tid)]
    with db.reading() as con:
        verify_state = con.execute("SELECT verification_status FROM auto_fixes WHERE id=?", (repair["id"],)).fetchone()[0]
    if verdict in ("changed", "disabled"):
        assert not events and verify_state == "inconclusive"
        return
    event, = events
    assert event["data"]["source"] == "local_check"
    assert event["data"]["auto_fix_id"] == repair["id"]
    assert event["data"]["build_version"] == verification["build_version"]
    assert event["data"]["outcome"] == {"passed": "Passed", "failed": "Failed", "unproved": "Inconclusive"}[verdict]
    assert verify_state == ("queued" if verdict == "unproved" else verdict)
    if verdict == "failed":
        assert latest["retry_attempt"] == 1 and latest["status"] == "queued"
    if verdict == "unproved":
        assert latest["verification_attempt"] == 1


def test_workers_recover_and_independently_verify_without_user_transitions(workspace, monkeypatch):
    admin, tmp_path = workspace
    root = project(tmp_path / "repo")
    share(admin, root)
    admin.put("/api/codex-settings", json={"enabled": True, "testing_enabled": True, "auto_fix_enabled": True}).raise_for_status()
    monkeypatch.setattr(auto_fixes, "RECOVERY_DELAYS", (0, 0))
    repairs, checks = [], []

    def choose_review(*args, **kwargs):
        return {"summary": "Located the old title.", "correction_prompt": "Change the heading to New.",
                "needs_browser": False, "browser_reason": "", "confirmed_source_refs": ["page.py:1"]}

    def repair(path, prompt, current, env):
        repairs.append(path)
        assert current()
        if len(repairs) == 1:
            raise codex_cli.CodexTemporaryError("Temporary provider error in Fixing.")
        assert "Temporary provider error in Fixing" in prompt
        (path / "page.py").write_text('title = "New"\n')

    def verify(payload, root, credentials, progress):
        checks.append(payload)
        assert Path(root) == repairs[-1]
        if len(checks) == 1:
            raise codex_cli.CodexTemporaryError("Temporary provider error in Testing.")
        assert "Temporary provider error in Testing" in payload["previous_verification_error"]
        observed = subprocess.check_output([sys.executable, "-c", "from page import title; print(title)"], cwd=root, text=True).strip()
        return {"status": "passed" if observed == "New" else "failed", "summary": "Observed the heading.",
                "local_checks": [{"label": "Heading", "status": "passed", "exit_code": 0, "output": observed}]}

    monkeypatch.setattr(codex_cli, "inspect_project", choose_review)
    monkeypatch.setattr(codex_cli, "repair_worktree", repair)
    monkeypatch.setattr(codex_cli, "verify_project", verify)
    workers = [threading.Thread(target=job, daemon=True) for job in (codex_reviews.worker, auto_fixes._worker)]
    for worker in workers:
        worker.start()
    try:
        tid = report(admin)
        deadline = time.monotonic() + 10
        while ticket(admin, tid)["status"] != "Fixed" and time.monotonic() < deadline:
            time.sleep(0.04)
        final = ticket(admin, tid)
        assert final["status"] == "Fixed", state(admin)["auto_fixes"].get(str(tid))
        assert len(repairs) == len(checks) == 2
        assert (root / "page.py").read_text() == 'title = "Old"\n'
        assert {event["kind"] for event in final["history"]} >= {"auto_fix_retry", "verification_retry", "verification"}
        assert state(admin)["auto_fixes"][str(tid)]["verification_status"] == "passed"
    finally:
        codex_reviews._stop.set()
        auto_fixes._stop.set()
        for worker in workers:
            worker.join(2)


def test_interrupted_repair_recovers_once_and_exhausted_retries_remain_visible(workspace, monkeypatch):
    admin, tmp_path = workspace
    share(admin, project(tmp_path / "repo"))
    set_auto_fix(admin, True).raise_for_status()
    monkeypatch.setattr(auto_fixes, "RECOVERY_DELAYS", (0, 0))
    tid = report(admin)
    confirm(admin, tid)
    first = auto_fixes.claim_next()
    assert first["retry_attempt"] == 0

    auto_fixes.recover_interrupted()
    auto_fixes.recover_interrupted()
    retry = auto_fixes.claim_next()
    assert retry["retry_attempt"] == 1 and retry["retry_of"] == first["id"]
    assert retry["retry_reason"] == "The server restarted during automatic repair."
    auto_fixes._record_failure(retry, "Temporary provider error.")
    retry = auto_fixes.claim_next()
    assert retry["retry_attempt"] == 2
    auto_fixes._record_failure(retry, "The provider is still unavailable.")
    assert auto_fixes.claim_next() is None
    with db.reading() as con:
        statuses = [row[0] for row in con.execute("SELECT status FROM auto_fixes WHERE ticket_id=? ORDER BY id", (tid,))]
    assert statuses == ["failed", "failed", "failed"]
    assert state(admin)["auto_fixes"][str(tid)]["error"] == "The provider is still unavailable."


def test_recovery_does_not_schedule_another_repair_after_revocation(workspace, monkeypatch):
    admin, tmp_path = workspace
    share(admin, project(tmp_path / "repo"))
    set_auto_fix(admin, True).raise_for_status()
    monkeypatch.setattr(auto_fixes, "RECOVERY_DELAYS", (0, 0))
    tid = report(admin)
    confirm(admin, tid)
    active = auto_fixes.claim_next()
    set_auto_fix(admin, False).raise_for_status()
    auto_fixes._record_failure(active, "The previous worker stopped.")
    assert auto_fixes.claim_next() is None
    assert state(admin)["auto_fixes"][str(tid)]["error"] == "Auto-fix was turned off."


def test_reproduced_bug_returns_for_repair_and_checks_the_new_build(workspace, monkeypatch):
    admin, tmp_path = workspace
    root = project(tmp_path / "repo")
    (root / "check.py").write_text('from page import title\nassert isinstance(title, str) and title\n')
    git(root, "add", "check.py")
    git(root, "-c", "user.name=QA", "-c", "user.email=qa@example.test", "commit", "-qm", "Basic developer check")
    share(admin, root)
    admin.put("/api/codex-settings", json={"testing_enabled": True, "auto_fix_enabled": True}).raise_for_status()
    monkeypatch.setattr(auto_fixes, "RECOVERY_DELAYS", (0, 0))
    observations = []

    def repair(path, prompt, current, env):
        if observations:
            assert "Still shows Interim" in prompt
        title = "New" if observations else "Interim"
        (path / "page.py").write_text(f'title = "{title}"\n')

    def verify(payload, root, credentials, progress):
        title = subprocess.check_output([sys.executable, "-c", "from page import title; print(title)"], cwd=root, text=True).strip()
        observations.append((title, payload["build_version"]))
        return {"status": "passed" if title == "New" else "failed", "summary": f"Still shows {title}.",
                "local_checks": [{"status": "passed", "exit_code": 0, "output": title}]}

    monkeypatch.setattr(codex_cli, "repair_worktree", repair)
    monkeypatch.setattr(codex_cli, "verify_project", verify)
    tid = report(admin)
    confirm(admin, tid)
    for _ in range(2):
        auto_fixes.run_job(auto_fixes.claim_next())
        auto_fixes.run_verification(auto_fixes.claim_verification())
    final = ticket(admin, tid)
    assert final["status"] == "Fixed" and final["build_version"] == observations[-1][1]
    assert [value for value, build in observations] == ["Interim", "New"]
    assert observations[0][1] != observations[1][1]
