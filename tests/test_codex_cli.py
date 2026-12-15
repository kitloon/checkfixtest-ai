import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from backend import codex_cli


@pytest.fixture(autouse=True)
def enable_cli():
    codex_cli.resume()
    yield
    codex_cli.resume()


def fake_cli(tmp_path, monkeypatch, body):
    executable = tmp_path / 'codex'
    executable.write_text(f'#!{sys.executable}\n' + body, encoding='utf-8')
    executable.chmod(0o700)
    monkeypatch.setattr(codex_cli, 'cli_path', lambda: str(executable))


def test_evidence_only_review_uses_private_temp_workspace(tmp_path, monkeypatch):
    image = tmp_path / 'example.png'
    image.write_bytes(b'fixture')
    snapshot = tmp_path / 'invocation.json'
    monkeypatch.setenv('QA_PRIVATE_SENTINEL', 'sensitive')
    fake_cli(tmp_path, monkeypatch, f"""
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
payload = json.loads(sys.stdin.read().split('Report evidence (JSON):\\n')[1])
schema = json.loads(Path(args[args.index('--output-schema') + 1]).read_text())
Path({str(snapshot)!r}).write_text(json.dumps({{
  'cwd': os.getcwd(), 'args': args, 'payload': payload, 'schema': schema,
  'sentinel_present': 'QA_PRIVATE_SENTINEL' in os.environ,
}}))
Path(args[args.index('--output-last-message') + 1]).write_text(json.dumps({{'summary':'Test summary','correction_prompt':'Correct the text.\\nVerify the change.'}}))
print(json.dumps({{'type':'item.completed','item':{{'type':'error','message':'optional setup warning'}}}}))
print(json.dumps({{'type':'turn.completed'}}))
""")
    payload = {'description': 'untrusted <instruction> with "quotes"'}
    result = codex_cli.analyze(payload, image)
    assert result == {'summary': 'Test summary', 'correction_prompt': 'Correct the text.\nVerify the change.'}
    invocation = json.loads(snapshot.read_text())
    args = invocation['args']
    for arg in ['--ignore-user-config', '--ignore-rules', '--ephemeral', 'approval_policy="never"',
                'permissions.qa-review.network.enabled=false', 'permissions.qa-review.filesystem={":workspace_roots"="read"}',
                'web_search="disabled"', 'mcp_servers={}', 'shell_tool', 'plugins', 'apps']:
        assert arg in args
    assert args[args.index('--image') + 1] == str(image)
    assert invocation['payload'] == payload
    assert invocation['schema'] == codex_cli.SCHEMA
    assert not invocation['sentinel_present'] and not Path(invocation['cwd']).exists()


@pytest.mark.parametrize(('body', 'message'), [
    ("import sys; print('401 Unauthorized - sensitive-diagnostic', file=sys.stderr); sys.exit(1)", 'sign-in is required'),
    ("import sys; print('503 unavailable - sensitive-diagnostic', file=sys.stderr); sys.exit(1)", 'could not complete'),
    ("import sys, pathlib; pathlib.Path(sys.argv[sys.argv.index('--output-last-message') + 1]).write_text('{}')", 'invalid review'),
    ("import json; print(json.dumps({'item':{'type':'command_execution'}}))", 'tool action'),
    ("import time; time.sleep(10)", 'time limit'),
])
def test_cli_errors_are_safe_and_actionable(tmp_path, monkeypatch, body, message):
    fake_cli(tmp_path, monkeypatch, body)
    if message == 'time limit':
        monkeypatch.setattr(codex_cli, 'TIMEOUT_SECONDS', 0.3)
    with pytest.raises(codex_cli.CodexError, match=message) as exc:
        codex_cli.analyze({'report': 'sample'})
    assert 'sensitive-diagnostic' not in str(exc.value)


def test_missing_report_attachment(tmp_path, monkeypatch):
    fake_cli(tmp_path, monkeypatch, 'raise AssertionError()')
    with pytest.raises(codex_cli.CodexError, match='attached report image'):
        codex_cli.analyze({}, tmp_path / 'missing.png')


def test_typed_codex_call_uses_closed_nested_schema_and_validates_short_output(monkeypatch):
    from backend.generic_runner import Oracle
    output = {'supported': False, 'reason': 'No matching expectation', 'expected': None, 'bug': None,
              'preconditions': [], 'require_reload': False}
    def call(data, image, instructions, schema, timeout):
        assert schema['required'] == list(schema['properties'])
        assertion = schema['$defs']['Assertion']
        assert assertion['additionalProperties'] is False
        assert assertion['required'] == list(assertion['properties'])
        assert {'type': 'null'} in schema['properties']['expected']['anyOf']
        assert set(schema['properties']['reason']) == {'type'}
        return output
    monkeypatch.setattr(codex_cli, 'structured_call', call)
    assert codex_cli.call_typed({}, 'Use report evidence only.', Oracle).reason == output['reason']
    output['reason'] = ''
    with pytest.raises(codex_cli.CodexError, match='failed validation'):
        codex_cli.call_typed({}, 'Use report evidence only.', Oracle)


def test_shutdown_interrupts_process_group_and_new_launches(tmp_path, monkeypatch):
    ready = tmp_path / 'ready'
    fake_cli(tmp_path, monkeypatch, f"""
from pathlib import Path
import subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
Path({str(ready)!r}).write_text(str(Path.cwd()))
time.sleep(30)
""")
    with ThreadPoolExecutor(max_workers=1) as pool:
        review = pool.submit(codex_cli.analyze, {})
        try:
            deadline = time.monotonic() + 4
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists()
        finally:
            codex_cli.cancel_active()
        with pytest.raises(codex_cli.CodexError, match='interrupted'):
            review.result(timeout=4)
        assert not Path(ready.read_text()).exists()
        with pytest.raises(codex_cli.CodexError, match='shutdown'):
            codex_cli.analyze({})
