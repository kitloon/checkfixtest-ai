"""Report delivery runs only against fake transports and a fresh local database."""
import socket

import pytest
from fastapi.testclient import TestClient

from backend import browser_jobs, db, jobs, report_delivery as delivery
from backend.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_DATA_DIR", str(tmp_path))
    for module in (jobs, browser_jobs, delivery):
        monkeypatch.setattr(module, "start_worker", lambda: None)
        monkeypatch.setattr(module, "stop_worker", lambda: None)
    with TestClient(app) as client:
        assert client.post("/api/auth/setup", json={
            "email": "admin@example.test", "password": "admin-password", "name": "Admin"
        }).is_success
        yield client


def settings(client, pid, **body):
    response = client.put("/api/report-connections", params={"project_id": pid}, json=body)
    assert response.is_success, response.text
    return response.json()


def submit(client, pid, key):
    response = client.post("/api/feedback", params={"project_id": pid}, data={
        "description": "Login did not finish", "expected": "Show dashboard", "idempotency_key": key
    })
    assert response.is_success, response.text
    return response.json()


def recent(client, pid):
    return client.get("/api/report-connections", params={"project_id": pid}).json()["delivery"]["recent"]


def test_project_delivery_routing_and_idempotency(client, monkeypatch):
    submit(client, 1, "off-report")
    assert recent(client, 1) == []
    config = settings(client, 1, mode="trello", trello_list_id="a" * 24,
                      trello_key="private_trello_key", trello_token="private_trello_token")
    assert config["has_trello_key"] and config["has_trello_token"]
    assert "private_trello" not in str(config)
    pid = client.post("/api/projects", json={"name": "Customer B"}).json()["id"]
    endpoint = "https://api.example.test/reports/private_path_token"
    settings(client, pid, mode="webhook", webhook_url=endpoint, webhook_token="private_webhook_token")
    first = submit(client, 1, "local-idempotency-key")
    assert submit(client, 1, "local-idempotency-key") == first
    second = submit(client, pid, "local-idempotency-key")

    with db.reading() as con:
        rows = con.execute("SELECT * FROM report_delivery_settings").fetchall()
        assert "private_" not in str([tuple(row) for row in rows])
    sent = []
    def capture(url, headers, payload):
        sent.append((url, dict(headers), dict(payload)))
        return 201
    monkeypatch.setattr(delivery, "_send", capture)
    with db.project_scope(pid):
        assert delivery.process_one()
    with db.project_scope(1):
        assert delivery.process_one()
        assert not delivery.process_one()
    trello, webhook = sent
    assert trello[0] == delivery.TRELLO_CARDS
    assert "private_trello_token" in trello[1]["Authorization"]
    assert trello[2]["idList"] == "a" * 24
    assert f"QA-{first['ticket_id']}" in trello[2]["name"]
    assert "Show dashboard" in trello[2]["desc"]
    assert webhook[0] == endpoint
    assert webhook[1]["Authorization"] == "Bearer private_webhook_token"
    assert webhook[1]["Idempotency-Key"] == f"qa-pilot-{pid}-{second['id']}"
    assert webhook[2]["event"] == "report.created"
    assert webhook[2]["project_id"] == pid and webhook[2]["ticket_id"] == second["ticket_id"]
    assert "email" not in webhook[2] and "photo" not in webhook[2]
    for project, feedback in ((1, first), (pid, second)):
        [item] = recent(client, project)
        assert item["feedback_id"] == feedback["id"] and item["status"] == "sent"


def test_deliveries_cancel_and_retry_safely(client, monkeypatch):
    config = settings(client, 1, mode="webhook", webhook_url="https://a.example.test/submit")
    submit(client, 1, "old-destination")
    config = settings(client, 1, version=config["version"], mode="webhook", webhook_url="https://b.example.test/submit")
    assert config["recent"][0]["status"] == "cancelled"
    assert not delivery.process_one()
    submit(client, 1, "new-destination")
    monkeypatch.setattr(delivery, "_send", lambda *args: 401)
    assert delivery.process_one()
    [item, _] = recent(client, 1)
    assert item["status"] == "failed" and item["retryable"]
    retry = f"/api/report-deliveries/{item['id']}/retry"
    pid = client.post("/api/projects", json={"name": "Other"}).json()["id"]
    assert client.post(retry, params={"project_id": pid}).status_code == 404
    with TestClient(app, raise_server_exceptions=False) as member:
        assert member.post("/api/auth/register", json={"email":"member@example.test","name":"Member",
                                                       "password":"member-password"}).is_success
        assert member.post(retry, params={"project_id": 1}).status_code == 403
    settings(client, 1, version=config["version"], mode="webhook", webhook_token="replacement")
    assert client.post(retry, params={"project_id": 1}).is_success
    monkeypatch.setattr(delivery, "_send", lambda *args: 503)
    assert delivery.process_one()
    assert not recent(client, 1)[0]["retryable"]
    assert client.post(retry, params={"project_id": 1}).status_code == 409


def test_changing_trello_list_only_routes_new_reports(client, monkeypatch):
    sent = []
    def capture(url, headers, payload):
        sent.append(payload["idList"])
        return 201

    monkeypatch.setattr(delivery, "_send", capture)
    other = client.post("/api/projects", json={"name": "Another client"}).json()["id"]
    saved = settings(client, 1, mode="trello", trello_list_id="a" * 24,
                     trello_key="first-key", trello_token="first-token")
    settings(client, other, mode="trello", trello_list_id="c" * 24,
             trello_key="other-key", trello_token="other-token")
    submit(client, 1, "already-delivered")
    assert delivery.process_one()
    submit(client, 1, "pending-when-switched")
    settings(client, 1, version=saved["version"], mode="trello", trello_list_id="b" * 24)
    submit(client, other, "independent-client")
    submit(client, 1, "after-list-switch")
    while delivery.process_one():
        pass
    assert sent == ["a" * 24, "c" * 24, "b" * 24]
    assert [row["status"] for row in recent(client, 1)] == ["sent", "cancelled", "sent"]


def test_local_addresses_rejected_before_connect(client, monkeypatch):
    for endpoint in ("http://example.test", "https://localhost/path", "https://127.0.0.1/path", "https://[::1]/path"):
        response = client.put("/api/report-connections", json={"mode":"webhook", "webhook_url":endpoint})
        assert response.status_code == 422
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
        (socket.AF_INET,socket.SOCK_STREAM,0,"",("10.0.2.3",443))])
    monkeypatch.setattr(socket, "socket", lambda *args, **kwargs: pytest.fail("private network connection"))
    with pytest.raises(delivery.DeliveryFailure, match="resolve to a public address"):
        delivery._send("https://test.example/path", {}, {})
