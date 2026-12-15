"""Cross-request guarantees: restart persistence and competing writes."""
from concurrent.futures import ThreadPoolExecutor
import io
import pytest
from PIL import Image
from fastapi.testclient import TestClient


def account(client, endpoint, email):
    response = client.post(endpoint, json={
        "email": email, "name": email.split("@")[0], "password": "LocalTest-2026!"
    })
    assert response.status_code in (200, 201), response.text
    return response.json()


def test_parallel_submit_and_restart(monkeypatch, tmp_path):
    monkeypatch.setenv("QA_DATA_DIR", str(tmp_path))
    from backend.main import app
    with TestClient(app) as admin:
        account(admin, "/api/auth/setup", "admin@example.test")
        with TestClient(app) as customer:
            account(customer, "/api/auth/register", "customer@example.test")
            photo = io.BytesIO()
            Image.new("RGB", (12, 12), "green").save(photo, "PNG")
            fields = {"description": "A saved report", "expected": "Expected output", "idempotency_key": "same-upload"}
            def submit(_):
                # Separate clients keep HTTP session mutation out of the concurrency test.
                with TestClient(app, cookies=dict(customer.cookies)) as c:
                    return c.post("/api/feedback", data=fields, files={"photo": ("proof.png", photo.getvalue(), "image/png")})
            with ThreadPoolExecutor(max_workers=2) as pool:
                replies = list(pool.map(submit, range(2)))
            assert all(r.status_code in (200, 201) for r in replies), [r.text for r in replies]
            assert replies[0].json()["id"] == replies[1].json()["id"]
            state = customer.get("/api/state").json()
            assert len(state["feedback"]) == 1
            reference = state["feedback"][0]
            assert customer.get(reference["photo_url"]).status_code == 200
        state = admin.get("/api/state").json()
        t = state["tickets"][0]
        body = {"version": t["version"], "status": "Confirmed", "evidence": "Manually reproduced with screenshot"}
        def update(_):
            with TestClient(app, cookies=dict(admin.cookies)) as c:
                return c.post(f"/api/tickets/{t['id']}/transition", json=body)
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(update, range(2)))
        assert sorted(r.status_code for r in replies) == [200, 409]
    with TestClient(app) as restarted:
        assert restarted.post("/api/auth/login", json={"email": "customer@example.test", "password": "LocalTest-2026!"}).status_code == 200
        state = restarted.get("/api/state").json()
        assert len(state["feedback"]) == 1
        assert state["feedback"][0]["status"] == "Fixing"
        assert restarted.get(reference["photo_url"]).status_code == 200


def test_first_admin_race(monkeypatch, tmp_path):
    monkeypatch.setenv("QA_DATA_DIR", str(tmp_path))
    from backend.main import app
    with TestClient(app):
        def setup(i):
            with TestClient(app) as c:
                return c.post("/api/auth/setup", json={"email": f"admin{i}@example.test", "name": "Admin", "password": "LocalTest-2026!"})
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(setup, range(2)))
        assert len([r for r in replies if r.status_code in (200, 201)]) == 1, [r.text for r in replies]
        assert any(r.status_code == 409 for r in replies), [r.text for r in replies]
