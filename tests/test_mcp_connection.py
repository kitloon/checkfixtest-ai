import base64
import io
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend import browser_jobs, codex_reviews, db, jobs, mcp_connection, report_delivery
from backend.main import app


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_DATA_DIR", str(tmp_path))
    for module in (browser_jobs, codex_reviews, jobs, report_delivery):
        monkeypatch.setattr(module, "start_worker", lambda: None)
        monkeypatch.setattr(module, "stop_worker", lambda: None)
    with TestClient(app, base_url="http://127.0.0.1") as admin:
        response = admin.post("/api/auth/setup", json={
            "name": "QA Admin", "email": "admin@example.test", "password": "example-password"
        })
        assert response.is_success, response.text
        yield admin


def issue(admin, project_id=1, label="Development tool", **permissions):
    response = admin.post("/api/mcp-connections", params={"project_id": project_id},
                          json={"label": label, **permissions})
    assert response.status_code == 201, response.text
    return response.json()


def rpc(client, token, method, params=None, *, modern=False, extra_headers=None, project_id=None):
    params = dict(params or {})
    headers = {"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}"}
    if modern:
        version = "2026-07-28"
        params["_meta"] = {"io.modelcontextprotocol/protocolVersion": version,
                           "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
                           "io.modelcontextprotocol/clientCapabilities": {}}
        headers.update({"MCP-Protocol-Version": version, "Mcp-Method": method})
        if method == "tools/call":
            headers["Mcp-Name"] = params["name"]
    headers.update(extra_headers or {})
    return client.post("/mcp", headers=headers, params={} if project_id is None else {"project_id": project_id},
                       json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


def submit(admin, pid=1, description="The confirmation banner stays blank"):
    screenshot = io.BytesIO()
    Image.new("RGB", (5, 5), "yellow").save(screenshot, "PNG")
    response = admin.post("/api/feedback", params={"project_id": pid}, files={
        "photo": ("banner.png", screenshot.getvalue(), "image/png")
    }, data={"description": description, "expected": "Show the confirmation banner",
             "idempotency_key": str(uuid.uuid4())})
    assert response.is_success, response.text
    return response.json(), screenshot.getvalue()


def tool(client, token, name, project_id=None, **arguments):
    response = rpc(client, token, "tools/call", {"name": name, "arguments": arguments}, project_id=project_id)
    assert response.status_code == 200, response.text
    return response.json()["result"]


def test_mcp_tools_read_the_existing_report_and_images_without_changing_ticket(workspace):
    admin = workspace
    connection = issue(admin)
    token = connection["token"]
    assert connection["endpoint"] == "http://127.0.0.1/mcp"
    listing = admin.get("/api/mcp-connections")
    assert listing.json()["connections"] == [connection["connection"]]
    assert token not in listing.text

    report, screenshot = submit(admin, description=f"Confirmation banner blank. This token was pasted: {token}")
    tid = report["ticket_id"]
    with db.transaction() as con:
        row = con.execute("SELECT token_hash FROM mcp_connections").fetchone()
        assert len(row["token_hash"]) == 64 and token not in row["token_hash"]
        rid = con.execute("""INSERT INTO browser_runs(ticket_id,actor_id,ticket_version,project_version,
            environment_version,mode,status,input_json,steps_json,outcome,summary,applied,created_at)
            VALUES(?,1,1,1,1,'reproduce','succeeded','{}','[{"action":"click","name":"Continue"}]',
            'reproduced','The confirmation banner did not appear',1,?)""", (tid, db.now())).lastrowid
        sid = con.execute("INSERT INTO browser_screenshots(run_id,name,content) VALUES(?,?,?)",
                          (rid, "result.png", screenshot)).lastrowid
        con.execute("""UPDATE browser_runs SET source_context_json=? WHERE id=?""",
                    ('{"summary":"/private/linked/repository/secret-file.ts"}', rid))
        con.execute("""INSERT INTO codex_reviews(ticket_id,status,correction_prompt)
            VALUES(?,'succeeded','Internal Codex review references /private/local/source')""", (tid,))

    initialize = rpc(admin, token, "initialize", {"protocolVersion": "2025-11-25"})
    assert initialize.json()["result"]["protocolVersion"] == "2025-11-25"
    assert initialize.headers["cache-control"] == "no-store"
    tools = rpc(admin, token, "tools/list").json()["result"]["tools"]
    assert [entry["name"] for entry in tools] == ["get_ticket", "get_ticket_evidence"]
    assert all(entry["annotations"]["readOnlyHint"] for entry in tools)

    result = tool(admin, token, "get_ticket", ticket_id=tid)
    assert result["structuredContent"] == {"ticket_id": tid, "ticket_version": 1, "status": "New"}
    prompt, evidence = (item["text"] for item in result["content"])
    assert "ticket_version: 1" in prompt
    assert "Confirmation banner blank" in prompt
    assert "Show the confirmation banner" in prompt
    assert "The confirmation banner did not appear" in prompt
    assert 'Click "Continue"' in prompt
    assert token not in prompt
    assert "/private/" not in prompt
    assert f"kind=report_photo, evidence_id={report['photo_id']}" in evidence
    assert f"kind=browser_screenshot, evidence_id={sid}" in evidence

    shot = tool(admin, token, "get_ticket_evidence", ticket_id=tid, kind="browser_screenshot", evidence_id=sid)
    assert shot["content"] == [{"type": "image", "mimeType": "image/png",
                                "data": base64.b64encode(screenshot).decode("ascii")}]
    photo = tool(admin, token, "get_ticket_evidence", ticket_id=tid,
                 kind="report_photo", evidence_id=report["photo_id"])
    assert photo["content"][0]["mimeType"] == "image/jpeg"
    assert base64.b64decode(photo["content"][0]["data"]) == admin.get(report["photo_url"]).content
    with db.reading() as con:
        assert tuple(con.execute("SELECT status,version FROM tickets WHERE id=?", (tid,)).fetchone()) == ("New", 1)


def test_connections_are_project_scoped_revocable_and_use_current_access(workspace):
    admin = workspace
    other = admin.post("/api/projects", json={"name": "Another project"}).json()["id"]
    local, _ = submit(admin)
    another, _ = submit(admin, other, description="Private QA issue in another project")
    connection = issue(admin)
    token = connection["token"]
    assert rpc(admin, "wrong", "tools/list").status_code == 401
    assert tool(admin, token, "get_ticket", project_id=other, ticket_id=local["ticket_id"]).get("isError") is None
    assert tool(admin, token, "get_ticket", project_id=other, ticket_id=another["ticket_id"])["isError"]
    assert tool(admin, token, "get_ticket_evidence", ticket_id=local["ticket_id"],
                kind="report_photo", evidence_id=another["photo_id"])["isError"]
    assert admin.delete(f"/api/mcp-connections/{connection['connection']['id']}").status_code == 204
    assert rpc(admin, token, "tools/list").status_code == 401

    with TestClient(app, base_url="http://127.0.0.1") as member:
        assert member.post("/api/auth/register", json={
            "email": "member@example.test", "password": "example-password", "name": "Member"
        }).is_success
        assert member.post("/api/mcp-connections", json={"label": "Member"}).status_code == 403
        uid = member.get("/api/auth/me").json()["id"]
        with db.transaction() as con:
            con.execute("INSERT INTO project_members(project_id,user_id,role) VALUES(?,?,'staff')", (other, uid))
        member_connection = issue(member, other)
        member_token = member_connection["token"]
        assert tool(member, member_token, "get_ticket", ticket_id=another["ticket_id"]).get("isError") is None
        assert admin.delete(f"/api/mcp-connections/{member_connection['connection']['id']}",
                            params={"project_id": other}).status_code == 404
        with db.transaction() as con:
            con.execute("DELETE FROM project_members WHERE project_id=? AND user_id=?", (other, uid))
        assert rpc(member, member_token, "tools/list").status_code == 401


def test_mcp_discovery_metadata_and_streamable_http(workspace):
    client = workspace
    token = issue(client)["token"]
    discovery = rpc(client, token, "server/discover", modern=True)
    assert discovery.json()["result"]["resultType"] == "complete"
    assert "2025-11-25" in discovery.json()["result"]["supportedVersions"]
    listing = rpc(client, token, "tools/list", modern=True)
    assert listing.json()["result"]["resultType"] == "complete"
    mismatched = rpc(client, token, "tools/list", modern=True, extra_headers={"Mcp-Method": "ping"})
    assert mismatched.status_code == 400 and mismatched.json()["error"]["code"] == -32020
    assert rpc(client, token, "unrecognized/method", modern=True).status_code == 404
    assert rpc(client, token, "ping", extra_headers={"Origin": "https://unexpected.example"}).status_code == 403
    bearer = {"Authorization": f"Bearer {token}"}
    assert client.get("/mcp", headers=bearer).status_code == 405
    assert client.post("/mcp", headers=bearer, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202


def start_fixing(client, ticket_id, project_id=1):
    path = f"/api/tickets/{ticket_id}/transition"
    confirmed = client.post(path, params={"project_id": project_id}, json={
        "status": "Confirmed", "version": 1, "evidence": "Verified the banner was absent."
    })
    assert confirmed.is_success, confirmed.text
    assert confirmed.json()["status"] == "Fixing"
    return confirmed.json()["version"]


def fix_payload(ticket_id, version, **overrides):
    return {
        "ticket_id": ticket_id, "ticket_version": version,
        "summary": "Show the confirmation banner after saving.",
        "tests": "The banner component test passed.",
        "build_version": "demo-fixed-v2", "pr_url": "https://github.com/example/app/pull/23",
        **overrides,
    }


def active_tools(client, token):
    return rpc(client, token, "tools/list").json()["result"]["tools"]


def test_v1_connections_migrate_as_read_only(workspace):
    connection = issue(workspace)
    with db.transaction() as con:
        con.execute("ALTER TABLE mcp_connections DROP COLUMN allow_fix_result")
        mcp_connection.init_schema(con)
        mcp_connection.init_schema(con)
    assert workspace.get("/api/mcp-connections").json()["connections"] == [connection["connection"]]
    assert all(item["annotations"]["readOnlyHint"] for item in active_tools(workspace, connection["token"]))


def test_only_project_admin_can_grant_fix_result_permission(workspace):
    admin = workspace
    other = admin.post("/api/projects", json={"name": "Unrelated project"}).json()["id"]
    report, _ = submit(admin)
    tid = report["ticket_id"]
    version = start_fixing(admin, tid)
    admin_connection = issue(admin)

    with TestClient(app, base_url="http://127.0.0.1") as member:
        assert member.post("/api/auth/register", json={
            "email": "contributor@example.test", "password": "example-password", "name": "Contributor"
        }).is_success
        uid = member.get("/api/auth/me").json()["id"]
        with db.transaction() as con:
            con.execute("UPDATE project_members SET role='staff' WHERE project_id=1 AND user_id=?", (uid,))
        assert member.post("/api/mcp-connections", json={"label": "Personal", "allow_fix_result": True}).status_code == 403
        member_connection = issue(member)
        token = member_connection["token"]
        path = f"/api/mcp-connections/{member_connection['connection']['id']}"
        assert member.get("/api/mcp-connections").json()["connections"] == [member_connection["connection"]]
        rows = admin.get("/api/mcp-connections").json()["connections"]
        assert rows == [{**member_connection["connection"], "is_owner": False}, admin_connection["connection"]]
        assert rows[0]["owner_name"] == "Contributor"
        assert all(item["name"] != "submit_fix_result" for item in active_tools(member, token))
        assert tool(member, token, "submit_fix_result", **fix_payload(tid, version))["isError"]
        assert member.patch(path, json={"allow_fix_result": True}).status_code == 403
        assert admin.patch(path, params={"project_id": other}, json={"allow_fix_result": True}).status_code == 404

        granted = admin.patch(path, json={"allow_fix_result": True})
        assert granted.is_success and granted.json()["connection"]["allow_fix_result"] is True
        write_tool = next(item for item in active_tools(member, token) if item["name"] == "submit_fix_result")
        assert write_tool["annotations"] == {
            "readOnlyHint": False, "openWorldHint": False, "destructiveHint": False, "idempotentHint": True
        }
        submitted = tool(member, token, "submit_fix_result", **fix_payload(tid, version))
        assert submitted["structuredContent"]["status"] == "Fixing"
        assert admin.patch(path, json={"allow_fix_result": False}).is_success
        assert all(item["name"] != "submit_fix_result" for item in active_tools(member, token))
        assert tool(member, token, "submit_fix_result", **fix_payload(tid, version + 1))["isError"]
        with db.reading() as con:
            assert con.execute("SELECT actor_id FROM events WHERE ticket_id=? AND kind='ai_fix_result'", (tid,)).fetchone()[0] == uid


def test_fix_result_respects_ticket_stage_scope_revision_and_retries(workspace):
    admin = workspace
    token = issue(admin, allow_fix_result=True)["token"]
    report, _ = submit(admin)
    tid = report["ticket_id"]
    assert tool(admin, token, "submit_fix_result", **fix_payload(tid, 1))["isError"]
    version = start_fixing(admin, tid)
    read = tool(admin, token, "get_ticket", ticket_id=tid)
    assert read["structuredContent"] == {"ticket_id": tid, "ticket_version": version, "status": "Fixing"}

    other = admin.post("/api/projects", json={"name": "Unrelated project"}).json()["id"]
    another, _ = submit(admin, other)
    foreign_id = another["ticket_id"]
    foreign_version = start_fixing(admin, foreign_id, other)
    assert tool(admin, token, "submit_fix_result", project_id=other, **fix_payload(foreign_id, foreign_version))["isError"]
    assert tool(admin, token, "submit_fix_result", **fix_payload(tid, version, pr_url="http://example.test/pull/1"))["isError"]
    assert tool(admin, token, "submit_fix_result", **fix_payload(tid, version, pr_url="https://example.test/pull/1?token=123"))["isError"]
    assert tool(admin, token, "submit_fix_result", **fix_payload(tid, version - 1))["isError"]

    payload = fix_payload(tid, version, tests=f"The banner component test passed. {token}")
    submitted = tool(admin, token, "submit_fix_result", **payload)["structuredContent"]
    assert submitted == {"ticket_id": tid, "ticket_version": version + 1, "submitted_ticket_version": version + 1,
                         "status": "Fixing", "build_version": "demo-fixed-v2", "duplicate": False}
    assert tool(admin, token, "submit_fix_result", **payload)["structuredContent"] == {**submitted, "duplicate": True}
    assert tool(admin, token, "submit_fix_result", **{**payload, "summary": "A different fix."})["isError"]
    with db.reading() as con:
        ticket = con.execute("SELECT status,version,build_version,retest_result FROM tickets WHERE id=?", (tid,)).fetchone()
        assert tuple(ticket) == ("Fixing", version + 1, None, None)
        events = con.execute("SELECT data FROM events WHERE ticket_id=? AND kind='ai_fix_result'", (tid,)).fetchall()
        assert len(events) == 1
        assert token not in events[0]["data"] and "[REDACTED]" in events[0]["data"]

    with db.transaction() as con:
        con.execute("""INSERT INTO browser_runs(ticket_id,actor_id,ticket_version,project_version,environment_version,
            mode,status,input_json,created_at) VALUES (?,1,?,1,1,'retest','queued','{}',?)""", (tid, version + 1, db.now()))
    blocked = tool(admin, token, "submit_fix_result", **fix_payload(tid, version + 1))
    assert blocked["isError"] and "active retest" in blocked["content"][0]["text"]


def test_simultaneous_identical_fix_results_are_recorded_once(workspace):
    admin = workspace
    token = issue(admin, allow_fix_result=True)["token"]
    report, _ = submit(admin)
    tid = report["ticket_id"]
    version = start_fixing(admin, tid)
    payload = fix_payload(tid, version)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = [workers.submit(tool, admin, token, "submit_fix_result", **payload) for _ in range(2)]
        responses = [request.result()["structuredContent"] for request in results]
    assert sorted(response["duplicate"] for response in responses) == [False, True]
    assert {response["ticket_version"] for response in responses} == {version + 1}
