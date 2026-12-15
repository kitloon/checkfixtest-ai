"""Mocked-provider tests: these do not claim a real model call occurred."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import ai_engine, browser_config, claude_cli, codex_cli, db, jobs, report_delivery, source_context
from backend.auth import staff


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("QA_AI_BASE_URL", "https://ai.example/v1")
    monkeypatch.setenv("QA_AI_API_KEY", "test-secret-do-not-leak")
    monkeypatch.setenv("QA_AI_MODEL", "test-model")
    db.migrate()
    with db.transaction() as con:
        jobs.init_schema(con)
        source_context.init_schema(con)
        browser_config.init_schema(con)
        report_delivery.init_schema(con)
        for i in (1, 2):
            con.execute("INSERT INTO tickets(id,title,status,version,created_at,updated_at) VALUES(?,?,'New',1,?,?)", (i, 'Issue '+str(i), db.now(), db.now()))
    jobs._stop.clear()
    yield
    jobs._stop.set()


@pytest.fixture
def client(database):
    app = FastAPI()
    app.include_router(jobs.router)
    app.dependency_overrides[staff] = lambda: {"id": 1, "role": "staff"}
    with TestClient(app) as client:
        yield client


def test_unconfigured_and_unknown_ticket(client, monkeypatch):
    with db.transaction() as con:
        ai_engine.set_engine(con, 1, "api")
    monkeypatch.delenv("QA_AI_API_KEY")
    assert client.post('/api/tickets/1/analyze').status_code == 503
    monkeypatch.setenv("QA_AI_API_KEY", 'secret')
    assert client.post('/api/tickets/999/analyze').status_code == 404


def test_enqueue_concurrency_deduplicates_active_jobs(database):
    with ThreadPoolExecutor(max_workers=6) as pool:
        ids = list(pool.map(lambda _: jobs.enqueue(1, {})['id'], range(6)))
    assert len(set(ids)) == 1
    with db.reading() as con:
        assert con.execute('SELECT count(*) FROM jobs').fetchone()[0] == 1


@pytest.mark.parametrize("engine,runner", [("codex", codex_cli), ("claude", claude_cli)])
def test_real_job_lifecycle_mocked_model(client, monkeypatch, engine, runner):
    with db.transaction() as con:
        ai_engine.set_engine(con, 1, engine)
    created = client.post('/api/tickets/1/analyze').json()
    expected = {"module": "Rewards", "summary": "Needs reproduction", "missing_info": [], "reproduction_steps": ["Open rewards"], "duplicate_candidates": [2]}
    def codex(payload, system, model, **kwargs):
        assert payload['ticket']['id'] == 1
        assert "_analysis_context" not in payload
        assert "test-secret-do-not-leak" not in json.dumps(payload)
        return model.model_validate(expected)
    monkeypatch.setattr(runner, 'call_typed', codex)
    monkeypatch.setattr(jobs, 'call_provider', lambda *_: pytest.fail('Unexpected optional API call'))
    claimed = jobs.claim_next()
    assert jobs.claim_next() is None
    jobs.run_job(claimed)
    result = client.get('/api/jobs/'+str(created['id'])).json()
    assert result['status'] == 'succeeded'
    assert result['result'] == expected
    assert not result['stale']
    with db.transaction() as con:
        assert con.execute('SELECT status FROM tickets WHERE id=1').fetchone()[0] == 'New'
        con.execute('UPDATE tickets SET version=2 WHERE id=1')
    assert client.get('/api/jobs/'+str(created['id'])).json()['stale']


def test_failure_retries_bounded_and_sanitized(client, monkeypatch):
    with db.transaction() as con:
        ai_engine.set_engine(con, 1, "api")
    row = client.post('/api/tickets/1/analyze').json()
    async def provider(payload):
        raise jobs.ProviderFailure('Provider unavailable.', True)
    monkeypatch.setattr(jobs, 'call_provider', provider)
    jobs.run_job(jobs.claim_next())
    result = client.get('/api/jobs/'+str(row['id'])).json()
    assert result['status'] == 'failed'
    assert result['attempts'] == 2
    assert result['error'] == 'Provider unavailable.'
    assert 'test-secret' not in json.dumps(result)


def test_restart_marks_interrupted_and_preserves_queued(client):
    first = client.post('/api/tickets/1/analyze').json()
    jobs.claim_next()
    second = client.post('/api/tickets/2/analyze').json()
    jobs.recover_interrupted()
    assert client.get('/api/jobs/'+str(first['id'])).json()['status'] == 'failed'
    assert client.get('/api/jobs/'+str(second['id'])).json()['status'] == 'queued'
    assert jobs.claim_next()['id'] == second['id']


@pytest.mark.parametrize("revoke", [False, True])
def test_codex_uses_report_photo_and_only_currently_shared_source(client, monkeypatch, tmp_path, revoke):
    root = tmp_path / "sample_app"
    root.mkdir()
    (root / "checkout.ts").write_text("export const checkout = 'test product button';")
    with db.transaction() as con:
        con.execute("INSERT INTO project_source(project_id,root,ai_excerpts) VALUES(1,?,1)", (str(root),))
        con.execute("""INSERT INTO users(id,email,name,password_hash,role,created_at)
            VALUES(4,'reporter@example.test','Reporter','unused','customer',?)""", (db.now(),))
        fid = con.execute("""INSERT INTO feedback(user_id,ticket_id,description,created_at,idempotency_key,payload_hash)
            VALUES(4,1,'checkout button missing',?,'test','test')""", (db.now(),)).lastrowid
        con.execute("INSERT INTO photos(feedback_id,content,mime,filename) VALUES(?,?,'image/jpeg','report.jpg')",
                    (fid, b"project screenshot"))
    monkeypatch.delenv("QA_AI_API_KEY")
    created = client.post("/api/tickets/1/analyze")
    assert created.status_code == 202
    if revoke:
        with db.transaction() as con:
            con.execute("UPDATE project_source SET ai_excerpts=0")
    def codex(payload, system, model, image_path):
        assert image_path.read_bytes() == b"project screenshot"
        assert ("source_excerpts" in payload) == (not revoke)
        if not revoke:
            assert "test product button" in payload["source_excerpts"][0]["excerpt"]
        return model(module="Checkout", summary="Check the button", missing_info=[], reproduction_steps=[], duplicate_candidates=[])
    monkeypatch.setattr(codex_cli, "call_typed", codex)
    jobs.run_job(jobs.claim_next())
    assert client.get("/api/jobs/" + str(created.json()["id"])).json()["status"] == "succeeded"


def test_codex_failure_shows_reason_without_falling_back_to_api(client, monkeypatch):
    def missing_cli(*args, **kwargs):
        raise codex_cli.CodexError("Codex sign-in is required on the QA Pilot server.")
    monkeypatch.setattr(codex_cli, "call_typed", missing_cli)
    monkeypatch.setattr(jobs, "call_provider", lambda *_: pytest.fail("Unexpected optional API call"))
    created = client.post("/api/tickets/1/analyze").json()
    jobs.run_job(jobs.claim_next())
    result = client.get("/api/jobs/" + str(created["id"])).json()
    assert (result["status"], result["attempts"]) == ("failed", 1)
    assert "Codex sign-in is required" in result["error"]


def test_queued_codex_job_never_switches_to_api(client, monkeypatch):
    created = client.post("/api/tickets/1/analyze").json()
    with db.transaction() as con:
        ai_engine.set_engine(con, 1, "api")
    monkeypatch.setattr(jobs, "call_provider", lambda *_: pytest.fail("Unexpected optional API call"))
    jobs.run_job(jobs.claim_next())
    result = client.get("/api/jobs/" + str(created["id"])).json()
    assert result["status"] == "failed" and "provider changed" in result["error"]


def test_invalid_output_and_unknown_candidates(database, monkeypatch):
    original = httpx.AsyncClient
    output = {"module": "Rewards", "summary": "Check", "missing_info": [], "reproduction_steps": [], "duplicate_candidates": [999]}
    def handle(request):
        assert request.headers['authorization'].startswith('Bearer ')
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(output)}}]})
    monkeypatch.setattr(jobs.httpx, 'AsyncClient', lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    with pytest.raises(jobs.ProviderFailure, match='unknown candidate'):
        asyncio.run(jobs.call_provider({'candidate_tickets': [{'id': 2}]}))
    output['duplicate_candidates'] = [2]
    assert asyncio.run(jobs.call_provider({'candidate_tickets': [{'id': 2}]}))['duplicate_candidates'] == [2]
    output['status'] = 'Fixed'
    with pytest.raises(jobs.ProviderFailure, match='invalid structured'):
        asyncio.run(jobs.call_provider({'candidate_tickets': [{'id': 2}]}))


def test_authentication_is_required(database):
    app = FastAPI()
    app.include_router(jobs.router)
    with TestClient(app) as client:
        assert client.post('/api/tickets/1/analyze').status_code == 401
        assert client.get('/api/jobs/1').status_code == 401


def test_rule_revision_makes_analysis_stale(client):
    created = client.post('/api/tickets/1/analyze').json()
    assert not created['stale']
    with db.transaction() as con:
        con.execute("UPDATE project SET version=version+1 WHERE id=1")
    assert client.get('/api/jobs/'+str(created['id'])).json()['stale']


def test_customer_cannot_access_analysis(database):
    import hashlib
    import time
    from backend.auth import COOKIE
    app = FastAPI()
    app.include_router(jobs.router)
    with db.transaction() as con:
        user_id = con.execute("INSERT INTO users(email,name,password_hash,role,created_at) VALUES('customer@example.com','Customer','unused','customer',?)", (db.now(),)).lastrowid
        con.execute("INSERT INTO sessions VALUES(?,?,?)", (hashlib.sha256(b'test-session').hexdigest(),user_id,time.time()+60))
    with TestClient(app) as client:
        client.cookies.set(COOKIE, 'test-session')
        assert client.post('/api/tickets/1/analyze').status_code == 403
        assert client.get('/api/jobs/1').status_code == 403
