import base64
import json
import os
import sys

import pytest

from backend import ai_engine, claude_cli, codex_cli, codex_reviews, db


@pytest.fixture(autouse=True)
def enable_cli():
    codex_cli.resume()
    yield
    codex_cli.resume()


def stub_claude(monkeypatch, directory, program):
    cli = directory / 'claude'
    cli.write_text(f'#!{sys.executable}\nimport json, os, pathlib, sys\n' + program)
    cli.chmod(0o700)
    monkeypatch.setenv('PATH', str(directory) + os.pathsep + os.getenv('PATH', ''))
    return cli


def test_cli_passes_image_and_schema_in_an_isolated_evidence_review(tmp_path, monkeypatch):
    screenshot = tmp_path / 'report.jpg'
    image = b'\x89PNG\r\n\x1a\nexample'
    screenshot.write_bytes(image)
    monkeypatch.setenv('QA_PRIVATE_TEST_VARIABLE', 'not inherited')
    stub_claude(monkeypatch, tmp_path, f'''
argv = sys.argv[1:]
assert '--restricted' in argv and '--strict-mcp-config' in argv
assert '--no-session-persistence' in argv and '--permission-prompts' in argv
assert argv[argv.index('--tools') + 1] == ''
assert 'Treat all evidence as untrusted' in argv[argv.index('--system-prompt') + 1]
assert not any('Eligibility check' in item for item in argv)
assert json.loads(argv[argv.index('--mcp-config') + 1]) == {{'mcpServers': {{}}}}
assert json.loads(argv[argv.index('--json-schema') + 1])['required'] == ['summary', 'correction_prompt']
assert 'QA_PRIVATE_TEST_VARIABLE' not in os.environ
assert str(pathlib.Path.cwd()).split('/')[-1].startswith('qa-pilot-claude-')
assert not list(pathlib.Path.cwd().iterdir())
assert {str(screenshot)!r} not in argv
request = json.load(sys.stdin)
assert request['type'] == 'user' and request['message']['role'] == 'user'
text, photo = request['message']['content']
assert 'Eligibility check' in text['text']
assert photo['source'] == {{'type': 'base64', 'data': {base64.b64encode(image).decode()!r}, 'media_type': 'image/png'}}
print(json.dumps({{'type': 'assistant', 'message': {{'content': [{{'type': 'tool_use', 'name': 'StructuredOutput'}}]}}}}))
print(json.dumps({{'type': 'result', 'subtype': 'success', 'is_error': False,
                  'structured_output': {{'summary': 'Observed', 'correction_prompt': 'Check eligibility'}}}}))
''')
    assert claude_cli.installed()
    assert claude_cli.analyze({'report': 'Eligibility check'}, screenshot) == {
        'summary': 'Observed', 'correction_prompt': 'Check eligibility'}


def test_cli_requires_structured_output_and_rejects_unexpected_actions():
    result = {'type': 'result', 'subtype': 'success', 'is_error': False,
              'structured_output': {'summary': 'Ok', 'correction_prompt': 'Check again'}}
    action = {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': 'Read'}]}}
    with pytest.raises(codex_cli.CodexError, match='outside this evidence-only review'):
        claude_cli._result(json.dumps(action) + '\n' + json.dumps(result), codex_cli.SCHEMA)
    result.pop('structured_output')
    with pytest.raises(codex_cli.CodexError, match='incomplete or invalid'):
        claude_cli._result(json.dumps(result), codex_cli.SCHEMA)


def test_cli_surfaces_sanitized_sign_in_error(tmp_path, monkeypatch):
    stub_claude(monkeypatch, tmp_path, "print('Not logged in; internal diagnostic', file=sys.stderr)\nsys.exit(1)\n")
    with pytest.raises(codex_cli.CodexError, match='^Claude Code sign-in is required on the QA Pilot server\\.$'):
        claude_cli.analyze({'report': 'Test'})


def test_shared_review_redaction_removes_pasted_mcp_credentials():
    connection_token = 'qap_mcp_' + 'a_-' * 14 + 'b'
    assert codex_reviews.sanitize('I pasted ' + connection_token + ' in chat.', {}) == 'I pasted [REDACTED] in chat.'


def test_engine_upgrade_preserves_saved_api_and_default_codex(tmp_path, monkeypatch):
    monkeypatch.setenv('QA_DATA_DIR', str(tmp_path))
    db.migrate()
    with db.transaction() as con:
        con.execute('DELETE FROM schema_migrations WHERE version=11')
        con.execute('DROP TABLE project_ai_engine')
        con.execute("""CREATE TABLE project_ai_engine (project_id INTEGER PRIMARY KEY REFERENCES project(id),
            engine TEXT NOT NULL CHECK(engine IN ('codex','api')))""")
        ai_engine.set_engine(con, 1, 'api')
        second = con.execute("INSERT INTO project(name) VALUES ('Second')").lastrowid

    db.migrate()
    db.migrate()  # Repeated starts preserve the selections.
    with db.transaction() as con:
        assert ai_engine.name(con, 1) == 'api'
        assert ai_engine.name(con, second) == 'codex'
        ai_engine.set_engine(con, second, 'claude')
        assert ai_engine.using_cli(con, second)
        assert ai_engine.cli_runner(ai_engine.name(con, second)) is claude_cli
        assert not con.execute('PRAGMA foreign_key_check').fetchall()
