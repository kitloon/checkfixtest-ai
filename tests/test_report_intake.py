from contextlib import closing

from fastapi.testclient import TestClient

from backend import browser_jobs, report_delivery
from test_core import customer, env


def test_incoming_key_and_report_lifecycle(env, monkeypatch):
    app, admin = env
    key_url = "/api/report-connections/intake-key"
    member = customer(app, "member@example.test")
    other = admin.post("/api/projects", json={"name": "Second project"}).json()["id"]
    target = f"/api/incoming/{other}/reports"
    selection = {"project_id": other}
    payload = {"external_id": "CRM-78", "description": "Login fails", "expected": "Dashboard opens"}
    assert member.get("/api/report-connections").status_code == 403
    assert member.post(key_url, json={"version": 1}).status_code == 403
    assert admin.get("/api/report-connections", params=selection).json()["intake"] == {"enabled": False, "version": 1}
    assert admin.post(target, json=payload).status_code == 401
    issued = admin.post(key_url, params=selection, json={"version": 1}).json()
    assert issued["token"] not in admin.get("/api/report-connections", params=selection).text
    assert admin.post(key_url, params=selection, json={"version": issued["version"]}).status_code == 409

    def unexpected_job(*args):
        raise AssertionError("An imported report triggered automation or outbound delivery")

    monkeypatch.setattr(browser_jobs, "enqueue_auto", unexpected_job)
    monkeypatch.setattr(report_delivery, "enqueue", unexpected_job)
    with closing(TestClient(app, headers={"Authorization": "Bearer " + issued["token"]})) as source:
        assert source.get("/api/state", params=selection).status_code == 401
        assert source.post("/api/incoming/1/reports", json=payload).status_code == 401
        assert source.post(target, json=payload, headers={"X-Project-ID": "1"}).status_code == 400
        assert source.post(target, json={**payload, "external_id": " "}).status_code == 422
        first = source.post(target, json=payload)
        assert first.is_success, first.text
        result = first.json()
        assert result["project_id"] == other
        assert source.post(target, json=payload).json() == result
        assert source.post(target, json={**payload, "description": "Different report"}).status_code == 409
        revoked = admin.delete(key_url, params={**selection, "version": issued["version"]}).json()
        assert not revoked["enabled"]
        assert source.post(target, json=payload).status_code == 401
        replacement = admin.post(key_url, params=selection, json={"version": revoked["version"]}).json()
        source.headers["Authorization"] = "Bearer " + replacement["token"]
        assert source.post(target, json=payload).json() == result
        state = admin.get("/api/state", params=selection).json()
        assert [record["user_name"] for record in state["feedback"]] == ["Project API"]
        assert [ticket["status"] for ticket in state["tickets"]] == ["New"]
        settings = admin.get(f"/api/projects/{other}/settings").json()
        assert all(user["name"] != "Project API" for user in settings["users"])
        assert member.get("/api/state").json()["feedback"] == []
        assert admin.delete(f"/api/projects/{other}", params={"version": settings["version"]}).is_success
        assert source.post(target, json=payload).status_code == 401
