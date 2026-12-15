import hashlib
import io
import json
import os
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import urlsplit, urlunsplit

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field, AliasChoices

from . import ai_config, ai_engine, auth, codex_reviews, cross_project, db, projects, report_intake, report_delivery, source_context
from . import auto_fixes, mcp_connection, repair_results


@asynccontextmanager
async def lifespan(app):
    db.migrate()
    from . import jobs, browser_jobs, project_launch
    with db.reading() as con:
        report_intake.init_schema(con)
        jobs.init_schema(con)
        browser_jobs.init_schema(con)
        report_delivery.init_schema(con)
        source_context.init_schema(con)
        cross_project.init_schema(con)
        mcp_connection.init_schema(con)
        auto_fixes.init_schema(con)
    jobs.start_worker()
    browser_jobs.start_worker()
    report_delivery.start_worker()
    codex_reviews.start_worker()
    auto_fixes.start_worker()
    try:
        yield
    finally:
        auto_fixes.stop_worker()
        codex_reviews.stop_worker()
        report_delivery.stop_worker()
        jobs.stop_worker()
        browser_jobs.stop_worker()
        project_launch.stop_all()


app = FastAPI(title="QA Pilot", lifespan=lifespan)


@app.middleware("http")
async def origin_and_limits(request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        expected = str(request.base_url).rstrip("/")
        if origin and origin != expected:
            return JSONResponse({"detail": "This request origin is not allowed."}, status_code=403)
        if request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail": "Cross-site mutation is not allowed."}, status_code=403)
        try:
            if int(request.headers.get("content-length", "0")) > 13 * 1024 * 1024:
                return JSONResponse({"detail": "Request exceeds 13 MB."}, status_code=413)
        except ValueError:
            return JSONResponse({"detail": "Invalid content length."}, status_code=400)
    project_ids = request.query_params.getlist("project_id") + request.headers.getlist("x-project-id")
    if project_ids and (len(set(project_ids)) != 1 or not re.fullmatch(r"[1-9][0-9]{0,17}",project_ids[0])):
        return JSONResponse({"detail": "Invalid or conflicting project selection."}, status_code=400)
    with db.project_scope(int(project_ids[0]) if project_ids else 1):
        response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path.startswith("/api/") or request.url.path == "/mcp":
        response.headers["Cache-Control"] = "no-store"
    elif request.url.path == "/" or request.url.path.endswith((".html", ".js", ".css")):
        response.headers["Cache-Control"] = "no-cache"
    return response


class RequestBodyLimit:
    """Bound actual received bytes, including chunked requests with no length header."""

    def __init__(self, app, maximum=13 * 1024 * 1024):
        self.app = app
        self.maximum = maximum

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            return await self.app(scope, receive, send)
        messages = []
        total = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            total += len(message.get("body", b""))
            if total > self.maximum:
                response = JSONResponse({"detail": "Request exceeds 13 MB."}, status_code=413)
                return await response(scope, receive, send)
            messages.append(message)
            if not message.get("more_body", False):
                break
        cursor = 0

        async def replay():
            nonlocal cursor
            if cursor < len(messages):
                message = messages[cursor]
                cursor += 1
                return message
            return await receive()

        await self.app(scope, replay, send)


app.add_middleware(RequestBodyLimit)


class Credentials(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=200)


class Registration(Credentials):
    name: str = Field(min_length=1, max_length=100)


def normalize_credentials(payload):
    email = payload.email.strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(422, "Enter a valid email address.")
    return email


def throttle(request, email):
    ip = request.client.host if request.client else "unknown"
    bucket = hashlib.sha256((ip + "|" + email).encode()).hexdigest()
    with db.transaction() as con:
        row = con.execute("SELECT * FROM login_attempts WHERE bucket=?", (bucket,)).fetchone()
        now = time.time()
        if row and now - row["window_start"] < 60:
            if row["count"] >= 15:
                raise HTTPException(429, "Too many authentication attempts. Try again in one minute.")
            con.execute("UPDATE login_attempts SET count=count+1 WHERE bucket=?", (bucket,))
        else:
            con.execute("INSERT OR REPLACE INTO login_attempts VALUES(?,1,?)", (bucket, now))


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/auth/status")
def setup_status():
    with db.reading() as con:
        return {"needs_setup": not bool(con.execute("SELECT 1 FROM users WHERE role='admin'").fetchone())}


def register(payload, request, response, role):
    email = normalize_credentials(payload)
    if len(payload.password) < 10 or not payload.name.strip():
        raise HTTPException(422, "Use a password of at least 10 characters and a non-empty name.")
    throttle(request, email)
    hashed = auth.password_hash(payload.password)
    with db.transaction() as con:
        has_admin = bool(con.execute("SELECT 1 FROM users WHERE role='admin'").fetchone())
        if role == "admin" and has_admin:
            raise HTTPException(409, "Workspace is already initialized.")
        if role == "customer" and not has_admin:
            raise HTTPException(409, "An administrator must initialize the workspace first.")
        try:
            uid = con.execute("INSERT INTO users(email,name,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                              (email, payload.name.strip(), hashed, role, db.now())).lastrowid
        except sqlite3.IntegrityError:
            raise HTTPException(409, "This email address is already registered.")
        if role != "admin":
            con.execute("INSERT INTO project_members(project_id,user_id,role) VALUES(1,?,?)", (uid,role))
        auth.set_session(con, response, uid, request.cookies.get(auth.COOKIE))
        return auth.public_user(con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())


@app.post("/api/auth/setup")
def setup(payload: Registration, request: Request, response: Response):
    return register(payload, request, response, "admin")


@app.post("/api/auth/register")
def customer_register(payload: Registration, request: Request, response: Response):
    return register(payload, request, response, "customer")


@app.post("/api/auth/login")
def login(payload: Credentials, request: Request, response: Response):
    email = normalize_credentials(payload)
    throttle(request, email)
    with db.transaction() as con:
        user = con.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if not user or not auth.password_matches(payload.password, user["password_hash"]):
            raise HTTPException(401, "Email or password is incorrect.")
        auth.set_session(con, response, user["id"], request.cookies.get(auth.COOKIE))
        return auth.public_user(user)


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    with db.transaction() as con:
        con.execute("DELETE FROM sessions WHERE token_hash=?",
                    (hashlib.sha256(request.cookies.get(auth.COOKIE, "").encode()).hexdigest(),))
    response.delete_cookie(auth.COOKIE, path="/")
    return {"ok": True}


@app.get("/api/auth/me")
def me(user=Depends(auth.session_user)):
    return user


def get_ticket(con, tid, version=None):
    t = con.execute("SELECT * FROM tickets WHERE id=? AND project_id=? AND archived=0", (tid,db.project_id())).fetchone()
    if not t:
        raise HTTPException(404, "Ticket not found.")
    if version is not None and t["version"] != version:
        raise HTTPException(409, "This ticket changed. Refresh and try again.")
    return t


def ticket_json(con, tid):
    t = dict(get_ticket(con, tid))
    owner = con.execute("SELECT name FROM users WHERE id=?", (t["owner_id"],)).fetchone()
    t["owner_name"] = owner["name"] if owner else None
    t["feedback_count"] = con.execute("SELECT count(*) FROM feedback WHERE ticket_id=?", (tid,)).fetchone()[0]
    t["history"] = [dict(r) for r in con.execute(
        "SELECT e.id,e.at,u.name actor,e.message,e.kind,e.data FROM events e JOIN users u ON u.id=e.actor_id WHERE ticket_id=? ORDER BY e.id DESC", (tid,))]
    for h in t["history"]:
        h["data"] = json.loads(h["data"])
    return t


def feedback_json(con, fid, user_id=None):
    row = con.execute("""SELECT f.*,u.name user_name,t.status,p.id photo_id FROM feedback f
                      JOIN users u ON u.id=f.user_id JOIN tickets t ON t.id=f.ticket_id
                      LEFT JOIN photos p ON p.feedback_id=f.id WHERE f.id=? AND t.project_id=?""", (fid,db.project_id())).fetchone()
    if not row:
        raise HTTPException(404, "Feedback not found.")
    result = dict(row)
    result.pop("payload_hash")
    result.pop("idempotency_key")
    result["photo_url"] = "/api/photos/" + str(row["photo_id"]) + "?project_id=" + str(db.project_id()) if row["photo_id"] else None
    result["unread"] = not bool(con.execute("SELECT 1 FROM feedback_reads WHERE feedback_id=? AND user_id=?", (fid, user_id)).fetchone())
    return result


def project_json(con):
    return projects.project_json(con,db.project_id())


@app.put("/api/ai-settings")
async def update_ai_settings(request: Request, user=Depends(auth.admin)):
    raw = await request.body()
    if len(raw) > 128 * 1024:
        raise HTTPException(413, "AI settings exceed 128 KB.")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(422, "Enter a valid AI settings object.") from None
    with auth.project_write(user, ("admin",)) as con:
        pid = db.project_id()
        workspace_admin = con.execute("SELECT role FROM users WHERE id=?", (user["id"],)).fetchone()["role"] == "admin"
        return {**ai_config.save_settings(con, pid, data),
                "can_reveal_key": ai_config.admin_can_reveal(pid, workspace_admin)}


@app.post("/api/ai-settings/{profile}/reveal")
def reveal_ai_key(profile: ai_config.ProfileId, request: Request, user=Depends(auth.session_user)):
    if "project_id" not in request.query_params and "x-project-id" not in request.headers:
        raise HTTPException(400, "Select a project to view its API key.")
    pid = db.project_id()
    with db.reading() as con:
        con.execute("BEGIN")
        if auth.role_for(con, user["id"], pid) != "admin":
            raise HTTPException(403, "Project administrator access required.")
        if not ai_config.admin_can_reveal(pid, user["role"] == "admin"):
            raise HTTPException(403, "Workspace administrator access required to view this project's API keys.")
        return ai_config.reveal_key(con, pid, profile)


@app.get("/api/state")
def state(activity_ticket_id: int = 0, user=Depends(auth.session_user)):
    from . import ai_activity, jobs, browser_jobs, browser_config
    with db.reading() as con:
        con.execute("BEGIN")
        pid = db.project_id()
        role = auth.role_for(con, user["id"], pid)
        if role is None:
            raise HTTPException(403, "Project access required.")
        session_workspace_admin = user["role"] == "admin"
        can_reveal_key = ai_config.admin_can_reveal(pid, session_workspace_admin)
        user = {**user, "role": role}
        staff = role in ("staff", "admin")
        ids = con.execute("SELECT id FROM feedback WHERE project_id=? " + ("" if staff else "AND user_id=? ") + "ORDER BY created_at DESC,id DESC",
                          (pid,) if staff else (pid,user["id"])).fetchall()
        tickets = [ticket_json(con, r["id"]) for r in con.execute(
            "SELECT id FROM tickets WHERE project_id=? AND archived=0 ORDER BY updated_at DESC", (pid,))] if staff else []
        users = projects.team(con, pid, staff_only=user["role"] != "admin") if staff else []
        job_rows = []
        if staff:
            for row in con.execute("SELECT j.* FROM jobs j JOIN tickets t ON t.id=j.ticket_id WHERE t.project_id=? ORDER BY j.id DESC LIMIT 100",(pid,)):
                job_rows.append(jobs.serialize_job(row, con))
        project = project_json(con)
        if not staff:
            project = {k:project[k] for k in ("id","name","subject","website")}
        browser = browser_jobs.configuration(con) if staff else {}
        if staff:
            automation = codex_reviews.settings(con, pid)
            browser["ai_auto_check"] = automation["testing_enabled"]
            browser["codex_managed"] = ai_engine.using_cli(con, pid) and automation["enabled"]
            browser["auto_fix_enabled"] = automation["auto_fix_enabled"]
        engine = ai_engine.name(con, pid)
        reviews = codex_reviews.list_for_project(con, pid, user["id"], session_workspace_admin) if staff else {}
        return {"user": user, "feedback": [feedback_json(con, r["id"], user["id"]) for r in ids],
                "tickets": tickets, "project": project, "users": users, "jobs": job_rows,
                "ai_engine": engine, "ai_configured": jobs.configured(),
                **({"ai": {**jobs.public_ai_settings(con, pid), "can_reveal_key": can_reveal_key}} if role == "admin" else {}),
                "browser_verification_configured": all(browser.get(k,False) for k in ("enabled", "runtime_ready", "ai_configured")),
                "browser_config": browser,
                "browser_settings": browser_config.public_settings(con) if staff else {},
                "reproduction_ticket_ids": browser_jobs.reproduction_ticket_ids(con, pid) if staff else [],
                **({"source_settings": source_context.settings(con, pid),
                    "source_links": cross_project.links(con, pid)} if session_workspace_admin else {}),
                **({"codex_settings": codex_reviews.settings(con, pid)} if session_workspace_admin else {}),
                "codex_reviews": reviews,
                "ai_activity": ai_activity.running(con, pid, tickets, reviews, job_rows, engine) if staff else [],
                "ai_activity_history": ai_activity.completed(con, pid, activity_ticket_id, user["id"], engine)
                                       if staff and activity_ticket_id else [],
                "auto_fixes": auto_fixes.list_for_project(con, pid, include_worktree=session_workspace_admin,
                                                        viewer_id=user["id"]) if staff else {},
                "inbox_runs": browser_jobs.inbox_runs(con, pid) if staff else {},
                "browser_runs": [browser_jobs.serialize(con,r) for r in con.execute("SELECT r.* FROM browser_runs r JOIN tickets t ON t.id=r.ticket_id WHERE t.project_id=? ORDER BY r.id DESC LIMIT 100",(pid,))] if staff else [],
                "demo_mode": browser_jobs.demo_config(con)["mode"] if staff else None,
                "demo_config": browser_jobs.demo_config(con) if staff else {}}


@app.get("/api/tickets/{tid}/ai-handoff")
def ai_handoff(tid: int, request: Request, user=Depends(auth.staff)):
    with db.reading() as con:
        con.execute("BEGIN")  # One consistent, read-only snapshot; no workflow mutation.
        return ticket_handoff(con, tid, user["id"], str(request.base_url))


def ticket_handoff(con, tid, user_id, base_url, *, external=False):
    from . import ai_handoff as handoff, browser_jobs

    ticket = ticket_json(con, tid)
    if not external:
        review = con.execute("SELECT correction_prompt FROM codex_reviews WHERE ticket_id=? AND status='succeeded'", (tid,)).fetchone()
        if review and cross_project.can_view(con, db.project_id(), cross_project.review(con, tid), user_id):
            return {"ticket_id": tid, "version": ticket["version"], "prompt": review["correction_prompt"]}
    feedback = [feedback_json(con, row["id"], user_id) for row in con.execute(
        "SELECT id FROM feedback WHERE ticket_id=? AND project_id=? ORDER BY created_at,id", (tid, db.project_id()))]
    runs = []
    for row in con.execute("SELECT * FROM browser_runs WHERE ticket_id=? ORDER BY id DESC", (tid,)):
        run = dict(row)
        run["screenshots"] = browser_jobs.serialize(con, row)["screenshots"]
        runs.append(run)
    repository = ""
    if not external:
        account = con.execute("SELECT role FROM users WHERE id=?", (user_id,)).fetchone()
        source = source_context.settings(con, db.project_id())
        repository = source["root"] if account["role"] == "admin" else ""
    prompt = handoff.build_prompt(project_json(con), ticket, feedback, runs, base_url,
                                  repository=repository, external=external)
    if external:
        secrets = codex_reviews.project_credentials(con, db.project_id())
        secrets["source_root"] = source_context.settings(con, db.project_id())["root"]
        prompt = codex_reviews.sanitize(prompt, secrets)
        return {"ticket_id": tid, "version": ticket["version"], "status": ticket["status"], "prompt": prompt}
    return {"ticket_id": tid, "version": ticket["version"], "prompt": prompt}


@app.api_route("/mcp", methods=["POST", "GET", "DELETE"], include_in_schema=False)
async def mcp_request(request: Request):
    return await mcp_connection.handle(request, ticket_handoff)


def sanitize_page_url(value, project, origin):
    if not value:
        return ""
    parsed = urlsplit(value)
    target_origin = parsed.scheme + "://" + parsed.netloc
    allowed = json.loads(project["allowed_origins"]) + [origin]
    if parsed.scheme not in ("http", "https") or parsed.username or parsed.password or target_origin not in allowed:
        raise HTTPException(422, "Page origin is not allowed for this project.")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


@app.post("/api/feedback")
async def submit_feedback(request: Request, description: str = Form(...), expected: str = Form(""),
                          idempotency_key: str = Form(...), page_url: str = Form(""), app_version: str = Form(""),
                          photo: Optional[UploadFile] = File(None), user=Depends(auth.current_user)):
    image_bytes = b""
    filename = ""
    if photo:
        raw = await photo.read(12 * 1024 * 1024 + 1)
        if len(raw) > 12 * 1024 * 1024:
            raise HTTPException(413, "Photo must be smaller than 12 MB.")
        try:
            image = Image.open(io.BytesIO(raw))
            if image.format not in ("JPEG", "PNG", "WEBP") or image.width * image.height > 25_000_000:
                raise ValueError()
            image.load()
            image.thumbnail((1600, 1600))
            out = io.BytesIO()
            image.convert("RGB").save(out, "JPEG", quality=85)
            image_bytes = out.getvalue()
            filename = Path(photo.filename or "photo").name[:100]
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
            raise HTTPException(422, "Upload a valid PNG, JPEG or WebP photo up to 25 megapixels.")
    with auth.project_write(user, ('customer', 'staff', 'admin')) as con:
        return record_feedback(con,user["id"],str(request.base_url).rstrip("/"),description,expected,
                               idempotency_key,page_url,app_version,image_bytes,filename)


class IncomingReport(BaseModel):
    external_id: str = Field(min_length=1,max_length=200)
    description: str = Field(min_length=1,max_length=2000)
    expected: str = Field(default="",max_length=800)


@app.post("/api/incoming/{pid}/reports")
def incoming_report(pid: int, payload: IncomingReport, request: Request):
    if not 0 < pid < 10**18:
        raise HTTPException(404, "Project not found.")
    if any(value != str(pid) for value in request.query_params.getlist("project_id") + request.headers.getlist("x-project-id")):
        raise HTTPException(400, "Conflicting project selection.")
    with db.project_scope(pid), db.transaction() as con:
        uid = report_intake.reporter(con,pid,request)
        external_id = payload.external_id.strip()
        if not external_id:
            raise HTTPException(422, "Provide a stable external report ID.")
        key = hashlib.sha256(external_id.encode()).hexdigest()
        result = record_feedback(con,uid,str(request.base_url).rstrip("/"),payload.description,payload.expected,
                                 key,"","",imported=True)
        return {"feedback_id": result["id"], "ticket_id": result["ticket_id"], "project_id": pid}


def record_feedback(con,uid,origin,description,expected,idempotency_key,page_url,app_version,
                    image_bytes=b"",filename="",imported=False):
    description, expected = description.strip(), expected.strip()
    if not 1 <= len(description) <= 2000 or len(expected) > 800 or not 8 <= len(idempotency_key) <= 100:
        raise HTTPException(422, "Provide a description (1–2000 characters) and a valid submission key.")
    if len(page_url) > 2000 or len(app_version) > 100:
        raise HTTPException(422, "Page metadata is too long.")
    payload_hash = hashlib.sha256(json.dumps([description, expected, page_url, app_version]).encode() + image_bytes).hexdigest()
    old = con.execute("SELECT * FROM feedback WHERE project_id=? AND user_id=? AND idempotency_key=?", (db.project_id(),uid, idempotency_key)).fetchone()
    if old:
        if old["payload_hash"] != payload_hash:
            raise HTTPException(409, "This submission key was already used for different content.")
        return feedback_json(con, old["id"], uid)
    project = con.execute("SELECT * FROM project WHERE id=? AND archived=0",(db.project_id(),)).fetchone()
    page_url = sanitize_page_url(page_url, project, origin)
    at = db.now()
    tid = con.execute("INSERT INTO tickets(project_id,title,created_at,updated_at) VALUES(?,?,?,?)", (db.project_id(),description[:100], at, at)).lastrowid
    fid = con.execute("""INSERT INTO feedback(project_id,user_id,ticket_id,description,expected,created_at,idempotency_key,payload_hash,page_url,app_version)
                      VALUES(?,?,?,?,?,?,?,?,?,?)""",
                      (db.project_id(),uid, tid, description, expected, at, idempotency_key, payload_hash, page_url, app_version)).lastrowid
    if image_bytes:
        con.execute("INSERT INTO photos(feedback_id,content,mime,filename) VALUES(?,?,?,?)", (fid, image_bytes, "image/jpeg", filename))
    message = "Feedback received via project API · New" if imported else "Feedback received · New"
    db.event(con, tid, uid, message, "submitted", {"feedback_id": fid})
    codex_queued = codex_reviews.enqueue(con, tid)
    if not imported:
        from . import browser_jobs
        if not codex_queued:
            browser_jobs.enqueue_auto(con, tid)
        report_delivery.enqueue(con,db.project_id(),fid)
    return feedback_json(con, fid, uid)


@app.get("/api/photos/{photo_id}")
def get_photo(photo_id: int, user=Depends(auth.current_user)):
    with db.reading() as con:
        row = con.execute("SELECT p.*,f.user_id FROM photos p JOIN feedback f ON f.id=p.feedback_id WHERE p.id=? AND f.project_id=?", (photo_id,db.project_id())).fetchone()
        if not row or (user["role"] == "customer" and row["user_id"] != user["id"]):
            raise HTTPException(404, "Photo not found.")
        return Response(row["content"], media_type=row["mime"], headers={"Content-Disposition": 'inline; filename="photo.jpg"'})


@app.post("/api/feedback/{fid}/read")
def read_feedback(fid: int, user=Depends(auth.staff)):
    with auth.project_write(user, ('staff', 'admin')) as con:
        feedback_json(con, fid)
        con.execute("INSERT OR IGNORE INTO feedback_reads VALUES(?,?)", (user["id"], fid))
    return {"ok": True}


class Versioned(BaseModel):
    version: int = Field(ge=1)


class Transition(Versioned):
    status: Literal["New", "Confirmed", "Fixing", "Testing", "Fixed"]
    evidence: str = Field(default="", max_length=5000)
    build_version: str = Field(default="", max_length=100)


@app.post("/api/tickets/{tid}/transition")
def transition(tid: int, payload: Transition, user=Depends(auth.staff)):
    from . import browser_jobs

    with auth.project_write(user, ('staff', 'admin')) as con:
        t = get_ticket(con, tid, payload.version)
        pair = (t["status"], payload.status)
        if pair == ("New", "Confirmed"):
            evidence = payload.evidence.strip()
            if not evidence:
                raise HTTPException(422, "Confirmation evidence is required.")
            data = {"evidence": evidence, "source": "manual"}
            if repair_evidence := codex_reviews.current_repair_evidence(con, t):
                data["repair_evidence"] = repair_evidence
            con.execute("UPDATE tickets SET evidence=?,status='Confirmed' WHERE id=?", (evidence, tid))
            db.event(con, tid, user["id"], "Manually confirmed with evidence", "confirmation", data)
        elif pair == ("Confirmed", "Fixing"):
            auto_fixes.start_fixing(con, tid, user["id"])
            return ticket_json(con, tid)
        elif pair == ("Fixing", "Testing"):
            if auto_fixes.pending(con, tid, t["version"]):
                raise HTTPException(409, "Wait for Auto-fix to finish or turn it off before moving to Testing.")
            repair = repair_results.latest_result(con, tid)
            requested_build = payload.build_version.strip()
            candidate = auto_fixes.repair_candidate(con, tid, repair, requested_build)
            reported_build = repair["data"].get("build_version") if repair else None
            build_version = requested_build or reported_build or ""
            con.execute("UPDATE tickets SET status='Testing',retest_result=NULL,build_version=NULL WHERE id=?", (tid,))
            test_data = {"build_version": build_version}
            if candidate:
                test_data["auto_fix_id"] = candidate["id"]
            db.event(con, tid, user["id"], "Started testing", "testing_started", test_data)
        elif pair in (("Confirmed", "New"), ("Fixing", "New"), ("Fixing", "Confirmed"), ("Testing", "Fixing")):
            con.execute("UPDATE tickets SET status=?,evidence=?,retest_result=NULL,build_version=NULL WHERE id=?",
                        (payload.status, t["evidence"] if payload.status != "New" else "", tid))
            db.event(con, tid, user["id"], f"{t['status']} → {payload.status}", "status_returned",
                     {"from_status": t["status"], "to_status": payload.status})
        elif pair == ("Fixed", "Fixing"):
            con.execute("UPDATE tickets SET status='Fixing',retest_result=NULL,build_version=NULL WHERE id=?", (tid,))
            db.event(con, tid, user["id"], "Reopened · prior pass retained in history", "reopened")
        else:
            raise HTTPException(409, "Invalid transition. Fixed requires a passed verification record.")
        db.bump(con, tid)
        if pair == ("New", "Confirmed"):
            auto_fixes.start_fixing(con, tid, user["id"], automatic=True)
        if payload.status == "Fixing":
            auto_fixes.queue_fixing(con, tid)
        if payload.status == "New":
            if not codex_reviews.enqueue(con, tid, restart=True):
                browser_jobs.enqueue_auto(con, tid, version=t["version"] + 1)
        if pair == ("Fixing", "Testing") and codex_reviews.settings(con, db.project_id())["testing_enabled"]:
            # Keep the status change even if the browser queue is unavailable.
            con.execute("SAVEPOINT automatic_testing")
            try:
                browser_jobs.enqueue_testing(con, tid, user, build_version=requested_build)
            except HTTPException as error:
                if error.status_code not in (409, 422, 429, 503):
                    raise
                con.execute("ROLLBACK TO automatic_testing")
                reason = str(error.detail)
                db.event(con, tid, user["id"], "Automatic test could not start: " + reason, "browser_queue",
                         {"reason": reason, "build_version": build_version})
            finally:
                con.execute("RELEASE automatic_testing")
        return ticket_json(con, tid)


class Verification(Versioned):
    outcome: Literal["Passed", "Failed"]
    evidence: str = Field(min_length=1, max_length=5000)
    build_version: str = Field(min_length=1, max_length=100, validation_alias=AliasChoices("build_version", "fix_version"))


@app.post("/api/tickets/{tid}/verify")
def verify(tid: int, payload: Verification, user=Depends(auth.staff)):
    if not payload.evidence.strip() or not payload.build_version.strip():
        raise HTTPException(422, "Verification evidence and build version are required.")
    with auth.project_write(user, ('staff', 'admin')) as con:
        t = get_ticket(con, tid, payload.version)
        if t["status"] != "Testing":
            raise HTTPException(409, "Verification requires a Testing ticket.")
        status = "Fixed" if payload.outcome == "Passed" else "Testing"
        build_version = payload.build_version.strip()
        candidate = auto_fixes.verification_target(con, tid)
        if candidate and build_version != candidate["build_version"]:
            raise HTTPException(409, "Record the exact repair build shown on this ticket.")
        if candidate and payload.outcome == "Passed":
            auto_fixes.validate_build(con, candidate)
        con.execute("UPDATE tickets SET status=?,retest_result=?,build_version=? WHERE id=?",
                    (status, payload.outcome, build_version, tid))
        event_data = {"outcome": payload.outcome, "evidence": payload.evidence.strip(),
                      "build_version": build_version, "source": "manual", "stage": "Testing"}
        repair_id = repair_results.matching_event_id(con, tid, build_version)
        if repair_id is not None:
            event_data["repair_result_id"] = repair_id
        db.event(con, tid, user["id"], "Manual verification " + payload.outcome.lower(), "verification", event_data)
        db.bump(con, tid)
        return ticket_json(con, tid)


class Assignment(Versioned):
    user_id: Optional[int] = None


@app.post("/api/tickets/{tid}/assign")
def assign(tid: int, payload: Assignment, user=Depends(auth.staff)):
    with auth.project_write(user, ('staff', 'admin')) as con:
        get_ticket(con, tid, payload.version)
        owner = con.execute("SELECT name FROM users WHERE id=?", (payload.user_id,)).fetchone() if auth.role_for(con,payload.user_id,db.project_id()) in ("staff","admin") else None
        if payload.user_id is not None and not owner:
            raise HTTPException(422, "Owner must be a team member.")
        con.execute("UPDATE tickets SET owner_id=? WHERE id=?", (payload.user_id, tid))
        db.event(con, tid, user["id"], "Assigned to " + (owner["name"] if owner else "unassigned"), "assigned")
        db.bump(con, tid)
        return ticket_json(con, tid)


class Comment(Versioned):
    message: str = Field(min_length=1, max_length=5000)


@app.post("/api/tickets/{tid}/comment")
def comment(tid: int, payload: Comment, user=Depends(auth.staff)):
    if not payload.message.strip():
        raise HTTPException(422, "Comment cannot be blank.")
    with auth.project_write(user, ('staff', 'admin')) as con:
        get_ticket(con, tid, payload.version)
        db.event(con, tid, user["id"], payload.message.strip(), "comment")
        db.bump(con, tid)
        return ticket_json(con, tid)


@app.put("/api/project")
def update_project(payload: projects.ProjectFields, user=Depends(auth.admin)):
    with auth.project_write(user, ('admin',)) as con:
        projects.save_fields(con,db.project_id(),payload)
        return project_json(con)


class RoleChange(BaseModel):
    role: Literal["customer", "staff", "admin"]


@app.patch("/api/users/{uid}")
def change_role(uid: int, payload: RoleChange, user=Depends(auth.admin)):
    with auth.project_write(user, ('admin',)) as con:
        pid = db.project_id()
        target = con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not target or auth.role_for(con,uid,pid) is None:
            raise HTTPException(404, "Project member not found.")
        if target["role"] == "admin":
            if payload.role != "admin":
                raise HTTPException(409, "Workspace administrator roles cannot be changed from a project.")
        else:
            projects.change_membership(con,pid,uid,payload.role,user["id"])
            con.execute("UPDATE project SET version=version+1 WHERE id=?", (pid,))
        return {**auth.public_user(target), "role": payload.role}


app.include_router(projects.router)
app.include_router(report_intake.router)
app.include_router(report_delivery.router)
app.include_router(source_context.router)
app.include_router(cross_project.router)
app.include_router(codex_reviews.router)
app.include_router(mcp_connection.router)


from . import jobs
app.include_router(jobs.router)
FRONTEND = db.ROOT / "frontend"


@app.get("/api/embed-config")
def embed_config():
    with db.reading() as con:
        p = project_json(con)
        return {"name": p["name"], "allowed_origins": p["allowed_origins"]}


@app.get("/demo")
def demo_page():
    return FileResponse(FRONTEND / "demo.html")


from . import browser_jobs, browser_config
app.include_router(browser_jobs.router)
app.include_router(browser_config.router)

app.mount("/", StaticFiles(directory=FRONTEND, html=True), name="frontend")
