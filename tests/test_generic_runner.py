"""Real browser integration with deterministic mocked model replies, never live AI claims."""
import asyncio
import copy
import json
import threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import parse_qs

import pytest

from backend import generic_runner as gr
from backend.browser_runner import execute_run, RunnerFailure


@pytest.fixture
def site():
    data={'fixed':False,'name':'Old Name','requests':[],'leak':False,'mode':'profile'}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def send(self,body,status=200,headers=None):
            self.send_response(status)
            for k,v in {'Content-Type':'text/html', **(headers or {})}.items():self.send_header(k,v)
            self.end_headers();self.wfile.write(body.encode())
        def do_GET(self):
            data['requests'].append(self.path)
            if self.path == '/member-check-start':
                return self.send('''<section><h1>Cookie Notice</h1><button onclick="this.parentElement.remove()">Reject all</button></section>
                    <a role="tab" href="/demo/memberships/purchase/list">Membership</a>''')
            if self.path == '/demo/memberships/purchase/list':
                return self.send('''<h1>Your Membership Cards</h1><p>3 memberships</p>
                  <button aria-label="Membership card slot 4 coming soon" disabled>Coming Soon <span>Card Slot 4</span></button>''')
            if self.path=='/account-context':
                name = {'session=testsession':'Configured account','session=alternate':'Alternate without membership'}.get(
                    self.headers.get('Cookie'), 'Guest catalogue')
                return self.send(f'<h1>{name}</h1>')
            if self.path == '/checkpoint-result':
                message = 'Voucher details ready' if data['fixed'] else 'Please try again before redeeming.'
                return self.send('<button id="open">Open voucher</button><p role="alert"></p><script>'
                                 'document.querySelector("#open").onclick=()=>{document.querySelector("p").textContent='
                                 + json.dumps(message) + ';};</script>')
            if self.path=='/test-voucher':
                if data.get('redeemed'):
                    return self.send('<h1>Redeemed voucher</h1><p>15 test points</p>')
                return self.send('''<h1>Test voucher details</h1><p>25 test points</p>
                    <button id="confirm" onclick="fetch('/test-voucher/use',{method:'POST'}).then(()=>{
                    this.disabled=true;document.querySelector('h1').textContent='Test voucher receipt';})">Confirm test voucher</button>''')
            if self.path=='/login':return self.send('<form action="/session" method="post"><label>Email<input name="email" type="email"></label><label>Password<input name="password" type="password"></label><button>Sign in</button></form>')
            if self.path=='/named-login':
                return self.send('''<form action="/session" method="post">
                    <label>Username<input name="username"></label><label>Password<input type="password"></label>
                    <button type="submit">Sign in to the dashboard</button></form>
                    <script>const xhr=new XMLHttpRequest();xhr.open('POST','/sockjs-node/123/dev_session/xhr_streaming');xhr.send();</script>''')
            if self.path == '/spa-login':
                return self.send('''<main></main><script>setTimeout(() => {
                    document.querySelector('main').innerHTML = '<input type="number" id="phone">'
                        + '<input type="password" id="pass"><input type="password" hidden>'
                        + '<uni-button>Sign In</uni-button>';
                    document.querySelector('uni-button').onclick = async () => {
                        const options = {method:'POST', headers:{'Content-Type':'application/json'},
                            body:JSON.stringify({accountLoginDto:{username:document.querySelector('#phone').value.slice(1),
                            password:document.querySelector('#pass').value}})};
                        await fetch('/api/telemetry', options).catch(() => {});
                        const result = await fetch('/api/v1/auth/login', options).then(response => response.json());
                        await fetch('/api/v1/auth/login', options).catch(() => {});
                        if (result.success) location.replace('/home');
                    };
                }, 400);</script>''')
            if self.path == '/ambiguous-login':
                return self.send('<form method="post" action="/session"><input type="email"><input type="password">'
                                 '<input type="password"><button>Sign In</button></form>')
            if self.path=='/bounce':return self.send('',302,{'Location':'/escape'})
            if self.path=='/escape':return self.send('',302,{'Location':data.get('redirect_to','http://169.254.169.254/latest/meta-data/')})
            if self.path=='/socket-ready':
                return self.send('<h1>Socket app</h1><button disabled>Continue</button><script>const ws=new WebSocket(location.origin.replace("http","ws")+"/socket");ws.onmessage=()=>{document.querySelector("button").disabled=false;};</script>')
            if self.path=='/socket':
                if data.get('socket_redirect'):return self.send('',302,{'Location':data['socket_redirect']})
                import hashlib,base64
                accept=base64.b64encode(hashlib.sha1((self.headers['Sec-WebSocket-Key']+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
                self.connection.sendall(('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: '+accept+'\r\n\r\n').encode()+b'\x81\x05ready')
                self.close_connection=True
                return
            if self.path=='/decorated-form':
                return self.send('<h1>Form</h1><label>First\n   name<span aria-hidden="true">*</span><input></label><button onclick="document.getElementById(\'outcome\').textContent=\'Sent\'"><span>Send\n Message</span><span aria-hidden="true">→</span><span hidden>Hidden decoration</span></button><p id="outcome"></p>')
            if self.path=='/form-check':
                message='Enter a valid email address.' if data['fixed'] else 'Name is required.'
                js='document.getElementById("send").onclick=()=>setTimeout(()=>{document.getElementById("message").textContent='+json.dumps(message)+';'+('document.getElementById("duplicate").textContent='+json.dumps(message)+';' if data.get('duplicate_error') else '')+'},'+str(data.get('error_delay_ms',0))+');'
                return self.send('<h1>Contact form</h1><label>Name<input id="name"></label><label>Email<input id="email"></label><label>Message<textarea id="content"></textarea></label><button id="send">Send Message</button><p id="message"></p><p id="duplicate"></p><script>'+js+'</script>')
            if self.path == '/social-footer':
                from html import escape
                url = escape(data['social_url'], quote=True)
                link = f'<a aria-label="Visit Instagram" href="{url}" target="_blank">IG</a>'
                return self.send('<header>' + link + '</header><footer>' + link * data.get('link_count',1) + '</footer>')
            if self.path=='/http-errors':
                return self.send('<h1>Checkout</h1><div role="alert">Checkout could not initialize.</div><script>fetch("/checkout-api/config?token=mock-secret")</script>')
            if self.path.startswith('/checkout-api/config?'):
                return self.send('Service unavailable',503)
            if self.path=='/search':return self.send('<h1>Catalog</h1><label>Search<input id="query" type="search"></label><button id="search" onclick="document.getElementById(\'result\').textContent='+ ('\'Found apple\'' if data['fixed'] else '\'No matches\'')+'">Search</button><p id="result"></p>')
            if self.headers.get('Cookie') not in {'session=testsession','session=alternate'}:return self.send('',302,{'Location':'/login'})
            if self.path=='/home':return self.send('<h1>Dashboard</h1><a href="/profile">Profile</a><button>Sign out</button>')
            if self.path=='/profile':return self.send('<h1>Profile</h1><p>test-person@example.test</p><label>Display name<input id="display" value="'+data['name']+'"></label><button id="save" onclick="fetch(\'/save\',{method:\'POST\',body:document.getElementById(\'display\').value}).then(()=>document.getElementById(\'saved\').textContent=\'Saved\')">Save</button><p id="saved"></p><button>Sign out</button>')
            return self.send('Not found',404)
        def do_POST(self):
            data['requests'].append(self.path)
            if self.path=='/test-voucher/use':
                data['redeemed']=True
                return self.send('Test receipt')
            body=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.path=='/session':
                parsed=parse_qs(body)
                if parsed.get('email')==['test-person@example.test'] and parsed.get('password')==['ultra-secret-password']:
                    return self.send('',302,{'Location':'/home','Set-Cookie':'session=testsession; HttpOnly; Path=/'})
                if parsed.get('email')==['alternate-person@example.test'] and parsed.get('password')==['alternate-fixture-secret']:
                    return self.send('',302,{'Location':'/home','Set-Cookie':'session=alternate; HttpOnly; Path=/'})
                return self.send('Invalid login',401)
            if self.path == '/api/v1/auth/login':
                expected = {'accountLoginDto': {'username': '2025550104', 'password': 'fixture-spa-password'}}
                if json.loads(body) == expected:
                    return self.send('{"success":true,"data":{"accessToken":"fixture-access-token"}}', headers={
                        'Content-Type':'application/json', 'Set-Cookie':'session=testsession; HttpOnly; Path=/'})
                return self.send('Invalid login', 401)
            if self.path=='/save':
                if data['fixed']:data['name']=body
                return self.send('Saved')
            return self.send('Not found',404)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    base=f'http://127.0.0.1:{server.server_port}'
    yield base,data
    server.shutdown();server.server_close();thread.join()


def payload(base,path='/home',login=True):
    return {'target_url':base+path,'credentials':{'username':'test-person@example.test','password':'ultra-secret-password'} if login else {},
            'browser_settings':{'target_url':base+path,'allowed_origins':[base],'auth_mode':'form' if login else 'none','login_url':base+'/login',
                                'allow_writes':True,'max_steps':12,'timeout_seconds':60},
            'feedback':[{'description':'I set Display name to New Name but after reload it is Old Name.','expected':'Display name should be New Name after reload.'}],
            'rules':[]}


def profile_oracle():
    return gr.Oracle.model_validate({'supported':True,'reason':'Verify persisted display name.',
        'expected':{'kind':'input_value','selector':{'by':'label','name':'Display name'},'value':'New Name','source_quote':'Display name should be New Name after reload.'},
        'bug':{'kind':'input_value','selector':{'by':'label','name':'Display name'},'value':'Old Name','source_quote':'I set Display name to New Name but after reload it is Old Name.'},
        'require_reload':True,'preconditions':[{'kind':'text_visible','value':'Dashboard','source_quote':'Dashboard'}]})


def install_profile_model(monkeypatch):
    calls=[]; decisions=[]
    async def oracle(p,observed):
        serialized=json.dumps([p,observed])
        assert 'ultra-secret-password' not in serialized and 'test-person@example.test' not in serialized
        calls.append(observed)
        return profile_oracle()
    async def decide(p,o,observed,history):
        assert 'ultra-secret-password' not in json.dumps(observed)
        assert 'test-person@example.test' not in json.dumps(observed)
        index=len(history)
        names={c['name']:c for c in observed['controls']}
        if index==0:r={'action':'click','target':names['Profile']['id']}
        elif index==1:r={'action':'fill','target':names['Display name']['id'],'value':'New Name'}
        elif index==2:r={'action':'click','target':names['Save']['id']}
        elif index==3:r={'action':'reload'}
        else:r={'action':'finish'}
        decisions.append(r)
        return gr.Decision.model_validate(r)
    monkeypatch.setattr(gr,'plan_oracle',oracle);monkeypatch.setattr(gr,'next_decision',decide)
    return calls,decisions


def test_multistep_login_profile_reload_and_same_plan_retest(site,monkeypatch):
    base,state=site;calls,decisions=install_profile_model(monkeypatch)
    p=payload(base)
    result=asyncio.run(execute_run(p))
    assert result['outcome']=='reproduced', result['summary']
    assert len(calls)==1 and len(decisions)==5
    assert any(s['action']=='login' for s in result['steps'])
    assert len(result['plan']['actions'])==4
    public={k:v for k,v in result.items() if k!='screenshots'}
    assert 'ultra-secret-password' not in json.dumps(public) and 'test-person@example.test' not in json.dumps(public)
    assert all(s['bytes'].startswith(b'\x89PNG') for s in result['screenshots'])
    state['fixed']=True
    retest=asyncio.run(execute_run(p,copy.deepcopy(result['plan'])))
    assert retest['outcome']=='passed', retest['summary']
    assert retest['plan']==result['plan'] and not retest['model_used']
    assert len(calls)==1 and len(decisions)==5


def test_generic_search_recipe_not_profile_specific(site,monkeypatch):
    base,state=site
    p=payload(base,'/home',False)
    p['start_url']=base+'/search'
    p['feedback']=[{'description':'Searching for apple displays No matches.','expected':'Searching for apple should show Found apple.'}]
    async def oracle(p,obs):
        return gr.Oracle.model_validate({'supported':True,'reason':'Compare explicit search result.',
          'expected':{'kind':'text_visible','value':'Found apple','source_quote':'Searching for apple should show Found apple.'},
          'bug':{'kind':'text_visible','value':'No matches','source_quote':'Searching for apple displays No matches.'}})
    async def decide(p,o,obs,history):
        if not history:
            c=next(c for c in obs['controls'] if c['role']=='searchbox');return gr.Decision(action='fill',target=c['id'],value='apple')
        if len(history)==1:
            c=next(c for c in obs['controls'] if c['role']=='button');return gr.Decision(action='click',target=c['id'])
        return gr.Decision(action='finish')
    monkeypatch.setattr(gr,'plan_oracle',oracle);monkeypatch.setattr(gr,'next_decision',decide)
    result=asyncio.run(execute_run(p));assert result['outcome']=='reproduced',result['summary']
    state['fixed']=True
    assert asyncio.run(execute_run(p,result['plan']))['outcome']=='passed'


def test_login_failure_never_reaches_model_or_screenshots(site,monkeypatch):
    base,_=site;p=payload(base);p['credentials']['password']='wrong'
    async def fail(*args):raise AssertionError('Model must not see login')
    monkeypatch.setattr(gr,'plan_oracle',fail)
    result=asyncio.run(execute_run(p))
    assert result['outcome']=='inconclusive' and not result['screenshots']
    assert 'wrong' not in result['summary']


def test_write_permission_failure_cannot_be_classified_as_bug(site,monkeypatch):
    base,_=site;install_profile_model(monkeypatch)
    p=payload(base);p['browser_settings']['allow_writes']=False
    result=asyncio.run(execute_run(p))
    assert result['outcome']=='inconclusive'
    assert 'blocked' in result['summary']


def test_origin_and_control_plane_restrictions():
    p=payload('http://127.0.0.1:8377','/demo',False);p['control_origin']='http://127.0.0.1:8377'
    agent=gr.AgentBrowser(p)
    assert agent.permitted('http://127.0.0.1:8377/demo')
    assert not agent.permitted('http://127.0.0.1:8377/api/auth/login','POST')
    assert not agent.permitted('http://127.0.0.1:8377/')
    assert not agent.permitted('http://127.0.0.1:8378/demo')
    # Even explicitly allowlisted aliases cannot bypass protection of the controller.
    agent.origins.update({gr.origin('http://localhost:8377'),gr.origin('http://[::1]:8377'),gr.origin('http://127.0.0.1:8380')})
    for alias in ['http://localhost:8377','http://[::1]:8377']:
        assert not agent.permitted(alias+'/api/auth/login','POST')
        assert not agent.permitted(alias+'/')
        assert agent.permitted(alias+'/demo')
    assert agent.permitted('http://127.0.0.1:8380/profile')
    for url in ['http://169.254.169.254/','http://224.0.0.1/','http://metadata.google.internal/','file:///etc/passwd']:
        with pytest.raises(RunnerFailure):gr.origin(url)
    assert gr.origin('http://localhost:8377')[1]=='localhost'


def test_oracle_requires_grounded_paired_expected_and_bug():
    p=payload('http://localhost:9000');o=profile_oracle();gr.validate_oracle(o,p)
    o.expected.value='Invented correct result'
    with pytest.raises(RunnerFailure):gr.validate_oracle(o,p)
    o=profile_oracle();o.require_reload=False
    with pytest.raises(RunnerFailure):gr.validate_oracle(o,p)
    assert 'secret' not in gr.redact('password=secret')


def test_retest_requires_original_field_state(site,monkeypatch):
    base,state=site;install_profile_model(monkeypatch)
    p=payload(base)
    first=asyncio.run(execute_run(p))
    assert first['outcome']=='reproduced',first['summary']
    fill=next(a for a in first['plan']['actions'] if a['action']=='fill')
    assert fill['before_value']=='Old Name' and fill['changed'] is True
    # A previously saved value must not make a broken save look repaired.
    state['name']='New Name'
    repeated=asyncio.run(execute_run(p,first['plan']))
    assert repeated['outcome']=='inconclusive'
    assert 'Reset test data' in repeated['summary']


def test_redirect_chain_cannot_escape_allowed_origin(site,monkeypatch):
    base,state=site; hits=[]
    class Outside(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path);self.send_response(200);self.end_headers();self.wfile.write(b'Outside')
        def log_message(self,*args):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Outside)
    t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
    try:
        state['redirect_to']=f'http://127.0.0.1:{server.server_port}/stolen'
        async def no_model(*args):raise AssertionError('Blocked redirect must not reach planner')
        monkeypatch.setattr(gr,'plan_oracle',no_model)
        result=asyncio.run(execute_run(payload(base,'/bounce',False)))
        assert result['outcome']=='inconclusive'
        outside=f'http://127.0.0.1:{server.server_port}'
        assert f'Website approval required for {outside}.' in result['summary']
        assert '/stolen' not in result['summary']
        direct=payload(base,'/home',False)
        direct['start_url']=state['redirect_to']
        result=asyncio.run(execute_run(direct))
        assert f'Website approval required for {outside}.' in result['summary']
        assert result['approval_origin']==outside
        assert not hits
        assert '/escape' in state['requests']
        direct['temporary_origins']=[outside]
        async def unsupported(*args):
            return gr.Oracle(supported=False,reason='Fixture reached')
        monkeypatch.setattr(gr,'plan_oracle',unsupported)
        result=asyncio.run(execute_run(direct))
        assert result['summary']=='Fixture reached'
        assert hits==['/stolen']
    finally:
        server.shutdown();server.server_close();t.join()


def test_failed_request_is_recorded_without_query_even_when_planning_stops(site, monkeypatch):
    base, _ = site

    async def unsupported(*args):
        return gr.Oracle(supported=False, reason='The report needs more detail.')

    monkeypatch.setattr(gr, 'plan_oracle', unsupported)
    result = asyncio.run(execute_run(payload(base, '/http-errors', False)))
    assert result['outcome'] == 'inconclusive' and result['steps'] == []
    assert result['http_errors'] == [{'method': 'GET', 'status': 503, 'url': base + '/checkout-api/config'}]
    assert result['visible_alerts'] == ['Checkout could not initialize.']


def test_final_screenshot_is_retained_at_cap():
    agent=gr.AgentBrowser(payload('http://127.0.0.1:9000','/search',False))
    agent.screenshots=[{'name':'start.png' if i==0 else 'step-'+str(i)+'.png','bytes':b'old'} for i in range(10)]
    class FakeLocator:
        async def evaluate_all(self,*args):return []
    class FakePage:
        def locator(self,*args):return FakeLocator()
        async def screenshot(self,**kwargs):return b'final-png'
    asyncio.run(agent.capture(FakePage(),'result.png'))
    assert len(agent.screenshots)==10
    assert agent.screenshots[0]['name']=='start.png'
    assert agent.screenshots[-1]=={'name':'result.png','bytes':b'final-png'}


def test_safe_url_preserves_hash_routes_and_benign_queries():
    assert gr.safe_url('https://app.example/?lang=en#/profile')=='https://app.example/?lang=en#/profile'
    assert gr.safe_url('https://app.example/?lang=en&access_token=hidden#/profile?tab=account&token=hidden')=='https://app.example/?lang=en#/profile?tab=account'
    assert gr.safe_url('https://app.example/#access_token=hidden&lang=en')=='https://app.example/#lang=en'
    assert gr.safe_url('https://app.example/?empty=#/profile?tab=')=='https://app.example/?empty=#/profile?tab='
    scrubbed=gr.safe_url('https://app.example/?q=person%40example.test#/profile/person%40example.test',{'username':'person@example.test'})
    assert 'person' not in scrubbed
    class FakePage:
        url='https://app.example/?lang=en&access_token=hidden#/profile'
    agent=gr.AgentBrowser(payload('https://app.example','/',False))
    assertion=gr.Assertion(kind='url',value='https://app.example/?lang=en#/profile',source_quote='https://app.example/?lang=en#/profile')
    assert asyncio.run(agent.assert_value(FakePage(),assertion)) is True


def form_oracle():
    return gr.Oracle.model_validate({'supported':True,'reason':'Validate the reported missing email message.',
        'expected':{'kind':'text_visible','value':'Enter a valid email address.','source_quote':'An invalid email should show Enter a valid email address.'},
        'bug':{'kind':'text_absent','value':'Enter a valid email address.','source_quote':'After Send Message, Enter a valid email address. is missing.'}})


def test_missing_validation_message_and_same_plan_retest(site,monkeypatch):
    base,state=site;p=payload(base,'/form-check',False)
    p['feedback']=[{'description':'After Send Message, Enter a valid email address. is missing.','expected':'An invalid email should show Enter a valid email address.'}]
    async def oracle(*args):return form_oracle()
    async def decide(p,o,obs,history):
        controls={c['name']:c for c in obs['controls']}
        if not history:return gr.Decision(action='fill',target=controls['Email']['id'],value='qa user@example.test')
        if len(history)==1:return gr.Decision(action='click',target=controls['Send Message']['id'])
        return gr.Decision(action='finish')
    monkeypatch.setattr(gr,'plan_oracle',oracle);monkeypatch.setattr(gr,'next_decision',decide)
    result=asyncio.run(execute_run(p))
    assert result['outcome']=='reproduced',result['summary']
    assert 'Not visible: Enter a valid email address.' in result['summary']
    state.update(fixed=True,error_delay_ms=800)
    retest=asyncio.run(execute_run(p,result['plan']))
    assert retest['outcome']=='passed',retest['summary']
    assert retest['plan']==result['plan']
    # Multiple visible matching messages are ambiguous for presence, never falsely absent.
    state['duplicate_error']=True
    ambiguous=asyncio.run(execute_run(p,result['plan']))
    assert ambiguous['outcome']=='inconclusive'
    assert ambiguous['steps'][-1]['bug_observed'] is False


def test_absence_assertion_requires_explicit_grounding():
    o=form_oracle()
    p={'feedback':[{'description':o.bug.source_quote,'expected':o.expected.source_quote}],'rules':[]}
    gr.validate_oracle(o,p)
    p['feedback'][0]['description']='Enter a valid email address. appears.'
    o.bug.source_quote=p['feedback'][0]['description']
    with pytest.raises(RunnerFailure,match='absence'):
        gr.validate_oracle(o,p)
    o=form_oracle();o.bug.value='Invented validation error'
    with pytest.raises(RunnerFailure,match='explicitly supplied'):
        gr.validate_oracle(o,{'feedback':[{'description':o.bug.source_quote,'expected':o.expected.source_quote}],'rules':[]})


def test_observed_semantic_names_ignore_decorations_and_whitespace(site):
    from playwright.async_api import async_playwright
    base,_=site
    async def check():
        async with async_playwright() as pw:
            browser=await pw.chromium.launch(headless=True)
            try:
                page=await browser.new_page()
                await page.goto(base+'/decorated-form')
                agent=gr.AgentBrowser(payload(base,'/decorated-form',False))
                observed=await agent.observe(page)
                field=next(c for c in observed['controls'] if c['role']=='textbox')
                button=next(c for c in observed['controls'] if c['role']=='button')
                assert field['name']=='First name'
                assert field['selector']=={'by':'role','name':'First name','role':'textbox'}
                assert button['name']=='Send Message'
                assert button['selector']=={'by':'role','role':'button','name':'Send Message'}
                await agent.act(page,gr.SavedAction(action='fill',selector=gr.Selector.model_validate(field['selector']),value='QA Test'))
                await agent.act(page,gr.SavedAction(action='click',selector=gr.Selector.model_validate(button['selector'])))
                assert await page.get_by_text('Sent',exact=True).is_visible()
            finally:await browser.close()
    asyncio.run(check())


def test_websocket_policy_requires_writes_and_allowed_noncontroller_origin():
    p=payload('http://127.0.0.1:3000','/app',False);p['control_origin']='http://127.0.0.1:8377'
    agent=gr.AgentBrowser(p)
    agent.origins.update({gr.origin('http://localhost:8377'),gr.origin('https://app.example')})
    class Socket:
        def __init__(self,url):self.url=url;self.connected=False;self.closed=False
        def connect_to_server(self):self.connected=True
        async def close(self):self.closed=True
    async def check():
        allowed=Socket('ws://127.0.0.1:3000/live');await agent.route_socket(allowed);assert allowed.connected
        secure=Socket('wss://app.example/live');await agent.route_socket(secure);assert secure.connected
        for url in ['ws://evil.example/live','ws://localhost:8377/api/admin','ws://user:secret@127.0.0.1:3000/live','ws://169.254.169.254/live','https://127.0.0.1:3000/live','ws://127.0.0.1:3000/live?token=secret']:
            denied=Socket(url);await agent.route_socket(denied);assert denied.closed and not denied.connected
        agent.allowed_writes=False
        denied=Socket('ws://127.0.0.1:3000/live');await agent.route_socket(denied);assert denied.closed and not denied.connected
    asyncio.run(check())


def test_websocket_dependent_page_can_become_ready_only_when_allowed(site):
    from playwright.async_api import async_playwright,expect
    base,state=site
    async def check():
        async with async_playwright() as pw:
            browser=await pw.chromium.launch(headless=True)
            try:
                for writes in (False,True):
                    p=payload(base,'/socket-ready',False);p['browser_settings']['allow_writes']=writes
                    agent=gr.AgentBrowser(p);context=await browser.new_context(service_workers='block')
                    await context.route('**/*',agent.route);await context.route_web_socket('**/*',agent.route_socket)
                    page=await context.new_page();await agent.login(page)
                    button=page.get_by_role('button',name='Continue',exact=True)
                    if writes:await expect(button).to_be_enabled(timeout=3000)
                    else:
                        assert not await button.is_enabled()
                        assert '/socket' not in state['requests']
                    await context.close()
            finally:await browser.close()
    asyncio.run(check())


def test_websocket_handshake_redirect_does_not_escape_origin(site):
    from playwright.async_api import async_playwright
    base,state=site;hits=[]
    class Outside(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path);self.send_response(200);self.end_headers()
        def log_message(self,*args):pass
    outside=ThreadingHTTPServer(('127.0.0.1',0),Outside)
    thread=threading.Thread(target=outside.serve_forever,daemon=True);thread.start()
    state['socket_redirect']=f'ws://127.0.0.1:{outside.server_port}/escape'
    async def check():
        async with async_playwright() as pw:
            browser=await pw.chromium.launch(headless=True)
            try:
                agent=gr.AgentBrowser(payload(base,'/socket-ready',False))
                context=await browser.new_context(service_workers='block')
                await context.route('**/*',agent.route);await context.route_web_socket('**/*',agent.route_socket)
                page=await context.new_page();await agent.login(page)
                assert not await page.get_by_role('button',name='Continue',exact=True).is_enabled()
                assert '/socket' in state['requests']
                assert not hits
                await context.close()
            finally:await browser.close()
    try:asyncio.run(check())
    finally:outside.shutdown();outside.server_close();thread.join()


def test_footer_link_check_records_destinations_and_replays_without_leaving_site(site, monkeypatch):
    base, data = site
    original = 'https://www.instagram.com/example_shop_demo/'
    expected = 'https://www.instagram.com/?hl=en'
    data['social_url'] = original
    report = payload(base, '/social-footer', False)
    report['feedback'] = [{'description':'下面的 footer 的 ig link 错了，应该要link去 '+expected,
                           'expected':'应该要link去 '+expected}]
    async def no_model(*args):
        pytest.fail('A static link comparison should not use the AI')
    monkeypatch.setattr(gr,'plan_oracle',no_model)
    result = asyncio.run(execute_run(report))
    assert result['outcome'] == 'reproduced'
    assert result['steps'] == [{'action':'inspect_link','label':'Footer · Instagram','expected_url':expected,'actual_url':original}]
    assert not result['approval_origin'] and not result['model_used']
    data['social_url'] = expected
    retest = asyncio.run(execute_run(report, stored_plan=result['plan']))
    assert retest['outcome'] == 'passed' and retest['steps'][0]['actual_url'] == expected
    data['social_url'] = expected + '&token=fixture-secret'
    private = asyncio.run(execute_run(report))
    assert private['outcome'] == 'inconclusive' and not private['steps']
    assert 'fixture-secret' not in str(private['summary'])
    data['link_count'] = 2
    ambiguous = asyncio.run(execute_run(report))
    assert ambiguous['outcome'] == 'inconclusive' and not ambiguous['steps']
    assert 'Multiple matching' in ambiguous['summary']


def test_static_link_inspection_only_for_explicit_destination_reports():
    find = gr.link_check.report_link_plan
    desc = 'Footer Instagram link points to the wrong destination.'
    assert find([{'description':desc,'expected':'It should link to https://example.test/'}], 'home')
    assert not find([{'description':desc,'expected':'It should link to https://example.test/ and show the feed.'}], 'home')
    assert not find([{'description':'Footer IG does not open after clicking','expected':'https://example.test/'}], 'home')


def test_codex_observation_uses_configured_same_site_sign_in_only(site, monkeypatch):
    base, state = site
    p = payload(base)
    p["codex_browser_reason"] = "Check that the dashboard is visible"
    def no_provider(*args):
        pytest.fail("Unexpected provider call")
    monkeypatch.setattr(gr, "plan_oracle", no_provider)
    result = asyncio.run(execute_run(p))
    assert "/session" in state["requests"]
    assert "Dashboard" in next(step["visible_text"] for step in result["steps"] if step["action"] == "observe_page")
    assert "ultra-secret-password" not in json.dumps(result["steps"])


def test_codex_login_recovers_delayed_phone_spa_and_stale_configured_fields(site):
    base, state = site
    p = payload(base)
    p["codex_browser_reason"] = "Check the signed-in home page"
    p["credentials"] = {"username": "02025550104", "password": "fixture-spa-password"}
    p["browser_settings"].update(login_url=base + "/spa-login", username_selector="#previous-username",
                                password_selector="#previous-password", submit_selector="#previous-button",
                                login_success_text="Previous success marker")
    result = asyncio.run(execute_run(p))
    assert any(step["action"] == "login" and step["completed"] for step in result["steps"]), result["summary"]
    assert state["requests"].count("/api/v1/auth/login") == 1
    assert "/api/telemetry" not in state["requests"]
    assert "Dashboard" in next(step["visible_text"] for step in result["steps"] if step["action"] == "observe_page")
    evidence = json.dumps({key: value for key, value in result.items() if key != "screenshots"})
    assert all(secret not in evidence for secret in ("fixture-spa-password", "fixture-access-token", "02025550104"))


def test_codex_login_stops_with_multiple_visible_password_fields(site, monkeypatch):
    base, state = site
    monkeypatch.setattr(gr, "LOGIN_CONTROL_WAIT_SECONDS", 1)
    p = payload(base)
    p["codex_browser_reason"] = "Check the signed-in home page"
    p["browser_settings"]["login_url"] = base + "/ambiguous-login"
    result = asyncio.run(execute_run(p))
    assert result["outcome"] == "inconclusive"
    assert "unique visible password field" in result["summary"]
    assert not result["screenshots"]
    assert result["steps"] == [{"action":"open_login", "completed":True, "page":base + "/ambiguous-login"}]
    assert "/session" not in state["requests"]


def test_testing_reports_observed_login_without_sending_credentials(site, monkeypatch):
    base, state = site
    p = payload(base, login=False)
    p.update(testing_workflow=True, follow_public_links=True)
    monkeypatch.setattr(gr, 'plan_oracle', lambda *args: pytest.fail('No model call is needed before sign-in.'))
    recorded = asyncio.run(execute_run(p))
    assert recorded['outcome'] == 'inconclusive' and recorded['setup_required']
    assert 'reached a sign-in page' in recorded['summary'] and recorded['screenshots'][0]['name'] == 'result.png'
    assert '/login' in state['requests'] and '/session' not in state['requests']


def test_provided_page_keeps_dev_server_writes_blocked_and_reports_named_login(site, monkeypatch):
    base, state = site
    p = payload(base, '/named-login', login=False)
    p.update(testing_workflow=True, provided_test_page=True)
    monkeypatch.setattr(gr, 'plan_oracle', lambda *args: pytest.fail('No model call is needed before sign-in.'))
    recorded = asyncio.run(execute_run(p))
    assert recorded['outcome'] == 'inconclusive' and recorded['setup_required']
    assert 'reached a sign-in page' in recorded['summary']
    assert '/named-login' in state['requests']
    assert '/sockjs-node/123/dev_session/xhr_streaming' not in state['requests']
    assert '/session' not in state['requests']


def test_testing_checks_disabled_membership_slot_after_cookie_notice(site, tmp_path, monkeypatch):
    base, state = site
    p = payload(base, '/member-check-start', login=False)
    p.update(testing_workflow=True, follow_public_links=True, source_folder=str(tmp_path))
    p['feedback'] = [{'description': '请开放第四张会员卡的购买功能', 'expected': ''}]
    monkeypatch.setattr(gr, 'plan_oracle', lambda *args: pytest.fail('The disabled control supplies the blocker evidence.'))

    result = asyncio.run(execute_run(p))

    assert result['outcome'] == 'reproduced', result['summary']
    assert any(step['action'] == 'cookie_notice' for step in result['steps'])
    assert any(shot['name'] == 'result.png' for shot in result['screenshots'])
    assert '/demo/memberships/purchase/list' in state['requests']


def test_testing_membership_list_page_read_preserves_purchase_request_restrictions(tmp_path):
    base = 'http://127.0.0.1:5173'
    p = payload(base, login=False)
    p.update(testing_workflow=True, follow_public_links=True, source_folder=str(tmp_path))
    p['feedback'] = [{'description': 'Allow purchase of the fourth membership card.'}]
    agent = gr.AgentBrowser(p)
    agent.search_request_allowed = gr.page_search.read_only_policy(agent)
    listing = base + '/demo/memberships/purchase/list'
    assert agent.permitted(listing, document=True)
    assert not agent.permitted(listing, 'POST', document=True)
    assert not agent.permitted(listing + '?token=secret', document=True)
    assert not agent.permitted(listing.replace('/list', '/create'), document=True)
    assert not agent.permitted(listing.replace(':5173', ':5174'), document=True)
    assert not agent.permitted(listing, resource_type='xhr')


@pytest.mark.parametrize('testing', [False, True])
def test_read_only_check_loads_local_dev_scripts_without_allowing_actions(tmp_path, testing):
    root = tmp_path.resolve()
    source = root / "src" / "api" / "redeem"
    source.mkdir(parents=True)
    (source / "index.js").write_text("export const voucher = {};", encoding="utf-8")
    base = "http://127.0.0.1:5173"
    p = payload(base, "/", login=False)
    p.update(source_folder=str(root), follow_public_links=True)
    if testing:
        p['testing_workflow'] = True
    else:
        p['codex_browser_reason'] = 'Observe the page'
    agent = gr.AgentBrowser(p)
    agent.search_request_allowed = gr.page_search.read_only_policy(agent)
    script = base + "/src/api/redeem/index.js"
    assert agent.permitted(script + "?t=123", resource_type="script")
    assert agent.permitted(base + "/@id/__x00__plugin-vue:export-helper", resource_type="script")
    assert not agent.permitted(script, resource_type="fetch")
    assert not agent.permitted(script, document=True, resource_type="script")
    assert not agent.permitted(script, "POST", resource_type="script")
    assert not agent.permitted(script + "?token=secret", resource_type="script")
    assert not agent.permitted(base + "/src/api/redeem/missing.js", resource_type="script")
    assert not agent.permitted(script.replace(":5173", ":5174"), resource_type="script")


def test_read_only_check_loads_vite_vue_styles_without_allowing_actions(tmp_path):
    root = tmp_path.resolve()
    source = root / "src" / "components" / "purchase-reward-card"
    source.mkdir(parents=True)
    (source / "index.vue").write_text("<style scoped lang='scss'>.card { color: red; }</style>", encoding="utf-8")
    (source / "index.js").write_text("export const voucher = {};", encoding="utf-8")
    base = "http://127.0.0.1:5173"
    p = payload(base, "/", login=False)
    p.update(source_folder=str(root), follow_public_links=True, codex_browser_reason="Observe the home page")
    agent = gr.AgentBrowser(p)
    agent.search_request_allowed = gr.page_search.read_only_policy(agent)
    script = base + "/src/components/purchase-reward-card/index.vue"
    style_query = "?vue&type=style&index=0&scoped=1a2b3c4d&lang.scss"
    render_query = "?vue&type=renderjs&index=0&name=openingMotion&lang.renderjs"
    assert agent.permitted(script + render_query, resource_type="script")
    assert not agent.permitted(script + render_query.replace("openingMotion", "../../outside"), resource_type="script")
    assert not agent.permitted(script + render_query, resource_type="fetch")
    assert agent.permitted(script + style_query, resource_type="script")
    assert agent.permitted(script + "?t=123&vue&type=style&index=1&lang.css", resource_type="script")
    assert not agent.permitted(script + style_query, resource_type="fetch")
    assert not agent.permitted(script + style_query, document=True, resource_type="script")
    assert not agent.permitted(script + style_query, "POST", resource_type="script")
    assert not agent.permitted(script + style_query + "&token=secret", resource_type="script")
    assert not agent.permitted(script + style_query + "&index=1", resource_type="script")
    assert not agent.permitted(script + style_query.replace("lang.scss", "lang.scss=external"), resource_type="script")
    assert not agent.permitted(script + style_query.replace("1a2b3c4d", "../unsafe"), resource_type="script")
    assert not agent.permitted(script.replace("index.vue", "index.js") + style_query, resource_type="script")
    assert not agent.permitted(script.replace("index.vue", "missing.vue") + style_query, resource_type="script")
    assert not agent.permitted(script.replace(":5173", ":5174") + style_query, resource_type="script")


@pytest.mark.parametrize("isolated", [False, True])
def test_guided_workflow_verifies_checkpoints_and_submits_only_at_isolated_origin(site, monkeypatch, isolated):
    base, state = site
    p = payload(base, "/test-voucher", login=False)
    p.update(guided_browser=True, codex_browser_reason="Verify a test voucher and reload.",
             follow_public_links=True, requested_test_submit=True, test_data_action=True,
             feedback=[{"description": "Submit a disposable test voucher, then refresh."}])
    if isolated:
        p["browser_settings"]["isolated_test_origin"] = base

    def decision(action, *, target="", checkpoint=0, expected=""):
        return {"action": action, "target": target, "value": "", "reason": "", "checkpoint": checkpoint,
                "assertion": {"kind": "text_visible", "value": expected, "source_quote": expected} if expected else None}

    decisions = iter([
        decision("check_result", expected="25 test points"), decision("submit", target="c0"),
        decision("check_result", checkpoint=1, expected="Test voucher receipt"), decision("reload"),
        decision("check_result", checkpoint=2, expected="15 test points"), decision("finish"),
    ])

    async def model(prompt, evidence, schema):
        if schema.__name__ == "WorkflowPlan":
            return schema.model_validate({"checkpoints": [
                {"goal": "Starting points", "stage": "before_submit"},
                {"goal": "Receipt", "stage": "after_submit"},
                {"goal": "Remaining points", "stage": "after_reload"},
            ]})
        return schema.model_validate(next(decisions))

    monkeypatch.setattr(gr, "model_json", model)
    result = asyncio.run(execute_run(p))
    assert state["requests"].count("/test-voucher/use") == int(isolated), result
    assert result["outcome"] == ("passed" if isolated else "inconclusive")
    assert sum(step["action"] == "check_result" and step["completed"] for step in result["steps"]) == (3 if isolated else 1)


def test_guided_local_membership_list_read_does_not_allow_purchase_or_submission(tmp_path):
    from backend import page_search

    base = 'http://127.0.0.1:5173'
    p = payload(base)
    p.update(guided_browser=True, codex_browser_reason='Read voucher details.',
             follow_public_links=True, source_folder=str(tmp_path))
    agent = gr.AgentBrowser(p)
    agent.search_request_allowed = page_search.read_only_policy(agent)
    path = '/demo/api/memberships/purchase/list'
    assert not agent.permitted(base + path, resource_type='xhr')
    agent.login_post_sent = True
    assert agent.permitted(base + path, resource_type='xhr')
    assert agent.permitted(base + path + '?page=1', resource_type='fetch')
    assert not agent.permitted(base + path, document=True, resource_type='document')
    assert not agent.permitted(base + path, method='POST', resource_type='xhr')
    assert not agent.permitted(base + path + '?token=hidden', resource_type='xhr')
    assert not agent.permitted(base + path.replace('/list', '/confirm'), resource_type='xhr')
    assert not agent.permitted(base + '/demo/api/vouchers/1/redeem', method='POST', resource_type='xhr')
    assert not agent.permitted('http://127.0.0.1:5174' + path, resource_type='xhr')


@pytest.mark.parametrize('ready', [False, True])
def test_guided_checkpoint_records_an_error_without_counting_it_as_success(site, monkeypatch, ready):
    base, state = site
    state['fixed'] = ready
    p = payload(base, '/checkpoint-result', login=False)
    p.update(guided_browser=True, codex_browser_reason='Verify that voucher details load.', follow_public_links=True)
    text = 'Voucher details ready' if ready else 'Please try again before redeeming.'

    def step(action, target='', assertion=None):
        return {'action': action, 'target': target, 'value': '', 'reason': '', 'checkpoint': 0, 'assertion': assertion}

    decisions = iter([
        step('click', 'c0'),
        step('check_result', assertion={'kind': 'text_visible', 'value': text, 'source_quote': text}),
        step('finish'),
    ])

    async def model(prompt, evidence, schema):
        if schema.__name__ == 'WorkflowPlan':
            return schema.model_validate({'checkpoints': [{'goal': 'Verify voucher content', 'stage': 'before_submit'}]})
        return schema.model_validate(next(decisions))

    monkeypatch.setattr(gr, 'model_json', model)
    result = asyncio.run(execute_run(p))
    checkpoints = [step for step in result['steps'] if step['action'] == 'check_result']
    assert [step['completed'] for step in checkpoints] == [ready], result['summary']
    assert result['outcome'] == ('passed' if ready else 'inconclusive')
    assert any(s['name'] == 'result.png' for s in result['screenshots'])


@pytest.mark.parametrize('alternate',[False,True])
def test_guided_compares_isolated_sessions_without_mixing_evidence(site, monkeypatch, alternate):
    base, state = site
    p = payload(base, '/account-context')
    p.update(guided_browser=True, codex_browser_reason='Compare account and guest views.',
             follow_public_links=True, feedback=[{'description':'Compare catalogue access.'}])
    if alternate:
        p['alternate_credentials']={'username':'alternate-person@example.test','password':'alternate-fixture-secret'}
        p['browser_settings']['alternate_label']='No membership account'

    def step(action, checkpoint=0, text=None):
        assertion = {'kind':'text_visible','value':text,'source_quote':text} if text else None
        return {'action':action,'target':'','value':'','reason':'','checkpoint':checkpoint,'assertion':assertion}

    decision_list = [
        step('open_guest'), step('record_observation', text='Guest catalogue'),
        step('check_result', checkpoint=0, text='Guest catalogue'),
        step('check_result', checkpoint=1, text='Guest catalogue'),
        step('return_to_test_account'), step('check_result', checkpoint=0, text='Configured account'), step('finish'),
    ]
    if alternate:
        decision_list[4:4] = [step('open_alternate_account'),step('check_result',checkpoint=2,text='Alternate without membership')]
    decisions = iter(decision_list)

    async def model(prompt, evidence, schema):
        assert 'alternate-fixture-secret' not in json.dumps(evidence)
        assert 'alternate-person@example.test' not in json.dumps(evidence)
        if schema.__name__ == 'WorkflowPlan':
            assert evidence['can_open_guest'] and evidence['account_context']=='test_account'
            assert ('alternate_account' in evidence['available_sessions'])==alternate
            goals = [
                {'goal':'Confirm authenticated view','stage':'any','account_context':'test_account'},
                {'goal':'Confirm guest view','stage':'any','account_context':'guest'},
            ]
            if alternate:
                goals.append({'goal':'Confirm alternate account view','stage':'any','account_context':'alternate_account'})
            return schema.model_validate({'checkpoints':goals})
        return schema.model_validate(next(decisions))

    monkeypatch.setattr(gr, 'model_json', model)
    result = asyncio.run(execute_run(p))
    assert result['outcome']=='passed',result['summary']
    assert state['requests'].count('/session')==1+int(alternate)
    assert state['requests'].count('/account-context')==2+int(alternate)
    steps = {name:[item for item in result['steps'] if item['action']==name]
             for name in ('open_guest','return_to_test_account','check_result','record_observation')}
    assert steps['open_guest'][0]['account_context']=='guest'
    assert steps['record_observation'][0]['completed'] is True
    assert steps['return_to_test_account'][0]['account_context']=='test_account'
    assert [item['completed'] for item in steps['check_result']]==[False,True,True]+[True]*int(alternate)
