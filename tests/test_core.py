import io
import uuid

import pytest
from fastapi.testclient import TestClient
from PIL import Image


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("QA_DATA_DIR", str(tmp_path))
    from backend.main import app
    with TestClient(app) as admin:
        setup = admin.post("/api/auth/setup", json={"email": "admin@example.com", "password": "long-password-123", "name": "Admin"})
        assert setup.status_code == 200
        yield app, admin


def customer(app, email):
    c = TestClient(app)
    r = c.post("/api/auth/register", json={"email": email, "password": "long-password-123", "name": email.split("@")[0]})
    assert r.status_code == 200, r.text
    return c


def submit(c, description="A broken button", photo=False, key=None):
    data = {"description": description, "idempotency_key": key or str(uuid.uuid4())}
    files = {}
    if photo:
        image = io.BytesIO()
        Image.new("RGB", (4, 4), "red").save(image, format="PNG")
        files["photo"] = ("proof.png", image.getvalue(), "image/png")
    return c.post("/api/feedback", data=data, files=files)


def tickets(c):
    return {t["id"]: t for t in c.get("/api/state").json()["tickets"]}


def test_roles_photos_and_origin(env):
    app, admin = env
    alice, bob = customer(app, "alice@example.com"), customer(app, "bob@example.com")
    f = submit(alice, photo=True).json()
    assert alice.get(f["photo_url"]).status_code == 200
    assert bob.get(f["photo_url"]).status_code == 404
    assert admin.get(f["photo_url"]).status_code == 200
    assert bob.get("/api/state").json()["feedback"] == []
    state = alice.get("/api/state").json()
    assert state["tickets"] == state["users"] == state["jobs"] == []
    assert len(state["feedback"]) == 1
    assert alice.post(f"/api/tickets/{f['ticket_id']}/transition", json={"version": 1, "status": "Confirmed", "evidence": "proof"}).status_code == 403
    assert alice.put("/api/project", json={"version": 1, "name": "x"}).status_code == 403
    assert admin.post("/api/auth/setup", json={"email": "x@ex.com", "password": "long-password-123", "name": "x"}).status_code == 409
    assert alice.post("/api/auth/logout", headers={"Origin": "https://attacker.example"}).status_code == 403
    assert alice.post("/api/auth/logout").status_code == 200
    assert alice.get("/api/auth/me").status_code == 401


def test_submission_idempotency_validation(env):
    app, admin = env
    c = customer(app, "a@example.com")
    key = str(uuid.uuid4())
    a = submit(c, key=key).json()
    b = submit(c, key=key).json()
    assert a["id"] == b["id"]
    assert submit(c, "Changed payload", key=key).status_code == 409
    assert submit(c, "Another report").json()["id"] != a["id"]
    assert submit(c, " ").status_code == 422
    invalid = c.post("/api/feedback", data={"description": "x", "idempotency_key": str(uuid.uuid4())},
                     files={"photo": ("bad.png", b"not-an-image", "image/png")})
    assert invalid.status_code == 422
    assert c.post("/api/feedback", headers={"Content-Length": str(14 * 1024 * 1024)}).status_code == 413
    assert len(c.get("/api/state").json()["feedback"]) == 2


def test_workflow_and_reopen_requires_fresh_retest(env):
    app, admin = env
    admin.put("/api/codex-settings", json={"auto_confirm_enabled": False}).raise_for_status()
    f = submit(admin).json()
    tid = f["ticket_id"]
    def transition(status, version, evidence=""):
        return admin.post(f"/api/tickets/{tid}/transition", json={"status": status, "version": version, "evidence": evidence})
    assert transition("Confirmed", 1).status_code == 422
    t = transition("Confirmed", 1, "Manual reproduction log").json()
    assert transition("Fixing", 1).status_code == 409
    assert transition("Testing", t["version"]).status_code == 409
    t = transition("Fixing", t["version"]).json()
    assert transition("Fixed", t["version"]).status_code == 409
    def verify(outcome, version):
        return admin.post(f"/api/tickets/{tid}/verify", json={"outcome": outcome, "version": version, "build_version": "2.0", "evidence": "Observed and checked"})
    assert verify("Passed", t["version"]).status_code == 409
    t = transition("Testing", t["version"]).json()
    assert t["status"] == "Testing"
    assert transition("Fixed", t["version"]).status_code == 409
    t = verify("Failed", t["version"]).json()
    assert t["status"] == "Testing"
    assert t["history"][0]["data"]["stage"] == "Testing"
    t = verify("Passed", t["version"]).json()
    assert t["status"] == "Fixed"
    t = transition("Fixing", t["version"]).json()
    assert t["retest_result"] is None
    assert transition("Fixed", t["version"]).status_code == 409
    assert len([h for h in t["history"] if h["kind"] == "verification"]) == 2


@pytest.mark.parametrize("destination", ["Confirmed", "New"])
def test_return_from_fixing(env, destination):
    _, admin = env
    tid = submit(admin).json()["ticket_id"]
    transition = f"/api/tickets/{tid}/transition"
    fixing = admin.post(transition, json={"status": "Confirmed", "version": 1, "evidence": "Reproduced"}).json()
    assert fixing["status"] == "Fixing"
    testing = admin.post(transition, json={"status": "Testing", "version": fixing["version"]}).json()
    failed = admin.post(f"/api/tickets/{tid}/verify", json={
        "version": testing["version"], "outcome": "Failed", "build_version": "v1", "evidence": "Still broken"
    }).json()
    rework = admin.post(transition, json={"status": "Fixing", "version": failed["version"]}).json()
    assert rework["evidence"] == "Reproduced" and rework["retest_result"] is None and rework["build_version"] is None
    payload = {"status": destination, "version": rework["version"]}
    response = admin.post(transition, json=payload)
    assert response.status_code == 200, response.text
    assert admin.post(transition, json=payload).status_code == 409
    ticket = tickets(admin)[tid]
    assert ticket["status"] == destination and ticket["retest_result"] is None and ticket["build_version"] is None
    assert ticket["evidence"] == ("Reproduced" if destination == "Confirmed" else "")
    event, rework_event, previous = ticket["history"][:3]
    assert event["kind"] == "status_returned" and event["actor"] == "Admin" and event["at"]
    assert event["data"] == {"from_status": "Fixing", "to_status": destination}
    assert rework_event["data"] == {"from_status": "Testing", "to_status": "Fixing"}
    assert previous["kind"] == "verification" and previous["data"]["evidence"] == "Still broken"
    assert admin.post(transition, json={"status": "Fixed", "version": ticket["version"]}).status_code == 409


def test_testing_preserves_fix_submission_and_rolls_back_a_blocked_automatic_check(env, monkeypatch):
    from fastapi import HTTPException

    from backend import browser_jobs, db

    _, admin = env
    admin_id = admin.get("/api/auth/me").json()["id"]
    tid = submit(admin).json()["ticket_id"]
    url = f"/api/tickets/{tid}/transition"
    fixing = admin.post(url, json={"status": "Confirmed", "version": 1, "evidence": "Observed failure"}).json()
    assert fixing["status"] == "Fixing"
    with db.transaction() as con:
        db.event(con, tid, admin_id, "Recorded code fix", "ai_fix_result", {"build_version": "candidate-v2"})
        db.bump(con, tid)
    before = tickets(admin)[tid]
    result_id = before["history"][0]["id"]
    calls = []

    def unavailable(con, ticket_id, user, build_version=""):
        calls.append(ticket_id)
        current = con.execute("SELECT status,version FROM tickets WHERE id=?", (ticket_id,)).fetchone()
        assert tuple(current) == ("Testing", before["version"] + 1)
        assert user["id"] == admin_id and build_version == ""
        db.event(con, ticket_id, admin_id, "Unfinished queue write", "activity")
        raise HTTPException(503, "Test website is unavailable.")

    monkeypatch.setattr(browser_jobs, "enqueue_testing", unavailable)
    admin.put("/api/codex-settings", json={"testing_enabled": True}).raise_for_status()
    payload = {"status": "Testing", "version": before["version"]}
    testing = admin.post(url, json=payload).json()
    assert admin.post(url, json=payload).status_code == 409
    assert calls == [tid] and testing["status"] == "Testing"
    blocked, started = testing["history"][:2]
    assert blocked["kind"] == "browser_queue"
    assert blocked["data"] == {"reason": "Test website is unavailable.", "build_version": "candidate-v2"}
    assert started["kind"] == "testing_started" and started["data"] == {"build_version": "candidate-v2"}
    assert not any(event["message"] == "Unfinished queue write" for event in testing["history"])
    verified = admin.post(f"/api/tickets/{tid}/verify", json={
        "version": testing["version"], "outcome": "Passed", "build_version": "candidate-v2", "evidence": "Verified on test website"
    }).json()
    assert verified["status"] == "Fixed" and verified["history"][0]["data"]["repair_result_id"] == result_id


def test_return_from_confirmed_to_new(env):
    _, admin = env
    admin.put("/api/codex-settings", json={"auto_confirm_enabled": False}).raise_for_status()
    tid = submit(admin).json()["ticket_id"]
    url = f"/api/tickets/{tid}/transition"
    confirmed = admin.post(url, json={"version": 1, "status": "Confirmed", "evidence": "Observed failure"}).json()
    response = admin.post(url, json={"version": confirmed["version"], "status": "New"})
    assert response.status_code == 200, response.text
    ticket = tickets(admin)[tid]
    assert ticket["status"] == "New" and ticket["evidence"] == ""
    event, confirmation = ticket["history"][:2]
    assert event["kind"] == "status_returned" and event["message"] == "Confirmed → New"
    assert event["actor"] == "Admin" and event["at"]
    assert event["data"] == {"from_status": "Confirmed", "to_status": "New"}
    assert confirmation["data"]["evidence"] == "Observed failure"


def test_assignment(env):
    app, admin = env
    bob = customer(app, "bob@example.com")
    report = submit(bob).json()
    t = tickets(admin)[report["ticket_id"]]
    uid = bob.get("/api/auth/me").json()["id"]
    assert admin.post(f"/api/tickets/{t['id']}/assign", json={"version": t["version"], "user_id": uid}).status_code == 422
    assert admin.patch(f"/api/users/{uid}", json={"role": "staff"}).status_code == 200
    assigned = admin.post(f"/api/tickets/{t['id']}/assign", json={"version": t["version"], "user_id": uid})
    assert assigned.status_code == 200
    assert admin.patch(f"/api/users/{admin.get('/api/auth/me').json()['id']}", json={"role": "customer"}).status_code == 409


def test_project_and_context(env):
    app, admin = env
    p = admin.get("/api/state").json()["project"]
    payload = {"version": p["version"], "name": "Member Hub", "website": "https://member.example", "rules": ["Expired vouchers cannot be claimed."], "allowed_origins": ["https://member.example"]}
    assert admin.put("/api/project", json=payload).status_code == 200
    assert admin.put("/api/project", json=payload).status_code == 409
    data = {"description": "A bug", "idempotency_key": str(uuid.uuid4()), "page_url": "https://member.example/rewards?token=secret#private"}
    f = admin.post("/api/feedback", data=data)
    assert f.status_code == 200
    assert f.json()["page_url"] == "https://member.example/rewards"
    data["idempotency_key"] = str(uuid.uuid4())
    data["page_url"] = "https://other.example/page"
    assert admin.post("/api/feedback", data=data).status_code == 422



def test_streamed_request_body_limit(env):
    app, admin = env
    before = len(admin.get("/api/state").json()["feedback"])

    def oversized_stream():
        for _ in range(14):
            yield b"x" * (1024 * 1024)

    # The generator uses Transfer-Encoding: chunked and has no Content-Length.
    response = admin.post("/api/feedback", content=oversized_stream(),
                          headers={"Content-Type": "application/octet-stream"})
    assert response.status_code == 413
    assert response.json()["detail"] == "Request exceeds 13 MB."
    # A dishonest smaller Content-Length cannot bypass actual-byte accounting.
    response = admin.post("/api/feedback", content=oversized_stream(),
                          headers={"Content-Type": "application/octet-stream", "Content-Length": "1"})
    assert response.status_code == 413
    assert len(admin.get("/api/state").json()["feedback"]) == before
    # Small chunked forms still reach the endpoint and retain regular validation.
    response = admin.post("/api/feedback", content=iter([b"description=streamed&", b"idempotency_key=stream-test-123"]),
                          headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert response.status_code == 200
    assert response.json()["description"] == "streamed"
