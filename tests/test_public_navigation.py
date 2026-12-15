import asyncio
import io
import socket
from types import SimpleNamespace

import pytest

from backend import public_navigation
from backend.browser_runner import RunnerFailure, execute_run
from backend.generic_runner import AgentBrowser
from test_page_search import website


def test_public_document_uses_pinned_socket_without_browser_headers(monkeypatch):
    requests = []
    resolutions = []

    class MockSocket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def settimeout(self, seconds):
            pass

        def connect(self, address):
            assert address == ('93.184.216.34', 80)

        def sendall(self, data):
            requests.append(data)

        def makefile(self, *args):
            if len(requests) == 1:
                return io.BytesIO(b'HTTP/1.1 302 Found\r\nLocation: http://next.example/public\r\nSet-Cookie: id=tracking\r\n\r\n')
            return io.BytesIO(b'HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n'
                              b'<title>Public page</title><p>Visible</p><form></form><script>evil()</script>')

        def close(self):
            pass

    def resolve(host, port, **kwargs):
        resolutions.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('93.184.216.34', port))]

    monkeypatch.setattr(public_navigation, 'socket', SimpleNamespace(
        getaddrinfo=resolve, SOCK_STREAM=socket.SOCK_STREAM, socket=lambda *args: MockSocket()))
    url, status, html = public_navigation.read_document('http://first.example/hello', lambda u: True)
    assert resolutions == ['first.example', 'next.example']
    assert url == 'http://next.example/public' and status == 200
    assert 'Visible' in html and '<form' not in html and 'evil()' not in html
    assert all(b'Cookie' not in req and b'Authorization' not in req and b'Referer' not in req for req in requests)


@pytest.mark.parametrize('address', ['127.0.0.1', '10.0.0.1', '169.254.169.254', '::1', '::ffff:127.0.0.1'])
def test_private_dns_answer_is_blocked_before_connect(monkeypatch, address):
    monkeypatch.setattr(public_navigation, 'socket', SimpleNamespace(
        SOCK_STREAM=socket.SOCK_STREAM,
        getaddrinfo=lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 0, '', (address, 80))]))
    with pytest.raises(RunnerFailure, match='private'):
        public_navigation.read_document('https://fixture.example/info', lambda u: True)


def test_reported_external_blank_link_is_opened_once_without_background_fetches(monkeypatch):
    hits = []
    public_url = 'https://partner.example/about'

    def fetch(url, allowed):
        assert allowed(url)
        hits.append(url)
        return url, 200, '<title>Public partner</title><p>About us</p>'

    monkeypatch.setattr(public_navigation, 'read_document', fetch)
    with website({'/': f'<a href="{public_url}" target="_blank">Partner</a>'
                  f'<script>fetch("{public_url}").catch(()=>{{}})</script>'}) as (site, _):
        result = asyncio.run(execute_run({'target_url': site, 'follow_public_links': True,
            'codex_browser_reason': 'Check reported link', 'feedback': [{'description': 'Click "Partner".'}],
            'browser_settings': {'target_url': site, 'auth_mode': 'none'}}))
    assert hits == [public_url], result['summary']
    click = next(s for s in result['steps'] if s['action'] == 'click')
    assert click['page_after'] == public_url and 'About us' in click['visible_text_after']
    assert not result['approval_origin']


def test_full_access_public_origin_is_not_a_general_network_permission():
    agent = AgentBrowser({'target_url':'http://localhost:3000', 'control_origin':'http://localhost:8377',
                          'follow_public_links':True, 'browser_settings':{'allowed_origins':['https://partner.example']}})
    assert agent.public_destination('https://partner.example/info')
    assert not agent.permitted('https://partner.example/info')
    assert not agent.permitted('https://partner.example/info', 'POST')
    assert not agent.public_destination('http://localhost:8377/api/settings')
    assert not agent.public_destination('https://partner.example/info?token=secret')


@pytest.mark.parametrize('full,writes,requested,enabled', [
    (True, True, True, True), (True, False, True, False),
    (True, True, False, False), (False, True, True, False)])
def test_reported_test_data_action_requires_full_project_and_explicit_opt_in(full, writes, requested, enabled):
    login = 'https://login.example.test'
    root = 'https://project.example.test'
    p = {'target_url': root, 'follow_public_links': full, 'codex_browser_reason': 'Verify on website',
         'test_data_action': requested, 'browser_settings': {'allow_writes': writes, 'login_url': login}}
    agent = AgentBrowser(p)
    assert agent.test_data_action is enabled
    assert agent.permitted(root+'/api/profile','POST') is enabled
    assert not agent.permitted(login+'/session','POST')
    assert not agent.permitted('https://external.example.test/data', 'POST')
    if full:
        assert agent.permitted(root+'/admin/profile',document=True)
    agent.login_phase = True
    agent.login_post_url = login+'/session'
    assert not agent.permitted(login+'/session','POST')
    assert agent.permitted(login+'/session','POST',login_submission=True)
    assert not agent.permitted(root+'/discarded','POST')
    assert not agent.permitted(login+'/discarded','POST')


def test_login_form_with_cross_site_action_is_rejected_before_fill():
    with website({'/receive': 'must not receive credentials'}) as (foreign, hits):
        with website({'/sign-in': f'<form action="{foreign}/receive" method="post"><input type="email">'
                      '<input type="password"><button>Sign in</button></form>'}) as (project, _):
            result = asyncio.run(execute_run({'target_url': project, 'follow_public_links': True,
                'codex_browser_reason':'Check the dashboard', 'credentials':{'username':'qa@local.test','password':'test-password'},
                'browser_settings':{'target_url':project, 'auth_mode':'form', 'login_url':project+'/sign-in'}}))
            assert 'another website' in result['summary']
            assert not hits
            assert [step['action'] for step in result['steps']] == ['open_login']


def test_unavailable_project_website_reports_the_connection_failure():
    with socket.socket() as unserved:
        unserved.bind(('127.0.0.1', 0))
        root = f'http://127.0.0.1:{unserved.getsockname()[1]}/'
    result = asyncio.run(execute_run({'target_url': root, 'follow_public_links': True,
        'codex_browser_reason':'Read the homepage', 'browser_settings':{'target_url':root}}))
    assert any(reason in result['summary'] for reason in ('refused the browser connection', 'website timed out'))


def test_manual_retest_follows_current_visible_public_anchor(monkeypatch):
    from backend.generic_runner import ReplayPlan, Oracle
    url = 'http://partner.example/info'
    hits = []

    def fetch(value, allowed):
        assert allowed(value)
        hits.append(value)
        return value, 200, '<p>Partner details</p>'

    monkeypatch.setattr(public_navigation, 'read_document', fetch)
    with website({'/':f'<a href="{url}" target="_blank">Partner</a>'}) as (root, _):
        payload = {'target_url': root, 'follow_public_links':True, 'browser_settings':{'target_url':root}}
        oracle = Oracle.model_validate({'supported':True, 'reason':'Read public destination',
            'expected':{'kind':'text_visible','value':'Partner details','source_quote':'Partner details'},
            'bug':{'kind':'text_visible','value':'Wrong page','source_quote':'Wrong page'}})
        for step in [{'action':'navigate', 'value':url}, {'action':'click', 'selector':{'by':'role','role':'link','name':'Partner'}}]:
            plan=ReplayPlan(target_url=root, oracle=oracle, actions=[step])
            result=asyncio.run(execute_run(payload,plan.model_dump()))
            assert result['outcome']=='passed', result['summary']
    assert hits == [url, url]


def test_full_project_report_can_open_account_view():
    with website({'/dashboard':'<a href="/account">Account</a>', '/account':'<h1>Account details</h1>'}) as (root, _):
        result=asyncio.run(execute_run({'target_url':root,'start_url':root+'/dashboard','follow_public_links':True,
            'codex_browser_reason':'Verify account view','feedback':[{'description':'Click "Account".'}],
            'browser_settings':{'target_url':root}}))
        click=next(s for s in result['steps'] if s['action']=='click')
        assert click['page_after']==root+'/account' and 'Account details' in click['visible_text_after']
