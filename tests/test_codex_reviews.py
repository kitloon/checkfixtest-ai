import json
from types import SimpleNamespace

import pytest

from backend import browser_jobs, claude_cli, codex_cli, codex_reviews
from test_generic_jobs import workspace, configure, report, run, ticket


@pytest.mark.parametrize("engine,runner", [("codex", codex_cli), ("claude", claude_cli)])
def test_project_opt_in_runs_source_first_then_optional_browser_and_preserves_copy(workspace, monkeypatch, engine, runner):
    admin, customer = workspace["admin"], workspace["customer"]
    claim_review = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    assert not admin.get("/api/state").json()["codex_settings"]["enabled"]
    if engine == "claude":
        monkeypatch.setattr(claude_cli, "cli_path", lambda: "mock-claude")
        settings = admin.get("/api/state").json()["ai"]
        selected = admin.put("/api/ai-settings", json={"version": settings["version"], "engine": engine,
                                                       "active_profile": settings["active_profile"]})
        assert selected.is_success and selected.json()["engine"] == engine
    assert customer.put("/api/codex-settings", json={"enabled": True}).status_code == 403
    before = report(customer)
    assert admin.put("/api/codex-settings", json={"enabled": True}).json() == {
        "enabled": True, "auto_confirm_enabled": True, "testing_enabled": False, "auto_fix_enabled": False}
    configure(workspace, auto_reproduce=True)
    tid = report(customer)["ticket_id"]
    state = admin.get("/api/state").json()
    assert str(before["ticket_id"]) not in state["codex_reviews"]
    assert state["codex_reviews"][str(tid)]["status"] == "queued"
    assert state["browser_runs"] == []
    def inspect(payload, image, root, mode, secrets, progress):
        progress("Checking the reported behavior")
        assert "browser" not in payload
        return {"summary":"Code alone cannot verify the refresh.", "correction_prompt":"Verify refresh.",
                "needs_browser":True, "browser_reason":"Check the displayed value after refresh."}
    monkeypatch.setattr(runner, "inspect_project", inspect)
    codex_reviews.perform(claim_review())
    assert admin.get("/api/state").json()["codex_reviews"][str(tid)]["phase"] == "browser"
    assert claim_review() is None
    run(monkeypatch)
    task = claim_review()
    assert task["ticket_id"] == tid
    assert task["engine"] == engine
    assert claim_review() is None
    prompt = "Check the saved phone, then refresh and verify."
    def analyze(payload, image):
        assert payload["browser"]["outcome"] == "reproduced"
        assert payload["initial_assessment"]["needs_browser"]
        assert "private-runner" not in json.dumps(payload)
        assert image is None
        return {"summary": "Observed old value after reload.", "correction_prompt": prompt}
    monkeypatch.setattr(runner, "analyze", analyze)
    codex_reviews.perform(task)
    assert admin.get('/api/state').json()['codex_reviews'][str(tid)]['browser_note'] == "The browser reproduced the reported issue."
    assert admin.get(f"/api/tickets/{tid}/ai-handoff").json()["prompt"] == prompt
    assert customer.get("/api/state").json()["codex_reviews"] == {}
    other = admin.post("/api/projects", json={"name":"Other project"}).json()["id"]
    other_state = admin.get("/api/state", params={"project_id":other}).json()
    assert other_state["codex_reviews"] == {} and not other_state["codex_settings"]["enabled"]
    assert other_state["ai_engine"] == "codex"
    assert admin.get(f"/api/tickets/{tid}/ai-handoff", params={"project_id":other}).status_code == 404


def test_new_auto_check_runs_again_on_return_to_new(workspace, monkeypatch):
    from backend import db

    admin, customer = workspace["admin"], workspace["customer"]
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    admin.put("/api/codex-settings", json={"testing_enabled": True}).raise_for_status()
    off_ticket = report(customer)["ticket_id"]
    state = admin.get("/api/state").json()
    assert str(off_ticket) not in state["codex_reviews"]
    assert state["browser_config"]["ai_auto_check"] and not state["browser_config"]["codex_managed"]

    admin.put("/api/codex-settings", json={"enabled": True, "testing_enabled": False}).raise_for_status()
    tid = report(customer)["ticket_id"]
    assert admin.get("/api/state").json()["codex_reviews"][str(tid)]["status"] == "queued"
    with db.transaction() as con:
        con.execute("UPDATE codex_reviews SET status='succeeded',summary='Earlier analysis' WHERE ticket_id=?", (tid,))
    url = f"/api/tickets/{tid}/transition"
    fixing = admin.post(url, json={"status": "Confirmed", "version": 1, "evidence": "Confirmed manually."}).raise_for_status().json()
    assert fixing["status"] == "Fixing"
    returned = admin.post(url, json={"status": "New", "version": fixing["version"]}).raise_for_status().json()
    state = admin.get("/api/state").json()
    review = state["codex_reviews"][str(tid)]
    assert returned["status"] == "New" and not state["browser_config"]["ai_auto_check"]
    assert review["status"] == "queued" and not review["summary"]


def test_source_access_matches_saved_grant_and_current_folder(workspace, monkeypatch, tmp_path):
    from backend import db, source_context

    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    protected = tmp_path / "source"
    other = tmp_path / "other"
    for folder, text in [(protected, "Original public copy"), (other, "Different repository")]:
        folder.mkdir()
        (folder / "PhoneSettings.ts").write_text(f'export const phone = "{text}"')
    admin, customer = workspace["admin"], workspace["customer"]
    assert admin.put("/api/codex-settings", json={"enabled": True}).is_success

    def grant(root, enabled):
        with db.transaction() as con:
            source_context.save_settings(con, 1, str(root), enabled)

    def enqueue():
        tid = report(customer)["ticket_id"]
        task = claim()
        assert task["ticket_id"] == tid
        state = admin.get("/api/state").json()["codex_reviews"][str(tid)]
        assert "source_root" not in state and str(protected) not in json.dumps(state)
        return task

    grant(protected, False)
    prior = enqueue()
    grant(protected, True)
    assert not codex_reviews.evidence(prior)[3]
    current = enqueue()
    assert codex_reviews.evidence(current)[3:] == (str(protected), "full_project")
    grant(other, True)
    assert not codex_reviews.evidence(current)[3]
    grant(protected, False)
    assert not codex_reviews.evidence(current)[3]


@pytest.mark.parametrize("case", ["confirmed", "disabled", "unseen_line", "changed_source", "question", "stale_ticket", "revoked_source"])
def test_clear_change_confirmation_requires_current_reviewed_source(workspace, monkeypatch, tmp_path, case):
    from backend import codex_cli, db, source_context

    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    admin = workspace["admin"]
    assert admin.put("/api/codex-settings", json={"enabled": True}).is_success
    if case == "disabled":
        settings = admin.put("/api/codex-settings", json={"auto_confirm_enabled": False}).raise_for_status().json()
        assert settings["enabled"] and not settings["auto_confirm_enabled"]
    root = tmp_path / "source"
    root.mkdir()
    footer = root / "Footer.tsx"
    footer.write_text('const facebook = "Facebook";\nconst google = "Rate us on Google";\n')
    with db.transaction() as con:
        source_context.save_settings(con, 1, str(root), True)
    response = workspace["customer"].post("/api/feedback", data={
        "description": "Remove the Facebook and Rate us on Google links from the footer.",
        "idempotency_key": "remove-footer-links",
    })
    assert response.is_success
    tid = response.json()["ticket_id"]
    task = claim()

    def respond(payload, image, instructions, schema, timeout):
        result = {"summary": "Located both footer links.", "correction_prompt": "Remove the two footer links.",
                  "needs_browser": False, "browser_reason": "", "question": "", "test_data_action": False,
                  "guided_browser": False, "source_confirmation": [], "requests": []}
        if not payload["source_results"]:
            result["requests"] = [{"op": "read", "path": footer.name, "query": "",
                                   "start_line": 1, "end_line": 2, "offset": 0}]
            return result
        result["source_confirmation"] = [{"path": footer.name, "line": line}
                                         for line in (1, 3 if case == "unseen_line" else 2)]
        if case == "changed_source":
            footer.write_text('const facebook = "Facebook moved";\nconst google = "Rate us on Google";\n')
        if case == "question":
            result["question"] = "Which footer should be updated?"
        if case in {"stale_ticket", "revoked_source"}:
            with db.transaction() as con:
                if case == "stale_ticket":
                    db.bump(con, tid)
                else:
                    source_context.save_settings(con, 1, str(root), False)
        return result

    monkeypatch.setattr(codex_cli, "structured_call", respond)
    codex_reviews.perform(task)
    current = ticket(admin, tid)
    state = admin.get("/api/state").json()
    review = state["codex_reviews"][str(tid)]
    assert state["browser_runs"] == [] and not review["verified"]
    assert review["status"] == ("waiting_for_input" if case == "question" else "succeeded")
    confirmations = [event for event in current["history"] if event["kind"] == "confirmation"]
    if case == "confirmed":
        assert current["status"] == "Fixing" and current["version"] == task["ticket_version"] + 2
        assert len(confirmations) == 1 and confirmations[0]["data"]["source"] == "codex_source"
        assert all(f"Footer.tsx:{line}" in current["evidence"] for line in (1, 2))
        assert current["history"][0]["kind"] == "transition"
        assert state["feedback"][0]["status"] == "Fixing" and state["auto_fixes"] == {}
    else:
        assert current["status"] == "New" and confirmations == []


def test_known_project_secrets_and_source_credentials_filtered_both_ways(workspace, monkeypatch, tmp_path):
    from backend import codex_cli, db, report_delivery, source_context

    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    configure(workspace)
    admin, customer = workspace["admin"], workspace["customer"]
    assert admin.put("/api/codex-settings", json={"enabled": True}).is_success
    folder = tmp_path / "project"
    folder.mkdir()
    key = 'unmarked-delivery-value'
    sample = 'never-include-source-literal'
    jwt = 'eyJhbGciOiJub25lIn0.eyJzdWIiOiJmYWtlIn0.example'
    (folder / "PhoneSettings.ts").write_text(
        "export const phone = 'Contact my team';\n"
        f"const apiKey = '{sample}';\n"
        f"const auth = process.env.GEMINI_API_KEY || '{sample}';\n"
        f"const accessToken =\n  '{sample}';\n"
        f"// pasted {jwt}\n// pasted {key}\n"
    )
    with db.transaction() as con:
        source_context.save_settings(con, 1, str(folder), True)
        report_delivery.save_settings(con, 1, {'mode': 'off', 'trello_token': key})
    tid = report(customer)["ticket_id"]
    secret_values = [key, sample, jwt, 'mock-provider-key-not-real', 'private-runner-password']
    with db.transaction() as con:
        con.execute("UPDATE feedback SET expected=? WHERE ticket_id=?",
                    ('Same phone after refresh. ' + ' '.join([key, jwt, *secret_values[-2:]]), tid))

    def check_request(payload, image, root, mode, credentials, progress):
        encoded = json.dumps(payload)
        assert root == str(folder)
        assert 'source_excerpts' not in payload
        excerpt = codex_reviews.sanitize((folder/'PhoneSettings.ts').read_text(), credentials)
        assert 'Contact my team' in excerpt
        assert all(value not in excerpt for value in secret_values)
        assert all(value not in encoded for value in secret_values)
        return {'needs_browser': False, 'browser_reason': '', 'summary': 'Checked. ' + ' '.join([key, jwt, *secret_values[-2:]]),
                'correction_prompt': f'Fix the phone.\nconst apiKey = "{sample}"'}

    monkeypatch.setattr(codex_cli, 'inspect_project', check_request)
    codex_reviews.perform(claim())
    state = admin.get('/api/state').json()['codex_reviews'][str(tid)]
    assert admin.get("/api/state").json()["browser_runs"] == []
    assert state['status'] == 'succeeded' and "Fix the phone." in state["correction_prompt"]
    assert "without running a browser test" in state["browser_note"]
    assert all(value not in json.dumps(state) for value in secret_values)


def test_existing_reviews_survive_source_snapshot_migration():
    import sqlite3

    with sqlite3.connect(':memory:') as con:
        con.executescript("""
            CREATE TABLE codex_reviews(ticket_id INTEGER PRIMARY KEY, run_id INTEGER, status TEXT,
                                       summary TEXT, correction_prompt TEXT, error TEXT);
            INSERT INTO codex_reviews VALUES(17,29,'succeeded','Existing summary','Existing prompt','');
        """)
        codex_reviews.init_schema(con)
        codex_reviews.init_schema(con)
        assert con.execute('SELECT status,correction_prompt,source_root FROM codex_reviews').fetchone() == (
            'succeeded', 'Existing prompt', '')


def test_automatic_test_data_action_requires_report_intent_and_project_grants(workspace, monkeypatch):
    from backend import codex_cli, db

    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    admin = workspace["admin"]
    for permission, intent, expected in [(True, True, True), (True, False, False), (False, True, False)]:
        configure(workspace, auth_mode="none", login_url="", allow_writes=permission)
        admin.put("/api/codex-settings", json={"enabled": True}).raise_for_status()
        monkeypatch.setattr(codex_cli, "inspect_project", lambda *a, **kw: {
            "needs_browser": True, "browser_reason": "Save test profile and check after reload.",
            "test_data_action": intent, "summary": "Verification needed.", "correction_prompt": "Check profile."})
        tid = report(workspace["customer"])["ticket_id"]
        codex_reviews.perform(claim())
        with db.transaction() as con:
            row = con.execute("SELECT id,input_json FROM browser_runs WHERE ticket_id=?", (tid,)).fetchone()
            assert json.loads(row["input_json"])["test_data_action"] is expected
            con.execute("UPDATE browser_runs SET status='failed' WHERE id=?", (row["id"],))
        # Consume the final review before starting the next report.
        monkeypatch.setattr(codex_cli, "analyze", lambda *a: {"summary": "Run stopped.", "correction_prompt": "Inspect the run."})
        codex_reviews.perform(claim())


def test_browser_unavailable_keeps_source_prompt_and_explains_limitation(workspace, monkeypatch):
    from backend import codex_cli

    admin, customer = workspace["admin"], workspace["customer"]
    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    assert admin.put("/api/codex-settings", json={"enabled": True}).is_success
    def inspect(payload, image, root, mode, credentials, progress):
        return {"summary": "Source checked.", "correction_prompt": "Check the actual screen.",
                "needs_browser": True, "browser_reason": "Verify the reported interaction."}
    monkeypatch.setattr(codex_cli, "inspect_project", inspect)
    tid = report(customer)["ticket_id"]
    codex_reviews.perform(claim())
    state = admin.get("/api/state").json()
    review = state["codex_reviews"][str(tid)]
    assert review["status"] == "succeeded" and state["browser_runs"] == []
    assert review["summary"] == "Source checked."
    assert "Browser verification unavailable" in review["correction_prompt"]
    assert "did not start" in review["browser_note"]
    assert "Check the actual screen." in review["correction_prompt"]


def test_retry_uses_existing_report_after_provider_failure(workspace, monkeypatch):
    from backend import codex_cli

    admin, customer = workspace["admin"], workspace["customer"]
    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    admin.put("/api/codex-settings", json={"enabled": True}).raise_for_status()
    tid = report(customer)["ticket_id"]
    def failed(*args, **kwargs):
        raise codex_cli.CodexError("Codex sign-in is required on the QA Pilot server.")
    monkeypatch.setattr(codex_cli, "inspect_project", failed)
    codex_reviews.perform(claim())
    assert admin.get("/api/state").json()["codex_reviews"][str(tid)]["status"] == "failed"
    url = f"/api/tickets/{tid}/codex-review/retry"
    assert customer.post(url).status_code == 403
    assert admin.post(url).json() == {"status": "queued"}
    assert admin.post(url).json() == {"status": "queued"}
    task = claim()
    assert task["ticket_id"] == tid and task["run_id"] is None and claim() is None
    assert len(admin.get("/api/state").json()["feedback"]) == 1


@pytest.mark.parametrize("exhausted", [False, True])
@pytest.mark.parametrize("error_class, first_reason", [
    (codex_cli.CodexTemporaryError, "Unknown provider error with [REDACTED]."),
    (codex_cli.CodexError, "Unknown provider error with [REDACTED]."),
    (RuntimeError, "QA Pilot could not prepare or read the Codex review (RuntimeError)."),
])
def test_new_review_retries_technical_errors_with_persisted_backoff(workspace, monkeypatch, exhausted,
                                                                 error_class, first_reason):
    from backend import db

    admin, customer = workspace["admin"], workspace["customer"]
    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    clock = SimpleNamespace(now=1000)
    monkeypatch.setattr(codex_reviews, "time", SimpleNamespace(time=lambda: clock.now))
    configure(workspace)
    admin.put("/api/codex-settings", json={"enabled": True}).raise_for_status()
    tid = report(customer)["ticket_id"]
    calls = []

    def inspect(payload, *args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            assert "previous_retry_error" not in payload
            raise error_class("Unknown provider error with private-runner-password.")
        expected = first_reason if len(calls) == 2 else "Codex returned an incomplete or invalid review."
        assert payload["previous_retry_error"] == expected
        if exhausted:
            raise codex_cli.CodexError("Codex returned an incomplete or invalid review.")
        return {"summary": "Reviewed after automatic retry.", "correction_prompt": "Keep the saved phone after reload.",
                "needs_browser": False, "browser_reason": ""}

    monkeypatch.setattr(codex_cli, "inspect_project", inspect)
    codex_reviews.perform(claim())
    for attempt, delay in enumerate(codex_reviews.REVIEW_RETRY_DELAYS, 1):
        with db.reading() as con:
            row = con.execute("SELECT * FROM codex_reviews WHERE ticket_id=?", (tid,)).fetchone()
            assert row["status"] == "queued" and row["retry_count"] == attempt and row["restart_count"] == 0
            assert row["not_before"] == clock.now + delay
            assert str(row["error"]) in row["progress"] and f"Automatic retry {attempt}/" in row["progress"]
            assert "private-runner-password" not in json.dumps(dict(row))
        clock.now += delay - 1
        assert claim() is None
        clock.now += 1
        codex_reviews.perform(claim())
        if not exhausted:
            break

    result = admin.get("/api/state").json()["codex_reviews"][str(tid)]
    assert result["status"] == ("failed" if exhausted else "succeeded")
    assert len(calls) == (3 if exhausted else 2) and claim() is None
    assert result["error"] == ("Codex returned an incomplete or invalid review." if exhausted else "")
    with db.reading() as con:
        history = con.execute("SELECT progress_history FROM codex_reviews WHERE ticket_id=?", (tid,)).fetchone()[0]
    assert first_reason in history


@pytest.mark.parametrize("change", ["ticket", "source", "engine"])
def test_queued_new_review_retry_ignores_stale_authorization(workspace, monkeypatch, tmp_path, change):
    from backend import ai_engine, db, source_context

    admin, customer = workspace["admin"], workspace["customer"]
    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    clock = SimpleNamespace(now=1000)
    monkeypatch.setattr(codex_reviews, "time", SimpleNamespace(time=lambda: clock.now))
    with db.transaction() as con:
        source_context.save_settings(con, 1, str(tmp_path), True)
    admin.put("/api/codex-settings", json={"enabled": True}).raise_for_status()
    tid = report(customer)["ticket_id"]

    def fail(*args, **kwargs):
        raise codex_cli.CodexTemporaryError("Upstream timed out.")

    monkeypatch.setattr(codex_cli, "inspect_project", fail)
    codex_reviews.perform(claim())
    with db.transaction() as con:
        assert con.execute("SELECT status FROM codex_reviews WHERE ticket_id=?", (tid,)).fetchone()[0] == "queued"
        if change == "source":
            source_context.save_settings(con, 1, str(tmp_path), False)
        elif change == "engine":
            ai_engine.set_engine(con, 1, "api")
        else:
            db.bump(con, tid)
    clock.now += 60
    assert claim() is None
    with db.reading() as con:
        row = con.execute("SELECT status,error FROM codex_reviews WHERE ticket_id=?", (tid,)).fetchone()
    assert tuple(row) == ("failed", "Upstream timed out.")


@pytest.mark.parametrize("submit_attempted", [None, 1])
def test_new_review_does_not_retry_if_an_earlier_submit_may_have_run(workspace, monkeypatch, submit_attempted):
    from backend import db

    admin, customer = workspace["admin"], workspace["customer"]
    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    admin.put("/api/codex-settings", json={"enabled": True}).raise_for_status()
    tid = report(customer)["ticket_id"]
    with db.transaction() as con:
        actor = con.execute("SELECT updated_by FROM codex_settings WHERE project_id=1").fetchone()[0]
        con.execute("""INSERT INTO browser_runs(ticket_id,actor_id,ticket_version,project_version,environment_version,
            mode,status,input_json,submit_attempted,created_at) VALUES(?,?,1,1,1,'reproduce','failed',?,?,?)""",
            (tid, actor, '{"test_data_action": true}', submit_attempted, db.now()))

    def fail(*args, **kwargs):
        raise codex_cli.CodexTemporaryError("Upstream timed out.")

    monkeypatch.setattr(codex_cli, "inspect_project", fail)
    codex_reviews.perform(claim())
    result = admin.get("/api/state").json()["codex_reviews"][str(tid)]
    assert result["status"] == "failed" and result["error"] == "Upstream timed out."


def test_guided_review_asks_restarts_and_uses_answers_until_browser_verifies(workspace, monkeypatch):
    from backend import codex_cli, db

    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    admin, customer = workspace["admin"], workspace["customer"]
    configure(workspace, auth_mode="none", login_url="", allow_writes=True)
    admin.put("/api/codex-settings", json={"enabled": True}).raise_for_status()
    tid = report(customer)["ticket_id"]
    url = f"/api/tickets/{tid}/codex-review/answer"
    def review():
        return admin.get("/api/state").json()["codex_reviews"][str(tid)]

    monkeypatch.setattr(codex_cli, "inspect_project", lambda *a, **kw: {
        "needs_browser": True, "browser_reason": "Check the test workflow.", "guided_browser": True,
        "test_data_action": True, "summary": "Need browser evidence.", "correction_prompt": "Verify test record."})
    codex_reviews.perform(claim())
    capture = {}
    run(monkeypatch, "inconclusive", capture=capture)
    assert capture["payload"]["guided_browser"] and not capture["payload"]["test_data_action"]
    monkeypatch.setattr(codex_cli, "continue_review", lambda *a: {
        "next_action": "ask", "question": "Which fixture should I open?", "browser_reason": "",
        "summary": "The fixture name is missing.", "correction_prompt": "Find the test fixture."})
    codex_reviews.perform(claim())
    first = review()
    assert first["status"] == "waiting_for_input" and not first["verified"]
    assert claim() is None
    assert customer.post(url, json={"question_id": first["question_id"], "answer": "Example"}).status_code == 403
    assert admin.post(url, json={"question_id": first["question_id"], "answer": "private-runner-password"}).status_code == 422
    response = {"question_id": first["question_id"], "answer": "Disposable test record A"}
    assert admin.post(url, json=response).status_code == 202
    assert admin.post(url, json=response).status_code == 409
    queued = review()
    assert queued["status"] == "queued" and not queued["question"]
    prior = queued["reply_history"]
    assert len(prior) == 1
    assert prior[0]["summary"] == first["summary"]
    assert prior[0]["question"] == first["question"]
    assert prior[0]["answer"] == response["answer"]
    assert prior[0]["author_id"] == admin.get("/api/auth/me").json()["id"]
    assert str(tid) not in customer.get("/api/state").json()["codex_reviews"]

    def ask_second(evidence, image):
        assert evidence["staff_answers"][-1]["answer"] == response["answer"]
        return {"next_action": "ask", "question": "Which isolated environment contains record A?",
                "browser_reason": "", "summary": "The fixture is named. The site is still missing.",
                "correction_prompt": "Set the isolated site."}

    monkeypatch.setattr(codex_cli, "continue_review", ask_second)
    codex_reviews.perform(claim())
    second = review()
    assert second["status"] == "waiting_for_input" and second["question_id"] != first["question_id"]
    assert admin.post(url, json=response).status_code == 409
    configured = configure(workspace, auth_mode="none", login_url="", allow_writes=True,
                           isolated_test_origin="http://127.0.0.1:9899")
    assert configured["isolated_test_origin"] == "http://127.0.0.1:9899"
    second_reply = {"question_id": second["question_id"], "answer": "The isolated local site is configured."}
    assert admin.post(url, json=second_reply).status_code == 202

    def retry(evidence, image):
        assert evidence["staff_answers"] == [{"question": first["question"], "answer": response["answer"]},
                                                {"question": second["question"], "answer": second_reply["answer"]}]
        assert evidence["browser"]["outcome"] == "inconclusive"
        return {"next_action": "retry", "question": "", "browser_reason": "Open disposable test record A.",
                "summary": "The tester supplied the fixture.", "correction_prompt": "Continue."}

    monkeypatch.setattr(codex_cli, "continue_review", retry)
    codex_reviews.perform(claim())
    assert review()["phase"] == "browser" and claim() is None
    run(monkeypatch, "passed", capture=capture)
    assert capture["payload"]["staff_answers"][0]["answer"] == response["answer"]
    assert capture["payload"]["test_data_action"]
    monkeypatch.setattr(codex_cli, "analyze", lambda *a: {"summary": "Verified the fixture.", "correction_prompt": "No change."})
    codex_reviews.perform(claim())
    finished = review()
    assert finished["verified"] and finished["status"] == "succeeded"
    assert finished["reply_history"][0] == prior[0]
    assert finished["reply_history"][1]["summary"] == second["summary"]
    assert finished["reply_history"][1]["answer"] == second_reply["answer"]
    with db.reading() as con:
        assert con.execute("SELECT COUNT(*) FROM browser_runs WHERE ticket_id=?", (tid,)).fetchone()[0] == 2


def test_inbox_checklist_keeps_run_and_fixture_facts_when_staff_replies(workspace, monkeypatch):
    from backend import codex_cli, db

    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    admin, customer = workspace["admin"], workspace["customer"]
    configure(workspace, auth_mode="none", login_url="")
    admin.put("/api/codex-settings", json={"enabled": True}).raise_for_status()
    tid = report(customer)["ticket_id"]
    monkeypatch.setattr(codex_cli, "inspect_project", lambda *a, **kw: {
        "needs_browser": True, "guided_browser": True, "browser_reason": "Check the site.",
        "summary": "Need evidence.", "correction_prompt": "Check the page."})
    codex_reviews.perform(claim())
    run(monkeypatch, "inconclusive")
    finish = {"next_action": "finish", "browser_reason": "", "question": "",
              "summary": "The page timed out.", "correction_prompt": "Find the test site."}
    monkeypatch.setattr(codex_cli, "continue_review", lambda *a: finish)
    task = claim()
    rid = task["run_id"]
    codex_reviews.perform(task)

    question = "Which test fixture can I use?"
    with db.transaction() as con:
        codex_reviews.record_inbox_checklist(con, tid, rid, {
            "actual": "Opened the page.", "blocked": "The page timed out.",
            "isolated": "Fixture passed.", "missing": "A test fixture.",
            "other_errors": "Fixture-only HTTP 500.",
        }, question)
    review = admin.get("/api/state").json()["codex_reviews"][str(tid)]
    assert review["status"] == "waiting_for_input"
    assert review["inbox_checklist"]["run_id"] == rid
    assert review["inbox_checklist"]["other_errors"] == "Fixture-only HTTP 500."
    assert customer.get("/api/state").json()["codex_reviews"] == {}
    assert admin.post(f"/api/tickets/{tid}/codex-review/answer", json={
        "question_id": review["question_id"], "answer": "Test fixture A."}).status_code == 202
    task = claim()
    assert task["run_id"] == rid
    evidence, *_ = codex_reviews.evidence(task)
    assert evidence["staff_verified_findings"]["isolated"] == "Fixture passed."
    assert evidence["staff_answers"] == [{"question": question, "answer": "Test fixture A."}]


@pytest.mark.parametrize(("repeat", "change_setup"), [("retry", False), ("ask", False), ("retry", True)])
def test_guided_acknowledgement_only_resumes_browser_after_setup_changes(workspace, monkeypatch, repeat, change_setup):
    from backend import codex_cli, db

    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    admin, customer = workspace["admin"], workspace["customer"]
    configure(workspace)
    admin.put("/api/codex-settings", json={"enabled": True}).raise_for_status()
    tid = report(customer)["ticket_id"]
    monkeypatch.setattr(codex_cli, "inspect_project", lambda *a, **kw: {
        "needs_browser": True, "browser_reason": "Check the test workflow.", "guided_browser": True,
        "summary": "Need browser evidence.", "correction_prompt": "Verify test record."})
    codex_reviews.perform(claim())
    run(monkeypatch, "inconclusive")
    first = {"next_action": "ask", "question": "Which test account fits this check?", "summary": "The account is missing.",
             "browser_reason": "", "correction_prompt": "Choose the approved test account."}
    monkeypatch.setattr(codex_cli, "continue_review", lambda *a: first)
    codex_reviews.perform(claim())
    review = admin.get("/api/state").json()["codex_reviews"][str(tid)]
    assert review["status"] == "waiting_for_input"
    assert admin.post(f"/api/tickets/{tid}/codex-review/answer", json={
        "question_id": review["question_id"], "answer": " OK! "}).status_code == 202
    if change_setup:
        configure(workspace, username="another-fixture-user")

    def propose_again(payload, _image):
        assert payload["latest_reply_is_acknowledgement"] is True
        assert payload["test_setup"]["browser_settings_changed_since_run"] is change_setup
        assert payload["test_setup"]["saved_account_changed_since_run"] is change_setup
        assert payload["can_retry_browser"] is change_setup
        assert payload["browser"]["purpose"] == "Check the test workflow."
        return {**first, "next_action": repeat, "browser_reason": "Check the same workflow again.",
                "summary": "Observed the available account. The requested account state remains unverified."}

    monkeypatch.setattr(codex_cli, "continue_review", propose_again)
    codex_reviews.perform(claim())
    review = admin.get("/api/state").json()["codex_reviews"][str(tid)]
    assert review["status"] == ("queued" if change_setup else "succeeded") and not review["verified"] and not review["question"]
    if not change_setup:
        assert "remains unverified" in review["summary"]
    with db.reading() as con:
        assert con.execute("SELECT COUNT(*) FROM browser_runs WHERE ticket_id=?", (tid,)).fetchone()[0] == (2 if change_setup else 1)


def test_follow_up_codex_can_answer_from_source_after_a_blocked_browser_check(monkeypatch, tmp_path):
    from backend import codex_cli

    (tmp_path / "Eligibility.ts").write_text("export const required = 'active membership';\n")
    calls = []

    def respond(payload, image, instructions, schema, timeout):
        assert payload["feedback"]["report"] == {"description": "Who can redeem?"}
        assert payload["feedback"]["browser"]["outcome"] == "inconclusive"
        calls.append(1)
        if len(calls) == 1:
            assert "requests" in schema["properties"]
            return {"requests": [{"op": "read", "path": "Eligibility.ts", "query": "", "offset": 0,
                                  "start_line": 1, "end_line": 1}]}
        assert "active membership" in payload["source_results"][0]["result"]["lines"][0]["text"]
        return {"requests": [], "next_action": "finish", "browser_reason": "", "question": "",
                "test_data_action": False, "correction_prompt": "Verify using a non-member test account.",
                "summary": "Eligibility.ts:1 requires an active membership. Actual redemption is unverified."}

    monkeypatch.setattr(codex_cli, "structured_call", respond)
    result = codex_cli.continue_review_with_source({"report": {"description": "Who can redeem?"},
                                                   "browser": {"outcome": "inconclusive"}},
                                                  None, str(tmp_path.resolve()), "full_project", {})
    assert result["next_action"] == "finish" and "Eligibility.ts:1" in result["summary"]


def test_browser_review_waits_for_automatic_local_startup(workspace, monkeypatch, tmp_path):
    from backend import codex_cli, db, project_browser, project_launch, source_context

    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    root = str(tmp_path.resolve())
    with db.transaction() as con:
        source_context.save_settings(con, 1, root, False)
    admin = workspace["admin"]
    assert admin.put("/api/codex-settings", json={"enabled": True}).is_success
    started = []
    site = "http://127.0.0.1:19471/"
    monkeypatch.setattr(project_browser, "folder_servers", lambda _: (site,) if started else ())

    def ensure(folder, pid):
        assert (folder, pid) == (root, 1)
        started.append(pid)
        return project_launch.LaunchStatus("starting", note="Starting the local app.") if len(started) == 1 else project_launch.LaunchStatus("ready", site)

    monkeypatch.setattr(project_launch, "ensure_started", ensure)
    analyzed = []

    def inspect(*args, **kwargs):
        analyzed.append(True)
        return {"needs_browser": True, "browser_reason": "Check the button.", "summary": "Need a browser.",
                "correction_prompt": "Check the button."}

    monkeypatch.setattr(codex_cli, "inspect_project", inspect)
    tid = report(workspace["customer"])["ticket_id"]
    codex_reviews.perform(claim())
    assert admin.get("/api/state").json()["codex_reviews"][str(tid)]["phase"] == "launch"
    with db.transaction() as con:
        con.execute("UPDATE codex_reviews SET not_before=0 WHERE ticket_id=?", (tid,))
    codex_reviews.perform(claim())
    assert analyzed == [True] and started == [1, 1]
    assert admin.get("/api/state").json()["codex_reviews"][str(tid)]["phase"] == "browser"
    with db.reading() as con:
        snapshot = con.execute("SELECT input_json FROM browser_runs WHERE ticket_id=?", (tid,)).fetchone()
    assert json.loads(snapshot["input_json"])["local_services_ready"] is True


@pytest.mark.parametrize("engine,runner", [("codex", codex_cli), ("claude", claude_cli)])
def test_legacy_patch_setting_does_not_run_a_fix_after_reproduction(workspace, monkeypatch, engine, runner):
    from backend import ai_engine, db, project_browser, project_repair, source_context

    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    root = str(workspace["path"].resolve())
    site = "http://127.0.0.1:9899/"
    monkeypatch.setattr(project_browser, "folder_servers", lambda _folder: (site,))
    with db.transaction() as con:
        ai_engine.set_engine(con, 1, engine)
        source_context.save_settings(con, 1, root, True)
    monkeypatch.setattr(runner, "cli_path", lambda: "mock-cli")
    admin = workspace["admin"]
    assert admin.put("/api/codex-settings", json={"enabled": True}).is_success
    with db.transaction() as con:
        con.execute("ALTER TABLE codex_settings ADD COLUMN action_root TEXT NOT NULL DEFAULT ''")
        con.execute("ALTER TABLE codex_settings ADD COLUMN propose_local_repair INTEGER NOT NULL DEFAULT 0")
        con.execute("UPDATE codex_settings SET propose_local_repair=1,action_root=?", (root,))

    result = {"summary": "Checked phone settings.", "correction_prompt": "Review phone settings."}
    monkeypatch.setattr(runner, "inspect_project", lambda *a, **kw: {
        **result, "needs_browser": True, "browser_reason": "Check the phone value."})
    monkeypatch.setattr(runner, "analyze", lambda *a: result)
    def prepare(*args, **kwargs):
        pytest.fail("A New-stage review must not prepare a repair.")

    monkeypatch.setattr(project_repair, "prepare", prepare)
    tid = report(workspace["customer"])["ticket_id"]
    codex_reviews.perform(claim())
    run(monkeypatch, "reproduced")
    codex_reviews.perform(claim())

    state = admin.get("/api/state").json()
    review = state["codex_reviews"][str(tid)]
    assert review["status"] == "succeeded" and not review.get("repair_patch")
    assert state["auto_fixes"] == {}
    assert next(item for item in state["tickets"] if item["id"] == tid)["status"] == "Fixing"
