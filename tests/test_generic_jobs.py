"""Generic-job integration: real API/SQLite, deliberately mocked browser execution."""
import json
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import pytest
from fastapi.testclient import TestClient

from backend import browser_config, browser_jobs, browser_runner, codex_cli, codex_reviews, db, jobs


@pytest.fixture
def workspace(tmp_path,monkeypatch):
    monkeypatch.setenv('QA_DATA_DIR',str(tmp_path))
    monkeypatch.setenv('QA_AI_BASE_URL','https://provider.example/v1')
    monkeypatch.setenv('QA_AI_API_KEY','mock-provider-key-not-real')
    monkeypatch.setenv('QA_AI_MODEL','mock-model')
    monkeypatch.delenv('QA_BROWSER_TARGET_URL',raising=False)
    monkeypatch.delenv('QA_BROWSER_ENABLED',raising=False)
    for module in (jobs,browser_jobs):
        monkeypatch.setattr(module,'start_worker',lambda:None)
        monkeypatch.setattr(module,'stop_worker',lambda:None)
    monkeypatch.setattr(browser_jobs,'_runtime',True)
    monkeypatch.setattr(codex_cli, 'cli_path', lambda: 'mock-codex')
    from backend.main import app
    with TestClient(app) as admin:
        assert admin.post('/api/auth/setup',json={'email':'admin@example.test','password':'admin-test-password','name':'Admin'}).status_code==200
        with TestClient(app) as customer:
            assert customer.post('/api/auth/register',json={'email':'customer@example.test','password':'customer-test-password','name':'Customer'}).status_code==200
            yield {'app':app,'admin':admin,'customer':customer,'path':tmp_path}


def save_settings(client,**changes):
    old=client.get('/api/browser-settings').json()
    body={k:old[k] for k in browser_config.DEFAULTS}
    body.update(version=old['version'])
    body.update(changes)
    r=client.put('/api/browser-settings',json=body)
    assert r.status_code==200,r.text
    return r.json()


def configure(workspace,**changes):
    value={'enabled':True,'target_url':'http://127.0.0.1:9899/profile','allowed_origins':['http://127.0.0.1:9899'],
           'auth_mode':'form','login_url':'http://127.0.0.1:9899/login','username':'private-runner-user',
           'password':'private-runner-password','allow_writes':True,'auto_reproduce':False}
    value.update(changes)
    return save_settings(workspace['admin'],**value)


def report(client, page_url=''):
    r=client.post('/api/feedback',data={'description':'Phone changes disappear after a page refresh.',
        'expected':'Saved phone number persists after refresh.','idempotency_key':str(uuid.uuid4()),'page_url':page_url})
    assert r.status_code in (200,201),r.text
    return r.json()


def ticket(client,tid):
    return next(t for t in client.get('/api/state').json()['tickets'] if t['id']==tid)


def enqueue(client,tid,mode='reproduce',build_version='',*,goal_test=False):
    return client.post(f'/api/tickets/{tid}/browser-runs',json={'version':ticket(client,tid)['version'],
        'mode':mode,'build_version':build_version,'goal_test':goal_test})


def start_testing(client, tid, **extra):
    response = client.post(f'/api/tickets/{tid}/transition', json={
        'version':ticket(client,tid)['version'], 'status':'Testing', **extra})
    assert response.status_code == 200, response.text


def result(outcome='reproduced',secret_echo=False):
    summary='The old phone value returned after refresh.'
    if secret_echo: summary+=' private-runner-user private-runner-password'
    return {'outcome':outcome,'summary':summary,'plan':{'schema_version':2,'actions':[
        {'action':'fill','name':'Phone','value':'5551002'}, {'action':'click','name':'Save'}, {'action':'reload'}],
        'expected':'5551002','bug':'5551001'},'steps':[{'action':'check','summary':summary}],
        'screenshots':[{'name':'after.png','bytes':b'\x89PNG\r\n\x1a\nunit-test-image'}],'model_used':True}


def run(monkeypatch,outcome='reproduced',capture=None,secret_echo=False,approval_origin='',before_finish=None):
    async def execute(payload,stored_plan=None):
        if capture is not None:
            capture.update(payload=payload,stored_plan=stored_plan)
        r=result(outcome,secret_echo)
        if approval_origin:
            r['approval_origin']=approval_origin
        if stored_plan is not None:
            r['plan']=stored_plan;r['model_used']=False
        if before_finish:
            before_finish()
        return r
    monkeypatch.setattr(browser_runner,'execute_run',execute)
    queued=browser_jobs.claim_next()
    assert queued
    browser_jobs.run_job(queued)
    return queued


def test_auto_report_queues_with_admin_and_keeps_credentials_private(workspace,monkeypatch):
    admin,customer=workspace['admin'],workspace['customer']
    settings=configure(workspace,auto_reproduce=True)
    report(customer)
    assert not admin.get('/api/state').json()['browser_runs']
    monkeypatch.setattr(codex_reviews, 'enqueue', lambda *args: False)
    admin.put('/api/codex-settings', json={'enabled':True}).raise_for_status()
    f=report(customer)
    state=admin.get('/api/state').json()
    assert len(state['browser_runs'])==1
    queued=state['browser_runs'][0]
    assert queued['status']=='queued' and queued['actor_id']==state['user']['id']
    assert state['inbox_runs'][str(f['ticket_id'])]['status']=='queued'
    with db.reading() as con:
        snapshot=con.execute('SELECT input_json FROM browser_runs WHERE id=?',(queued['id'],)).fetchone()[0]
    assert 'private-runner-user' not in snapshot and 'private-runner-password' not in snapshot
    assert json.loads(snapshot)['browser_settings']['credential_revision']==settings['credential_revision']
    capture={}
    run(monkeypatch,capture=capture,secret_echo=True)
    assert capture['payload']['credentials']=={'username':'private-runner-user','password':'private-runner-password'}
    assert capture['stored_plan'] is None
    observed=admin.get(f"/api/browser-runs/{queued['id']}").json()
    assert observed['applied'] and observed['outcome']=='reproduced'
    assert ticket(admin,f['ticket_id'])['status']=='Fixing'
    with db.reading() as con:
        stored=con.execute('SELECT input_json,plan_json,steps_json,summary,error FROM browser_runs WHERE id=?',(queued['id'],)).fetchone()
        values=json.dumps(list(stored))
    assert 'private-runner-user' not in values and 'private-runner-password' not in values
    assert 'private-runner-password' not in json.dumps(admin.get('/api/state').json())
    inbox_run=admin.get('/api/state').json()['inbox_runs'][str(f['ticket_id'])]
    assert inbox_run['id']==queued['id'] and inbox_run['outcome']=='reproduced' and inbox_run['step_count']==1
    customer_state=customer.get('/api/state').json()
    assert customer_state['inbox_runs']=={}
    assert customer_state['feedback'][0]['status']=='Fixing'
    assert customer_state['browser_settings']=={} and customer_state['browser_runs']==[]
    assert customer.get('/api/browser-settings').status_code==403
    assert customer.get(observed['screenshots'][0]['url']).status_code==403


def test_guided_alternate_credentials_only_exist_in_worker_memory(workspace, monkeypatch):
    admin = workspace['admin']
    alternate = {'username': 'alternate-qa-login', 'password': 'private-alternate-password'}
    configure(workspace, alternate_label='Lapsed membership', alternate_username=alternate['username'],
              alternate_password=alternate['password'])
    tid = report(workspace['customer'])['ticket_id']
    with db.transaction() as con:
        rid, error = browser_jobs.enqueue_codex_requested(con, tid, 'Compare account conditions.', guided_browser=True)
        assert rid and not error

    async def execute(payload, stored_plan=None):
        assert payload['alternate_credentials'] == alternate
        output = result('inconclusive')
        output['summary'] = f"Observed {alternate['username']} and {alternate['password']}."
        output['steps'] = [{'action': 'check', 'summary': output['summary']}]
        return output

    monkeypatch.setattr(browser_runner, 'execute_run', execute)
    browser_jobs.run_job(browser_jobs.claim_next())
    with db.reading() as con:
        stored = con.execute('SELECT input_json,steps_json,summary,error FROM browser_runs WHERE id=?', (rid,)).fetchone()
    assert '[REDACTED]' in stored['summary']
    assert all(value not in json.dumps(list(stored)) for value in alternate.values())
    assert all(value not in admin.get('/api/state').text for value in alternate.values())

    assert enqueue(admin, tid).status_code == 202
    capture = {}
    run(monkeypatch, 'inconclusive', capture=capture)
    assert 'alternate_credentials' not in capture['payload']


@pytest.mark.parametrize('missing',['model','runtime'])
def test_unavailable_queue_does_not_reject_report(workspace,monkeypatch,missing):
    configure(workspace,auto_reproduce=True)
    monkeypatch.setattr(codex_reviews, 'enqueue', lambda *args: False)
    workspace['admin'].put('/api/codex-settings', json={'enabled':True}).raise_for_status()
    if missing == 'model':
        def missing_codex():
            raise codex_cli.CodexError('Codex CLI was not found on the QA Pilot server.')
        monkeypatch.setattr(codex_cli, 'cli_path', missing_codex)
    else:
        monkeypatch.setattr(browser_jobs, '_runtime', False)
    f=report(workspace['customer'])
    state=workspace['admin'].get('/api/state').json()
    assert not state['browser_runs']
    t=ticket(workspace['admin'],f['ticket_id'])
    assert t['status']=='New'
    assert any('unavailable' in h['message'] for h in t['history'])


def test_revoked_actor_cancels_before_any_browser_action(workspace,monkeypatch):
    admin=workspace['admin'];configure(workspace)
    f=report(workspace['customer']);assert enqueue(admin,f['ticket_id']).status_code==202
    queued=browser_jobs.claim_next()
    with db.transaction() as con: con.execute("UPDATE users SET role='customer' WHERE id=?",(queued['actor_id'],))
    async def never(*args,**kwargs): pytest.fail('Revoked actor must not execute browser actions')
    monkeypatch.setattr(browser_runner,'execute_run',never)
    browser_jobs.run_job(queued)
    with db.reading() as con:
        row=con.execute('SELECT status,applied FROM browser_runs WHERE id=?',(queued['id'],)).fetchone()
        assert row['status']=='failed' and not row['applied']
        assert con.execute('SELECT status FROM tickets WHERE id=?',(f['ticket_id'],)).fetchone()[0]=='New'


def test_changed_configuration_cancels_before_execution(workspace,monkeypatch):
    admin=workspace['admin'];configure(workspace)
    f=report(workspace['customer']);assert enqueue(admin,f['ticket_id']).status_code==202
    queued=browser_jobs.claim_next()
    # API rejects active configuration edits; simulate external restoration/config replacement.
    with db.transaction() as con: con.execute('UPDATE browser_settings SET version=version+1 WHERE id=1')
    async def never(*args,**kwargs): pytest.fail('Old configuration must not execute browser actions')
    monkeypatch.setattr(browser_runner,'execute_run',never)
    browser_jobs.run_job(queued)
    observed=admin.get(f"/api/browser-runs/{queued['id']}").json()
    assert observed['status']=='failed' and not observed['applied']
    assert ticket(admin,f['ticket_id'])['status']=='New'


def test_retest_uses_saved_plan_and_arbitrary_build_label(workspace,monkeypatch):
    admin=workspace['admin'];configure(workspace)
    f=report(workspace['customer']);assert enqueue(admin,f['ticket_id']).status_code==202
    original={};run(monkeypatch,capture=original)
    tid=f['ticket_id']
    assert ticket(admin,tid)['status']=='Fixing'
    admin.put('/api/codex-settings', json={'testing_enabled':True}).raise_for_status()
    start_testing(admin, tid, build_version='release-2026.11.18')
    run(monkeypatch, 'inconclusive')
    assert enqueue(admin,tid,'retest','release-2026.11.18').status_code==202
    replay={};run(monkeypatch,'passed',capture=replay)
    assert replay['stored_plan']==result()['plan']
    assert replay['payload']['build_version']=='release-2026.11.18'
    assert replay['payload']['target_url']==original['payload']['target_url']
    assert replay['payload']['start_url']==original['payload']['start_url']=='http://127.0.0.1:9899/'
    assert ticket(admin,tid)['status']=='Fixed'
    assert workspace['customer'].get('/api/state').json()['feedback'][0]['status']=='Fixed'


def test_testing_checks_current_build_read_only_without_a_baseline(workspace, monkeypatch):
    admin = workspace['admin']
    configure(workspace)
    tid = report(workspace['customer'])['ticket_id']
    transition = f'/api/tickets/{tid}/transition'
    fixing = admin.post(transition, json={'version':1, 'status':'Confirmed', 'evidence':'Confirmed by reading the source.'}).raise_for_status().json()
    assert fixing['status'] == 'Fixing'
    admin.put('/api/codex-settings', json={'testing_enabled':True}).raise_for_status()
    start_testing(admin,tid)
    observation = {}
    queued = run(monkeypatch, 'passed', capture=observation)
    assert queued['build_version'] == 'Current test build'
    assert observation['stored_plan'] is None
    assert observation['payload']['goal_test'] and not observation['payload']['browser_settings']['allow_writes']
    assert ticket(admin,tid)['status'] == 'Fixed'


@pytest.mark.parametrize('action', ['verified', 'uncertain', 'revoked'])
def test_end_to_end_retest_is_explicit_and_guards_writes(workspace, monkeypatch, action):
    from backend import codex_reviews, local_mock_workflow, project_browser, project_launch

    admin, customer = workspace['admin'], workspace['customer']
    monkeypatch.setattr(codex_reviews, 'claim', lambda: None)
    monkeypatch.setattr(browser_jobs, '_stop', Event())
    site = 'http://127.0.0.1:9899/profile'
    configure(workspace)
    root = workspace['path'] / 'frontend'
    root.mkdir()
    admin.put('/api/project-source', json={'root':str(root), 'ai_excerpts':True}).raise_for_status()
    admin.put('/api/codex-settings', json={'enabled':True,'testing_enabled':True}).raise_for_status()
    running = False
    proof = ''
    mock_api = 'http://127.0.0.1:8089'

    def start(folder, pid):
        nonlocal running
        assert (folder, pid) == (str(root), 1)
        running = True
        return project_launch.LaunchStatus('ready', site)

    monkeypatch.setattr(project_launch, 'ensure_started', start)
    monkeypatch.setattr(project_browser, 'folder_servers', lambda folder: (site,) if running else ())
    monkeypatch.setattr(local_mock_workflow, 'configuration', lambda url: proof if url == site else '')
    tid = report(customer)['ticket_id']
    transition = f'/api/tickets/{tid}/transition'
    browser_runs = f'/api/tickets/{tid}/browser-runs'
    fixing = admin.post(transition, json={'version':1, 'status':'Confirmed', 'evidence':'Observed in the project.'}).raise_for_status().json()
    assert fixing['status'] == 'Fixing'
    start_testing(admin,tid)
    run(monkeypatch, 'inconclusive')

    request = {'mode':'retest', 'version':ticket(admin,tid)['version'], 'e2e_goal':'Verify an entire simulated purchase.'}
    denied = admin.post(browser_runs, json=request)
    assert denied.status_code == 422 and 'verified local mock environment' in denied.text
    assert admin.post(browser_runs, json={**request, 'mode':'reproduce'}).status_code == 422

    proof = mock_api
    running = False
    queued = admin.post(browser_runs, json=request).raise_for_status().json()
    assert queued['phase'] == 'preparing'
    assert admin.post(browser_runs, json=request).raise_for_status().json()['id'] == queued['id']
    assert admin.post(browser_runs, json={**request, 'e2e_goal':'A different goal.'}).status_code == 409
    assert enqueue(admin,tid,'retest').status_code == 409

    async def execute(payload, stored_plan=None):
        nonlocal proof
        assert payload['e2e_goal'] == request['e2e_goal'] and payload['isolated_workflow']
        assert payload['workflow_api'] == mock_api and payload['test_data_action']
        assert payload['browser_settings']['isolated_test_origin'] == 'http://127.0.0.1:9899'
        assert payload['browser_settings']['timeout_seconds'] > 300 and stored_plan is None
        if action == 'revoked':
            proof = ''
            assert not payload['workflow_guard']()
        else:
            assert payload['workflow_guard']()
        return result('inconclusive' if action == 'uncertain' else 'passed')

    monkeypatch.setattr(browser_runner, 'execute_run', execute)
    browser_jobs.run_job(browser_jobs.claim_next())
    final = admin.get(f'/api/browser-runs/{queued["id"]}').raise_for_status().json()
    assert final['applied'] == (action == 'verified')
    assert final['stale'] == (action == 'revoked')
    assert bool(final['submit_attempted']) == (action != 'revoked')
    if action == 'uncertain':
        duplicate = admin.post(browser_runs, json=request)
        assert duplicate.status_code == 409 and 'earlier end-to-end run sent a test request' in duplicate.text


@pytest.mark.parametrize('case', ['different_origin', 'same_origin', 'revoked', 'changed_login'])
def test_testing_prepares_the_approved_linked_folder_with_scoped_login(workspace, monkeypatch, case):
    from backend import codex_reviews, cross_project, project_browser, project_launch

    admin, customer, root = workspace['admin'], workspace['customer'], workspace['path']
    monkeypatch.setattr(codex_reviews, 'claim', lambda: None)
    frontend = admin.post('/api/projects', json={'name': 'Local frontend'}).raise_for_status().json()['id']
    primary_folder, frontend_folder = root / 'backend', root / 'frontend'
    primary_folder.mkdir()
    frontend_folder.mkdir()
    admin.put('/api/project-source', json={'root':str(primary_folder), 'ai_excerpts':True}).raise_for_status()
    admin.put('/api/project-source', params={'project_id':frontend},
              json={'root':str(frontend_folder), 'ai_excerpts':True}).raise_for_status()
    admin.put('/api/codex-settings', json={'testing_enabled':True}).raise_for_status()
    admin.put('/api/codex-settings', params={'project_id':frontend}, json={'testing_enabled':True}).raise_for_status()
    admin.put('/api/project-source/links', json={'project_id':frontend, 'linked':True}).raise_for_status()
    admin_id = admin.get('/api/auth/me').json()['id']
    site = 'http://127.0.0.1:4777/membership'
    login = 'http://localhost:4777/login' if case in {'same_origin', 'changed_login'} else 'https://other-project.example.test/login'
    credentials = {'username':'linked-test-user', 'password':'linked-test-password'}
    with TestClient(workspace['app'], headers={'X-Project-Id':str(frontend)}, cookies=admin.cookies) as linked_admin:
        linked_settings = save_settings(linked_admin, enabled=True, auth_mode='form', target_url='https://other-project.example.test/',
                                       login_url=login, allowed_origins=[browser_config.origin(login)], allow_writes=True,
                                       alternate_username='alternate-project-user', alternate_password='alternate-project-password',
                                       **credentials)

    started = []
    monkeypatch.setattr(project_browser, 'folder_servers', lambda folder: (site,) if folder == str(frontend_folder) and len(started)>1 else ())
    monkeypatch.setattr(browser_jobs._stop, 'wait', lambda delay: False)
    tid = report(customer)['ticket_id']
    with db.transaction() as con:
        plan = [{**cross_project.targets(con, 1)[frontend], 'action':'read_source', 'reason':'Membership page lives here.'}]
        con.execute("INSERT INTO cross_project_reviews(ticket_id,request_id,status,plan_json,decided_by) VALUES(?,?,'approved',?,?)",
                    (tid, uuid.uuid4().hex, json.dumps(plan), admin_id))

    transition = f'/api/tickets/{tid}/transition'
    fixing = admin.post(transition, json={'version':1, 'status':'Confirmed', 'evidence':'Current limitation confirmed from source.'}).raise_for_status().json()
    assert fixing['status'] == 'Fixing'
    start_testing(admin,tid)
    first = enqueue(admin,tid,'retest',goal_test=True).raise_for_status().json()
    assert first['phase'] == 'preparing' and first['status'] == 'queued'

    def start(folder, pid):
        assert (folder, pid) == (str(frontend_folder), frontend)
        started.append(pid)
        if case == 'revoked':
            admin.put('/api/project-source/links', json={'project_id':frontend, 'linked':False}).raise_for_status()
        return project_launch.LaunchStatus('starting') if len(started) == 1 else project_launch.LaunchStatus('ready', site)

    def rotate_login():
        with TestClient(workspace['app'], headers={'X-Project-Id':str(frontend)}, cookies=admin.cookies) as linked_admin:
            save_settings(linked_admin, password='new-linked-test-password')

    monkeypatch.setattr(project_launch, 'ensure_started', start)
    observation = {}
    queued = run(monkeypatch, 'passed', capture=observation,
                 before_finish=rotate_login if case == 'changed_login' else None)
    assert queued['id'] == first['id']
    final = admin.get(f'/api/browser-runs/{queued["id"]}').raise_for_status().json()
    if case == 'revoked':
        assert not observation and final['stale'] and final['status'] == 'failed'
        assert ticket(admin,tid)['status'] == 'Testing'
    else:
        assert started == [frontend, frontend] and final['phase'] == 'browser' and final['outcome'] == 'passed'
        run_input = observation['payload']
        assert run_input['target_url'] == run_input['start_url'] == site
        assert run_input['source_folder'] == str(frontend_folder) and run_input['local_services_ready']
        assert run_input['follow_public_links'] and run_input['goal_test'] and observation['stored_plan'] is None
        if case == 'different_origin':
            assert run_input['browser_settings']['auth_mode'] == 'none' and not any(run_input['credentials'].values())
        else:
            assert run_input['browser_settings']['auth_mode'] == 'form'
            assert run_input['browser_settings']['login_url'] == 'http://127.0.0.1:4777/login'
            assert run_input['linked_login_revision'] == linked_settings['version']
            assert run_input['credentials'] == credentials and 'alternate_credentials' not in run_input
            assert not run_input['browser_settings']['allow_writes']
            with db.reading() as con:
                saved = con.execute('SELECT input_json FROM browser_runs WHERE id=?', (queued['id'],)).fetchone()[0]
            assert all(secret not in saved for secret in credentials.values())
        changed = case == 'changed_login'
        assert final['stale'] is changed and final['applied'] is not changed
        assert ticket(admin,tid)['status'] == ('Testing' if changed else 'Fixed')


def test_reproduction_opens_the_reported_page(workspace,monkeypatch):
    admin=workspace['admin']
    configure(workspace)
    site='http://127.0.0.1:9899'
    version=admin.get('/api/state').json()['project']['version']
    assert admin.put('/api/project',json={'name':'Test project','allowed_origins':[site],'version':version}).is_success
    page=site+'/a-different-page'
    feedback=report(workspace['customer'],page_url=page)
    assert enqueue(admin,feedback['ticket_id']).status_code==202
    captured={}
    run(monkeypatch,capture=captured)
    assert captured['payload']['start_url']==page
    assert captured['payload']['target_url']==site+'/profile'


@pytest.mark.parametrize('decision',['always','once','deny'])
def test_website_approval_from_test_result(workspace,monkeypatch,decision):
    admin,customer=workspace['admin'],workspace['customer']
    config=configure(workspace)
    feedback=report(customer)
    ticket_id=feedback['ticket_id']
    assert enqueue(admin,ticket_id).status_code==202
    site='http://127.0.0.1:3001'
    blocked=run(monkeypatch,'inconclusive',approval_origin=site)
    result_url=f"/api/browser-runs/{blocked['id']}"
    assert admin.get(result_url).json()['approval_origin']==site
    path=result_url+'/website-approval'
    body={'decision':decision}
    assert customer.post(path,json=body).status_code==403

    response=admin.post(path,json=body)
    assert response.is_success,response.text
    assert admin.post(path,json=body).json()==response.json()
    assert admin.get(result_url).json()['approval_decision']==decision
    assert admin.post(path,json={'decision':'once' if decision=='deny' else 'deny'}).status_code==409
    settings=admin.get('/api/browser-settings').json()
    assert (site in settings['allowed_origins'])==(decision=='always')
    assert settings['credential_revision']==config['credential_revision']
    if decision=='deny':
        assert response.json()['retry_id'] is None
        assert browser_jobs.claim_next() is None
    else:
        captured={}
        retried=run(monkeypatch,'inconclusive',capture=captured)
        assert retried['id']==response.json()['retry_id']
        assert captured['payload'].get('temporary_origins',[])==([site] if decision=='once' else [])
        assert enqueue(admin,ticket_id).status_code==202
        run(monkeypatch,'inconclusive',capture=captured)
        assert 'temporary_origins' not in captured['payload']


def test_changed_credentials_prevent_replaying_another_accounts_plan(workspace,monkeypatch):
    admin=workspace['admin'];configure(workspace)
    f=report(workspace['customer']);assert enqueue(admin,f['ticket_id']).status_code==202
    run(monkeypatch)
    tid=f['ticket_id']
    assert ticket(admin,tid)['status']=='Fixing'
    old=browser_config.settings_revision()
    save_settings(admin,password='a-different-test-password')
    assert browser_config.settings_revision()>old
    admin.put('/api/codex-settings', json={'testing_enabled':True}).raise_for_status()
    start_testing(admin,tid,build_version='release-2')
    retried=enqueue(admin,tid,'retest',goal_test=True)
    assert retried.status_code==202
    capture={}
    queued=run(monkeypatch,'inconclusive',capture=capture)
    assert queued['id']==retried.json()['id'] and queued['build_version']=='release-2'
    assert capture['stored_plan'] is None and capture['payload']['goal_test']
    assert not capture['payload']['browser_settings']['allow_writes']
    assert ticket(admin,tid)['status']=='Testing'


def test_project_revision_change_cannot_apply_old_result(workspace,monkeypatch):
    admin=workspace['admin'];configure(workspace)
    f=report(workspace['customer']);assert enqueue(admin,f['ticket_id']).status_code==202
    async def execute(payload,stored_plan=None):
        with db.transaction() as con: con.execute('UPDATE project SET version=version+1 WHERE id=1')
        return result()
    monkeypatch.setattr(browser_runner,'execute_run',execute)
    queued=browser_jobs.claim_next();browser_jobs.run_job(queued)
    observed=admin.get(f"/api/browser-runs/{queued['id']}").json()
    assert observed['stale'] and not observed['applied']
    assert ticket(admin,f['ticket_id'])['status']=='New'


def test_runner_exception_cannot_persist_credentials(workspace,monkeypatch):
    admin=workspace['admin'];configure(workspace)
    f=report(workspace['customer']);assert enqueue(admin,f['ticket_id']).status_code==202
    async def execute(payload,stored_plan=None):
        secrets=payload['credentials']
        raise browser_runner.RunnerFailure('Login failed for '+secrets['username']+' with '+secrets['password'])
    monkeypatch.setattr(browser_runner,'execute_run',execute)
    queued=browser_jobs.claim_next();browser_jobs.run_job(queued)
    observed=admin.get(f"/api/browser-runs/{queued['id']}").json()
    assert observed['status']=='failed'
    assert 'private-runner-user' not in json.dumps(observed)
    assert 'private-runner-password' not in json.dumps(observed)


def test_enqueue_uses_one_consistent_configuration_snapshot(workspace,monkeypatch):
    admin=workspace['admin'];configure(workspace)
    f=report(workspace['customer'])
    original=browser_jobs.configuration
    triggered=False
    def racing_configuration(con=None):
        nonlocal triggered
        value=original(con)
        if con is None and not triggered:
            triggered=True
            with db.transaction() as active:
                row=active.execute('SELECT settings_json FROM browser_settings WHERE id=1').fetchone()
                settings=json.loads(row[0]);settings['target_url']='http://127.0.0.1:9899/settings'
                active.execute('UPDATE browser_settings SET settings_json=?,version=version+1 WHERE id=1',(json.dumps(settings),))
        return value
    monkeypatch.setattr(browser_jobs,'configuration',racing_configuration)
    r=enqueue(admin,f['ticket_id'])
    assert r.status_code==202,r.text
    with db.reading() as con:
        saved=json.loads(con.execute('SELECT input_json FROM browser_runs WHERE id=?',(r.json()['id'],)).fetchone()[0])
    assert saved['target_url']==saved['browser_settings']['target_url']


def test_codex_browser_dispatch_is_same_project_optional_and_has_no_provider_dependency(workspace, monkeypatch):
    from backend import codex_reviews
    tid = report(workspace["customer"])["ticket_id"]
    with db.transaction() as con:
        assert browser_jobs.enqueue_codex_requested(con, tid, "Observe the details tab")[0] is None
    configure(workspace, auth_mode="none", login_url="", auto_reproduce=False)
    other = report(workspace["customer"])["ticket_id"]
    monkeypatch.setattr(jobs, "configuration", lambda: None)
    monkeypatch.setattr(codex_reviews, "enqueue", lambda *_: pytest.fail("Recursive review"))
    with db.transaction() as con:
        rid, error = browser_jobs.enqueue_codex_requested(con, tid, "Observe the details tab")
        assert rid and not error
        assert browser_jobs.enqueue_codex_requested(con, tid, "Same request")[0] == rid
        snapshot = json.loads(con.execute("SELECT input_json FROM browser_runs WHERE id=?", (rid,)).fetchone()[0])
        assert snapshot["codex_browser_reason"] == "Observe the details tab"
        assert snapshot["start_url"].startswith("http://127.0.0.1:9899/")
    with db.transaction() as con:
        # An older report can belong to the website that was configured before the current target.
        con.execute("UPDATE feedback SET page_url=? WHERE ticket_id=?", ("https://outside.example/elsewhere", other))
        rid, error = browser_jobs.enqueue_codex_requested(con, other, "Inspect form")
        assert rid is None and "outside" in error


def test_linked_folder_drives_codex_browser_without_browser_setup(workspace, monkeypatch):
    from backend import project_browser, source_context

    root = str(workspace["path"])
    site = "http://127.0.0.1:4777/"
    monkeypatch.setattr(project_browser, "folder_servers", lambda path: (site,) if path == root else ())
    admin = workspace["admin"]
    assert admin.put("/api/codex-settings", json={"enabled": True}).status_code == 200
    tid = report(workspace["customer"])["ticket_id"]
    with db.transaction() as con:
        source_context.save_settings(con, 1, root, False)
        con.execute("UPDATE feedback SET page_url='http://127.0.0.1:8888/private' WHERE ticket_id=?", (tid,))
        assert not browser_config.public_settings(con)["configured"]
        cfg = browser_jobs.configuration(con)
        assert cfg["target_url"] == site and cfg["target_source"] == "folder"
        rid, error = browser_jobs.enqueue_codex_requested(con, tid, "Check the footer link")
        assert rid and not error
        snapshot = json.loads(con.execute("SELECT input_json FROM browser_runs WHERE id=?", (rid,)).fetchone()[0])
        assert snapshot["target_url"] == snapshot["start_url"] == snapshot["browser_settings"]["target_url"] == site
        assert snapshot["browser_settings"]["allowed_origins"] == [site.rstrip("/")]
        assert snapshot["follow_public_links"]
    captured = {}
    run(monkeypatch, capture=captured)
    assert captured["payload"]["source_folder"] == root


def test_missing_folder_server_explained_and_no_other_site_used(workspace, monkeypatch):
    from backend import project_browser, source_context

    configure(workspace)
    monkeypatch.setattr(project_browser, "folder_servers", lambda _: ())
    tid = report(workspace["customer"])["ticket_id"]
    with db.transaction() as con:
        source_context.save_settings(con, 1, str(workspace["path"]), True)
        rid, error = browser_jobs.enqueue_codex_requested(con, tid, "Check the page")
        assert rid is None and "Start the web app from the selected source folder" in error
        con.execute("UPDATE project SET website='https://staging.example.test/app/' WHERE id=1")
        cfg = browser_jobs.configuration(con)
        assert cfg["target_url"] == "" and cfg["target_source"] == "folder"


def test_retest_replays_authorized_codex_test_data_action(workspace, monkeypatch):
    admin = workspace["admin"]
    admin.put("/api/codex-settings", json={"enabled": True, "testing_enabled": True}).raise_for_status()
    configure(workspace, auth_mode="none", login_url="", allow_writes=True)
    tid = report(workspace["customer"])["ticket_id"]
    with db.transaction() as con:
        rid, error = browser_jobs.enqueue_codex_requested(con, tid, "Save the test profile.", test_data_action=True)
        assert rid and not error
    run(monkeypatch)
    assert ticket(admin, tid)["status"] == "Fixing"
    start_testing(admin,tid,build_version='fixture-v2')
    run(monkeypatch, 'inconclusive')
    rid = enqueue(admin, tid, "retest", "fixture-v2").json()["id"]
    with db.reading() as con:
        snapshot = json.loads(con.execute("SELECT input_json FROM browser_runs WHERE id=?", (rid,)).fetchone()[0])
        assert snapshot["test_data_action"] and snapshot["codex_browser_reason"] == "Save the test profile."


def test_folder_discovery_uses_listeners_in_nested_web_apps_only(tmp_path, monkeypatch):
    from backend import project_browser
    root = tmp_path / "demo"
    root.mkdir()
    checked = []

    def inspect(args):
        assert args[0] == "lsof"
        if "-sTCP:LISTEN" in args:
            return "p11\nn*:4321\np12\nn127.0.0.1:3000\np13\nn127.0.0.1:5432\n"
        assert "-d" in args
        return f"p11\nn{root}/apps/web\np12\nn{root}-other\np13\nn{root}/db\n"

    def web_address(url):
        checked.append(url)
        return url if url == "http://127.0.0.1:4321/" else ""

    monkeypatch.setattr(project_browser, "_inspect", inspect)
    monkeypatch.setattr(project_browser, "_web_address", web_address)
    assert project_browser.folder_servers(str(root)) == ("http://127.0.0.1:4321/",)
    assert sorted(checked) == ["http://127.0.0.1:4321/", "http://127.0.0.1:5432/"]


@pytest.mark.parametrize(("head_status", "get_status", "mime", "location", "usable"), [
    (302, None, "", "/login", True),
    (302, None, "", "https://other.example/login", False),
    (200, None, "text/html; charset=utf-8", "", True),
    (200, None, "application/json", "", False),
    (501, 200, "text/html", "", True),
    (501, 200, "application/json", "", False),
    (501, 404, "text/html", "", False),
])
def test_website_probe_checks_homepage_without_following_redirects(head_status, get_status, mime, location, usable):
    from backend import project_browser

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            requests.append((self.command, self.path))
            self.send_response(head_status)
            if location:
                self.send_header("Location", location)
            if mime and get_status is None:
                self.send_header("Content-Type", mime)
            self.end_headers()

        def do_GET(self):
            requests.append((self.command, self.path))
            self.send_response(get_status)
            self.send_header("Content-Type", mime)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            address = f"http://127.0.0.1:{server.server_port}/"
            assert project_browser._web_address(address) == (address if usable else "")
            assert requests == [("HEAD", "/")] + ([("GET", "/")] if get_status else [])
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(("bindings", "own_ip", "uses_loopback"), [
    ("n127.0.0.1:5173\n", "192.168.1.171", True),
    ("n*:5173\n", "192.168.1.171", True),
    ("n127.0.0.1:5173\nn192.168.1.171:5173\n", "192.168.1.171", False),
    ("n127.0.0.1:5173\n", "192.168.1.172", False),
])
def test_login_uses_loopback_only_for_same_computer(bindings, own_ip, uses_loopback, monkeypatch):
    from backend import project_browser

    class LocalRoute:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def connect(self, destination):
            assert destination == ("192.168.1.171", 5173)

        def getsockname(self):
            return own_ip, 50000

    monkeypatch.setattr(project_browser, "_inspect", lambda _: bindings)
    monkeypatch.setattr(project_browser.socket, "socket", lambda *_: LocalRoute())
    login = "http://192.168.1.171:5173/login"
    assert project_browser.normalize_local_url("http://127.0.0.1:5173/", login) == (
        "http://127.0.0.1:5173/login" if uses_loopback else login)


def test_retest_pre_folder_run_restores_its_saved_page(workspace, monkeypatch):
    from backend import project_browser, source_context
    admin = workspace["admin"]
    configure(workspace)
    tid = report(workspace["customer"])["ticket_id"]
    baseline = enqueue(admin, tid).json()["id"]
    run(monkeypatch)
    assert ticket(admin, tid)["status"] == "Fixing"
    site = "http://127.0.0.1:9899/"
    monkeypatch.setattr(project_browser, "folder_servers", lambda _: (site,))
    with db.transaction() as con:
        old = json.loads(con.execute("SELECT input_json FROM browser_runs WHERE id=?", (baseline,)).fetchone()[0])
        old.pop("source_folder")
        old.pop("follow_public_links")
        old["start_url"] = site + "previous/start"
        con.execute("UPDATE browser_runs SET input_json=? WHERE id=?", (json.dumps(old), baseline))
        source_context.save_settings(con, 1, str(workspace["path"]), False)
    admin.put('/api/codex-settings', json={'testing_enabled':True}).raise_for_status()
    start_testing(admin,tid,build_version='build2')
    run(monkeypatch, 'inconclusive')
    assert enqueue(admin, tid, "retest", "build2").status_code == 202
    replay = {}
    run(monkeypatch, "passed", capture=replay)
    assert replay["payload"]["target_url"] == site
    assert replay["payload"]["start_url"] == site + "previous/start"


def test_reported_page_disambiguates_only_proven_folder_servers(workspace, monkeypatch):
    from backend import project_browser, source_context
    configure(workspace)
    root = str(workspace["path"])
    first, second = "http://127.0.0.1:4111/", "http://127.0.0.1:4222/"
    monkeypatch.setattr(project_browser, "folder_servers", lambda _: (first, second))
    tid = report(workspace["customer"])["ticket_id"]
    with db.transaction() as con:
        source_context.save_settings(con, 1, root, False)
        rid, error = browser_jobs.enqueue_codex_requested(con, tid, "Check page")
        assert not rid and "Multiple web apps" in error
        con.execute("UPDATE feedback SET page_url=? WHERE ticket_id=?", (second + "career", tid))
    # This goes through the normal endpoint's readiness check and the worker recheck.
    assert enqueue(workspace["admin"], tid).status_code == 202
    observed = {}
    run(monkeypatch, capture=observed)
    assert observed["payload"]["target_url"] == second
    assert observed["payload"]["start_url"] == second + "career"
    assert ticket(workspace["admin"], tid)["status"] == "Fixing"
