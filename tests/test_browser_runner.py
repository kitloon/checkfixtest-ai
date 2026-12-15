"""Real Chromium fixture checks with mocked plan generation, NOT real-model proof."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from pydantic import ValidationError

from backend import ai_engine, browser_runner as runner, claude_cli, codex_cli

PLAN = {"supported": True, "reason": "Expired vouchers must be blocked.", "precondition": "Expired",
        "actions": [{"action": "click", "role": "button", "name": "Claim voucher"}],
        "expected_text": "Claim blocked", "bug_text": "Voucher claimed"}


@pytest.fixture
def demo_server():
    control = {"mode": "buggy", "requests": [], "version": "demo-buggy-v1"}
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            control["requests"].append(self.path)
            if self.path != "/demo":
                self.send_response(404)
                self.end_headers()
                return
            outcome = {"buggy": "Voucher claimed", "fixed": "Claim blocked", "unknown": "Try again", "both": "Claim blocked Voucher claimed"}[control["mode"]]
            html = '<html><body><h1>Member Hub</h1><p>Expired</p><span id="demo-version">'+control['version']+'</span><button onclick="document.getElementById(\'result\').textContent='+"'"+outcome+"'"+'">Claim voucher</button><p id="result"></p><script>fetch("/api/private").catch(()=>{});</script></body></html>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(html.encode())
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{server.server_port}/demo', control
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def model(monkeypatch):
    calls = []
    async def fake(payload, text):
        calls.append({"payload": payload, "text": text})
        return runner.BrowserPlan.model_validate(PLAN)
    monkeypatch.setattr(runner, "generate_plan", fake)
    return calls


def test_real_browser_reproduction_and_identical_retest(demo_server, model):
    target, control = demo_server
    reproduced = asyncio.run(runner.execute_run({"target_url": target, "feedback": [{"description": "Expired voucher can be claimed"}]}))
    assert reproduced['outcome'] == 'reproduced'
    assert reproduced['observed_version'] == 'demo-buggy-v1'
    assert len(reproduced['screenshots']) == 2
    assert reproduced['screenshots'][0]['bytes'].startswith(b'\x89PNG')
    assert reproduced['steps'][-1]['bug_visible']
    assert len(model) == 1
    assert '/api/private' not in control['requests']
    control.update(mode='fixed', version='demo-fixed-v2')
    retest = asyncio.run(runner.execute_run({'target_url': target, 'build_version': 'demo-fixed-v2'}, reproduced['plan']))
    assert retest['outcome'] == 'passed'
    assert retest['plan'] == reproduced['plan']
    assert not retest['model_used']
    assert len(model) == 1


@pytest.mark.parametrize('mode', ['unknown', 'both'])
def test_unambiguous_evidence_required(demo_server, model, mode):
    target, control = demo_server
    control['mode'] = mode
    result = asyncio.run(runner.execute_run({'target_url': target}))
    assert result['outcome'] == 'inconclusive'


def test_wrong_build_cannot_pass(demo_server, model):
    target, control = demo_server
    control['mode'] = 'fixed'
    result = asyncio.run(runner.execute_run({'target_url': target, 'build_version': 'other-build'}, PLAN))
    assert result['outcome'] == 'inconclusive'
    assert 'version' in result['summary']
    assert not result['steps']


def test_unsupported_report_does_not_execute(demo_server, monkeypatch):
    target, _ = demo_server
    async def unsupported(payload, text):
        return runner.BrowserPlan.model_validate(dict(PLAN, supported=False, reason='Unrelated account issue'))
    monkeypatch.setattr(runner, 'generate_plan', unsupported)
    result = asyncio.run(runner.execute_run({'target_url': target}))
    assert result['outcome'] == 'inconclusive'
    assert not result['steps']


def test_plan_and_network_boundaries():
    origin = runner.validated_target('http://127.0.0.1:8377/demo')
    assert runner.allowed_request('http://127.0.0.1:8377/api/demo-config', 'GET', origin)
    for url, method in [('http://127.0.0.1:8377/api/state', 'GET'), ('http://127.0.0.1:8377/demo', 'POST'),
                        ('http://127.0.0.1:8378/demo', 'GET'), ('https://example.com/demo', 'GET'),
                        ('http://127.0.0.1:8377/demo?admin=1', 'GET'), ('ws://127.0.0.1:8377/demo', 'GET')]:
        assert not runner.allowed_request(url, method, origin)
    for url in ['https://example.com/demo', 'http://127.0.0.1:8377/', 'file:///demo', 'http://user:secret@127.0.0.1/demo']:
        with pytest.raises(runner.RunnerFailure):
            runner.validated_target(url)
    with pytest.raises(ValidationError):
        runner.BrowserPlan.model_validate(dict(PLAN, actions=[{'action':'eval','role':'button','name':'Claim voucher'}]))
    with pytest.raises(ValidationError):
        runner.BrowserPlan.model_validate(dict(PLAN, expected_text='Anything'))


@pytest.fixture
def api_engine(monkeypatch, tmp_path):
    monkeypatch.setenv('QA_DATA_DIR', str(tmp_path))
    monkeypatch.setattr(ai_engine, 'name', lambda con, pid: 'api')


@pytest.mark.parametrize('engine,cli', [('codex', codex_cli), ('claude', claude_cli)])
def test_demo_plan_uses_selected_cli_without_api_credentials(monkeypatch, tmp_path, engine, cli):
    monkeypatch.setenv('QA_DATA_DIR', str(tmp_path))
    monkeypatch.setattr(ai_engine, 'name', lambda con, pid: engine)
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: pytest.fail('Unexpected API request'))

    def codex(data, prompt, model_cls, timeout):
        assert data['visible_page'] == 'Expired Claim voucher'
        assert 'Member Hub' in prompt
        return model_cls.model_validate(PLAN)

    monkeypatch.setattr(cli, 'call_typed', codex)
    result = asyncio.run(runner.generate_plan({}, 'Expired Claim voucher'))
    assert result.model_dump() == PLAN


def test_provider_adapter_is_real_http_contract(monkeypatch, api_engine):
    monkeypatch.setenv('QA_AI_BASE_URL','https://api.openai.com/v1')
    monkeypatch.setenv('QA_AI_API_KEY','test-local-secret')
    monkeypatch.setenv('QA_AI_MODEL','test-model')
    real_client = httpx.AsyncClient
    def transport(request):
        assert request.url.path == '/v1/chat/completions'
        body = json.loads(request.content)
        assert body['model'] == 'test-model'
        assert request.headers['Authorization'] == 'Bearer test-local-secret'
        return httpx.Response(200, json={'choices':[{'message':{'content':json.dumps(PLAN)}}]})
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: real_client(transport=httpx.MockTransport(transport), **kwargs))
    result = asyncio.run(runner.generate_plan({'feedback':[], 'rules':[]}, 'Expired Claim voucher'))
    assert result.model_dump() == PLAN


def test_invalid_provider_plan_is_rejected_without_secret(monkeypatch, api_engine):
    monkeypatch.setenv('QA_AI_BASE_URL','https://api.openai.com/v1')
    monkeypatch.setenv('QA_AI_API_KEY','test-local-secret')
    monkeypatch.setenv('QA_AI_MODEL','test-model')
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={'choices':[{'message':{'content':'{"script":"steal()"}'}}]}))
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: real_client(transport=transport, **kwargs))
    with pytest.raises(runner.RunnerFailure) as error:
        asyncio.run(runner.generate_plan({}, ''))
    assert 'test-local-secret' not in str(error.value)
    assert 'invalid' in str(error.value)
