"""Settings confidentiality, revision safety, and explicit target boundaries."""
import json
import os
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from backend import auth, browser_config as config, db, project_browser


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv('QA_DATA_DIR', str(tmp_path))
    monkeypatch.delenv('QA_BROWSER_TARGET_URL', raising=False)
    monkeypatch.delenv('QA_BROWSER_ENABLED', raising=False)
    db.migrate()
    with db.reading() as con:
        config.init_schema(con)
        con.execute("INSERT INTO users(id,email,name,password_hash,role,created_at) VALUES(1,'admin@test','Admin','not-used','admin',?)", (db.now(),))
        con.execute("CREATE TABLE browser_runs(id INTEGER PRIMARY KEY,status TEXT)")
        con.commit()
    app = FastAPI()
    app.include_router(config.router)
    def identity(request: Request):
        role=request.headers.get('X-Test-Role')
        if not role:
            from fastapi import HTTPException
            raise HTTPException(401,'Sign in')
        return {'id':1,'role':role}
    monkeypatch.setattr(auth,'current_user',identity)
    with TestClient(app) as client:
        yield client,tmp_path


def data(client, **changes):
    public=client.get('/api/browser-settings',headers={'X-Test-Role':'admin'}).json()
    result={k:public[k] for k in config.DEFAULTS}
    result['version']=public['version']
    result.update(changes)
    return result


def save(client, **changes):
    return client.put('/api/browser-settings',json=data(client,**changes),headers={'X-Test-Role':'admin'})


def form(client, **changes):
    return save(client,enabled=True,target_url='http://127.0.0.1:9900/profile',auth_mode='form',
                login_url='http://127.0.0.1:9900/login',username='qa-user@example.test',password='private-browser-password',**changes)


def test_roles_and_no_secret_response(workspace):
    client,path=workspace
    assert client.get('/api/browser-settings').status_code==401
    assert client.get('/api/browser-settings',headers={'X-Test-Role':'customer'}).status_code==403
    assert client.get('/api/browser-settings',headers={'X-Test-Role':'staff'}).status_code==200
    response=client.put('/api/browser-settings',json=data(client),headers={'X-Test-Role':'staff'})
    assert response.status_code==403
    response=form(client)
    assert response.status_code==200,response.text
    assert response.json()['has_credentials']
    assert response.json()['configured']
    assert 'username' not in response.json() and 'password' not in response.json()
    assert 'private-browser-password' not in response.text
    assert 'qa-user@example.test' not in response.text
    with db.reading() as con:
        row=con.execute('SELECT * FROM browser_settings').fetchone()
        assert b'private-browser-password' not in row['credentials_ciphertext']
        assert b'qa-user@example.test' not in row['credentials_ciphertext']
        assert config.config_owner(con)==1
    key=path/'browser-secret.key'
    assert key.stat().st_mode&0o777==0o600
    assert config.runtime_settings()['credentials']=={'username':'qa-user@example.test','password':'private-browser-password'}
    # Reopening reads the exact encrypted credentials without generating a new key.
    before=key.read_bytes()
    with db.reading() as con:
        config.init_schema(con)
    assert key.read_bytes()==before
    assert config.runtime_settings()['credentials']['password']=='private-browser-password'


def test_blank_credentials_preserve_and_clear_is_explicit(workspace):
    client,_=workspace
    assert form(client).status_code==200
    old=data(client)
    response=save(client,username='',password='')
    assert response.status_code==200
    assert response.json()['version']==old['version']
    assert config.runtime_settings()['credentials']['password']=='private-browser-password'
    assert save(client,clear_credentials=True).status_code==422
    response=save(client,enabled=False,clear_credentials=True)
    assert response.status_code==200
    assert not response.json()['has_credentials']
    assert config.runtime_settings()['credentials']=={'username':'','password':''}


def test_revisions_and_active_run_protection(workspace):
    client,_=workspace
    before=data(client)
    changed=save(client,target_url='http://localhost:9900/app',enabled=True,auto_reproduce=True)
    assert changed.status_code==200
    assert changed.json()['allowed_origins']==['http://localhost:9900']
    assert changed.json()['auto_reproduce'] is True
    assert changed.json()['version']==before['version']+1
    assert client.put('/api/browser-settings',json=before,headers={'X-Test-Role':'admin'}).status_code==409
    with db.transaction() as con: con.execute("INSERT INTO browser_runs VALUES(1,'running')")
    assert save(client,enabled=False).status_code==409
    assert config.public_settings()['enabled'] is True


@pytest.mark.parametrize('url',[
    'http://169.254.169.254/latest/meta-data','http://metadata.google.internal/',
    'http://0.0.0.0/','http://224.0.0.1/','http://[fe80::1]/',
    'http://[::ffff:169.254.169.254]/','file:///tmp/private',
    'https://user:pass@example.com/','https://example.com/?token=private',
    'https://example.com/#token','http://2852039166/','http://0xa9fea9fe/',
    'http://0251.0376.0251.0376/','http://example.com\\@169.254.169.254/',
])
def test_unsafe_destinations_rejected(workspace,url):
    client,_=workspace
    response=save(client,target_url=url,enabled=True)
    assert response.status_code==422
    assert not config.public_settings()['enabled']


def test_test_network_and_allowlist(workspace):
    client,_=workspace
    assert save(client,target_url='http://[::1]:9900/app',enabled=True).status_code==200
    assert save(client,target_url='http://192.168.1.22:8080/app',enabled=True).status_code==200
    assert save(client,target_url='https://staging.example.test/',enabled=True,
                auth_mode='form',login_url='https://login.example.test/',username='qa',password='pw').status_code==422
    assert save(client,target_url='https://staging.example.test/',enabled=True,
                auth_mode='form',login_url='https://login.example.test/',allowed_origins=['https://login.example.test'],username='qa',password='pw').status_code==200
    assert save(client,login_url='https://different-login.example.test/',allowed_origins=['https://different-login.example.test']).status_code==422
    assert save(client,target_url='http://testserver/',auth_mode='none').status_code==422
    assert save(client,target_url='http://testserver/demo',auth_mode='none',login_url='').status_code==200


def test_validation_does_not_echo_secrets(workspace):
    client,_=workspace
    body=data(client,username='unique-private-user',password={'bad':'unique-private-secret'},max_steps=21)
    r=client.put('/api/browser-settings',json=body,headers={'X-Test-Role':'admin'})
    assert r.status_code==422
    assert 'unique-private-secret' not in r.text and 'unique-private-user' not in r.text
    assert all('input' not in e for e in r.json()['detail'])
    assert not config.public_settings()['has_credentials']


def test_lost_key_fails_closed_and_can_replace(workspace):
    client,path=workspace
    assert form(client).status_code==200
    (path/'browser-secret.key').unlink()
    # Public settings continue to load without disclosing/decrypting the password.
    assert client.get('/api/browser-settings',headers={'X-Test-Role':'staff'}).status_code==200
    with pytest.raises(Exception) as error:
        config.runtime_settings()
    assert getattr(error.value,'status_code',None)==503
    assert save(client,username='replacement-user',password='replacement-password').status_code==200
    assert config.runtime_settings()['credentials']['password']=='replacement-password'


def test_seed_legacy_environment_is_not_generic_configuration(workspace,monkeypatch):
    client,_=workspace
    with db.transaction() as con: con.execute('DELETE FROM browser_settings')
    monkeypatch.setenv('QA_BROWSER_TARGET_URL','http://127.0.0.1:8377/demo')
    monkeypatch.setenv('QA_BROWSER_ENABLED','1')
    with db.reading() as con: config.init_schema(con)
    settings=config.public_settings()
    assert settings['enabled'] and not settings['configured']
    assert not settings['has_credentials'] and config.config_owner() is None


def test_credential_revision_tracks_only_secret_changes(workspace):
    client,_=workspace
    first=form(client).json()
    assert first['credential_revision']==2
    same=form(client).json()
    assert same['credential_revision']==first['credential_revision']
    assert same['version']==first['version']
    settings_only=save(client,max_steps=10).json()
    assert settings_only['credential_revision']==first['credential_revision']
    updated=save(client,password='new-private-password').json()
    assert updated['credential_revision']==first['credential_revision']+1
    assert save(client,enabled=False,clear_credentials=True).json()['credential_revision']==first['credential_revision']+2


def test_alternate_account_is_write_only_and_has_its_own_credential_lifecycle(workspace):
    client, _ = workspace
    original = form(client).json()
    assert not original['has_alternate_credentials']
    assert config.runtime_settings()['alternate_credentials'] == {}

    alternate = {'username': 'alternate@example.test', 'password': 'alternate-private-secret'}
    response = save(client, alternate_label='No active membership',
                    alternate_username=alternate['username'], alternate_password=alternate['password'])
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved['alternate_label'] == 'No active membership'
    assert saved['has_alternate_credentials']
    assert saved['credential_revision'] == original['credential_revision'] + 1
    assert saved['version'] == original['version'] + 1
    assert all(value not in response.text for value in alternate.values())
    with db.reading() as con:
        row = con.execute('SELECT alternate_credentials_ciphertext,settings_json FROM browser_settings').fetchone()
        assert all(value.encode() not in row['alternate_credentials_ciphertext'] for value in alternate.values())
        assert all(value not in row['settings_json'] for value in alternate.values())
    assert config.runtime_settings()['alternate_credentials'] == alternate

    blank = save(client, alternate_username='', alternate_password='').json()
    assert blank == saved
    renamed = save(client, alternate_label='Lapsed member').json()
    assert renamed['version'] == saved['version'] + 1
    assert renamed['credential_revision'] == saved['credential_revision']
    cleared = save(client, clear_alternate_credentials=True).json()
    assert cleared['has_credentials'] and not cleared['has_alternate_credentials']
    assert cleared['alternate_label'] == '' and config.runtime_settings()['alternate_credentials'] == {}
    assert cleared['credential_revision'] == renamed['credential_revision'] + 1


def test_alternate_requires_distinct_paired_credentials_and_cannot_follow_a_new_login_origin(workspace):
    client, _ = workspace
    assert form(client).status_code == 200
    assert save(client, alternate_username='only-username@example.test').status_code == 422
    assert save(client, alternate_username='QA-USER@example.test', alternate_password='different-secret').status_code == 422
    leaked_label = save(client, alternate_label='display-secret', alternate_username='alt-user', alternate_password='display-secret')
    assert leaked_label.status_code == 422 and 'display-secret' not in leaked_label.text
    assert not config.public_settings()['has_alternate_credentials']
    saved = save(client, alternate_username='alt-user', alternate_password='paired-secret').json()
    another_site = dict(target_url='http://127.0.0.1:9911/app', login_url='http://127.0.0.1:9911/login',
                        username='new-user', password='new-private-password')
    assert save(client, **another_site).status_code == 422
    assert config.public_settings()['version'] == saved['version']
    changed = save(client, clear_alternate_credentials=True, **another_site)
    assert changed.status_code == 200 and not changed.json()['has_alternate_credentials']


def test_existing_browser_settings_gains_alternate_storage_without_changing_primary_login(workspace):
    client, _ = workspace
    saved = form(client).json()
    with db.transaction() as con:
        con.execute('ALTER TABLE browser_settings DROP COLUMN alternate_credentials_ciphertext')
    with db.reading() as con:
        config.init_schema(con)
    settings = config.runtime_settings()
    assert settings['version'] == saved['version']
    assert settings['credential_revision'] == saved['credential_revision']
    assert settings['credentials']['password'] == 'private-browser-password'
    assert settings['alternate_credentials'] == {}


def test_hash_routes_and_benign_queries_are_preserved(workspace):
    client,_=workspace
    target='http://127.0.0.1:9900/?lang=en&view=profile#/settings?tab=contact'
    login='http://127.0.0.1:9900/?lang=en#/login'
    response=save(client,enabled=True,target_url=target,auth_mode='form',login_url=login,
                  username='qa-user',password='private-password')
    assert response.status_code==200,response.text
    assert response.json()['target_url']==target
    assert response.json()['login_url']==login
    assert response.json()['allowed_origins']==['http://127.0.0.1:9900']
    assert config.runtime_settings()['target_url']==target


@pytest.mark.parametrize('url',[
    'https://staging.example.test/?api_key=private',
    'https://staging.example.test/?token=private?lang=en',
    'https://staging.example.test/?accessToken=private',
    'https://staging.example.test/?%2574oken=private',
    'https://staging.example.test/#/login?password=private',
    'https://staging.example.test/#/login?code=private',
    'https://staging.example.test/#access_token=private&expires_in=60',
    'https://staging.example.test/#/login?session_id=private',
    'https://staging.example.test/#/login?auth=private',
])
def test_credential_queries_and_fragment_parameters_rejected(workspace,url):
    client,_=workspace
    assert save(client,target_url=url,enabled=True).status_code==422
    assert save(client,target_url='https://staging.example.test/',auth_mode='form',login_url=url,
                username='qa',password='private').status_code==422


@pytest.mark.parametrize('allowed',['https://staging.example.test/?lang=en','https://staging.example.test/#/login'])
def test_allowed_origins_stay_strict_with_routes_enabled(workspace,allowed):
    client,_=workspace
    assert save(client,target_url='https://staging.example.test/#/home',allowed_origins=[allowed],enabled=True).status_code==422
    assert save(client,target_url='http://testserver/#/login',enabled=True).status_code==422


def test_save_optional_login_without_manually_configuring_target(workspace):
    client, _ = workspace
    response = client.put('/api/browser-settings', headers={'X-Test-Role': 'admin'}, json={
        'version': 1, 'enabled': True, 'auth_mode': 'form', 'login_url': 'https://login.example.test/sign-in',
        'username': 'test-user', 'password': 'test-password',
    })
    assert response.status_code == 200, response.text
    settings = response.json()
    assert settings['enabled'] and settings['has_credentials']
    assert settings['target_url'] == '' and settings['allowed_origins'] == []


def test_hidden_legacy_configuration_is_retained_on_save(workspace):
    client, _ = workspace
    old = save(client, enabled=True, target_url='https://staging.example.test/app/',
               allowed_origins=['https://assets.example.test']).json()
    changed = client.put('/api/browser-settings', headers={'X-Test-Role': 'admin'}, json={
        'version': old['version'], 'enabled': True, 'allow_writes': True,
    })
    assert changed.status_code == 200, changed.text
    assert changed.json()['target_url'] == old['target_url']
    assert changed.json()['allowed_origins'] == old['allowed_origins']


def test_explicit_test_website_preserves_route_and_can_restore_discovery(workspace, monkeypatch):
    client, path = workspace
    inferred = 'http://127.0.0.1:9900/'
    explicit = 'http://127.0.0.1:5173/#/membership?tab=cards'
    monkeypatch.setattr(project_browser.source_context, 'linked_folder', lambda con, pid: str(path))
    monkeypatch.setattr(project_browser, 'folder_servers', lambda folder: (inferred,))

    original = save(client, enabled=True, target_url=inferred).json()
    response = save(client, test_website_url=explicit)
    assert response.status_code == 200, response.text
    selected = response.json()
    assert selected['test_website_url'] == explicit
    assert selected['target_url'] == original['target_url']
    assert selected['allowed_origins'] == original['allowed_origins']
    with db.reading() as con:
        assert project_browser.project_address(con, 1, selected) == (explicit, 'explicit')

    response = save(client, test_website_url='')
    assert response.status_code == 200, response.text
    with db.reading() as con:
        assert project_browser.project_address(con, 1, response.json()) == (inferred, 'folder')


def test_explicit_test_website_validates_control_urls_and_login_origin(workspace):
    client, _ = workspace
    assert save(client, test_website_url='http://testserver/').status_code == 422
    assert save(client, test_website_url='https://test.example.test/#/home?token=private').status_code == 422
    fields = {'test_website_url': 'https://test.example.test/#/home', 'enabled': True, 'auth_mode': 'form',
              'username': 'test-user', 'password': 'test-password'}
    assert save(client, login_url='https://other.example.test/login', **fields).status_code == 422
    result = save(client, login_url='https://test.example.test/login', **fields)
    assert result.status_code == 200, result.text
    assert result.json()['has_credentials']
    assert 'test-password' not in result.text
