"""Project directory, scoped workspace operations, and background execution."""
import io

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from backend import browser_jobs, browser_runner, db, jobs
from backend.main import app


@pytest.fixture()
def clients(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_DATA_DIR", str(tmp_path))
    for module in (jobs, browser_jobs):
        monkeypatch.setattr(module, "start_worker", lambda: None)
        monkeypatch.setattr(module, "stop_worker", lambda: None)
    monkeypatch.setattr(browser_jobs, "_runtime", True)
    with TestClient(app) as admin:
        assert admin.post("/api/auth/setup", json={
            "email": "admin@example.test", "password": "admin-password", "name": "Admin"
        }).is_success
        member = TestClient(app)
        assert member.post("/api/auth/register", json={
            "email": "member@example.test", "password": "member-password", "name": "Member"
        }).is_success
        yield admin, member
        member.close()


def create(client, name, **settings):
    response = client.post("/api/projects", json={"name": name, **settings})
    assert response.is_success, response.text
    return response.json()["id"]


def submit(client, pid, description, photo=False):
    files = {}
    if photo:
        picture = io.BytesIO()
        Image.new("RGB", (3, 3)).save(picture, format="PNG")
        files["photo"] = ("test.png", picture.getvalue(), "image/png")
    response = client.post("/api/feedback", params={"project_id": pid}, data={
        "description": description, "idempotency_key": "same-key-for-projects"
    }, files=files)
    assert response.is_success, response.text
    return response.json()


def test_directory_and_ticket_boundaries(clients):
    admin, member = clients
    b = create(admin, "Client B", subject="Staff portal", rules=["Only staff may approve requests."])
    a_feedback = submit(admin, 1, "A issue", photo=True)
    b_feedback = submit(admin, b, "B issue")
    assert a_feedback["ticket_id"] != b_feedback["ticket_id"]
    assert [p["id"] for p in member.get("/api/projects").json()["projects"]] == [1]
    assert member.get("/api/state", params={"project_id": b}).status_code in (403, 404)
    assert admin.put(f"/api/projects/{b}/favorite", json={"favorite": True}).is_success
    listing = admin.get("/api/projects").json()["projects"]
    b_item = next(p for p in listing if p["id"] == b)
    assert b_item["favorite"] and b_item["feedback_count"] == b_item["rules_count"] == 1
    b_state = admin.get("/api/state", params={"project_id": b}).json()
    assert [f["description"] for f in b_state["feedback"]] == ["B issue"]
    assert admin.get(a_feedback["photo_url"].split("?")[0], params={"project_id": b}).status_code in (403, 404)
    settings = admin.get(f"/api/projects/{b}/settings").json()
    uid = member.get("/api/auth/me").json()["id"]
    edited = admin.put(f"/api/projects/{b}", json={
        "name": "B revised", "version": settings["version"], "members": [{"user_id": uid, "role": "staff"}]
    })
    assert edited.is_success, edited.text
    assert member.get("/api/state", params={"project_id": b}).json()["user"]["role"] == "staff"
    assert member.get("/api/state").json()["user"]["role"] == "customer"
    assert admin.get(f"/api/tickets/{b_feedback['ticket_id']}/ai-handoff", params={"project_id": 1}).status_code == 404
    version = admin.get(f"/api/projects/{b}/settings").json()["version"]
    assert admin.delete(f"/api/projects/{b}", params={"version": version}).is_success
    assert all(row["id"] != b for row in admin.get("/api/projects").json()["projects"])
    assert admin.get("/api/state", params={"project_id": b}).status_code in (403, 404)
    with db.reading() as con:
        assert con.execute("SELECT title FROM tickets WHERE id=?", (b_feedback["ticket_id"],)).fetchone()[0] == "B issue"


def test_queued_run_keeps_its_project(clients, monkeypatch):
    admin, _ = clients
    pid = create(admin, "Membership", ai={
        "version": 1, "engine": "api", "provider": "OpenAI-compatible", "base_url": "https://provider.example/v1",
        "model": "member-model", "api_key": "test-model-key",
    }, browser_settings={
        "version": 1, "enabled": True, "auto_reproduce": True,
        "target_url": "https://members.example/", "auth_mode": "form",
        "username": "test-member", "password": "test-browser-secret",
    })
    admin.put("/api/codex-settings", params={"project_id": pid}, json={"enabled": True}).raise_for_status()
    ticket = submit(admin, pid, "Membership page fails to load")
    second = create(admin, "Other client")
    assert not admin.get("/api/state", params={"project_id": second}).json()["browser_runs"]
    queued = browser_jobs.claim_next()
    assert queued and queued["ticket_id"] == ticket["ticket_id"]

    async def fake_browser(payload, stored_plan=None):
        assert db.project_id() == pid
        assert tuple(jobs.configuration()) == ("https://provider.example/v1", "test-model-key", "member-model")
        assert payload["target_url"] == "https://members.example/"
        assert payload["credentials"] == {"username": "test-member", "password": "test-browser-secret"}
        return {"outcome": "inconclusive", "summary": "Inspected", "steps": [], "screenshots": [], "model_used": True}

    monkeypatch.setattr(browser_runner, "execute_run", fake_browser)
    with db.project_scope(second):
        browser_jobs.run_job(queued)
    result = admin.get(f"/api/browser-runs/{queued['id']}", params={"project_id": pid})
    assert result.json()["status"] == "succeeded", result.text
    assert admin.get(f"/api/browser-runs/{queued['id']}", params={"project_id": second}).status_code == 404
    assert "test-model-key" not in admin.get(f"/api/projects/{pid}/settings").text
    assert "test-browser-secret" not in admin.get(f"/api/projects/{pid}/settings").text


def test_saved_ai_profiles_switch_off_and_project_boundaries(clients):
    admin, member = clients
    pid = create(admin, "Model connections")
    params = {"project_id": pid}
    key_a, key_b = "openai-test-secret", "gemini-test-secret"
    endpoint = "/api/ai-settings"
    result = admin.put(endpoint, params=params, json={
        "version": 1, "active_profile": "gemini", "profiles": {
            "openai": {"model": "openai-model", "api_key": key_a},
            "gemini": {"model": "gemini-model", "api_key": key_b},
        }})
    assert result.is_success, result.text
    assert key_a not in result.text and key_b not in result.text
    settings = result.json()
    assert settings["version"] == 2 and settings["active_profile"] == "gemini"
    assert settings["profiles"]["openai"]["configured"] and settings["profiles"]["gemini"]["configured"]
    assert admin.get("/api/state", params=params).json()["ai"] == settings
    assert "ai" not in member.get("/api/state").json()
    assert member.put(endpoint, json={"version": 1, "active_profile": "off"}).status_code == 403
    with db.project_scope(pid):
        assert jobs.configuration() == ("https://generativelanguage.googleapis.com/v1beta/openai", key_b, "gemini-model")
        denied = admin.put(endpoint, params=params, json={
            "version": 2, "active_profile": "gemini", "profiles": {"gemini": {"base_url": "https://another.example"}}})
        assert denied.status_code == 422
        assert admin.put(endpoint, params=params, json={"version": 2, "active_profile": "off"}).is_success
        assert jobs.configuration() is None
        assert admin.put(endpoint, params=params, json={"version": 2, "active_profile": "gemini"}).status_code == 409
        assert admin.put(endpoint, params=params, json={"version": 3, "active_profile": "openai"}).is_success
        assert jobs.configuration() == ("https://api.openai.com/v1", key_a, "openai-model")
        ticket = submit(admin, pid, "Check selection for queued work")
        queued = admin.post(f"/api/tickets/{ticket['ticket_id']}/analyze", params=params)
        assert queued.status_code == 202, queued.text
        assert admin.put(endpoint, params=params, json={"version": 4, "active_profile": "gemini"}).status_code == 409
        edited = admin.put(endpoint, params=params, json={
            "version": 4, "active_profile": "openai", "profiles": {"gemini": {"model": "other-gemini", "clear_api_key": True}}})
        assert edited.is_success and not edited.json()["profiles"]["gemini"]["has_api_key"]
    with db.project_scope(create(admin, "Independent client")):
        assert jobs.configuration() is None


def test_legacy_ai_row_and_environment_migrate_on_edit(clients, monkeypatch):
    from backend import ai_config, browser_config
    admin, _ = clients
    pid = create(admin, "Legacy client")
    baseline_key = "legacy-test-key"
    with db.transaction() as con:
        # Recreate the original six-column schema and exercise startup migration.
        con.execute("DROP TABLE ai_settings")
        con.execute("""CREATE TABLE ai_settings(project_id INTEGER PRIMARY KEY,
            provider TEXT NOT NULL,base_url TEXT NOT NULL,model TEXT NOT NULL,key_ciphertext BLOB,version INTEGER NOT NULL)""")
        stored_key = browser_config._fernet(create=True).encrypt(baseline_key.encode())
        con.execute("INSERT INTO ai_settings VALUES(?,?,?,?,?,?)",
                    (pid, "Legacy gateway", "https://gateway.example/v1", "old-model", stored_key, 7))
        ai_config.init_schema(con)
    legacy = admin.get("/api/projects/%s/settings" % pid).json()["ai"]
    assert legacy["active_profile"] == "custom" and legacy["version"] == 7 and legacy["has_api_key"]
    with db.project_scope(pid):
        assert jobs.configuration() == ("https://gateway.example/v1", baseline_key, "old-model")
        changed_host = admin.put("/api/ai-settings", params={"project_id": pid}, json={
            "version": 7, "active_profile": "custom", "profiles": {"custom": {"base_url": "https://new.example/v1"}}})
        assert changed_host.status_code == 422
        assert admin.put("/api/ai-settings", params={"project_id": pid}, json={"version": 7, "active_profile": "off"}).is_success
        assert jobs.configuration() is None
        assert admin.put("/api/ai-settings", params={"project_id": pid}, json={"version": 8, "active_profile": "custom"}).is_success
        assert jobs.configuration() == ("https://gateway.example/v1", baseline_key, "old-model")
        with db.reading() as con:
            assert con.execute("SELECT key_ciphertext FROM ai_settings WHERE project_id=?", (pid,)).fetchone()[0] is None
            assert con.execute("SELECT key_ciphertext FROM ai_profiles WHERE project_id=? AND profile='custom'", (pid,)).fetchone()[0] == stored_key

    monkeypatch.setenv("QA_AI_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("QA_AI_API_KEY", "original-env-secret")
    monkeypatch.setenv("QA_AI_MODEL", "env-model")
    monkeypatch.setenv("QA_AI_REASONING_EFFORT", "low")
    with db.project_scope(1):
        original = jobs.configuration()
        assert original == ("https://api.openai.com/v1", "original-env-secret", "env-model")
        assert jobs.generation_options(original[0], original[2], 500) == {"reasoning_effort": "low", "max_completion_tokens": 500}
        assert jobs.generation_options(ai_config.PRESETS["gemini"][1], "gemini-model", 500) == {"max_tokens": 500}
        assert admin.put("/api/ai-settings", json={"version": 1, "active_profile": "off"}).is_success
        assert jobs.configuration() is None
        monkeypatch.setenv("QA_AI_API_KEY", "new-env-value")
        assert admin.put("/api/ai-settings", json={"version": 2, "active_profile": "openai"}).is_success
        assert jobs.configuration() == original


def test_ai_key_reveal_is_explicit_and_scoped(clients, monkeypatch):
    admin, member = clients
    monkeypatch.setenv("QA_AI_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("QA_AI_MODEL", "test-model")
    monkeypatch.setenv("QA_AI_API_KEY", "test-deployment-secret")
    uid = member.get("/api/auth/me").json()["id"]
    pid = create(admin, "Private project", ai={
        "version": 1, "active_profile": "off", "profiles": {
            "openai": {"api_key": "test-project-secret"},
            "gemini": {"api_key": "test-other-model"},
        }})
    path = "/api/ai-settings/openai/reveal"
    params = {"project_id": pid}
    assert admin.post(path).status_code == 400
    with TestClient(app) as anonymous:
        assert anonymous.post(path, params=params).status_code == 401
    assert member.post(path, params=params).status_code == 403
    assert member.post(path, params={"project_id": 1}).status_code == 403
    assert admin.post(path, params=params, headers={"Origin": "https://unrelated.example"}).status_code == 403
    assert admin.post(path, params=params, headers={"X-Project-Id": "1"}).status_code == 400

    assert admin.put(f"/api/projects/{pid}", json={
        "name": "Private project", "version": 1, "members": [{"user_id": uid, "role": "staff"}]
    }).is_success
    assert member.post(path, params=params).status_code == 403
    assert admin.patch(f"/api/users/{uid}", params=params, json={"role": "admin"}).is_success
    revealed = member.post(path, headers={"X-Project-Id": str(pid)})
    assert revealed.json() == {"api_key": "test-project-secret"}
    assert revealed.headers["cache-control"] == "no-store"
    assert member.post("/api/ai-settings/gemini/reveal", params=params).json() == {"api_key": "test-other-model"}
    assert member.post("/api/ai-settings/custom/reveal", params=params).status_code == 404
    for response in (member.get("/api/state", params=params), member.get(f"/api/projects/{pid}/settings")):
        assert response.json()["ai"]["can_reveal_key"]
        assert "test-project-secret" not in response.text and "test-other-model" not in response.text
    assert member.put("/api/ai-settings", params=params, json={
        "version": 2, "active_profile": "off", "profiles": {"openai": {"clear_api_key": True}}}).is_success
    assert member.post(path, params=params).status_code == 404

    # The first project's inherited deployment key stays workspace-admin-only after migration.
    first = {"project_id": 1}
    assert admin.patch(f"/api/users/{uid}", params=first, json={"role": "admin"}).is_success
    assert not member.get("/api/state", params=first).json()["ai"]["can_reveal_key"]
    assert not member.get("/api/projects/1/settings").json()["ai"]["can_reveal_key"]
    assert member.post(path, params=first).status_code == 403
    assert admin.post(path, params=first).json() == {"api_key": "test-deployment-secret"}
    assert member.put("/api/ai-settings", params=first, json={"version": 1, "active_profile": "off"}).is_success
    monkeypatch.delenv("QA_AI_API_KEY")
    assert member.post(path, params=first).status_code == 403
    assert admin.post(path, params=first).json() == {"api_key": "test-deployment-secret"}
    version = admin.get(f"/api/projects/{pid}/settings").json()["version"]
    assert admin.delete(f"/api/projects/{pid}", params={"version": version}).is_success
    assert admin.post(path, params=params).status_code == 403


def test_ai_switch_routes_analysis_and_browser_requests(clients, monkeypatch):
    import asyncio
    import json
    import httpx
    from backend import generic_runner

    admin, _ = clients
    pid = create(admin, "Provider routing", ai={
        "version": 1, "engine": "api", "active_profile": "openai", "profiles": {
            "openai": {"model": "model-a", "api_key": "secret-a"},
            "gemini": {"model": "model-b", "api_key": "secret-b"},
            "custom": {"model": "model-c", "api_key": "secret-c", "base_url": "https://gateway.example/v1/chat/completions/"},
        }})
    seen = []

    def provider(request):
        body = json.loads(request.content)
        seen.append((str(request.url), request.headers["Authorization"], body["model"]))
        data = {"module": "Forms", "summary": "Check the form", "missing_info": [],
                "reproduction_steps": [], "duplicate_candidates": []}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(data)}}]})

    original_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(provider), **kwargs))
    with db.project_scope(pid):
        for index, profile in enumerate(("openai", "gemini", "custom")):
            if index:
                assert admin.put("/api/ai-settings", params={"project_id": pid}, json={"version": index + 1, "active_profile": profile}).is_success
            asyncio.run(jobs.call_provider({"candidate_tickets": []}))
            asyncio.run(generic_runner.model_json("Browser check", {}, jobs.Analysis))
    assert seen == [
        ("https://api.openai.com/v1/chat/completions", "Bearer secret-a", "model-a"),
        ("https://api.openai.com/v1/chat/completions", "Bearer secret-a", "model-a"),
        ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "Bearer secret-b", "model-b"),
        ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "Bearer secret-b", "model-b"),
        ("https://gateway.example/v1/chat/completions", "Bearer secret-c", "model-c"),
        ("https://gateway.example/v1/chat/completions", "Bearer secret-c", "model-c"),
    ]


def test_api_profiles_are_dormant_until_explicitly_enabled(clients):
    admin, _ = clients
    project = create(admin, "Saved optional Gemini", ai={
        "version": 1, "active_profile": "gemini",
        "profiles": {"gemini": {"model": "test-model", "api_key": "local-test-value"}},
    })
    scope = {"project_id": project}
    state = admin.get("/api/state", params=scope).json()
    assert state["ai_engine"] == "codex"
    assert state["ai"]["profiles"]["gemini"]["has_api_key"]
    saved = {"version": state["ai"]["version"], "active_profile": "gemini"}
    assert admin.put("/api/ai-settings", params=scope, json={**saved, "engine": "api"}).json()["engine"] == "api"
    assert admin.get("/api/state", params=scope).json()["ai_engine"] == "api"
    assert admin.get("/api/state").json()["ai_engine"] == "codex"
    assert admin.put("/api/ai-settings", params=scope, json={**saved, "engine": "codex"}).status_code == 409
    disabled = admin.put("/api/ai-settings", params=scope, json={
        **saved, "version": saved["version"] + 1, "engine": "codex"}).json()
    assert disabled["engine"] == "codex" and disabled["profiles"]["gemini"]["has_api_key"]
    assert admin.put("/api/ai-settings", json={"version": 1, "engine": "api", "active_profile": "off"}).status_code == 422
