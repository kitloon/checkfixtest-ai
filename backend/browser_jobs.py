"""Persistent browser runs, protected evidence, and revision-checked application."""
import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field

from . import ai_activity, ai_engine, auth, codex_cli, codex_reviews, db, jobs, repair_results

router = APIRouter(prefix="/api")
_stop = threading.Event()
_worker = None
_lock = threading.Lock()
DEMO_VERSIONS = {"buggy": "demo-buggy-v1", "fixed": "demo-fixed-v2"}
REPLAYABLE_EVIDENCE = """r.status='succeeded' AND r.stale=0
    AND json_type(r.plan_json)='object' AND r.plan_json<>'{}'"""
REPLAYABLE_RUN = f"{REPLAYABLE_EVIDENCE} AND r.applied=1"
REPRODUCTION_BASELINE = f"r.mode='reproduce' AND r.outcome='reproduced' AND {REPLAYABLE_EVIDENCE}"
MISSING_TEST_ACCOUNT = "Add a test account from this ticket before running the browser check."


def init_schema(con):
    from . import browser_config, source_context
    source_context.init_schema(con)
    browser_config.init_schema(con)
    codex_reviews.init_schema(con)
    browser_config.migrate_singleton(con, "demo_settings", """
        id INTEGER PRIMARY KEY REFERENCES project(id), mode TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 1""")
    con.executescript("""
    INSERT OR IGNORE INTO demo_settings VALUES(1,'buggy',1);
    CREATE TABLE IF NOT EXISTS browser_runs(
      id INTEGER PRIMARY KEY AUTOINCREMENT,ticket_id INTEGER NOT NULL REFERENCES tickets(id),
      actor_id INTEGER NOT NULL REFERENCES users(id),ticket_version INTEGER NOT NULL,
      project_version INTEGER NOT NULL,environment_version INTEGER NOT NULL,
      mode TEXT NOT NULL,status TEXT NOT NULL,build_version TEXT NOT NULL DEFAULT '',
      input_json TEXT NOT NULL,plan_json TEXT,outcome TEXT,summary TEXT,error TEXT,
      steps_json TEXT NOT NULL DEFAULT '[]',model_used INTEGER NOT NULL DEFAULT 0,
      applied INTEGER NOT NULL DEFAULT 0,stale INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL,started_at TEXT,finished_at TEXT);
    CREATE UNIQUE INDEX IF NOT EXISTS browser_one_active ON browser_runs(ticket_id) WHERE status IN ('queued','running');
    CREATE TABLE IF NOT EXISTS browser_screenshots(
      id INTEGER PRIMARY KEY AUTOINCREMENT,run_id INTEGER NOT NULL REFERENCES browser_runs(id),name TEXT NOT NULL,content BLOB NOT NULL);
    """)
    ai_activity.init_progress(con, "browser_runs")
    columns = {row[1] for row in con.execute("PRAGMA table_info(browser_runs)")}
    if "approval_origin" not in columns:
        con.execute("ALTER TABLE browser_runs ADD COLUMN approval_origin TEXT NOT NULL DEFAULT ''")
    if "approval_decision" not in columns:
        con.execute("ALTER TABLE browser_runs ADD COLUMN approval_decision TEXT NOT NULL DEFAULT ''")
    if "approval_retry_id" not in columns:
        con.execute("ALTER TABLE browser_runs ADD COLUMN approval_retry_id INTEGER REFERENCES browser_runs(id)")
    if "http_errors_json" not in columns:
        con.execute("ALTER TABLE browser_runs ADD COLUMN http_errors_json TEXT NOT NULL DEFAULT '[]'")
    if "visible_alerts_json" not in columns:
        con.execute("ALTER TABLE browser_runs ADD COLUMN visible_alerts_json TEXT NOT NULL DEFAULT '[]'")
    if "page_search_json" not in columns:
        con.execute("ALTER TABLE browser_runs ADD COLUMN page_search_json TEXT NOT NULL DEFAULT '{}'")
    if "source_context_json" not in columns:
        con.execute("ALTER TABLE browser_runs ADD COLUMN source_context_json TEXT NOT NULL DEFAULT '{}'")
    if "submit_attempted" not in columns:
        con.execute("ALTER TABLE browser_runs ADD COLUMN submit_attempted INTEGER")


def browser_site(con, settings, reported_pages=()):
    from . import project_browser
    pid = db.project_id()
    automation = codex_reviews.settings(con, pid)
    codex_enabled = automation["enabled"] or automation["testing_enabled"]
    url, source = project_browser.project_address(con, pid, settings, reported_pages)
    enabled = settings["enabled"] if settings["configured"] else bool(source)
    if source or settings["configured"]:
        return url, source, enabled or codex_enabled
    value = os.getenv("QA_BROWSER_TARGET_URL", "").strip()
    if pid == 1 and os.getenv("QA_BROWSER_ENABLED") == "1":
        try:
            from .browser_runner import validated_target
            validated_target(value)
            return value, "demo", True
        except Exception:
            pass
    return "", "", codex_enabled


def target_url(con=None, reported_pages=()):
    from . import browser_config
    if con is None:
        with db.reading() as connection:
            return target_url(connection, reported_pages)
    url, _, enabled = browser_site(con, browser_config.public_settings(con), reported_pages)
    return url if enabled else None


def runtime_ready():
    try:
        # Check install without launching a browser or creating a nested event loop.
        from playwright._impl._driver import compute_driver_executable
        driver, _ = compute_driver_executable()
        import subprocess
        probe = subprocess.run([str(driver), str(Path(driver).parent / "package" / "cli.js"), "install", "--dry-run", "chromium"],
                               capture_output=True, text=True, timeout=5)
        locations = [Path(line.split(":", 1)[1].strip()) for line in probe.stdout.splitlines() if line.strip().startswith("Install location:")]
        return probe.returncode == 0 and bool(locations) and all(path.exists() for path in locations)
    except Exception:
        return False


_runtime = None
def configuration(con=None, *, resolve_site=True):
    global _runtime
    from . import browser_config, local_mock_workflow
    if _runtime is None:
        _runtime = runtime_ready()
    if con is None:
        with db.reading() as connection:
            return configuration(connection, resolve_site=resolve_site)
    engine = ai_engine.name(con, db.project_id())
    if engine in ai_engine.CLI_LABELS:
        model = ai_engine.cli_label(engine)
        try:
            ai_engine.cli_runner(engine).cli_path()
            model_available = True
        except codex_cli.CodexError:
            model_available = False
    else:
        model_config = jobs.configuration()
        model = model_config[2] if model_config else ""
        model_available = bool(model_config)
    settings = browser_config.public_settings(con)
    url, source, enabled = browser_site(con, settings) if resolve_site else ("", "", False)
    local_origin = local_mock_workflow.loopback_origin(os.getenv('QA_LOCAL_MOCK_WORKFLOW_ORIGIN', ''))
    local_api = local_mock_workflow.loopback_origin(os.getenv('QA_LOCAL_MOCK_WORKFLOW_API', ''))
    return {"enabled": enabled, "target_url": url, "target_source": source, "ai_configured": model_available, "runtime_ready": _runtime,
            "engine": engine, "model": model, "generic": source != "demo", "goal_testing": True,
            "local_workflow_available": bool(settings["allow_writes"] and local_origin and local_api
                                             and (not url or local_mock_workflow.loopback_origin(url) == local_origin)),
            "auto_reproduce": settings.get("auto_reproduce", False), "version": settings["version"]}


def unavailable_model(cfg):
    if cfg["engine"] in ai_engine.CLI_LABELS:
        return f'{ai_engine.cli_label(cfg["engine"])} CLI was not found on the QA Pilot server.'
    return "Configure the selected API provider in Project setup before starting a browser check."


def demo_config(con):
    row = con.execute("SELECT * FROM demo_settings WHERE id=?", (db.project_id(),)).fetchone()
    if not row:
        return {"mode": "buggy", "version": DEMO_VERSIONS["buggy"], "revision": 1}
    return {"mode": row["mode"], "version": DEMO_VERSIONS[row["mode"]], "revision": row["version"]}


@router.get("/demo-config")
def public_demo_config():
    with db.reading() as con:
        return demo_config(con)


class DemoMode(BaseModel):
    mode: Literal["buggy", "fixed"]


@router.post("/demo-mode")
def set_demo_mode(payload: DemoMode, user=Depends(auth.admin)):
    with db.transaction() as con:
        from .browser_config import active_runs
        if active_runs(con, db.project_id()):
            raise HTTPException(409, "Wait for the active browser run before changing demo behavior.")
        con.execute("""INSERT INTO demo_settings(id,mode,version) VALUES(?,?,2)
            ON CONFLICT(id) DO UPDATE SET mode=excluded.mode,version=version+1""", (db.project_id(), payload.mode))
        return demo_config(con)


def serialize(con, row):
    r = dict(row)
    snapshot = json.loads(row["input_json"])
    r["has_activity"] = row["progress_history"] != "[]"
    for key in ("input_json", "plan_json", "steps_json", "progress_history"):
        r.pop(key, None)
    r["phase"] = "preparing" if snapshot.get("prepare_project") else "browser"
    r["setup_required"] = bool(snapshot.get("setup_required"))
    r["test_page_required"] = bool(not snapshot.get("e2e_goal") and row["mode"] == "retest" and
        (snapshot.get("test_page_required") or (r["setup_required"] and (row["error"] or "").startswith((
            "No standard web startup", "No standard development web script", "No test website", "More than one project website")))))
    r["steps"] = json.loads(row["steps_json"])
    r["http_errors"] = json.loads(r.pop("http_errors_json"))
    r["visible_alerts"] = json.loads(r.pop("visible_alerts_json"))
    r["page_search"] = json.loads(r.pop("page_search_json"))
    r["source_context"] = json.loads(r.pop("source_context_json"))
    r["screenshots"] = [{"name": s["name"], "url": "/api/browser-screenshots/"+str(s["id"])+"?project_id="+str(db.project_id())} for s in
        con.execute("SELECT id,name FROM browser_screenshots WHERE run_id=? ORDER BY id", (row["id"],))]
    for k in ("model_used", "applied", "stale"):
        r[k] = bool(r[k])
    return r


def inbox_runs(con, pid):
    rows = con.execute("""
        SELECT r.id, r.ticket_id, r.mode, r.status, r.outcome, r.summary, r.error, r.model_used,
               r.stale, r.created_at, r.finished_at, r.approval_origin, r.approval_decision,
               r.http_errors_json, r.visible_alerts_json, r.source_context_json, r.page_search_json,
               json_array_length(r.steps_json) AS step_count,
               json_extract(r.steps_json,'$[#-1].observation_complete') AS observation_complete,
               (SELECT s.id FROM browser_screenshots s WHERE s.run_id=r.id AND s.name='result.png'
                ORDER BY s.id DESC LIMIT 1) AS result_screenshot_id,
               (SELECT item.value FROM json_each(r.steps_json) AS item
                WHERE item.type='object' AND json_extract(item.value,'$.action')='inspect_link'
                ORDER BY item.key DESC LIMIT 1) AS link_check_json
        FROM browser_runs r JOIN (
            SELECT max(r.id) AS id
            FROM browser_runs r JOIN tickets t ON t.id = r.ticket_id
            WHERE t.project_id = ? AND t.archived = 0
            GROUP BY r.ticket_id
        ) latest ON latest.id = r.id
    """, (pid,))
    results = {}
    for row in rows:
        run = dict(row)
        run["http_errors"] = json.loads(run.pop("http_errors_json"))
        run["visible_alerts"] = json.loads(run.pop("visible_alerts_json"))
        run["page_search"] = json.loads(run.pop("page_search_json"))
        run["source_context"] = json.loads(run.pop("source_context_json"))
        screenshot_id = run.pop("result_screenshot_id")
        if screenshot_id is not None:
            run["result_screenshot_url"] = f"/api/browser-screenshots/{screenshot_id}?project_id={pid}"
        link_check = run.pop("link_check_json")
        if link_check:
            run["link_check"] = json.loads(link_check)
        results[run["ticket_id"]] = run
    return results


def reports(con, tid):
    return [dict(r) for r in con.execute("SELECT id,description,expected FROM feedback WHERE ticket_id=? ORDER BY id", (tid,))]


def same_site(page, target):
    from . import browser_config
    try:
        return browser_config.origin(page) == browser_config.origin(target)
    except HTTPException:
        return False


def reproduction_start(target, reported_pages, control_origin):
    from . import browser_config

    site = browser_config.origin(target)
    control = browser_config.origin(control_origin)
    site_parts, control_parts = urlsplit(site), urlsplit(control)
    local_aliases = {"localhost", "127.0.0.1", "::1"}
    same_local_server = (site_parts.hostname in local_aliases and control_parts.hostname in local_aliases
                         and site_parts.scheme == control_parts.scheme and site_parts.port == control_parts.port)
    if site == control or same_local_server:
        # The bundled demo and local fixtures live below the QA Pilot server root.
        return target
    for page in reported_pages:
        try:
            page = browser_config.validate_url(page)
        except HTTPException:
            continue
        if browser_config.origin(page) != control:
            return page
    return site + "/"


class RunRequest(BaseModel):
    version: int = Field(ge=1)
    mode: Literal["reproduce", "retest"]
    build_version: str = Field(default="", max_length=100)
    e2e_goal: str = Field(default="", max_length=3000)
    test_page_url: str = Field(default="", max_length=2000)
    goal_test: bool = False


class WebsiteApproval(BaseModel):
    decision: Literal["always", "once", "deny"]


@router.get("/tickets/{tid}/browser-runs")
def list_runs(tid: int, user=Depends(auth.staff)):
    with db.reading() as con:
        if not con.execute("SELECT 1 FROM tickets WHERE id=? AND project_id=? AND archived=0", (tid,db.project_id())).fetchone():
            raise HTTPException(404, "Ticket not found.")
        return [dict(row) for row in con.execute("""
            SELECT id, mode, status, outcome, build_version, created_at
            FROM browser_runs WHERE ticket_id=? ORDER BY id DESC
        """, (tid,))]


def require_browser(cfg):
    if cfg["target_source"] == "folder_ambiguous":
        raise HTTPException(503, "Multiple web apps are running from this folder. Include the affected page URL in the report or run only the app to be tested.")
    if not cfg["enabled"] or not cfg["target_url"]:
        raise HTTPException(503, "Set the Test website URL in Project setup. Start the web app from the selected source folder if it runs locally.")
    if not cfg["runtime_ready"]:
        raise HTTPException(503, "Install Playwright Chromium on the QA Pilot server and retry the check.")


def saved_reproduction(con, tid):
    return con.execute(f"""SELECT r.* FROM browser_runs r WHERE r.ticket_id=? AND {REPRODUCTION_BASELINE}
        ORDER BY r.id DESC LIMIT 1""", (tid,)).fetchone()


def reproduction_ticket_ids(con, pid):
    return [row[0] for row in con.execute(f"""
        SELECT DISTINCT r.ticket_id FROM browser_runs r JOIN tickets t ON t.id=r.ticket_id
        WHERE t.project_id=? AND t.archived=0 AND {REPRODUCTION_BASELINE}
    """, (pid,))]


def replay_overrides(original, current, target_source):
    from . import browser_config

    target_matches = original["target_url"] == current["target_url"]
    # Older snapshots stored the entry page as the target.
    if not target_matches and target_source in ("folder", "project") and "source_folder" not in original:
        target_matches = same_site(original["target_url"], current["target_url"])
    if not target_matches or original["feedback"] != current["feedback"] or original["rules"] != current["rules"]:
        return None
    if original.get("linked_login_revision") != current.get("linked_login_revision"):
        return None
    if current.get("linked_login_revision") and original.get("linked_test_project") != current.get("linked_test_project"):
        return None
    original_settings = original.get("browser_settings")
    settings = current.get("browser_settings")
    if bool(original_settings) != bool(settings):
        return None
    if not settings:
        return {}
    comparable_fields = ("auth_mode", "login_url", "username_selector", "password_selector", "submit_selector",
                         "login_success_text", "allow_writes", "credential_revision", "max_steps")
    if (any(original_settings.get(key) != settings.get(key) for key in comparable_fields)
            or not set(original_settings.get("allowed_origins", [])).issubset(settings.get("allowed_origins", []))):
        return None
    if "source_folder" in original and original["source_folder"] != current["source_folder"]:
        return None
    start_url = original.get("start_url") or original["target_url"]
    if target_source == "explicit" and start_url != current["target_url"]:
        return None
    follow_public_links = bool(original.get("follow_public_links"))
    if follow_public_links and not same_site(start_url, current["target_url"]):
        return None
    if original.get("test_data_action"):
        if not (follow_public_links and settings["allow_writes"] and target_source in ("folder", "saved")
                and (not original.get("guided_browser") or settings["isolated_test_origin"] == browser_config.origin(current["target_url"]))):
            return None
    overrides = {"start_url": start_url, "follow_public_links": follow_public_links}
    for key in ("codex_browser_reason", "guided_browser", "requested_test_submit", "test_data_action"):
        if key in original:
            overrides[key] = original[key]
    return overrides


@dataclass(frozen=True)
class TestEnvironment:
    project_id: int
    folder: str
    website: str
    source: str


def linked_test_folders(con, tid, actor):
    from . import cross_project

    pid = db.project_id()
    if not codex_reviews.automation_owner(con, pid, testing=True):
        return {}
    return {linked: item["root"] for linked, item in cross_project.approved_roots(con, pid, cross_project.review(con, tid)).items()
            if linked > 0 and codex_reviews.startup_folder(con, linked, testing=True) == item["root"]
            and auth.role_for(con, actor, linked) in ("admin", "staff")}


def test_environment(con, tid, actor, pages):
    from . import browser_config, project_browser

    pid = db.project_id()
    root = codex_reviews.startup_folder(con, pid, testing=True)
    website, source, _ = browser_site(con, browser_config.public_settings(con), pages)
    primary = TestEnvironment(pid, root, website, source)
    if website or source == "folder_ambiguous":
        return primary
    linked = [TestEnvironment(linked_id, folder, *project_browser.folder_address(folder, linked_id, pages))
              for linked_id, folder in linked_test_folders(con, tid, actor).items()]
    if len(linked) == 1:
        return linked[0]
    matching = [env for env in linked if env.website and any(same_site(page, env.website) for page in pages)]
    if len(matching) == 1:
        return matching[0]
    if linked:
        return TestEnvironment(pid, "", "", "folder_ambiguous")
    return primary


def current_run_target(con, run, snapshot):
    from . import project_browser

    if snapshot.get("auto_fix_id"):
        from . import project_launch

        if not repair_build_current(con, run, snapshot):
            return None
        return project_launch.isolated_ready_site(snapshot["source_folder"], -snapshot["auto_fix_id"])
    if snapshot.get("provided_test_page"):
        return snapshot["target_url"] if auth.role_for(con, run["actor_id"], db.project_id()) == "admin" else None
    pages = snapshot.get("reported_pages", [])
    linked = snapshot.get("linked_test_project")
    if linked:
        root = linked_test_folders(con, run["ticket_id"], run["actor_id"]).get(linked)
        return project_browser.folder_address(root, linked, pages)[0] if root == snapshot["source_folder"] else None
    return target_url(con, pages)


def repair_build_current(con, run, snapshot):
    from . import auto_fixes, auto_repair_runner, browser_config

    pid = db.project_id()
    target = auto_fixes.verification_target(con, run["ticket_id"])
    if (not target or target["worktree"] != snapshot["source_folder"]
            or (target.get("target_project_id") or pid) != snapshot.get("repair_target_project_id", pid)):
        return False
    linked = snapshot.get("repair_target_project_id")
    if linked and linked != pid and (
            auth.role_for(con, run["actor_id"], linked) not in ("staff", "admin")
            or browser_config.public_settings(con, linked)["version"] != snapshot.get("linked_repair_browser_revision")):
        return False
    if not auto_fixes.verification_is_current(con, run["ticket_id"], snapshot["auto_fix_id"], run["build_version"]):
        return False
    try:
        return auto_repair_runner.build_version(snapshot["source_folder"]) == run["build_version"]
    except (auto_repair_runner.RepairFailure, OSError, ValueError):
        return False


def linked_login_settings(con, linked_project, actor, website):
    """Use a linked project's test login only on that project's approved browser origin."""
    from . import browser_config, project_browser

    if auth.role_for(con, actor, linked_project) != "admin":
        return None
    owner = browser_config.config_owner(con, linked_project)
    if not owner or auth.role_for(con, owner, linked_project) != "admin":
        return None
    settings = browser_config.public_settings(con, linked_project)
    if not (settings["configured"] and settings["enabled"] and settings["auth_mode"] == "form"
            and settings["has_credentials"]):
        return None
    login_url = project_browser.normalize_local_url(website, settings["login_url"])
    if not same_site(login_url, website):
        return None
    return {**settings, "login_url": login_url}


def linked_login_is_current(con, run, snapshot):
    if "linked_login_revision" not in snapshot:
        return True
    settings = linked_login_settings(con, snapshot["linked_test_project"], run["actor_id"], snapshot["target_url"])
    return bool(settings and settings["version"] == snapshot["linked_login_revision"]
                and settings["login_url"] == snapshot["browser_settings"]["login_url"])


def workflow_is_current(con, run, snapshot):
    if not snapshot.get("isolated_workflow"):
        return True
    from . import browser_config, local_mock_workflow

    return (auth.role_for(con, run["actor_id"], db.project_id()) == "admin"
            and browser_config.public_settings(con)["allow_writes"]
            and local_mock_workflow.configuration(snapshot["target_url"]) == snapshot["workflow_api"])


def auto_check_is_enabled(con, run, snapshot):
    if not (snapshot.get("ai_auto_check") or snapshot.get("goal_test")):
        return True
    flag = "testing_enabled" if run["mode"] == "retest" else "enabled"
    return codex_reviews.settings(con, db.project_id())[flag]


def mark_workflow_submission(run, snapshot):
    """Recheck authorization and persist the attempt before forwarding a write."""
    with db.transaction() as con:
        row = con.execute("SELECT status FROM browser_runs WHERE id=?", (run["id"],)).fetchone()
        if (_stop.is_set() or not row or row["status"] != "running" or not run_is_current(con, run, generic=True)
                or not auto_check_is_enabled(con, run, snapshot)
                or current_run_target(con, run, snapshot) != snapshot["target_url"]
                or not linked_login_is_current(con, run, snapshot) or not workflow_is_current(con, run, snapshot)):
            return False
        con.execute("UPDATE browser_runs SET submit_attempted=1 WHERE id=?", (run["id"],))
        return True


def enqueue_testing(con, tid, user, build_version=""):
    """Schedule the first check in the same transaction as entry into Testing."""
    ticket = con.execute("SELECT version FROM tickets WHERE id=? AND project_id=? AND archived=0",
                         (tid, db.project_id())).fetchone()
    if ticket is None:
        raise HTTPException(404, "Ticket not found.")
    return _enqueue(con, tid, RunRequest(version=ticket["version"], mode="retest", build_version=build_version,
                                         goal_test=True), user)


@router.post("/tickets/{tid}/browser-runs", status_code=202)
def enqueue(tid: int, payload: RunRequest, user=Depends(auth.staff)):
    with db.transaction() as con:
        return _enqueue(con, tid, payload, user)


def _enqueue(con, tid, payload, user, temporary_origins=(), *, codex_request="", test_data_action=False,
             guided_browser=False, staff_answers=(), requested_test_submit=None, project_ready=False, prepared=None,
             auto_check=False):
    from . import auto_fixes, browser_config
    e2e_goal = payload.e2e_goal.strip()
    if payload.goal_test and (payload.mode != "retest" or e2e_goal):
        raise HTTPException(422, "A ticket goal test requires a Testing ticket.")
    role = auth.role_for(con, user["id"], db.project_id())
    repair = auto_fixes.verification_target(con, tid) if payload.mode == "retest" else None
    repair_project = (repair.get("target_project_id") or db.project_id()) if repair else None
    linked_repair = repair_project is not None and repair_project != db.project_id()
    if repair:
        if (payload.test_page_url.strip() or e2e_goal or temporary_origins
                or payload.build_version.strip() not in ("", repair["build_version"])):
            raise HTTPException(409, "This ticket must test the exact code in its repair worktree.")
        if not auto_fixes.verification_is_current(con, tid, repair["id"], repair["build_version"]):
            raise HTTPException(409, "The repair build or its automation authorization changed.")
        if linked_repair and auth.role_for(con, user["id"], repair_project) not in ("staff", "admin"):
            raise HTTPException(409, "Access to the linked project is required to test its repair worktree.")
    if auto_check or payload.goal_test or repair:
        testing = payload.mode == "retest"
        flag = "testing_enabled" if testing else "enabled"
        if not codex_reviews.settings(con, db.project_id())[flag]:
            stage = "Testing" if testing else "New"
            raise HTTPException(409, f"Enable “Auto-check in {stage}” under Project setup → AI connection.")
    provided_page = payload.test_page_url.strip()
    if provided_page:
        if role != "admin":
            raise HTTPException(403, "A project administrator must provide a test page.")
        if payload.mode != "retest" or e2e_goal:
            raise HTTPException(422, "A supplied page can be used for a standard retest.")
        provided_page = browser_config.validate_url(provided_page)
        control = browser_config.origin(os.getenv("QA_PUBLIC_ORIGIN", "http://127.0.0.1:" + os.getenv("PORT", "8377")))
        page_site = browser_config.origin(provided_page)
        if page_site == control or (urlsplit(page_site).hostname in {"localhost", "127.0.0.1", "::1"}
                and urlsplit(control).hostname in {"localhost", "127.0.0.1", "::1"}
                and urlsplit(page_site).port == urlsplit(control).port):
            raise HTTPException(422, "Enter the website being tested instead of the QA Pilot address.")
    if e2e_goal and payload.mode != "retest":
        raise HTTPException(422, "An end-to-end workflow requires a Testing ticket.")
    if e2e_goal and role != "admin":
        raise HTTPException(403, "A project administrator must start a simulated end-to-end workflow.")
    cfg = configuration(con, resolve_site=False) if linked_repair else configuration(con)
    pages = [r["page_url"] for r in con.execute(
        "SELECT page_url FROM feedback WHERE ticket_id=? AND project_id=? AND page_url<>'' ORDER BY id", (tid, db.project_id()))]
    settings = browser_config.public_settings(con)
    linked_repair_settings = browser_config.public_settings(con, repair_project) if linked_repair else None
    project_allows_writes = settings["allow_writes"]
    if e2e_goal and not project_allows_writes:
        raise HTTPException(422, "Enable changes to test data before starting a simulated end-to-end workflow.")
    if cfg["target_source"] in ("folder", "folder_ambiguous") and pages:
        cfg["target_url"], cfg["target_source"], cfg["enabled"] = browser_site(con, settings, pages)
    preparation_id, environment = prepared or (None, None)
    if repair:
        if prepared and (not environment or environment.folder != repair["worktree"]
                         or environment.project_id != repair_project):
            raise HTTPException(409, "The prepared test website is not from this repair worktree.")
        if environment:
            original_targets = (linked_repair_settings["test_website_url"], linked_repair_settings["target_url"],
                                environment.website) if linked_repair else (cfg["target_url"],)
            target = urlsplit(environment.website)
            pages = [urlunsplit(urlsplit(page)._replace(scheme=target.scheme, netloc=target.netloc))
                     for page in pages if any(original and same_site(page, original) for original in original_targets)]
        cfg.update(target_url=environment.website if environment else "", target_source="repair_worktree",
                   enabled=True, generic=True)
    elif environment:
        cfg.update(target_url=environment.website, target_source=environment.source, enabled=True)
    if provided_page:
        cfg.update(target_url=provided_page, target_source="provided_page", enabled=True, generic=True)
    goal_test = bool((payload.goal_test or repair) and cfg["generic"])
    folder_to_start = codex_reviews.startup_folder(con, db.project_id(), testing=True) if payload.mode == "retest" and not repair else ""
    defer_startup = (payload.mode == "retest" and cfg["generic"] and not prepared and
                     (repair is not None or (cfg["target_source"] not in ("explicit", "provided_page") and
                                 (not cfg["target_url"] or codex_reviews.needs_startup(folder_to_start, cfg["target_url"])))))
    if not defer_startup:
        require_browser(cfg)
    if payload.mode == "reproduce" and not codex_request and not cfg["ai_configured"]:
        raise HTTPException(503, unavailable_model(cfg))
    if (not linked_repair and not defer_startup and settings["auth_mode"] == "form" and not settings["has_credentials"]
            and (not provided_page or same_site(settings["login_url"], provided_page))):
        raise HTTPException(422 if payload.mode == "retest" else 503, MISSING_TEST_ACCOUNT)
    t = con.execute("SELECT * FROM tickets WHERE id=? AND project_id=? AND archived=0", (tid,db.project_id())).fetchone()
    if not t:
        raise HTTPException(404, "Ticket not found.")
    generic = cfg["generic"]
    demo = demo_config(con)
    build_version = repair["build_version"] if repair else payload.build_version.strip()
    if payload.mode == "retest" and not build_version:
        prior_repair = repair_results.latest_result(con, tid)
        reported_build = prior_repair["data"].get("build_version") if prior_repair else None
        entry = con.execute("""SELECT id,json_extract(data,'$.build_version') AS build_version FROM events
            WHERE ticket_id=? AND kind='testing_started' ORDER BY id DESC LIMIT 1""", (tid,)).fetchone()
        entry_build = entry["build_version"] if entry and (not prior_repair or entry["id"] > prior_repair["id"]) else None
        build_version = (entry_build or reported_build or t["build_version"] or "Current test build") if generic else demo["version"]
    if t["version"] != payload.version:
        raise HTTPException(409, "This ticket changed. Refresh and try again.")
    active = con.execute("SELECT * FROM browser_runs WHERE ticket_id=? AND status IN ('queued','running')", (tid,)).fetchone()
    if repair and not prepared and active and active["ticket_version"] != t["version"] and active["status"] == "queued":
        con.execute("""UPDATE browser_runs SET status='failed',error=?,finished_at=?,stale=1 WHERE id=?""",
                    ("The ticket advanced to the repair build before this check started.", db.now(), active["id"]))
        active = None
    if prepared and (not active or active["id"] != preparation_id or active["status"] != "running"):
        raise HTTPException(409, "The queued test changed while its environment was being prepared.")
    if active and active["id"] != preparation_id:
        active_input = json.loads(active["input_json"])
        if codex_request and not active_input.get("codex_browser_reason"):
            raise HTTPException(409, "A different browser check is already active for this ticket.")
        if (active["ticket_version"] != t["version"] or active["mode"] != payload.mode
                or active["build_version"] != build_version or active_input.get("e2e_goal", "") != e2e_goal
                or active_input.get("auto_fix_id") != (repair["id"] if repair else None)
                or bool(active_input.get("goal_test")) != goal_test
                or (active_input.get("target_url", "") if active_input.get("provided_test_page") else "") != provided_page):
            raise HTTPException(409, "Another browser task is already active for this ticket.")
        return serialize(con, active)
    required = "New" if payload.mode == "reproduce" else "Testing"
    if t["status"] != required:
        raise HTTPException(409, "This browser task requires a " + required + " ticket.")
    if not prepared and con.execute("SELECT count(*) FROM browser_runs WHERE status IN ('queued','running')").fetchone()[0] >= 25:
        raise HTTPException(429, "Browser queue is full. Try again after an active check finishes.")
    if role not in ("staff", "admin"):
        raise HTTPException(403, "Team access required.")
    if e2e_goal or goal_test:
        if not generic:
            raise HTTPException(422, "Choose the configured local mock project for this end-to-end workflow.")
        if not cfg["ai_configured"]:
            raise HTTPException(503, unavailable_model(cfg))
        uncertain = con.execute("""SELECT 1 FROM browser_runs WHERE ticket_id=? AND submit_attempted=1
            AND json_extract(input_json,'$.isolated_workflow')=1 AND COALESCE(outcome,'')<>'passed'
            AND status IN ('failed','succeeded') LIMIT 1""", (tid,)).fetchone()
        if uncertain and e2e_goal:
            raise HTTPException(409, "An earlier end-to-end run sent a test request. Verify that attempt before starting another.")
    project = con.execute("SELECT rules,version FROM project WHERE id=?", (db.project_id(),)).fetchone()
    data = {"target_url": cfg["target_url"], "feedback": reports(con, tid), "rules": json.loads(project["rules"]),
            "demo_version": demo["version"], "build_version": build_version or demo["version"]}
    if defer_startup:
        data = {"prepare_project": True, "reported_pages": pages, "temporary_origins": list(temporary_origins)}
        if e2e_goal:
            data["e2e_goal"] = e2e_goal
        if goal_test:
            data["goal_test"] = True
    elif generic:
        from . import project_browser, source_context
        folder = repair["worktree"] if repair else source_context.linked_folder(con, db.project_id())
        linked_project = environment.project_id if environment and environment.project_id != db.project_id() else None
        if linked_project:
            folder = environment.folder
        if linked_repair:
            settings = {**linked_repair_settings, "allow_writes": False, "isolated_test_origin": "",
                        "has_alternate_credentials": False}
        settings = {**settings, "target_url": cfg["target_url"], "enabled": True}
        linked_login = None
        if linked_repair and settings["auth_mode"] == "form":
            linked_login = linked_login_settings(con, repair_project, user["id"], cfg["target_url"])
            if not linked_login:
                raise HTTPException(422, "Use the linked project's test account configured for the repair worktree's website.")
            settings["login_url"] = linked_login["login_url"]
        elif linked_repair:
            settings.update(login_url="", has_credentials=False)
        elif linked_project and payload.mode == "retest" and settings["auth_mode"] == "none" and not settings["has_credentials"]:
            linked_login = linked_login_settings(con, linked_project, user["id"], cfg["target_url"])
            if linked_login:
                settings.update({key: linked_login[key] for key in (
                    "auth_mode", "has_credentials", "credential_revision", "login_url", "username_selector",
                    "password_selector", "submit_selector", "login_success_text",
                )})
                settings["allow_writes"] = False
        if repair or (cfg["target_source"] == "folder" and (guided_browser or codex_request or payload.mode == "retest")):
            settings["login_url"] = project_browser.normalize_local_url(cfg["target_url"], settings["login_url"])
        project_origin = browser_config.origin(cfg["target_url"])
        follow_public_links = bool(not repair and not provided_page and (codex_request or payload.mode == "retest")
                                  and codex_reviews.automation_owner(con, db.project_id(), testing=payload.mode == "retest"))
        if repair and settings["auth_mode"] == "form" and not same_site(settings["login_url"], cfg["target_url"]):
            raise HTTPException(422, "Use a test account set up for the repair worktree's website.")
        if provided_page:
            settings.update(allow_writes=False, isolated_test_origin="")
            if settings["auth_mode"] == "form" and not same_site(settings["login_url"], provided_page):
                settings.update(auth_mode="none", login_url="", has_credentials=False)
        if folder or follow_public_links or provided_page:
            settings["allowed_origins"] = [project_origin]
        else:
            settings["allowed_origins"] = list(dict.fromkeys([project_origin, *settings["allowed_origins"]]))
        data = {"target_url": cfg["target_url"], "feedback": reports(con, tid), "rules": json.loads(project["rules"]),
                "browser_settings": settings, "source_folder": folder, "follow_public_links": follow_public_links,
                "build_version": build_version,
                "reported_pages": pages,
                "model": cfg["model"], "control_origin": os.getenv("QA_PUBLIC_ORIGIN", "http://127.0.0.1:" + os.getenv("PORT", "8377"))}
        if provided_page:
            data["provided_test_page"] = True
        if linked_project:
            data["linked_test_project"] = linked_project
        if linked_login:
            data["linked_login_revision"] = linked_login["version"]
        if payload.mode == "retest":
            data["testing_workflow"] = True
        if project_ready:
            data["local_services_ready"] = True
        if payload.mode == "reproduce" or not codex_request:
            if codex_request:
                site = browser_config.origin(data["target_url"])
                if not follow_public_links and settings["auth_mode"] == "form" and browser_config.origin(settings["login_url"] or data["target_url"]) != site:
                    raise HTTPException(422, "The configured sign-in is hosted outside this test website.")
                for url in data["reported_pages"]:
                    if not follow_public_links and browser_config.origin(url) != site:
                        raise HTTPException(422, "The reported page is outside this project's test website.")
                data["codex_browser_reason"] = codex_request
                data["test_data_action"] = bool(test_data_action and follow_public_links and settings["allow_writes"]
                                                and cfg["target_source"] in ("folder", "saved")
                                                and (not guided_browser or settings["isolated_test_origin"] == site))
                if guided_browser:
                    data["guided_browser"] = True
                    data["requested_test_submit"] = test_data_action if requested_test_submit is None else requested_test_submit
                    if staff_answers:
                        data["staff_answers"] = staff_answers
            pages = data["reported_pages"]
            if follow_public_links:
                # Begin on the project's own site. Other destinations must be reached via the page.
                pages = [page for page in pages if same_site(page, data["target_url"])]
            if (cfg["target_source"] in ("explicit", "provided_page") or (not pages and cfg["target_source"] == "project")
                    or (payload.mode == "retest" and project_ready and not pages)):
                data["start_url"] = data["target_url"]
            else:
                data["start_url"] = reproduction_start(data["target_url"], pages, data["control_origin"])
        if temporary_origins:
            data["temporary_origins"] = list(temporary_origins)
        can_use_mock = (goal_test and not uncertain and role == "admin" and project_allows_writes and folder
                        and follow_public_links and settings["auth_mode"] == "form" and settings["has_credentials"]
                        and same_site(settings["login_url"], data["target_url"]))
        if e2e_goal or can_use_mock:
            from . import local_mock_workflow

            workflow_api = local_mock_workflow.configuration(data["target_url"])
            if e2e_goal and (not workflow_api or not folder or not follow_public_links):
                raise HTTPException(422, "This workflow requires an authorized project folder and its verified local mock environment.")
            if e2e_goal and (settings["auth_mode"] != "form" or not settings["has_credentials"]
                             or not same_site(settings["login_url"], data["target_url"])):
                raise HTTPException(422, MISSING_TEST_ACCOUNT)
            if workflow_api:
                settings.update(allow_writes=True, isolated_test_origin=project_origin, max_steps=60, timeout_seconds=540)
                data.update(isolated_workflow=True, workflow_api=workflow_api, requires_mock_payment=True, test_data_action=True)
                data.pop("temporary_origins", None)
        if e2e_goal:
            data.update(e2e_goal=e2e_goal, codex_browser_reason=e2e_goal, guided_browser=True, requested_test_submit=True)
        if goal_test:
            goal = "\n\n".join("\n".join(filter(None, (report["description"], report["expected"]))) for report in data["feedback"])
            data.update(goal_test=True, codex_browser_reason=goal or t["title"], guided_browser=True)
            if not data.get("isolated_workflow"):
                settings.update(allow_writes=False, max_steps=60, timeout_seconds=540)
    plan = None
    if payload.mode == "retest" and not defer_startup and not (e2e_goal or goal_test):
        if not generic and build_version != demo["version"]:
            raise HTTPException(422, "Use the current demo build: " + demo["version"])
        previous_acceptance = con.execute(f"""SELECT r.* FROM browser_runs r
            WHERE r.ticket_id=? AND r.mode='retest' AND r.outcome='reproduced' AND {REPLAYABLE_RUN}
            AND json_extract(r.input_json,'$.fresh_acceptance')=1 ORDER BY r.id DESC LIMIT 1""", (tid,)).fetchone()
        read_only_settings = {**settings, "allow_writes": False}
        for baseline in (() if provided_page else (saved_reproduction(con, tid), previous_acceptance)):
            if baseline is None:
                continue
            original = json.loads(baseline["input_json"])
            fresh_acceptance = bool(original.get("fresh_acceptance"))
            replay_data = {**data, "browser_settings": read_only_settings} if generic and fresh_acceptance else data
            overrides = replay_overrides(original, replay_data, cfg["target_source"])
            if overrides is None:
                continue
            plan = baseline["plan_json"]
            data = {**replay_data, **overrides}
            if fresh_acceptance:
                data["fresh_acceptance"] = True
            break
        if plan is None:
            if not cfg["ai_configured"]:
                raise HTTPException(503, unavailable_model(cfg))
            data["fresh_acceptance"] = True
            if generic:
                data["browser_settings"] = read_only_settings
    if repair:
        data.update(auto_fix_id=repair["id"], source_folder=repair["worktree"])
        if linked_repair:
            data.update(repair_target_project_id=repair_project,
                        linked_repair_browser_revision=linked_repair_settings["version"])
    if auto_check or payload.goal_test or repair:
        data["ai_auto_check"] = True
    if prepared:
        con.execute("UPDATE browser_runs SET input_json=?,plan_json=? WHERE id=?", (json.dumps(data), plan, preparation_id))
        return dict(con.execute("SELECT r.*,t.project_id FROM browser_runs r JOIN tickets t ON t.id=r.ticket_id WHERE r.id=?", (preparation_id,)).fetchone())
    rid = con.execute("""INSERT INTO browser_runs(ticket_id,actor_id,ticket_version,project_version,environment_version,mode,status,build_version,input_json,plan_json,created_at)
        VALUES(?,?,?,?,?,?,'queued',?,?,?,?)""", (tid,user["id"],t["version"],project["version"],settings["version"] if generic else demo["revision"],payload.mode,
        build_version,json.dumps(data),plan,db.now())).lastrowid
    if not codex_request and payload.mode == "reproduce":
        codex_reviews.enqueue(con, tid, rid)
    return serialize(con, con.execute("SELECT * FROM browser_runs WHERE id=?", (rid,)).fetchone())


@router.post("/browser-runs/{rid}/website-approval")
def decide_website_approval(rid: int, payload: WebsiteApproval, user=Depends(auth.admin)):
    from . import browser_config

    with auth.project_write(user, ("admin",)) as con:
        pid = db.project_id()
        run = con.execute("""SELECT r.*, t.version AS current_ticket_version, p.version AS current_project_version
            FROM browser_runs r JOIN tickets t ON t.id=r.ticket_id JOIN project p ON p.id=t.project_id
            WHERE r.id=? AND p.id=? AND p.archived=0 AND t.archived=0""", (rid, pid)).fetchone()
        if not run or not run["approval_origin"]:
            raise HTTPException(404, "Website approval request not found.")
        if run["approval_decision"]:
            if run["approval_decision"] == payload.decision:
                return {"retry_id": run["approval_retry_id"]}
            raise HTTPException(409, "This website request was already answered.")
        if (run["status"] != "succeeded" or run["outcome"] != "inconclusive" or run["stale"]
                or run["ticket_version"] != run["current_ticket_version"]
                or run["project_version"] != run["current_project_version"]
                or run["environment_version"] != browser_config.settings_revision(con)
                or con.execute("SELECT 1 FROM browser_runs WHERE ticket_id=? AND id>? LIMIT 1",
                               (run["ticket_id"], rid)).fetchone()):
            raise HTTPException(409, "This request is from an earlier test. Start a new test to approve the current website.")
        retry_id = None
        if payload.decision != "deny":
            site = browser_config.validate_url(run["approval_origin"], origin_only=True)
            snapshot = json.loads(run["input_json"])
            temporary = snapshot.get("temporary_origins", [])
            if payload.decision == "always":
                browser_config.add_allowed_origin(con, pid, site)
            else:
                temporary = list(dict.fromkeys([*temporary, site]))
            request = RunRequest(version=run["ticket_version"], mode=run["mode"], build_version=run["build_version"])
            retry_id = _enqueue(con, run["ticket_id"], request, user, temporary_origins=temporary,
                                auto_check=bool(snapshot.get("ai_auto_check") or snapshot.get("goal_test")))["id"]
        con.execute("UPDATE browser_runs SET approval_decision=?,approval_retry_id=? WHERE id=?",
                    (payload.decision, retry_id, rid))
        return {"retry_id": retry_id}


@router.get("/browser-runs/{rid}")
def get_run(rid: int, user=Depends(auth.staff)):
    with db.reading() as con:
        row = con.execute("SELECT r.* FROM browser_runs r JOIN tickets t ON t.id=r.ticket_id WHERE r.id=? AND t.project_id=?", (rid, db.project_id())).fetchone()
        if not row:
            raise HTTPException(404, "Browser run not found.")
        return serialize(con, row)


@router.get("/browser-screenshots/{sid}")
def screenshot(sid: int, user=Depends(auth.staff)):
    with db.reading() as con:
        row = con.execute("""SELECT s.content FROM browser_screenshots s JOIN browser_runs r ON r.id=s.run_id
            JOIN tickets t ON t.id=r.ticket_id WHERE s.id=? AND t.project_id=?""", (sid, db.project_id())).fetchone()
        if not row:
            raise HTTPException(404, "Screenshot not found.")
        return Response(row["content"], media_type="image/png")


def claim_next():
    with db.transaction() as con:
        row = con.execute("SELECT r.*,t.project_id FROM browser_runs r JOIN tickets t ON r.ticket_id=t.id WHERE r.status='queued' ORDER BY r.id LIMIT 1").fetchone()
        if row:
            con.execute("UPDATE browser_runs SET status='running',started_at=? WHERE id=?", (db.now(),row["id"]))
            return dict(row)


def _report_repair_browser_outcome(con, run, snapshot, *, outcome, summary, can_retry):
    if run["mode"] == "retest" and snapshot.get("auto_fix_id"):
        from . import auto_fixes

        auto_fixes.finish_browser_verification(con, run, outcome=outcome, summary=summary, can_retry=can_retry)


def _read_only_browser_recovery(run, snapshot, *, submit_attempted=None, pending_approval=False):
    return not (pending_approval or run["approval_origin"] or run["submit_attempted"] == 1 or submit_attempted == 1
                or snapshot.get("test_data_action") or snapshot.get("isolated_workflow")
                or snapshot.get("browser_settings", {}).get("allow_writes"))


def _current_repair_browser_recovery(con, run, snapshot):
    """Check a failed startup or interrupted run without requiring a still-running site."""
    return (snapshot.get("auto_fix_id") and _read_only_browser_recovery(run, snapshot)
            and auto_check_is_enabled(con, run, snapshot) and run_is_current(con, run, generic=True)
            and repair_build_current(con, run, snapshot))


def finish(run, result=None, error=None, stale_error=False, setup_required=False, test_page_required=False):
    with db.transaction() as con:
        current = con.execute("SELECT * FROM browser_runs WHERE id=?", (run["id"],)).fetchone()
        if not current or current["status"] != "running":
            return
        saved = json.loads(current["input_json"])
        if not error and not auto_check_is_enabled(con, run, saved):
            error = "Auto-check was turned off before this run finished."
        if error:
            con.execute("UPDATE browser_runs SET status='failed',error=?,finished_at=?,stale=? WHERE id=?", (error,db.now(),stale_error,run["id"]))
            if setup_required:
                con.execute("UPDATE browser_runs SET input_json=json_set(input_json,'$.setup_required',json('true')) WHERE id=?", (run["id"],))
            if test_page_required:
                con.execute("UPDATE browser_runs SET input_json=json_set(input_json,'$.test_page_required',json('true')) WHERE id=?", (run["id"],))
            _report_repair_browser_outcome(con, run, saved, outcome="inconclusive", summary=error,
                                           can_retry=not (stale_error or _stop.is_set()) and bool(
                                               _current_repair_browser_recovery(con, current, saved)))
            return
        t = con.execute("SELECT * FROM tickets WHERE id=? AND project_id=?", (run["ticket_id"],db.project_id())).fetchone()
        p = con.execute("SELECT version FROM project WHERE id=? AND archived=0", (db.project_id(),)).fetchone()
        actor_role = auth.role_for(con, run["actor_id"], db.project_id())
        from . import browser_config
        environment_version = browser_config.public_settings(con)["version"] if saved.get("browser_settings") else demo_config(con)["revision"]
        stale = bool(not t or t["archived"] or t["version"] != run["ticket_version"] or not p or p["version"] != run["project_version"] or
                     environment_version != run["environment_version"] or current_run_target(con, run, saved) != saved["target_url"] or
                     actor_role not in ("staff","admin") or not linked_login_is_current(con, run, saved)
                     or not workflow_is_current(con, run, saved))
        # Browser evidence, not the model's assertion, determines transitions.
        outcome = result["outcome"]
        if not stale and outcome == "inconclusive" and result.get("setup_required"):
            con.execute("UPDATE browser_runs SET input_json=json_set(input_json,'$.setup_required',json('true')) WHERE id=?", (run["id"],))
        plan = result.get("plan")
        if saved.get("local_services_ready"):
            result["steps"] = [{"action": "local_services_ready", "description": "Local project services were ready.",
                                "completed": True}, *result.get("steps", [])]
        kind = None
        summary = result["summary"][:4000]
        if stale and saved.get("auto_fix_id"):
            outcome = "inconclusive"
            summary = "The repair build or its test environment changed during verification."
        if (not stale and run["mode"] == "reproduce" and outcome == "reproduced" and t["status"] == "New"
                and codex_reviews.settings(con, db.project_id())["auto_confirm_enabled"]):
            con.execute("UPDATE tickets SET status='Confirmed',evidence=? WHERE id=?", (summary, t["id"]))
            kind = "confirmation"
        elif not stale and run["mode"] == "retest" and t["status"] == "Testing" and outcome in ("passed","reproduced"):
            passed = outcome == "passed"
            con.execute("UPDATE tickets SET status=?,retest_result=?,build_version=? WHERE id=?",
                        ("Fixed" if passed else "Testing", "Passed" if passed else "Failed", run["build_version"],t["id"]))
            kind = "verification"
        if kind:
            event_data = {"source":"browser","run_id":run["id"],"evidence":summary,
                          "outcome":"Passed" if outcome=="passed" else "Failed","build_version":run["build_version"]}
            if kind == "verification":
                event_data["stage"] = "Testing"
                if saved.get("auto_fix_id"):
                    event_data["auto_fix_id"] = saved["auto_fix_id"]
                else:
                    repair_id = repair_results.matching_event_id(con, t["id"], run["build_version"])
                    if repair_id is not None:
                        event_data["repair_result_id"] = repair_id
            db.event(con,t["id"],run["actor_id"],"Browser " + run["mode"] + " · " + outcome,kind,event_data)
            db.bump(con,t["id"])
            if kind == "confirmation":
                from . import auto_fixes

                auto_fixes.start_fixing(con, t["id"], run["actor_id"], automatic=True)
        for shot in result.get("screenshots",[])[:10]:
            if len(shot["bytes"]) <= 5*1024*1024:
                con.execute("INSERT INTO browser_screenshots(run_id,name,content) VALUES(?,?,?)", (run["id"],shot["name"][:100],shot["bytes"]))
        approval = result.get("approval_origin") or ""
        if approval and outcome == "inconclusive" and not stale:
            try:
                approval = browser_config.validate_url(approval, origin_only=True)
            except HTTPException:
                approval = ""
        else:
            approval = ""
        con.execute("""UPDATE browser_runs SET status='succeeded',outcome=?,summary=?,plan_json=?,steps_json=?,model_used=?,applied=?,stale=?,
                    submit_attempted=CASE WHEN submit_attempted=1 THEN 1 ELSE ? END,
                    finished_at=?,approval_origin=?,http_errors_json=?,visible_alerts_json=?,source_context_json=?,page_search_json=? WHERE id=?""",
                    (outcome,summary,json.dumps(plan),json.dumps(result.get("steps",[])),bool(result.get("model_used")),bool(kind),stale,
                     result.get("submit_attempted"),db.now(),approval,json.dumps(result.get("http_errors",[])),json.dumps(result.get("visible_alerts",[])),
                     json.dumps(result.get("source_context",{})),json.dumps(result.get("page_search",{})),run["id"]))
        repair_outcome = {"passed": "passed", "reproduced": "failed"}.get(outcome, "inconclusive") if kind == "verification" else "inconclusive"
        _report_repair_browser_outcome(con, run, saved, outcome=repair_outcome, summary=summary,
                                       can_retry=repair_outcome != "passed" and not (stale or _stop.is_set()) and _read_only_browser_recovery(
                                           current, saved, submit_attempted=result.get("submit_attempted"),
                                           pending_approval=bool(result.get("approval_origin"))))


def redact_runtime(value, credentials):
    """Last persistence boundary: never keep configured login literals in run text."""
    if isinstance(value, str):
        for secret in sorted((v for v in credentials.values() if v),key=len,reverse=True):
            value = value.replace(secret, "[REDACTED]")
        return value
    if isinstance(value, dict):
        return {key:redact_runtime(item,credentials) for key,item in value.items()}
    if isinstance(value, list):
        return [redact_runtime(item,credentials) for item in value]
    return value


def run_job(run):
    with db.project_scope(run["project_id"]):
        _run_job(run)


def run_is_current(con, run, generic):
    from . import browser_config

    actor_role = auth.role_for(con, run["actor_id"], db.project_id())
    ticket = con.execute("SELECT version,archived FROM tickets WHERE id=? AND project_id=?", (run["ticket_id"], db.project_id())).fetchone()
    project = con.execute("SELECT version FROM project WHERE id=? AND archived=0", (db.project_id(),)).fetchone()
    environment = browser_config.public_settings(con)["version"] if generic else demo_config(con)["revision"]
    return (actor_role in ("staff", "admin") and ticket and not ticket["archived"] and ticket["version"] == run["ticket_version"]
            and project and project["version"] == run["project_version"] and environment == run["environment_version"])


def prepare_repair_testing(run, pending):
    from . import project_launch

    worktree = pending["source_folder"]
    launch_id = -pending["auto_fix_id"]
    deadline = time.monotonic() + 90
    while True:
        with db.reading() as con:
            current = run_is_current(con, run, generic=True) and repair_build_current(con, run, pending)
        if not current:
            finish(run, error="The repair worktree or its authorization changed before testing.", stale_error=True)
            return None
        launch = project_launch.ensure_started(worktree, launch_id, isolated=True)
        if launch.phase == "blocked":
            finish(run, error="The repair worktree could not start: " + launch.note)
            return None
        if launch.phase == "ready":
            break
        if time.monotonic() >= deadline or _stop.wait(1):
            finish(run, error="The repair worktree website did not finish starting.")
            return None
    website = project_launch.isolated_ready_site(worktree, launch_id)
    if not website:
        finish(run, error="The test website could not be verified as running from the repair worktree.")
        return None
    environment = TestEnvironment(pending.get("repair_target_project_id", db.project_id()), worktree, website, "repair_worktree")
    try:
        with db.transaction() as con:
            if not run_is_current(con, run, generic=True) or not repair_build_current(con, run, pending):
                raise HTTPException(409, "The ticket, worktree, or test settings changed before testing.")
            request = RunRequest(version=run["ticket_version"], mode="retest", build_version=run["build_version"],
                                 goal_test=True)
            return _enqueue(con, run["ticket_id"], request, {"id": run["actor_id"]},
                            prepared=(run["id"], environment), project_ready=True)
    except HTTPException as error:
        finish(run, error=str(error.detail), stale_error=error.status_code == 409)
        return None


def prepare_testing(run, pending):
    from . import project_launch

    if pending.get("auto_fix_id"):
        return prepare_repair_testing(run, pending)
    tid, actor = run["ticket_id"], run["actor_id"]
    pages = pending["reported_pages"]

    def reuse_provided_page():
        if pending.get("e2e_goal"):
            return None
        with db.transaction() as con:
            if not run_is_current(con, run, generic=True) or auth.role_for(con, actor, db.project_id()) != "admin":
                return None
            previous = con.execute("""SELECT json_extract(input_json,'$.target_url') FROM browser_runs
                WHERE ticket_id=? AND actor_id=? AND project_version=? AND environment_version=?
                AND id<? AND json_extract(input_json,'$.provided_test_page')=1 ORDER BY id DESC LIMIT 1""",
                (tid, actor, run["project_version"], run["environment_version"], run["id"])).fetchone()
            if not previous:
                return None
            request = RunRequest(version=run["ticket_version"], mode="retest", build_version=run["build_version"],
                                 test_page_url=previous[0], goal_test=bool(pending.get("goal_test")))
            return _enqueue(con, tid, request, {"id": actor}, prepared=(run["id"], None))

    def missing_page(error):
        try:
            resumed = reuse_provided_page()
        except HTTPException as failure:
            finish(run, error=str(failure.detail), stale_error=failure.status_code == 409)
            return None
        if resumed:
            return resumed
        finish(run, error=error, setup_required=True, test_page_required=True)
        return None

    with db.reading() as con:
        if not run_is_current(con, run, generic=True):
            finish(run, error="Ticket or team access changed before testing could start.", stale_error=True)
            return None
        environment = test_environment(con, tid, actor, pages)
        if not configuration(con)["runtime_ready"]:
            finish(run, error="Install Playwright Chromium on the QA Pilot server and retry the check.")
            return None
    if environment.source == "folder_ambiguous":
        return missing_page("More than one project website could match this issue. Provide the page to test.")
    deadline = time.monotonic() + 90
    continuing = False
    while True:
        launch = codex_reviews.startup_step(environment.folder, environment.project_id, environment.website, continuing=continuing)
        with db.reading() as con:
            owner_root = codex_reviews.startup_folder(con, environment.project_id, testing=True)
            if environment.project_id == db.project_id():
                allowed = not environment.folder or owner_root == environment.folder
            else:
                allowed = linked_test_folders(con, tid, actor).get(environment.project_id) == environment.folder
            current = run_is_current(con, run, generic=True)
        if not allowed or not current:
            if launch and owner_root != environment.folder:
                project_launch.stop_project(environment.project_id)
            finish(run, error="Project or ticket access changed while preparing the test.", stale_error=True)
            return None
        if launch is None or launch.phase != "starting":
            break
        continuing = True
        if time.monotonic() >= deadline or _stop.wait(1):
            finish(run, error="The local project did not finish starting. Check its development service and retry.", setup_required=True)
            return None
    if launch and launch.phase == "blocked":
        if not environment.website:
            return missing_page(launch.note)
        finish(run, error=launch.note, setup_required=True)
        return None
    if launch and launch.site_url and environment.source != "explicit":
        environment = TestEnvironment(environment.project_id, environment.folder, launch.site_url, "folder")
    if not environment.website:
        return missing_page("No test website could be found for this issue. Provide the page to test.")
    try:
        with db.transaction() as con:
            if not run_is_current(con, run, generic=True):
                raise HTTPException(409, "Ticket or team access changed before testing could start.")
            request = RunRequest(version=run["ticket_version"], mode="retest", build_version=run["build_version"],
                                 e2e_goal=pending.get("e2e_goal", ""), goal_test=bool(pending.get("goal_test")))
            return _enqueue(con, tid, request, {"id": actor}, pending["temporary_origins"],
                            prepared=(run["id"], environment), project_ready=bool(launch or environment.source == "folder"))
    except HTTPException as error:
        finish(run, error=str(error.detail), stale_error=error.status_code == 409, setup_required=error.status_code == 422)
        return None


def _run_job(run):
    from .browser_runner import execute_run, RunnerFailure
    from . import browser_config, project_launch, source_context
    credentials = {}
    alternate = {}
    repair_id = None
    try:
        payload = json.loads(run["input_json"])
        repair_id = payload.get("auto_fix_id")
        with db.reading() as con:
            enabled = auto_check_is_enabled(con, run, payload)
        if not enabled:
            finish(run,error="AI auto-check was turned off before this test started.")
            return
        if payload.get("prepare_project"):
            if not run["plan_json"]:
                with db.transaction() as con:
                    detail = ai_activity.browser_check_detail(run["mode"], preparing=True)
                    ai_activity.record_progress(con, "browser_runs", "id", run["id"], detail)
            run = prepare_testing(run, payload)
            if not run:
                return
            payload = json.loads(run["input_json"])
        stored = json.loads(run["plan_json"]) if run["plan_json"] else None
        timeout = 75
        if payload.get("browser_settings"):
            with db.reading() as con:
                target = current_run_target(con, run, payload)
                current = (run_is_current(con, run, generic=True) and target == payload["target_url"]
                           and linked_login_is_current(con, run, payload) and workflow_is_current(con, run, payload))
                if current and "linked_login_revision" in payload:
                    credentials = browser_config.primary_credentials(con, payload["linked_test_project"])
                elif current and not ((repair_id or payload.get("provided_test_page"))
                                      and payload["browser_settings"]["auth_mode"] == "none"):
                    runtime = browser_config.runtime_settings(con)
                    credentials = runtime.get("credentials", {})
                    if not repair_id:
                        alternate = runtime.get("alternate_credentials") or {}
            if not current:
                finish(run,error="Browser configuration changed before execution. Start a new run.",stale_error=True)
                return
            payload["credentials"] = credentials
            if payload.get("guided_browser") and payload.get("codex_browser_reason") and all(
                    alternate.get(key) for key in ("username", "password")):
                payload["alternate_credentials"] = alternate
                credentials = {**credentials, **{f"alternate_{key}": value for key, value in alternate.items()}}
            # Credentials exist only in worker memory. No request snapshot or model payload receives them.
            timeout = int(payload["browser_settings"].get("timeout_seconds",120)) + 10
        with db.reading() as con:
            if not run_is_current(con, run, generic=bool(payload.get("browser_settings"))):
                finish(run,error="Ticket or team access changed before execution. Start a new run.",stale_error=True)
                return
            if ("source_folder" in payload and not repair_id and not payload.get("linked_test_project")
                    and payload["source_folder"] != source_context.linked_folder(con, db.project_id())):
                finish(run,error="Project folder changed before execution. Start a new check.",stale_error=True)
                return
        if payload.get("isolated_workflow"):
            payload["workflow_guard"] = lambda: mark_workflow_submission(run, payload)
            def save_progress(steps):
                with db.transaction() as con:
                    con.execute("UPDATE browser_runs SET steps_json=? WHERE id=? AND status='running'",
                                (json.dumps(redact_runtime(steps[-60:], credentials)), run["id"]))
                    if not stored:
                        detail = ai_activity.browser_check_detail(run["mode"], steps=min(len(steps), 60))
                        ai_activity.record_progress(con, "browser_runs", "id", run["id"], detail)
            payload["workflow_progress"] = save_progress
        if not stored:
            with db.transaction() as con:
                detail = ai_activity.browser_check_detail(run["mode"])
                ai_activity.record_progress(con, "browser_runs", "id", run["id"], detail)
        result = asyncio.run(asyncio.wait_for(execute_run(payload, stored_plan=stored), timeout=timeout))
        if result.get("outcome") != "passed" and not payload.get("codex_browser_reason"):
            try:
                with db.reading() as con:
                    source = source_context.settings(con, db.project_id())
                result["source_context"] = source_context.diagnose(source, payload, result)
            except (ValueError, OSError, RuntimeError):
                # A source lookup failure does not discard browser evidence.
                pass
        finish(run,result=redact_runtime(result,credentials))
    except RunnerFailure as error:
        finish(run,error=redact_runtime(str(error),credentials))
    except asyncio.TimeoutError:
        finish(run,error="Browser verification exceeded its time limit before completing the reported steps.")
    except Exception as error:
        logging.getLogger(__name__).warning("Browser run %s stopped (%s)", run["id"], type(error).__name__)
        finish(run,error="Browser verification stopped unexpectedly (" + type(error).__name__ + ").")
    finally:
        if repair_id:
            project_launch.stop_project(-repair_id)


def enqueue_codex_requested(con, tid, reason, *, test_data_action=False, guided_browser=False, staff_answers=(),
                            requested_test_submit=None, project_ready=False):
    """Queue a UI observation using the administrator who authorized automation."""
    from . import browser_config
    codex_owner = codex_reviews.automation_owner(con, db.project_id())
    actor_id = next((uid for uid in (codex_owner, browser_config.config_owner(con))
                     if uid and auth.role_for(con, uid, db.project_id()) == "admin"), None)
    if not actor_id:
        return None, "Save the AI review settings as a project administrator to authorize automatic browser checks."
    ticket = con.execute("SELECT version FROM tickets WHERE id=? AND project_id=? AND archived=0",
                         (tid, db.project_id())).fetchone()
    if not ticket:
        return None, "The ticket is unavailable in this project."
    request = RunRequest(version=ticket["version"], mode="reproduce")
    try:
        run = _enqueue(con, tid, request, {"id": actor_id},
                       codex_request=str(reason or "Check the reported UI.")[:500], test_data_action=test_data_action,
                       guided_browser=guided_browser, staff_answers=staff_answers, requested_test_submit=requested_test_submit,
                       project_ready=project_ready, auto_check=bool(codex_owner))
    except HTTPException as error:
        return None, str(error.detail)
    return run["id"], ""


def enqueue_auto(con, tid, *, version=1):
    """Called in the report transaction: an accepted report remains accepted if checking is unavailable."""
    from . import browser_config
    settings = browser_config.public_settings(con)
    if (not settings.get("configured") or not settings.get("enabled") or not settings.get("auto_reproduce")
            or not codex_reviews.settings(con, db.project_id())["enabled"]):
        return
    actor_id = browser_config.config_owner(con)
    if not actor_id or auth.role_for(con, actor_id, db.project_id()) != "admin":
        return
    cfg = configuration(con)
    if not cfg["runtime_ready"] or not cfg["ai_configured"]:
        db.event(con,tid,actor_id,"Automatic check unavailable: " + (unavailable_model(cfg) if not cfg["ai_configured"] else "Install Playwright Chromium on the server."),"browser_queue")
        return
    try:
        _enqueue(con,tid,RunRequest(version=version,mode="reproduce"),{"id": actor_id},auto_check=True)
    except HTTPException as error:
        db.event(con,tid,actor_id,"Automatic check was not queued: " + str(error.detail),"browser_queue")


def recover_interrupted():
    with db.transaction() as con:
        repair_runs = con.execute("""SELECT r.*,t.project_id FROM browser_runs r JOIN tickets t ON t.id=r.ticket_id
            WHERE r.status IN ('queued','running') AND r.mode='retest' AND json_extract(r.input_json,'$.auto_fix_id') IS NOT NULL""").fetchall()
        con.execute("UPDATE browser_runs SET status='failed',error=?,finished_at=? WHERE status IN ('queued','running')",
                    ("Server restarted. Start a new run to avoid replaying actions automatically.",db.now()))
        for run in repair_runs:
            with db.project_scope(run["project_id"]):
                saved = json.loads(run["input_json"])
                can_retry = bool(_current_repair_browser_recovery(con, run, saved))
                if can_retry:
                    con.execute("UPDATE browser_runs SET error=? WHERE id=?",
                                ("Server restarted before the read-only browser verification finished.", run["id"]))
                _report_repair_browser_outcome(con, dict(run), saved, outcome="inconclusive",
                                               summary="Server restarted before the browser verification finished.", can_retry=can_retry)


def worker_loop():
    while not _stop.is_set():
        try:
            row = claim_next()
            if row:
                run_job(row)
                continue
        except sqlite3.Error:
            pass
        _stop.wait(.5)


def start_worker():
    global _worker
    with _lock:
        if _worker and _worker.is_alive():
            return
        recover_interrupted()
        _stop.clear()
        _worker = threading.Thread(target=worker_loop,daemon=True,name="qa-browser-worker")
        _worker.start()


def stop_worker():
    _stop.set()
    if _worker:
        _worker.join(timeout=195)
