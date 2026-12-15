import json
from pathlib import Path

import pytest

from backend import codex_cli
from backend.codex_source import SourceLookup, MAX_FILE_BYTES


def request(op, path='', query='', start=0, end=0, offset=0):
    return {'op': op, 'path': path, 'query': query, 'start_line': start, 'end_line': end, 'offset': offset}


def decision(**values):
    return {'summary': 'The old text remains in the source.', 'correction_prompt': 'Update the Career component.',
            'needs_browser': False, 'browser_reason': '', **values}


def test_full_source_lookup_searches_beyond_first_files_with_pagination(tmp_path):
    root = tmp_path.resolve()
    (root/'jobs').mkdir()
    for i in range(55):
        (root/'jobs'/f'Component{i:02}.tsx').write_text(f'const job = "Career desk {i}";')
    lookup = SourceLookup(root, 'full_project', {})
    page = lookup.operation(request('list', path='jobs'))
    assert len(page['files']) == 40 and page['next_offset'] == 40
    more = lookup.operation(request('list', path='jobs', offset=page['next_offset']))
    assert 'jobs/Component54.tsx' in more['files'] and more['next_offset'] is None
    found = lookup.operation(request('search', query='desk 54'))
    assert found['matches'] == [{'path':'jobs/Component54.tsx', 'line':1, 'text':'const job = "Career desk 54";'}]
    second = lookup.operation(request('search', query='Career desk'))
    assert second['next_offset'] is not None
    third = lookup.operation(request('search', query='Career desk', offset=second['next_offset']))
    assert not set(x['path'] for x in second['matches']) & set(x['path'] for x in third['matches'])
    assert lookup.operation(request('read','jobs/Component45.tsx',start=1,end=2))['total_lines']==1


def test_read_only_uses_search_hits_and_masks_credentials_before_returning_lines(tmp_path):
    root = tmp_path.resolve()
    (root/'Career.tsx').write_text(
        'const cfg = {\n  apiKey: "not-for-model",\n};\n'
        'const pem = `-----BEGIN RSA PRIVATE KEY-----\nsecret private line\n-----END RSA PRIVATE KEY-----`\n'
        'const text = "Hello fixed-project-credential";\n')
    lookup = SourceLookup(root, 'read_only', {'integration': 'fixed-project-credential'})
    assert 'error' in lookup.operation(request('list'))
    assert 'error' in lookup.operation(request('read','Career.tsx',start=1,end=7))
    assert lookup.operation(request('search',query='not-for-model'))['matches'] == []
    hit = lookup.operation(request('search',query='Hello'))['matches'][0]
    assert hit['line'] == 7 and 'fixed-project-credential' not in hit['text']
    lines = lookup.operation(request('read','Career.tsx',start=1,end=7))['lines']
    assert lines[-1]['line'] == 7
    assert 'secret private line' not in repr(lines) and 'not-for-model' not in repr(lines)
    assert '[REDACTED]' in repr(lines)

    (root/'service.toml').write_text('dsn="postgres://sample:fixture-pass@example.test/database"')
    config = SourceLookup(root, 'full_project', {}).operation(request('read','service.toml',start=1,end=1))
    assert 'fixture-pass' not in repr(config) and 'example.test/database' in repr(config)


def test_denied_paths_symlinks_and_large_files(tmp_path):
    root = tmp_path.resolve() / 'project'
    root.mkdir()
    outside = tmp_path / 'outside.ts'
    outside.write_text('hidden data')
    (root/'link.ts').symlink_to(outside)
    (root/'Credential.ts').write_text('secret')
    (root/'Large.ts').write_bytes(b'a' * (MAX_FILE_BYTES + 1))
    (root/'App.ts').write_text('real code')
    lookup = SourceLookup(root, 'full_project', {})
    files = lookup.operation(request('list'))['files']
    assert set(files)=={'App.ts', 'Large.ts'}
    for name in ['../outside.ts', str(outside), 'link.ts','Credential.ts','Large.ts']:
        assert 'error' in lookup.operation(request('read', name,start=1,end=1))
    (root/'App.ts').unlink()
    (root/'App.ts').symlink_to(outside)
    assert 'error' in lookup.operation(request('read','App.ts',start=1,end=1))


def test_codex_chooses_search_then_line_range_and_receives_only_selected_code(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    (root/'Career.tsx').write_text('const label = "Career desk";\nconst message = "Hello current";')
    (root/'Other.ts').write_text('unrelated private material')
    seen = []
    def respond(payload, image, instructions, schema, timeout):
        snap = json.loads(json.dumps(payload))
        seen.append(snap)
        assert image == 'photo.png' and timeout <= codex_cli.TIMEOUT_SECONDS
        if len(seen)==1:
            return decision(requests=[request('search',query='career desk')])
        if len(seen)==2:
            assert snap['source_results'][-1]['result']['matches'][0]['line']==1
            return decision(requests=[request('read','Career.tsx',start=2,end=2)])
        return decision(requests=[])
    monkeypatch.setattr(codex_cli,'structured_call',respond)
    progress = []
    result = codex_cli.inspect_project({'report': 'choose the career text abc123'},'photo.png',str(root),'full_project',
                                      {'stored': 'abc123'},progress.append)
    assert result == decision()
    assert seen[-1]['source_results'][-1]['result']['lines']==[{'line':2,'text':'const message = "Hello current";'}]
    assert 'unrelated private material' not in repr(seen) and 'abc123' not in repr(seen)
    assert len(progress)==5


def test_codex_can_choose_browser_without_source_and_enforces_final_turn(tmp_path, monkeypatch):
    requested = []
    def respond(payload, image, instructions, schema, timeout):
        requested.append(schema is codex_cli.LOOKUP_SCHEMA)
        if requested[-1]:
            return decision(requests=[request('list',query='Unique'+str(len(requested)))])
        return decision(needs_browser=True,browser_reason='Verify the checkout screen in the browser.')
    monkeypatch.setattr(codex_cli,'structured_call',respond)
    result = codex_cli.inspect_project({},None,'','read_only',{},None)
    assert result['needs_browser'] and requested==[False]
    (tmp_path/'App.ts').write_text('export const text="label"')
    requested.clear()
    codex_cli.inspect_project({},None,str(tmp_path.resolve()),'read_only',{},None)
    assert requested==[True,True,True,False]


def test_linked_projects_are_only_candidates_before_approval(monkeypatch):
    candidate = {'project_id': 7, 'name': 'Customer', 'root': '/private/customer', 'credentials': {'key': 'test-only'}}
    expected = {'project_id': 7, 'reason': 'Find the membership entry in the Customer app.'}

    def respond(payload, image, instructions, schema, timeout):
        assert payload['linked_projects'] == [{'project_id': 7, 'name': 'Customer'}]
        assert 'approved_linked_sources' not in payload and payload['source_results'] == []
        assert 'cross_project_requests' in schema['required']
        assert 'test-only' not in repr(payload) and '/private/customer' not in repr(payload)
        return decision(cross_project_requests=[expected, expected])

    monkeypatch.setattr(codex_cli, 'structured_call', respond)
    reviewed = codex_cli.inspect_project({}, None, '', 'read_only', {}, linked_projects=[candidate])
    assert reviewed['cross_project_requests'] == [expected]

    monkeypatch.setattr(codex_cli, 'structured_call', lambda *args: decision(
        cross_project_requests=[{'project_id': 8, 'reason': 'Unlinked project.'}]))
    with pytest.raises(codex_cli.CodexError, match='invalid linked project'):
        codex_cli.inspect_project({}, None, '', 'read_only', {}, linked_projects=[candidate])


def test_approved_linked_source_is_attributed_redacted_and_read_only(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    (root / 'Member.ts').write_text('const label = "Add membership";\n// local-fixture-secret')
    (root / '.env').write_text('isolated-test-value')
    linked = {7: {'root': str(root), 'access_mode': 'full_project', 'name': 'Customer',
                  'credentials': {'fixture': 'local-fixture-secret'}}}
    calls = []
    guard = []

    def respond(payload, image, instructions, schema, timeout):
        calls.append(1)
        assert 'project_id' in schema['properties']['source_confirmation']['items']['required']
        context = payload['approved_linked_sources'][0]
        assert context['project_id'] == 7 and context['mode'] == 'read_only'
        assert 'local-fixture-secret' not in repr(payload) and str(root) not in repr(payload)
        results = payload['source_results']
        if len(calls) == 1:
            return decision(requests=[{**request('read', 'Member.ts', start=1, end=1), 'project_id': 7}])
        if len(calls) == 2:
            assert 'error' in results[-1]['result']
            return decision(requests=[{**request('search', query='Add membership'), 'project_id': 7}])
        if len(calls) == 3:
            assert results[-1]['project'] == 'Customer' and results[-1]['request']['project_id'] == 7
            assert results[-1]['result']['matches'][0]['path'] == 'Member.ts'
            return decision(requests=[{**request('read', 'Member.ts', start=1, end=2), 'project_id': 7}])
        assert results[-1]['result']['lines'][1]['text'] == '// [REDACTED]'
        return decision(summary='Located Customer Member.ts:1.', needs_browser=True,
                        browser_reason='Run the linked Customer app.', test_data_action=True, guided_browser=True,
                        source_confirmation=[{'project_id': 7, 'path': 'Member.ts', 'line': 1}], requests=[])

    monkeypatch.setattr(codex_cli, 'structured_call', respond)
    reviewed = codex_cli.inspect_project({}, None, '', 'read_only', {}, linked_sources=linked,
                                        check_linked_source=guard.append)
    assert len(calls) == 4 and len(guard) >= 5 and set(guard) == {7}
    assert 'Customer Member.ts:1' in reviewed['summary']
    assert 'confirmed_source_refs' not in reviewed and not reviewed['needs_browser']
    assert not reviewed['test_data_action'] and not reviewed['guided_browser']


@pytest.mark.parametrize('case', ['valid', 'wrong_project', 'unapproved_project', 'unread_line', 'changed_line', 'question'])
def test_linked_source_confirmation_requires_current_read_from_its_project(tmp_path, monkeypatch, case):
    linked_root = tmp_path.resolve() / 'customer'
    linked_root.mkdir()
    path = linked_root / 'Member.ts'
    path.write_text('const label = "Add membership";\nconst disabled = true;')
    primary_root = tmp_path.resolve() / 'backend'
    primary_root.mkdir()
    (primary_root / 'Member.ts').write_text(path.read_text())
    linked = {7: {'root': str(linked_root), 'name': 'Customer', 'credentials': {}}}

    def respond(payload, image, instructions, schema, timeout):
        results = payload['source_results']
        if not results:
            return decision(requests=[{**request('search', query='Add membership'), 'project_id': 7}])
        if len(results) == 1:
            return decision(requests=[{**request('read', 'Member.ts', start=1, end=1), 'project_id': 7}])
        if case == 'changed_line':
            path.write_text('const label = "Updated label";\nconst disabled = true;')
        return decision(
            source_confirmation=[{
                'project_id': {'wrong_project': 0, 'unapproved_project': 8}.get(case, 7),
                'path': 'Member.ts',
                'line': 2 if case == 'unread_line' else 1,
            }],
            question='Which card?' if case == 'question' else '',
        )

    monkeypatch.setattr(codex_cli, 'structured_call', respond)
    reviewed = codex_cli.inspect_project({}, None, str(primary_root), 'full_project', {}, linked_sources=linked)
    refs = reviewed.get('confirmed_source_refs', [])
    if case == 'valid':
        assert len(refs) == 1 and 'Member.ts:1' in refs[0]
    else:
        assert not refs


def test_revoked_linked_source_cannot_supply_evidence_to_next_model_round(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    (root / 'Member.ts').write_text('const label = "Add membership";')
    linked = {7: {'root': str(root), 'name': 'Customer', 'credentials': {}}}
    calls = []
    revoked = False
    operate = SourceLookup.operation

    def respond(*args):
        calls.append(1)
        return decision(requests=[{**request('search', query='Add membership'), 'project_id': 7}])

    def operation(source, params):
        nonlocal revoked
        result = operate(source, params)
        revoked = True
        return result

    def guard(project_id):
        if revoked:
            raise codex_cli.CodexError('Linked project source access was revoked.')

    monkeypatch.setattr(codex_cli, 'structured_call', respond)
    monkeypatch.setattr(SourceLookup, 'operation', operation)
    with pytest.raises(codex_cli.CodexError, match='revoked'):
        codex_cli.inspect_project({}, None, '', 'read_only', {}, linked_sources=linked, check_linked_source=guard)
    assert calls == [1]


def test_full_project_includes_authored_project_files_and_excludes_private_data(tmp_path):
    from subprocess import run
    root = tmp_path.resolve()
    run(['git','init','-q',str(root)],check=True)
    public = ['tests/test_label.py','src/Career.test.tsx','db/schema.prisma','db/001_labels.sql',
              'docs/setup.md','package.json','compose.yml','Dockerfile','.github/workflows/check.yml',
              'src/auth.ts','.gitignore']
    excluded = ['node_modules/pkg/index.ts','private-key.json','adminsdk-prod.json','package-lock.json',
                '.env.local','ignored.tsx','.git/config','dist/bundle.ts','local.properties','images/raw.jpg']
    for name in public + [item for item in excluded if item != '.git/config']:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('ignored.tsx\n' if name=='.gitignore' else 'test project data')
    full = SourceLookup(root, 'full_project', {})
    assert set(full.operation(request('list'))['files']) == set(public)
    focused = SourceLookup(root, 'read_only', {})
    assert focused.names==['src/auth.ts']


def test_revocation_in_progress_callback_prevents_next_model_round(tmp_path, monkeypatch):
    (tmp_path/'career.ts').write_text('const label="Career desk";')
    calls = []
    def respond(*args):
        calls.append(1)
        return decision(requests=[request('search',query='Career desk')])
    monkeypatch.setattr(codex_cli,'structured_call',respond)
    def check(message):
        if message.startswith('Codex is') and calls:
            raise codex_cli.CodexError('Source access revoked')
    import pytest
    with pytest.raises(codex_cli.CodexError, match='revoked'):
        codex_cli.inspect_project({},None,str(tmp_path.resolve()),'full_project',{},check)
    assert calls == [1]


def test_temporary_service_failure_retries_once_and_auth_does_not(monkeypatch):
    import pytest
    calls = []
    def unavailable(*args):
        calls.append(1)
        raise codex_cli.CodexTemporaryError('Upstream temporarily unavailable')
    monkeypatch.setattr(codex_cli, 'structured_call', unavailable)
    progress = []
    with pytest.raises(codex_cli.CodexTemporaryError, match='temporarily'):
        codex_cli.inspect_project({}, None, '', 'read_only', {}, progress.append)
    assert calls == [1, 1] and 'Retrying once' in progress[-1]
    def auth_failure(*args):
        calls.append(1)
        raise codex_cli.CodexError('Sign-in required')
    monkeypatch.setattr(codex_cli, 'structured_call', auth_failure)
    with pytest.raises(codex_cli.CodexError, match='Sign-in'):
        codex_cli.inspect_project({}, None, '', 'read_only', {})
    assert calls == [1, 1, 1]
