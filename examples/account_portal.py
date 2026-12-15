"""Local-only integration fixture: login, navigation, and a profile-save regression.

Run: .venv/bin/python examples/account_portal.py
Set data/account-portal-mode.txt to buggy or fixed. Restart resets the profile.
Credentials below are public fixture values, never real system credentials.
"""
from pathlib import Path
import secrets
import sys

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
app = FastAPI(title='Account Portal integration fixture')
sessions = set()
profile_name = 'Alex Original'
FIXTURE_USERNAME = 'qa@example.test'
FIXTURE_PASSWORD = 'Local-QA-Example-2026!'


def mode():
    p = ROOT / 'data/account-portal-mode.txt'
    return 'fixed' if p.exists() and p.read_text().strip() == 'fixed' else 'buggy'


def page(title, body):
    return HTMLResponse('''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Account Portal · ''' + title + '''</title><style>body{margin:0;background:#f3f5f8;color:#202536;font:15px system-ui}header{padding:20px 8%;background:white;border-bottom:1px solid #e2e5ec}main{max-width:620px;margin:48px auto;padding:30px;background:white;border-radius:16px}h1{font-size:26px}label{display:block;margin:20px 0 6px}input{box-sizing:border-box;width:100%;padding:12px;border:1px solid #cbd1dd;border-radius:8px}button,a.action{display:inline-block;margin:20px 12px 0 0;padding:12px 18px;border:0;background:#293c71;color:white;border-radius:8px;text-decoration:none;cursor:pointer}.muted{color:#667085;font-size:13px}.error{color:#a52828}</style>
    <header><strong>Account Portal</strong> <span class="muted">Local integration test</span></header><main>''' + body + '</main></html>')


def authenticated(request):
    return request.cookies.get('portal_session') in sessions


@app.get('/login')
def login_page():
    return page('Sign in','''<h1>Sign in</h1><p>Use the dedicated fixture account.</p><form action="/login" method="post"><label for="email">Email</label><input id="email" name="email" type="email" autocomplete="username" required><label for="password">Password</label><input id="password" name="password" type="password" autocomplete="current-password" required><button type="submit">Sign in</button></form>''')


@app.post('/login')
def login(email: str = Form(...), password: str = Form(...)):
    if email != FIXTURE_USERNAME or password != FIXTURE_PASSWORD:
        return page('Sign in','<h1>Sign in</h1><p class="error">Login failed.</p><a href="/login">Try again</a>')
    token = secrets.token_urlsafe(24)
    sessions.add(token)
    response = RedirectResponse('/', status_code=303)
    response.set_cookie('portal_session',token,httponly=True,samesite='lax')
    return response


@app.get('/')
def home(request: Request):
    if not authenticated(request): return RedirectResponse('/login',303)
    return page('Workspace','<h1>Workspace</h1><p>Manage your account settings.</p><a class="action" href="/profile">Profile</a><a class="action" href="/search">Search members</a>')


@app.get('/profile')
def profile(request: Request):
    if not authenticated(request): return RedirectResponse('/login',303)
    import html
    return page('Profile','''<a href="/">Workspace</a><h1>Profile</h1><p class="muted">Build: portal-''' + mode() + '''</p><label for="display-name">Display name</label><input id="display-name" name="display_name" value="''' + html.escape(profile_name,quote=True) + '''"><button id="save" type="button">Save</button><p id="notice" role="status"></p><script>document.querySelector('#save').onclick=async()=>{const r=await fetch('/api/profile',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({display_name:document.querySelector('#display-name').value})});document.querySelector('#notice').textContent=r.ok?'Profile saved':'Unable to save';};</script>''')


@app.post('/api/profile')
async def update_profile(request: Request):
    global profile_name
    if not authenticated(request): return JSONResponse({'error':'Sign in'},status_code=401)
    data = await request.json()
    if mode() == 'fixed': profile_name = str(data.get('display_name',''))[:100]
    return {'saved':True}


@app.get('/search')
def search(request: Request, q: str = ''):
    if not authenticated(request): return RedirectResponse('/login',303)
    import html
    found = 'Alex Original' if 'alex' in q.lower() else 'No matching members'
    return page('Search','<a href="/">Workspace</a><h1>Search members</h1><form><label for="q">Member name</label><input id="q" name="q" value="'+html.escape(q,quote=True)+'"><button>Search</button></form><p>'+ (found if q else 'Enter a member name.')+'</p>')


if __name__ == '__main__':
    uvicorn.run(app, host='127.0.0.1', port=int(sys.argv[1]) if len(sys.argv)>1 else 8380, log_level='warning')
