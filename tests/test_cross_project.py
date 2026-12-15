import json
import subprocess

from backend import codex_cli, codex_reviews, cross_project, db
from test_generic_jobs import workspace


def source_project(admin, directory, *, shared=True):
    directory.mkdir()
    (directory / "Link.ts").write_text("export const reviewed = true;\n")
    pid = admin.post("/api/projects", json={"name": directory.name}).raise_for_status().json()["id"]
    admin.put("/api/project-source", params={"project_id": pid},
              json={"root": str(directory), "ai_excerpts": shared}).raise_for_status()
    return pid


def test_linked_repair_grant_is_separate_and_revocable(workspace):
    admin, customer, tmp_path = workspace["admin"], workspace["customer"], workspace["path"]
    target = admin.post("/api/projects", json={"name": "Linked Git project"}).raise_for_status().json()["id"]
    source = tmp_path / "linked-git-project"
    source.mkdir()
    config = {"root": str(source), "ai_excerpts": True}
    target_params = {"project_id": target}
    admin.put("/api/project-source", params=target_params, json=config).raise_for_status()
    url = "/api/project-source/links/repair"
    payload = {"project_id": target, "enabled": True}
    assert admin.put(url, json=payload).status_code == 404
    assert admin.put(url, json={**payload, "project_id": -1}).status_code == 422

    link = {"project_id": target, "linked": True}
    row, = admin.put("/api/project-source/links", json=link).raise_for_status().json()["linked_projects"]
    assert row["ready"] and not row["repair_available"] and not row["repair_enabled"]
    assert admin.put(url, json=payload).status_code == 422
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    assert customer.put(url, json=payload).status_code == 403
    row, = admin.put(url, json=payload).raise_for_status().json()["linked_projects"]
    assert row["repair_available"] and row["repair_enabled"]

    def grant():
        with db.reading() as con:
            return cross_project.repair_grant(con, 1, target)

    first = grant()
    assert first and first["root"] == str(source.resolve())
    admin.put(url, json=payload).raise_for_status()
    assert grant()["generation"] == first["generation"]
    admin.put(url, json={**payload, "enabled": False}).raise_for_status()
    assert grant() is None
    admin.put(url, json=payload).raise_for_status()
    second = grant()
    assert second["generation"] != first["generation"] and second["revision"] == first["revision"]

    admin.put("/api/project-source", params=target_params, json={**config, "ai_excerpts": False}).raise_for_status()
    assert grant() is None
    admin.put("/api/project-source", params=target_params, json=config).raise_for_status()
    assert grant() is None
    admin.put(url, json=payload).raise_for_status()
    assert grant()["revision"] != second["revision"]
    admin.put("/api/project-source/links", json={**link, "linked": False}).raise_for_status()
    assert grant() is None
    row, = admin.put("/api/project-source/links", json=link).raise_for_status().json()["linked_projects"]
    assert row["ready"] and row["repair_available"] and not row["repair_enabled"]
    with db.reading() as con:
        assert con.execute("SELECT count(*) FROM linked_repair_grants").fetchone()[0] == 0


def test_auto_approval_is_opt_in_and_queues_only_new_eligible_source_requests(workspace, monkeypatch):
    admin, customer, tmp_path = workspace["admin"], workspace["customer"], workspace["path"]
    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    setting = "/api/project-source/links/auto-approve"
    codex_settings = admin.put("/api/codex-settings", json={"enabled": True}).raise_for_status().json()
    assert "auto_approve_linked_source" not in codex_settings
    source = tmp_path / "linked-frontend"
    target = source_project(admin, source)
    other_target = source_project(admin, tmp_path / "linked-backend")
    params = {"project_id": target}
    source_config = {"root": str(source), "ai_excerpts": True}
    admin.put("/api/project-source/links", json={"project_id": target, "linked": True}).raise_for_status()
    admin.put("/api/project-source/links", json={"project_id": other_target, "linked": True}).raise_for_status()
    payload = {"project_id": target, "enabled": True}
    assert admin.put(setting, json={**payload, "enabled": "true"}).status_code == 422
    assert customer.put(setting, json=payload).status_code == 403
    assert all(not row["auto_approve_enabled"]
               for row in admin.get("/api/project-source/links").json()["linked_projects"])
    requested_projects = [target]

    def submit(key):
        ticket = customer.post("/api/feedback", data={"description": "Check the linked view.",
                                                      "idempotency_key": "linked-approval-" + key})
        return ticket.raise_for_status().json()["ticket_id"]

    def perform(tid):
        task = claim()
        assert task["ticket_id"] == tid
        codex_reviews.perform(task)

    def respond(payload, image, instructions, schema, timeout):
        result = {"summary": "Review the linked view.", "correction_prompt": "Check the link.",
                  "needs_browser": False, "browser_reason": "", "test_data_action": False,
                  "guided_browser": False, "source_confirmation": [], "question": ""}
        if "approved_linked_sources" not in payload:
            assert "Link.ts" not in json.dumps(payload)
            return {**result, "cross_project_requests": [
                {"project_id": pid, "reason": "Read the linked view."} for pid in requested_projects
            ]}
        if len(payload["source_results"]) < 2:
            search = not payload["source_results"]
            return {**result, "requests": [{"project_id": target, "op": "search" if search else "read",
                    "path": "" if search else "Link.ts", "query": "reviewed" if search else "",
                    "offset": 0, "start_line": 0 if search else 1, "end_line": 0 if search else 1}]}
        assert payload["source_results"][-1]["result"]["lines"][0]["text"] == "export const reviewed = true;"
        return {**result, "summary": "The linked source was read.",
                "needs_browser": True, "browser_reason": "Check the view.", "test_data_action": True,
                "guided_browser": True}

    monkeypatch.setattr(codex_cli, "structured_call", respond)
    manual = submit("manual")
    perform(manual)
    assert admin.get("/api/state").json()["codex_reviews"][str(manual)]["status"] == "waiting_for_approval"

    changed = admin.put(setting, json=payload).raise_for_status().json()["linked_projects"]
    assert {row["project_id"]: row["auto_approve_enabled"] for row in changed} == {target: True, other_target: False}
    requested_projects = [other_target]
    other_manual = submit("other-manual")
    perform(other_manual)
    requested_projects = [target, other_target]
    mixed = submit("mixed")
    perform(mixed)
    for tid in (other_manual, mixed):
        review = admin.get("/api/state").json()["codex_reviews"][str(tid)]
        assert review["status"] == "waiting_for_approval"
        assert review["cross_project"]["status"] == "pending"
        assert review["cross_project"]["automatic"] is False

    requested_projects = [target]
    automatic = submit("automatic")
    perform(automatic)
    state = admin.get("/api/state").json()
    assert state["codex_reviews"][str(manual)]["status"] == "waiting_for_approval"
    approved = state["codex_reviews"][str(automatic)]
    assert approved["status"] == "queued"
    assert approved["cross_project"]["status"] == "approved"
    assert approved["cross_project"]["automatic"] is True
    assert approved["cross_project"]["can_decide"] is False
    perform(automatic)
    state = admin.get("/api/state").json()
    assert state["codex_reviews"][str(automatic)]["summary"] == "The linked source was read."
    history = next(ticket["history"] for ticket in state["tickets"] if ticket["id"] == automatic)
    assert [event["data"] for event in history if event["kind"] == "cross_project"] == [
        {"decision": "approved", "automatic": True}]
    assert state["browser_runs"] == []

    revoked = submit("revoked")
    perform(revoked)
    admin.put("/api/project-source", params=params, json={**source_config, "ai_excerpts": False}).raise_for_status()
    perform(revoked)
    stale = admin.get("/api/state").json()["codex_reviews"][str(revoked)]
    assert stale["status"] == "failed" and "access changed" in stale["error"]
    admin.put("/api/project-source", params=params, json=source_config).raise_for_status()
    after_restore = admin.get("/api/project-source/links").json()["linked_projects"]
    assert all(not row["auto_approve_enabled"] for row in after_restore)
    disabled = submit("disabled-again")
    perform(disabled)
    assert admin.get("/api/state").json()["codex_reviews"][str(disabled)]["status"] == "waiting_for_approval"


def test_legacy_auto_approval_migrates_eligible_links_once(workspace):
    admin, tmp_path = workspace["admin"], workspace["path"]
    ready = source_project(admin, tmp_path / "ready")
    unshared = source_project(admin, tmp_path / "unshared", shared=False)
    future = source_project(admin, tmp_path / "future")
    for target in (ready, unshared):
        admin.put("/api/project-source/links", json={"project_id": target, "linked": True}).raise_for_status()
    admin.put("/api/codex-settings", json={"enabled": True}).raise_for_status()
    actor = admin.get("/api/auth/me").raise_for_status().json()["id"]
    with db.transaction() as con:
        con.execute("UPDATE codex_settings SET auto_approve_by=? WHERE project_id=1", (actor,))
        con.execute("DROP TABLE linked_auto_approvals")
    with db.transaction() as con:
        cross_project.init_schema(con)

    admin.put("/api/project-source/links", json={"project_id": future, "linked": True}).raise_for_status()
    url = "/api/project-source/links"
    flags = {row["project_id"]: row["auto_approve_enabled"] for row in admin.get(url).json()["linked_projects"]}
    assert flags == {ready: True, unshared: False, future: False}
    admin.put(url + "/auto-approve", json={"project_id": ready, "enabled": False}).raise_for_status()
    with db.transaction() as con:
        cross_project.init_schema(con)
    assert all(not row["auto_approve_enabled"] for row in admin.get(url).json()["linked_projects"])


def test_linked_source_requires_per_ticket_approval_and_is_revocable(workspace, monkeypatch, tmp_path):
    admin, customer = workspace["admin"], workspace["customer"]
    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    admin.put("/api/codex-settings", json={"enabled": True}).raise_for_status()
    target = admin.post("/api/projects", json={"name": "Customer App"}).json()["id"]
    target_params = {"project_id": target}
    source = tmp_path / "customer-app"
    source.mkdir()
    marker = "Unique fourth card control"
    (source / "Membership.vue").write_text(f"<button>{marker}</button>\n")
    assert admin.get("/api/project-source/links").json()["available_projects"] == [
        {"project_id": target, "name": "Customer App", "ready": False}]
    assert admin.put("/api/project-source/links", json={"project_id": 1, "linked": True}).status_code == 422
    assert customer.put("/api/project-source/links", json={"project_id": target, "linked": True}).status_code == 403
    admin.put("/api/project-source", params=target_params,
              json={"root": str(source), "ai_excerpts": True}).raise_for_status()
    link = {"project_id": target, "linked": True}
    expected_link = {"project_id": target, "name": "Customer App", "ready": True,
                     "repair_available": False, "repair_enabled": False,
                     "auto_approve_available": True, "auto_approve_enabled": False}
    assert admin.put("/api/project-source/links", json=link).json()["linked_projects"] == [expected_link]
    assert admin.get("/api/project-source/links", params=target_params).json()["linked_projects"] == []

    def submit_report(key):
        response = customer.post("/api/feedback", data={
            "description": "Make the fourth membership card open the plan selector.",
            "idempotency_key": key,
        })
        response.raise_for_status()
        return response.json()["ticket_id"]

    first = submit_report("fourth-card-first")
    second = submit_report("fourth-card-second")
    reason = "Locate the fourth-card button in the Customer App."
    needs_runtime = True

    def respond(payload, image, instructions, schema, timeout):
        result = {"summary": "Need to check the Customer App.", "correction_prompt": "Check the card.",
                  "needs_browser": False, "browser_reason": "", "test_data_action": False, "guided_browser": False,
                  "source_confirmation": [], "question": ""}
        if "approved_linked_sources" not in payload:
            assert payload["linked_projects"] == [{"project_id": target, "name": "Customer App"}]
            assert str(source) not in json.dumps(payload) and marker not in json.dumps(payload)
            return {**result, "cross_project_requests": [{"project_id": target, "reason": reason}]}
        assert payload["feedback"]["ticket"] == f"QA-{first}"
        assert payload["feedback"]["approved_linked_source_plan"][0]["reason"] == reason
        assert payload["approved_linked_sources"][0]["project_id"] == target
        if len(payload["source_results"]) < 2:
            match = not payload["source_results"]
            return {**result, "requests": [{"project_id": target, "op": "search" if match else "read",
                "path": "" if match else "Membership.vue", "query": marker if match else "", "offset": 0,
                "start_line": 0 if match else 1, "end_line": 0 if match else 1}]}
        assert payload["source_results"][-1]["project"] == "Customer App"
        assert marker in payload["source_results"][-1]["result"]["lines"][0]["text"]
        return {**result, "summary": f"Customer App shows {marker}.", "correction_prompt": "Customer App: update Membership.vue.",
                "source_confirmation": [{"project_id": target, "path": "Membership.vue", "line": 1}],
                "needs_browser": needs_runtime, "browser_reason": "Check the workflow." if needs_runtime else "",
                "test_data_action": needs_runtime, "guided_browser": needs_runtime}

    monkeypatch.setattr(codex_cli, "structured_call", respond)
    for tid in (first, second):
        task = claim()
        assert task["ticket_id"] == tid
        codex_reviews.perform(task)
    assert claim() is None
    state = admin.get("/api/state").json()
    pending = state["codex_reviews"][str(first)]
    assert pending["status"] == "waiting_for_approval"
    assert state["browser_runs"] == [] and state["source_links"]["linked_projects"] == [expected_link]
    assert pending["cross_project"]["projects"] == [
        {"project_id": target, "name": "Customer App", "action": "read_source", "reason": reason}]
    path = f"/api/tickets/{first}/cross-project/decision"
    approval = {"request_id": pending["cross_project"]["id"], "decision": "approve"}
    assert admin.post(path, params=target_params, json=approval).status_code == 409
    assert customer.post(path, json=approval).status_code == 403
    admin.post(path, json=approval).raise_for_status()
    assert admin.post(path, json=approval).status_code == 409
    task = claim()
    assert task["ticket_id"] == first
    codex_reviews.perform(task)
    state = admin.get("/api/state").json()
    completed = state["codex_reviews"][str(first)]
    assert completed["cross_project"]["status"] == "approved"
    assert completed["status"] == "succeeded" and marker in completed["summary"]
    assert not completed["verified"] and state["browser_runs"] == []
    assert completed["can_resume"]
    assert next(ticket for ticket in state["tickets"] if ticket["id"] == first)["status"] == "New"
    assert state["codex_reviews"][str(second)]["status"] == "waiting_for_approval"
    assert "Membership.vue" in admin.get(f"/api/tickets/{first}/ai-handoff").json()["prompt"]

    needs_runtime = False
    assert admin.post(f"/api/tickets/{first}/codex-review/retry").json() == {"status": "queued"}
    task = claim()
    assert task["ticket_id"] == first and task["run_id"] is None
    codex_reviews.perform(task)
    state = admin.get("/api/state").json()
    resumed = state["codex_reviews"][str(first)]
    assert resumed["cross_project"]["id"] == approval["request_id"]
    assert resumed["cross_project"]["status"] == "approved"
    assert resumed["status"] == "succeeded" and not resumed["verified"] and state["browser_runs"] == []
    confirmed = next(ticket for ticket in state["tickets"] if ticket["id"] == first)
    assert confirmed["status"] == "Fixing" and not resumed["can_resume"]
    confirmations = [event for event in confirmed["history"] if event["kind"] == "confirmation"]
    assert len(confirmations) == 1 and confirmations[0]["data"]["source"] == "codex_source"
    assert "Membership.vue" not in json.dumps(confirmed) and str(source) not in json.dumps(confirmed)

    uid = customer.get("/api/auth/me").json()["id"]
    with db.transaction() as con:
        con.execute("INSERT INTO project_members(project_id,user_id,role) VALUES(1,?,'staff') "
                    "ON CONFLICT(project_id,user_id) DO UPDATE SET role='staff'", (uid,))
    staff_state = customer.get("/api/state").json()
    assert str(first) not in staff_state["codex_reviews"]
    assert "Membership.vue" not in json.dumps(next(ticket for ticket in staff_state["tickets"] if ticket["id"] == first))
    assert "Membership.vue" not in customer.get(f"/api/tickets/{first}/ai-handoff").json()["prompt"]

    for share_source in (False, True):
        admin.put("/api/project-source", params=target_params,
                  json={"root": str(source), "ai_excerpts": share_source}).raise_for_status()
        assert "Membership.vue" not in admin.get(f"/api/tickets/{first}/ai-handoff").json()["prompt"]
    admin.put("/api/project-source/links", json={**link, "linked": False}).raise_for_status()
    admin.put("/api/project-source/links", json=link).raise_for_status()
    assert "Membership.vue" not in admin.get(f"/api/tickets/{first}/ai-handoff").json()["prompt"]
    other_request = state["codex_reviews"][str(second)]["cross_project"]["id"]
    other_path = f"/api/tickets/{second}/cross-project/decision"
    assert admin.post(other_path, json={"request_id": other_request, "decision": "approve"}).status_code == 409
    admin.post(other_path, json={"request_id": other_request, "decision": "deny"}).raise_for_status()
    assert claim() is None
    assert admin.get("/api/state").json()["codex_reviews"][str(second)]["cross_project"]["status"] == "denied"
