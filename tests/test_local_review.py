import pytest

from backend import codex_cli, codex_reviews, db, local_review, source_context
from backend.codex_source import SourceLookup
from test_generic_jobs import workspace, ticket


pytestmark = pytest.mark.skipif(not local_review.SANDBOX.is_file(), reason='Requires the macOS local check sandbox')


@pytest.mark.parametrize('browser_first', [False, True])
def test_local_check_retries_and_confirms_from_recorded_artifact(workspace, monkeypatch, browser_first):
    admin = workspace['admin']
    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, 'claim', lambda: None)
    project = (workspace['path'] / 'project').resolve()
    project.mkdir()
    (project / 'export.py').write_text(
        'from pathlib import Path\nPath("export.csv").write_text("Postcode,12345\\n")\n'
    )
    with db.transaction() as con:
        source_context.save_settings(con, 1, str(project), True)
    assert admin.put('/api/codex-settings', json={'enabled': True}).is_success
    response = workspace['customer'].post('/api/feedback', data={
        'description': 'The generated export shows postcode 12345.',
        'expected': 'Postcode should be 47300.',
        'idempotency_key': 'test-local-export',
    })
    assert response.is_success
    tid = response.json()['ticket_id']

    def model(payload, image, instructions, schema, timeout):
        checks = payload['local_checks']
        result = {'summary': 'Check the generated export.', 'correction_prompt': 'Use the postcode field.',
                  'needs_browser': False, 'browser_reason': '', 'question': '', 'test_data_action': False,
                  'guided_browser': False, 'requests': [], 'source_confirmation': [], 'local_confirmation': []}
        check = {'label': 'Export postcode', 'files': ['export.py'], 'artifact': 'export.csv'}
        if browser_first and 'browser_start_failure' not in payload['feedback']:
            result.update(needs_browser=True, browser_reason='Open the export page.')
        elif not checks:
            result['local_checks'] = [{**check, 'script': 'echo missing runtime >&2; exit 2'}]
        elif len(checks) == 1:
            assert checks[0]['exit_code'] == 2 and 'missing runtime' in checks[0]['output']
            result['local_checks'] = [{**check, 'script': '"$QA_PYTHON" export.py'}]
        else:
            assert checks[1]['output'] == 'Artifact: export.csv\nPostcode,12345\n'
            result['local_confirmation'] = [{'id': 2, 'actual': 'Postcode,12345', 'expected': '47300'}]
        return result

    monkeypatch.setattr(codex_cli, 'structured_call', model)
    codex_reviews.perform(claim())
    status = admin.get('/api/state').json()
    assert not status['browser_runs']
    assert [check['status'] for check in status['codex_reviews'][str(tid)]['local_checks']] == ['failed', 'passed']
    confirmed = next(event for event in ticket(admin, tid)['history'] if event['kind'] == 'confirmation')
    assert confirmed['data']['source'] == 'local_check' and confirmed['data']['local_check_id'] == 2
    assert not (project / 'export.csv').exists()


def test_local_check_cannot_read_unshared_files_or_confirm_invented_output(tmp_path):
    project = (tmp_path / 'project').resolve()
    project.mkdir()
    (project / 'case.py').write_text('print("fixture")\n')
    private = tmp_path / 'private.txt'
    private.write_text('unshared sample')
    source = SourceLookup(str(project), 'full_project', {})
    request = {'label': 'Check', 'files': ['case.py'], 'artifact': '',
               'script': f'if cat "{private}"; then exit 1; fi\n'
                         'if echo replaced > case.py; then exit 1; fi\ncat case.py'}
    result = local_review.run(source, request, 1, 10)
    assert result['status'] == 'passed' and 'unshared sample' not in result['output']
    assert local_review.confirmation([result], [{'id': 1, 'actual': 'invented', 'expected': 'correct'}], 'correct') is None
    blocked = local_review.run(source, {**request, 'files': ['../private.txt']}, 2, 10)
    assert blocked['status'] == 'blocked'


@pytest.mark.parametrize('claim, expected, expected_status', [
    ('Postcode,47300', '47300', 'passed'), ('Postcode,47300', 'Postcode,47300', 'passed'),
    ('Postcode,99999', '47300', 'inconclusive'), ('Postcode,47300', '4730', 'inconclusive'),
])
def test_independent_codex_retest_requires_its_own_artifact(tmp_path, monkeypatch, claim, expected, expected_status):
    root = tmp_path.resolve()
    (root / 'export.py').write_text('from pathlib import Path\nPath("fix.csv").write_text("Postcode,47300\\n")\n')

    def model(payload, image, instructions, schema, timeout):
        assert 'separate QA verifier' in instructions
        result = {'summary': 'Verified the postcode.', 'needs_browser': False, 'browser_reason': '',
                  'outcome': 'inconclusive', 'observations': [], 'requests': []}
        if not payload['local_checks']:
            return {**result, 'local_checks': [{'label': 'Generate export on repaired build', 'files': ['export.py'],
                                               'script': '"$QA_PYTHON" export.py', 'artifact': 'fix.csv'}]}
        return {**result, 'outcome': 'passed', 'observations': [
            {'id': 1, 'actual': claim, 'expected': expected, 'comparison': 'equals'}]}

    monkeypatch.setattr(codex_cli, 'structured_call', model)
    result = codex_cli.verify_project({'report': {'expected': f'Expected output: {expected}.'}}, str(root), {})
    assert result['status'] == expected_status
    assert result['local_checks'][0]['output'] == 'Artifact: fix.csv\nPostcode,47300\n'
