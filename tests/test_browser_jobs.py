"""API/state workflow tests using explicitly mocked browser results.

Real Chromium behavior is separately exercised by test_browser_runner.py.
"""
import copy
import json
import uuid

import pytest
from fastapi.testclient import TestClient

from backend import ai_engine, browser_jobs, browser_runner, codex_cli, db, jobs
from backend.main import app

PLAN = {"supported": True, "reason": "Expired vouchers must be blocked.", "precondition": "Expired",
        "actions": [{"action": "click", "role": "button", "name": "Claim voucher"}],
        "expected_text": "Claim blocked", "bug_text": "Voucher claimed"}


@pytest.fixture
def workspace(monkeypatch, tmp_path):
    monkeypatch.setenv('QA_DATA_DIR', str(tmp_path))
    monkeypatch.setenv('QA_BROWSER_ENABLED', '1')
    monkeypatch.setenv('QA_BROWSER_TARGET_URL', 'http://127.0.0.1:8377/demo')
    monkeypatch.setenv('QA_AI_BASE_URL', 'https://api.openai.com/v1')
    monkeypatch.setenv('QA_AI_API_KEY', 'not-a-real-key')
    monkeypatch.setenv('QA_AI_MODEL', 'test-model')
    monkeypatch.setattr(browser_jobs, '_runtime', True)
    monkeypatch.setattr(codex_cli, 'cli_path', lambda: 'mock-codex')
    for module in (jobs, browser_jobs):
        monkeypatch.setattr(module, 'start_worker', lambda: None)
        monkeypatch.setattr(module, 'stop_worker', lambda: None)
    with TestClient(app) as admin:
        assert admin.post('/api/auth/setup', json={'email':'admin@example.test','password':'local-test-password','name':'Admin'}).status_code == 200
        with TestClient(app) as customer:
            assert customer.post('/api/auth/register', json={'email':'customer@example.test','password':'local-test-password','name':'Customer'}).status_code == 200
            report = customer.post('/api/feedback', data={'description':'Expired voucher can still be claimed','expected':'Claim blocked','idempotency_key':str(uuid.uuid4())}).json()
            yield admin, customer, report['ticket_id']


def ticket(admin, tid):
    return next(t for t in admin.get('/api/state').json()['tickets'] if t['id'] == tid)


def enqueue(admin, tid, mode='reproduce', **extra):
    return admin.post(f'/api/tickets/{tid}/browser-runs', json={'version':ticket(admin,tid)['version'],'mode':mode,**extra})


def perform(monkeypatch, outcome='reproduced', expected_plan=None):
    calls = []
    async def fake_execute(payload, stored_plan=None):
        if expected_plan is not None:
            assert stored_plan == expected_plan
        calls.append((payload, copy.deepcopy(stored_plan)))
        return {'outcome':outcome, 'summary':'MOCKED browser observation: '+outcome,
                'plan':stored_plan or PLAN, 'steps':[{'action':'assert','expected_visible':outcome=='passed','bug_visible':outcome=='reproduced'}],
                'screenshots':[{'name':'result.png','bytes':b'\x89PNG\r\n\x1a\nTEST'}],
                'model_used':stored_plan is None,'observed_version':payload['build_version']}
    monkeypatch.setattr(browser_runner,'execute_run',fake_execute)
    row = browser_jobs.claim_next()
    assert row is not None
    browser_jobs.run_job(row)
    return row, calls


def prepare_fixing(admin, tid, monkeypatch):
    assert enqueue(admin,tid).status_code == 202
    perform(monkeypatch)
    current = ticket(admin,tid)
    assert current['status'] == 'Fixing'
    return current


def start_testing(admin, tid, *, auto_check=True, **extra):
    admin.put('/api/codex-settings', json={'testing_enabled':auto_check}).raise_for_status()
    response = admin.post(f'/api/tickets/{tid}/transition',
                          json={'version':ticket(admin,tid)['version'],'status':'Testing',**extra})
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'Testing'
    return response.json()


def test_ai_auto_check_blocks_goal_runs_until_enabled(workspace, monkeypatch):
    admin, _, tid = workspace
    prepare_fixing(admin, tid, monkeypatch)
    admin.put('/api/codex-settings', json={'enabled':True}).raise_for_status()
    start_testing(admin, tid, auto_check=False)
    assert admin.get('/api/state').json()['browser_config']['ai_auto_check'] is False
    assert browser_jobs.claim_next() is None
    blocked = enqueue(admin, tid, 'retest', goal_test=True)
    assert blocked.status_code == 409 and 'Auto-check in Testing' in blocked.json()['detail']

    admin.put('/api/codex-settings', json={'testing_enabled':True}).raise_for_status()
    admin.put('/api/codex-settings', json={'enabled':False}).raise_for_status()
    state = admin.get('/api/state').json()
    assert state['browser_config']['ai_auto_check'] is True and not state['browser_config']['codex_managed']
    accepted = enqueue(admin, tid, 'retest', goal_test=True).raise_for_status().json()
    admin.put('/api/codex-settings', json={'testing_enabled':False}).raise_for_status()
    async def unexpected_execution(*args, **kwargs):
        pytest.fail('A queued AI check must not execute after the switch is turned off.')
    monkeypatch.setattr(browser_runner, 'execute_run', unexpected_execution)
    browser_jobs.run_job(browser_jobs.claim_next())
    stopped = admin.get(f"/api/browser-runs/{accepted['id']}").json()
    assert stopped['status'] == 'failed' and 'turned off' in stopped['error']
    version = ticket(admin, tid)['version']
    recorded = admin.post(f'/api/tickets/{tid}/verify', json={
        'version':version, 'outcome':'Passed', 'evidence':'Manually checked', 'build_version':'local test'})
    assert recorded.raise_for_status().json()['status'] == 'Fixed'


def test_testing_stage_and_run_button_use_ticket_goal(workspace, monkeypatch):
    admin, _, tid = workspace
    prepare_fixing(admin, tid, monkeypatch)
    monkeypatch.setattr(browser_jobs, 'browser_site', lambda *args: ('http://127.0.0.1:5171/dashboard', 'explicit', True))
    start_testing(admin, tid)
    automatic, calls = perform(monkeypatch, 'inconclusive')
    payload, replay = calls[0]
    assert replay is None
    assert payload['goal_test'] and payload['guided_browser']
    assert 'Claim blocked' in payload['codex_browser_reason']
    assert not payload['browser_settings']['allow_writes']
    assert ticket(admin, tid)['status'] == 'Testing'

    retry = enqueue(admin, tid, 'retest', goal_test=True)
    assert retry.status_code == 202 and retry.json()['id'] != automatic['id']
    _, calls = perform(monkeypatch, 'passed')
    assert calls[0][0]['codex_browser_reason'] == payload['codex_browser_reason']
    assert ticket(admin, tid)['status'] == 'Fixed'


@pytest.mark.parametrize('case', ['linked-login', 'no-login', 'wrong-login', 'changed-settings', 'revoked-during-run'])
def test_linked_repair_verification_uses_the_pinned_worktree_and_its_own_login(workspace, monkeypatch, tmp_path, case):
    from backend import auto_fixes, auto_repair_runner, project_launch

    admin, _, tid = workspace
    prepare_fixing(admin, tid, monkeypatch)
    linked = admin.post('/api/projects', json={'name': 'Linked Web'}).raise_for_status().json()['id']
    origin_site = 'https://ticket-project.example.test'
    linked_site = 'http://localhost:5181'
    worktree_site = 'http://127.0.0.1:5181'
    saved_credentials = {'username': 'linked-test-account', 'password': 'linked-test-password'}

    def profile(site, login, credentials):
        return {
            'enabled': True,
            'target_url': site + '/',
            'allowed_origins': [site, login.rsplit('/', 1)[0]] if login else [site],
            'auth_mode': 'form' if login else 'none',
            'login_url': login,
            'username_selector': '#account',
            'password_selector': '#password',
            'submit_selector': '#sign-in',
            **credentials,
        }

    admin.put('/api/browser-settings', json={
        'version': 1, **profile(origin_site, origin_site + '/signin',
                                {'username': 'ticket-project-account', 'password': 'ticket-project-password'}),
    }).raise_for_status()
    linked_header = {'X-Project-Id': str(linked)}
    linked_login = '' if case == 'no-login' else linked_site + '/signin'
    if case == 'wrong-login':
        linked_login = 'https://another-project.example.test/signin'
    linked_profile = profile(linked_site, linked_login, saved_credentials if linked_login else {})
    linked_settings = admin.put('/api/browser-settings', headers=linked_header, json={
        'version': 1, **linked_profile,
    }).raise_for_status().json()
    with db.transaction() as con:
        con.execute('UPDATE feedback SET page_url=? WHERE ticket_id=?', (linked_site + '/memberships', tid))

    worktree = str(tmp_path / 'repair')
    repair = {'id': 17, 'worktree': worktree, 'build_version': 'linked-repair-v1', 'target_project_id': linked}
    allow = True
    monkeypatch.setattr(auto_fixes, 'verification_target', lambda con, ticket_id: repair)
    monkeypatch.setattr(auto_fixes, 'verification_is_current', lambda *args: allow)
    monkeypatch.setattr(auto_repair_runner, 'build_version', lambda root: repair['build_version'])
    launches = []

    def launch(root, pid, *, isolated=False):
        launches.append((root, pid, isolated))
        assert (root, pid, isolated) == (worktree, -repair['id'], True)
        return project_launch.LaunchStatus('ready', site_url=worktree_site + '/')

    monkeypatch.setattr(project_launch, 'ensure_started', launch)
    monkeypatch.setattr(project_launch, 'isolated_ready_site', lambda *args: worktree_site + '/')

    async def run_browser(payload, stored_plan=None):
        nonlocal allow
        assert case not in {'wrong-login', 'changed-settings'}
        assert payload['target_url'] == worktree_site + '/'
        assert payload['start_url'] == worktree_site + '/memberships'
        assert payload['browser_settings']['allowed_origins'] == [worktree_site]
        assert not payload['browser_settings']['allow_writes']
        assert not payload['follow_public_links']
        assert payload['credentials'] == ({} if case == 'no-login' else saved_credentials)
        assert payload['browser_settings']['login_url'] == ('' if case == 'no-login' else worktree_site + '/signin')
        if case == 'revoked-during-run':
            allow = False
        return {'outcome': 'passed', 'summary': 'Checked the linked repair worktree.', 'steps': []}

    monkeypatch.setattr(browser_runner, 'execute_run', run_browser)
    start_testing(admin, tid)
    run = browser_jobs.claim_next()
    queued = json.loads(run['input_json'])
    assert queued['repair_target_project_id'] == linked
    assert queued['linked_repair_browser_revision'] == linked_settings['version']
    assert 'credentials' not in queued and 'browser_settings' not in queued
    if case == 'changed-settings':
        admin.put('/api/browser-settings', headers=linked_header, json={
            **linked_profile, 'version': linked_settings['version'], 'login_success_text': 'Changed',
        }).raise_for_status()

    browser_jobs.run_job(run)
    result = admin.get(f"/api/browser-runs/{run['id']}").raise_for_status().json()
    if case in {'linked-login', 'no-login'}:
        assert result['status'] == 'succeeded' and result['applied'], result
        assert ticket(admin, tid)['status'] == 'Fixed'
    else:
        assert not result['applied'], result
        assert ticket(admin, tid)['status'] == 'Testing'
        if case == 'wrong-login':
            assert 'linked project' in result['error']
        if case == 'changed-settings':
            assert result['stale'] and not launches
        if case == 'revoked-during-run':
            assert result['stale'] and result['outcome'] == 'inconclusive'


def test_one_off_test_page_retries_without_changing_project_settings(workspace, monkeypatch):
    admin, customer, tid = workspace
    prepare_fixing(admin, tid, monkeypatch)
    start_testing(admin, tid)
    perform(monkeypatch, "inconclusive")
    before = admin.get('/api/state').json()['browser_settings']
    url = 'http://127.0.0.1:5171/#/dashboard/live-tv'
    request = {'version': ticket(admin, tid)['version'], 'mode': 'retest', 'test_page_url': url}

    assert customer.post(f'/api/tickets/{tid}/browser-runs', json=request).status_code == 403
    assert enqueue(admin, tid, 'retest', test_page_url='http://localhost:8377/').status_code == 422
    assert enqueue(admin, tid, 'retest', test_page_url=url, e2e_goal='Try payment').status_code == 422
    queued = enqueue(admin, tid, 'retest', test_page_url=url)
    assert queued.status_code == 202
    assert enqueue(admin, tid, 'retest', test_page_url=url).json()['id'] == queued.json()['id']
    assert enqueue(admin, tid, 'retest', test_page_url='http://localhost:5181/').status_code == 409
    _, calls = perform(monkeypatch, 'inconclusive')
    payload, replay = calls[0]
    assert replay is None
    assert payload['target_url'] == payload['start_url'] == url
    assert not payload['browser_settings']['allow_writes'] and not payload['follow_public_links']
    assert admin.get('/api/state').json()['browser_settings'] == before

    monkeypatch.setattr(browser_jobs, 'browser_site', lambda *_: ('', 'folder', True))
    retry = enqueue(admin, tid, 'retest')
    assert retry.status_code == 202 and retry.json()['phase'] == 'preparing'
    _, calls = perform(monkeypatch, 'passed')
    assert calls[0][0]['start_url'] == url
    assert ticket(admin, tid)['status'] == 'Fixed'


def test_auth_and_configuration_gates(workspace, monkeypatch):
    admin, customer, tid = workspace
    payload = {'version':1,'mode':'reproduce'}
    with TestClient(app) as anon:
        assert anon.post(f'/api/tickets/{tid}/browser-runs',json=payload).status_code == 401
    assert customer.post(f'/api/tickets/{tid}/browser-runs',json=payload).status_code == 403
    monkeypatch.setattr(ai_engine, 'name', lambda con, pid: 'api')
    monkeypatch.delenv('QA_AI_API_KEY')
    assert enqueue(admin,tid).status_code == 503
    with db.reading() as con:
        assert con.execute('SELECT count(*) FROM browser_runs').fetchone()[0] == 0
    monkeypatch.setenv('QA_AI_API_KEY','not-real')
    monkeypatch.setenv('QA_BROWSER_ENABLED','0')
    assert enqueue(admin,tid).status_code == 503


def test_default_browser_uses_codex_without_a_provider(workspace, monkeypatch):
    admin, _, tid = workspace
    monkeypatch.delenv('QA_AI_API_KEY')
    monkeypatch.setattr(jobs, 'configuration', lambda: pytest.fail('Unexpected API configuration lookup'))
    cfg = browser_jobs.configuration()
    assert cfg['engine'] == 'codex' and cfg['model'] == 'Codex' and cfg['ai_configured']
    assert enqueue(admin, tid).status_code == 202


def test_auto_confirm_off_keeps_browser_evidence_for_manual_confirmation(workspace, monkeypatch):
    admin, _, tid = workspace
    settings = admin.put("/api/codex-settings", json={"auto_confirm_enabled": False}).raise_for_status().json()
    assert not settings["auto_confirm_enabled"] and not settings["enabled"]
    assert enqueue(admin, tid).status_code == 202
    perform(monkeypatch)

    state = admin.get("/api/state").raise_for_status().json()
    run = state["browser_runs"][0]
    assert run["outcome"] == "reproduced" and not run["applied"]
    assert tid in state["reproduction_ticket_ids"]
    new = ticket(admin, tid)
    assert new["status"] == "New"
    confirmed = admin.post(f"/api/tickets/{tid}/transition", json={
        "status": "Confirmed", "version": new["version"], "evidence": run["summary"],
    }).raise_for_status().json()
    assert confirmed["status"] == "Confirmed"


def test_reproduction_retest_and_screenshot_acl(workspace, monkeypatch):
    admin, customer, tid = workspace
    created = enqueue(admin,tid).json()
    row, calls = perform(monkeypatch)
    assert calls[0][1] is None
    result = admin.get('/api/browser-runs/'+str(created['id'])).json()
    assert result['status'] == 'succeeded' and result['outcome'] == 'reproduced' and result['applied']
    current = ticket(admin,tid)
    assert current['status'] == 'Fixing'
    assert [event['kind'] for event in current['history'][:2]] == ['transition', 'confirmation']
    shot = result['screenshots'][0]['url']
    assert admin.get(shot).status_code == 200
    assert customer.get(shot).status_code == 403
    assert customer.get('/api/browser-runs/'+str(created['id'])).status_code == 403
    assert customer.get('/api/state').json()['browser_runs'] == []
    with TestClient(app) as anon:
        assert anon.get(shot).status_code == 401
    assert admin.post('/api/demo-mode',json={'mode':'fixed'}).status_code == 200
    assert enqueue(admin,tid,'retest',build_version='demo-fixed-v2').status_code == 409
    start_testing(admin,tid)
    created = enqueue(admin,tid,'retest',build_version='demo-fixed-v2').json()
    row, calls = perform(monkeypatch, 'passed', PLAN)
    assert row['id'] == created['id']
    assert calls[0][1] == PLAN
    finished = admin.get('/api/browser-runs/'+str(created['id'])).json()
    assert finished['applied'] and not finished['model_used']
    assert ticket(admin,tid)['status'] == 'Fixed'
    assert ticket(admin,tid)['history'][0]['data']['source'] == 'browser'
    assert customer.get('/api/state').json()['feedback'][0]['status'] == 'Fixed'


def test_testing_without_a_reproduction_checks_current_build_and_can_retry(workspace, monkeypatch):
    admin, _, tid = workspace
    transition = f'/api/tickets/{tid}/transition'
    source_evidence = 'The reported condition was confirmed from source.'
    confirmed = admin.post(transition, json={'version': 1, 'status': 'Confirmed', 'evidence': source_evidence})
    assert confirmed.raise_for_status().json()['status'] == 'Fixing'
    assert enqueue(admin, tid).status_code == 409
    assert enqueue(admin, tid, 'retest', build_version='demo-buggy-v1').status_code == 409

    with monkeypatch.context() as scope:
        scope.setattr(browser_jobs.codex_reviews, 'enqueue', lambda *args: pytest.fail('Verification should not replace a source review'))
        start_testing(admin,tid)
        attempt = enqueue(admin,tid,'retest').json()
        row, calls = perform(scope, 'inconclusive')
        assert row['id'] == attempt['id'] and calls[0][1] is None
        assert not admin.get(f"/api/browser-runs/{attempt['id']}").json()['applied']

        created = enqueue(admin,tid,'retest')
        assert created.status_code == 202
        _, calls = perform(scope)
        assert calls[0][1] is None
        reproduction = admin.get(f"/api/browser-runs/{created.json()['id']}").json()
        assert reproduction['applied'] and reproduction['outcome'] == 'reproduced'

    current = ticket(admin, tid)
    assert current['status'] == 'Testing' and current['evidence'] == source_evidence
    assert current['history'][0]['kind'] == 'verification'
    assert current['history'][0]['data']['run_id'] == reproduction['id']
    assert current['history'][0]['data']['stage'] == 'Testing'
    assert sum(event['kind'] == 'confirmation' for event in current['history']) == 1
    with db.reading() as con:
        assert browser_jobs.reproduction_ticket_ids(con, 1) == []
    assert enqueue(admin, tid).status_code == 409

    assert admin.post('/api/demo-mode', json={'mode': 'fixed'}).status_code == 200
    assert enqueue(admin, tid, 'retest', build_version='demo-fixed-v2').status_code == 202
    perform(monkeypatch, 'passed', PLAN)
    assert ticket(admin, tid)['status'] == 'Fixed'


def test_inbox_exposes_recorded_link_evidence(workspace):
    admin, _, tid = workspace
    rid = enqueue(admin, tid).json()["id"]
    step = {"action": "inspect_link", "label": "Footer Instagram", "expected_url": "https://example.org/?hl=en",
            "actual_url": "https://example.org/profile/"}
    with db.transaction() as con:
        con.execute("UPDATE browser_runs SET steps_json=? WHERE id=?", (json.dumps([step]), rid))
    run = admin.get('/api/state').json()['inbox_runs'][str(tid)]
    assert run['step_count'] == 1 and run['link_check'] == step


def test_inbox_exposes_only_latest_final_screenshot_to_staff(workspace, monkeypatch):
    admin, customer, tid = workspace
    assert enqueue(admin, tid).status_code == 202
    first, _ = perform(monkeypatch, 'passed')
    path = admin.get('/api/state').json()['inbox_runs'][str(tid)]['result_screenshot_url']
    assert admin.get(path).headers['content-type'] == 'image/png'
    assert customer.get(path).status_code == 403
    assert str(tid) not in customer.get('/api/state').json()['inbox_runs']

    latest = enqueue(admin, tid).json()['id']
    assert latest != first['id']
    with db.transaction() as con:
        con.execute('INSERT INTO browser_screenshots(run_id,name,content) VALUES(?,?,?)',
                    (latest, 'step-1.png', b'not the final screenshot'))
    run = admin.get('/api/state').json()['inbox_runs'][str(tid)]
    assert run['id'] == latest and 'result_screenshot_url' not in run


def test_ticket_run_history_includes_older_runs_and_is_staff_only(workspace):
    admin, customer, tid = workspace
    other_tid = customer.post('/api/feedback', data={
        'description':'Unrelated report', 'idempotency_key':str(uuid.uuid4())
    }).json()['ticket_id']
    with db.transaction() as con:
        insert = """INSERT INTO browser_runs
            (ticket_id,actor_id,ticket_version,project_version,environment_version,
             mode,status,build_version,input_json,created_at)
            VALUES (?,1,1,1,1,'retest','failed',?,'{}',?)"""
        con.execute(insert, (tid, 'older-build', db.now()))
        con.executemany(insert, [(other_tid, 'unrelated-build', db.now())]*101)
        con.execute(insert, (tid, 'newer-build', db.now()))

    path = f'/api/tickets/{tid}/browser-runs'
    assert customer.get(path).status_code == 403
    assert admin.get(path).status_code == 200
    history = admin.get(path).json()
    assert [row['build_version'] for row in history] == ['newer-build', 'older-build']
    assert set(history[1]) == {'id', 'mode', 'status', 'outcome', 'build_version', 'created_at'}
    assert admin.get(f"/api/browser-runs/{history[1]['id']}").json()['ticket_id'] == tid


@pytest.mark.parametrize('outcome',['reproduced','inconclusive'])
def test_failed_or_inconclusive_retest_does_not_fix(workspace, monkeypatch, outcome):
    admin, _, tid = workspace
    prepare_fixing(admin,tid,monkeypatch)
    start_testing(admin,tid)
    perform(monkeypatch,outcome,PLAN)
    current = ticket(admin,tid)
    assert current['status'] == 'Testing'
    assert current['retest_result'] == ('Failed' if outcome=='reproduced' else None)


def test_verification_links_only_the_latest_matching_repair_in_the_current_cycle(workspace, monkeypatch):
    admin, _, tid = workspace
    prepare_fixing(admin, tid, monkeypatch)
    with db.transaction() as con:
        for build in ('demo-buggy-v1', 'demo-fixed-v2'):
            db.event(con, tid, 1, 'AI fix result submitted', 'ai_fix_result', {'build_version': build})
            db.bump(con, tid)
    repair_id = ticket(admin, tid)['history'][0]['id']

    start_testing(admin,tid,build_version='demo-buggy-v1')
    perform(monkeypatch, 'reproduced', PLAN)
    current = ticket(admin, tid)
    assert current['status'] == 'Testing'
    assert current['history'][0]['data']['outcome'] == 'Failed'
    assert 'repair_result_id' not in current['history'][0]['data']

    def manual_retest(version):
        response = admin.post(f'/api/tickets/{tid}/verify', json={
            'version': version, 'outcome': 'Failed', 'evidence': 'Browser still shows the issue.',
            'build_version': 'demo-fixed-v2',
        })
        assert response.status_code == 200, response.text
        return response.json()

    manual = manual_retest(current['version'])
    assert manual['history'][0]['data']['repair_result_id'] == repair_id

    assert admin.post('/api/demo-mode', json={'mode': 'fixed'}).status_code == 200
    assert enqueue(admin, tid, 'retest', build_version='demo-fixed-v2').status_code == 202
    perform(monkeypatch, 'passed', PLAN)
    current = ticket(admin, tid)
    assert current['status'] == 'Fixed'
    assert current['history'][0]['data']['repair_result_id'] == repair_id

    reopened = admin.post(f'/api/tickets/{tid}/transition', json={
        'version': current['version'], 'status': 'Fixing',
    })
    assert reopened.status_code == 200
    testing = start_testing(admin,tid)
    assert 'repair_result_id' not in manual_retest(testing['version'])['history'][0]['data']


@pytest.mark.parametrize('change',['ticket','project','environment','actor'])
def test_stale_results_do_not_apply(workspace, monkeypatch, change):
    admin, _, tid = workspace
    created = enqueue(admin,tid).json()
    # Change the source after queueing, as if another request completed during execution.
    with db.transaction() as con:
        if change == 'ticket':
            db.bump(con,tid)
        elif change == 'project':
            con.execute('UPDATE project SET version=version+1 WHERE id=1')
        elif change == 'environment':
            con.execute('UPDATE demo_settings SET version=version+1 WHERE id=1')
        elif change == 'actor':
            con.execute("UPDATE users SET role='customer' WHERE id=1")
    perform(monkeypatch)
    with db.reading() as con:
        result = con.execute('SELECT * FROM browser_runs WHERE id=?',(created['id'],)).fetchone()
        assert result['stale'] and not result['applied']
        assert con.execute('SELECT status FROM tickets WHERE id=?',(tid,)).fetchone()[0] == 'New'


def test_duplicate_enqueue_and_restart_never_replays(workspace):
    admin, _, tid = workspace
    first = enqueue(admin,tid).json()
    assert enqueue(admin,tid).json()['id'] == first['id']
    assert enqueue(admin,tid,'retest',build_version='demo-buggy-v1').status_code == 409
    assert admin.post('/api/demo-mode',json={'mode':'fixed'}).status_code == 409
    browser_jobs.recover_interrupted()
    assert browser_jobs.claim_next() is None
    old = admin.get('/api/browser-runs/'+str(first['id'])).json()
    assert old['status'] == 'failed'
    assert enqueue(admin,tid).json()['id'] != first['id']
    browser_jobs.claim_next()
    browser_jobs.recover_interrupted()
    assert browser_jobs.claim_next() is None


def test_reentering_testing_does_not_reuse_a_run_from_an_earlier_cycle(workspace, monkeypatch):
    admin, _, tid = workspace
    prepare_fixing(admin, tid, monkeypatch)
    first = start_testing(admin, tid)
    old_run = admin.get(f'/api/tickets/{tid}/browser-runs').json()[0]
    admin.post(f'/api/tickets/{tid}/transition', json={'version':first['version'], 'status':'Fixing'}).raise_for_status()
    start_testing(admin, tid)
    assert enqueue(admin, tid, 'retest').status_code == 409

    queued = browser_jobs.claim_next()
    assert queued['id'] == old_run['id']
    browser_jobs.run_job(queued)
    assert admin.get(f"/api/browser-runs/{old_run['id']}").json()['stale']
    assert enqueue(admin, tid, 'retest').status_code == 202
    new_run, _ = perform(monkeypatch, 'passed', PLAN)
    assert new_run['id'] != old_run['id']
    assert ticket(admin, tid)['status'] == 'Fixed'


def test_retest_requires_testing_stage_and_correct_demo_version(workspace,monkeypatch):
    admin, _, tid = workspace
    assert enqueue(admin,tid,'retest',build_version='demo-buggy-v1').status_code == 409
    prepare_fixing(admin,tid,monkeypatch)
    start_testing(admin,tid,build_version='invented-version')
    assert enqueue(admin,tid,'retest',build_version='invented-version').status_code == 422
    # Retest replay does not need a model key, since the original recipe must not change.
    monkeypatch.delenv('QA_AI_API_KEY')
    assert enqueue(admin,tid,'retest',build_version='demo-buggy-v1').status_code == 202
    perform(monkeypatch,'passed',PLAN)
    assert ticket(admin,tid)['status'] == 'Fixed'


def test_modified_rules_cannot_reuse_original_plan(workspace,monkeypatch):
    admin, _, tid = workspace
    prepare_fixing(admin,tid,monkeypatch)
    with db.transaction() as con:
        con.execute('UPDATE project SET rules=?,version=version+1 WHERE id=1',(json.dumps(['Changed rule']),))
    start_testing(admin,tid)
    retried = enqueue(admin,tid,'retest',build_version='demo-buggy-v1')
    assert retried.status_code == 202
    row, calls = perform(monkeypatch, 'inconclusive')
    assert row['id'] == retried.json()['id']
    payload, stored_plan = calls[0]
    assert stored_plan is None and payload['fresh_acceptance']
    assert payload['rules'] == ['Changed rule']


@pytest.mark.parametrize('has_baseline',[True, False])
def test_real_browser_full_api_lifecycle_with_mocked_planner(workspace, monkeypatch, has_baseline):
    """Real app HTTP, Chromium, screenshots and status transitions; ONLY model reply mocked."""
    import socket
    import threading
    import time
    import uvicorn

    admin, customer, tid = workspace
    calls = []
    monkeypatch.delenv('QA_AI_API_KEY')
    def mocked_codex(payload, image_path, instructions, schema, timeout):
        calls.append(payload)
        assert 'Expired' in payload['visible_page'] and 'Claim voucher' in payload['visible_page']
        assert 'Member Hub' in instructions and 'actions' in schema['required']
        return PLAN
    monkeypatch.setattr(codex_cli, 'structured_call', mocked_codex)
    sock = socket.socket()
    sock.bind(('127.0.0.1',0))
    port = sock.getsockname()[1]
    sock.listen(16)
    server = uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=port,log_level='error',lifespan='off'))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]),daemon=True)
    thread.start()
    try:
        deadline = time.monotonic()+5
        while not server.started and time.monotonic()<deadline:
            time.sleep(.02)
        assert server.started
        monkeypatch.setenv('QA_BROWSER_TARGET_URL',f'http://127.0.0.1:{port}/demo')
        if has_baseline:
            created = enqueue(admin,tid).json()
            browser_jobs.run_job(browser_jobs.claim_next())
            baseline = admin.get('/api/browser-runs/'+str(created['id'])).json()
            assert baseline['outcome'] == 'reproduced', baseline
            assert baseline['applied'] and ticket(admin,tid)['status'] == 'Fixing'
            photo = admin.get(baseline['screenshots'][-1]['url'])
            assert photo.content.startswith(b'\x89PNG') and len(photo.content)>1000
        else:
            admin.post(f'/api/tickets/{tid}/transition',json={'version':1,'status':'Confirmed',
                       'evidence':'Confirmed through source review.'}).raise_for_status()
        assert ticket(admin,tid)['status'] == 'Fixing'
        assert admin.post('/api/demo-mode',json={'mode':'fixed'}).status_code==200
        start_testing(admin,tid)
        created = browser_jobs.claim_next()
        assert created is not None and created['mode'] == 'retest'
        browser_jobs.run_job(created)
        retest = admin.get('/api/browser-runs/'+str(created['id'])).json()
        assert retest['outcome']=='passed', retest
        assert retest['applied'] and ticket(admin,tid)['status']=='Fixed'
        assert customer.get('/api/state').json()['feedback'][0]['status']=='Fixed'
        assert len(calls)==1
    finally:
        server.should_exit=True
        thread.join(timeout=5)
        sock.close()
