import contextlib
from contextvars import ContextVar
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


_project_id = ContextVar("qa_project_id", default=1)


def project_id():
    return _project_id.get()


@contextlib.contextmanager
def project_scope(pid):
    token = _project_id.set(pid)
    try:
        yield
    finally:
        _project_id.reset(token)


def data_dir():
    path = Path(os.environ.get("QA_DATA_DIR", str(ROOT / "data"))).resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def now():
    return datetime.now(timezone.utc).isoformat()


def connect():
    con = sqlite3.connect(data_dir() / "qa-pilot.sqlite3", timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=15000")
    return con


@contextlib.contextmanager
def transaction():
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()


@contextlib.contextmanager
def reading():
    con = connect()
    try:
        yield con
    finally:
        con.close()


def migrate():
    with reading() as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript("""
        CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY AUTOINCREMENT,email TEXT NOT NULL UNIQUE,name TEXT NOT NULL,
          password_hash TEXT NOT NULL,role TEXT NOT NULL CHECK(role IN ('customer','staff','admin')),
          created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions(
          token_hash TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          expires_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS project(
          id INTEGER PRIMARY KEY CHECK(id=1),name TEXT NOT NULL,website TEXT NOT NULL DEFAULT '',
          rules TEXT NOT NULL DEFAULT '[]',allowed_origins TEXT NOT NULL DEFAULT '[]',version INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS project_ai_engine(
          project_id INTEGER PRIMARY KEY REFERENCES project(id),
          engine TEXT NOT NULL CHECK(engine IN ('codex','api')));
        CREATE TABLE IF NOT EXISTS tickets(
          id INTEGER PRIMARY KEY AUTOINCREMENT,title TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'New',
          owner_id INTEGER REFERENCES users(id),evidence TEXT NOT NULL DEFAULT '',retest_result TEXT,
          build_version TEXT,version INTEGER NOT NULL DEFAULT 1,archived INTEGER NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS feedback(
          id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL REFERENCES users(id),
          ticket_id INTEGER NOT NULL REFERENCES tickets(id),description TEXT NOT NULL,expected TEXT NOT NULL DEFAULT '',
          created_at TEXT NOT NULL,idempotency_key TEXT NOT NULL,payload_hash TEXT NOT NULL,
          page_url TEXT NOT NULL DEFAULT '',app_version TEXT NOT NULL DEFAULT '',
          UNIQUE(user_id,idempotency_key));
        CREATE TABLE IF NOT EXISTS photos(
          id INTEGER PRIMARY KEY AUTOINCREMENT,feedback_id INTEGER NOT NULL UNIQUE REFERENCES feedback(id),
          content BLOB NOT NULL,mime TEXT NOT NULL,filename TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events(
          id INTEGER PRIMARY KEY AUTOINCREMENT,ticket_id INTEGER NOT NULL REFERENCES tickets(id),
          actor_id INTEGER NOT NULL REFERENCES users(id),at TEXT NOT NULL,message TEXT NOT NULL,
          kind TEXT NOT NULL DEFAULT 'activity',data TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE IF NOT EXISTS feedback_reads(
          user_id INTEGER NOT NULL REFERENCES users(id),feedback_id INTEGER NOT NULL REFERENCES feedback(id),
          PRIMARY KEY(user_id,feedback_id));
        CREATE TABLE IF NOT EXISTS login_attempts(
          bucket TEXT PRIMARY KEY,count INTEGER NOT NULL,window_start REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS feedback_user_time ON feedback(user_id,created_at);
        CREATE INDEX IF NOT EXISTS events_ticket ON events(ticket_id,id);
        """)
        con.execute("INSERT OR IGNORE INTO project(id,name) VALUES(1,'My project')")
        con.execute("INSERT OR IGNORE INTO schema_migrations VALUES(1,?)", (now(),))
        con.commit()

    migrate_projects()
    with transaction() as con:
        if con.execute("SELECT 1 FROM schema_migrations WHERE version=11").fetchone():
            return
        con.execute("""CREATE TABLE project_ai_engine_new(
            project_id INTEGER PRIMARY KEY REFERENCES project(id),
            engine TEXT NOT NULL CHECK(engine IN ('codex','claude','api')))""")
        con.execute("INSERT INTO project_ai_engine_new SELECT project_id,engine FROM project_ai_engine")
        con.execute("DROP TABLE project_ai_engine")
        con.execute("ALTER TABLE project_ai_engine_new RENAME TO project_ai_engine")
        con.execute("INSERT INTO schema_migrations VALUES(11,?)", (now(),))


def migrate_projects():
    # Rebuild the legacy singleton and the two tables whose keys gain a project
    # dimension. Existing dependent tables keep their names and row references.
    with reading() as con:
        con.execute("PRAGMA foreign_keys=OFF")
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM schema_migrations WHERE version=10").fetchone():
            return
        con.execute("""CREATE TABLE project_multi(
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, website TEXT NOT NULL DEFAULT '',
            rules TEXT NOT NULL DEFAULT '[]', allowed_origins TEXT NOT NULL DEFAULT '[]',
            version INTEGER NOT NULL DEFAULT 1, subject TEXT NOT NULL DEFAULT '',
            archived INTEGER NOT NULL DEFAULT 0)""")
        con.execute("""INSERT INTO project_multi(id,name,website,rules,allowed_origins,version)
                       SELECT id,name,website,rules,allowed_origins,version FROM project""")
        con.execute("DROP TABLE project")
        con.execute("ALTER TABLE project_multi RENAME TO project")
        con.execute("ALTER TABLE tickets ADD COLUMN project_id INTEGER NOT NULL DEFAULT 1 REFERENCES project(id)")
        con.execute("CREATE INDEX tickets_by_project ON tickets(project_id,archived,updated_at)")
        con.execute("""CREATE TABLE feedback_multi(
            id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL REFERENCES users(id),
            ticket_id INTEGER NOT NULL REFERENCES tickets(id),description TEXT NOT NULL,expected TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,idempotency_key TEXT NOT NULL,payload_hash TEXT NOT NULL,
            page_url TEXT NOT NULL DEFAULT '',app_version TEXT NOT NULL DEFAULT '',
            project_id INTEGER NOT NULL DEFAULT 1 REFERENCES project(id),UNIQUE(project_id,user_id,idempotency_key))""")
        con.execute("""INSERT INTO feedback_multi(id,user_id,ticket_id,description,expected,created_at,idempotency_key,payload_hash,page_url,app_version)
            SELECT id,user_id,ticket_id,description,expected,created_at,idempotency_key,payload_hash,page_url,app_version FROM feedback""")
        con.execute("DROP TABLE feedback")
        con.execute("ALTER TABLE feedback_multi RENAME TO feedback")
        con.execute("CREATE INDEX feedback_user_time ON feedback(project_id,user_id,created_at)")
        con.execute("""CREATE TABLE project_members(project_id INTEGER REFERENCES project(id),user_id INTEGER REFERENCES users(id),
            role TEXT NOT NULL CHECK(role IN ('customer','staff','admin')),PRIMARY KEY(project_id,user_id))""")
        con.execute("INSERT INTO project_members SELECT 1,id,role FROM users WHERE role!='admin'")
        con.execute("""CREATE TRIGGER legacy_role_update AFTER UPDATE OF role ON users
            BEGIN UPDATE project_members SET role=NEW.role WHERE project_id=1 AND user_id=NEW.id; END""")
        con.execute("""CREATE TABLE project_favorites(project_id INTEGER REFERENCES project(id),
            user_id INTEGER REFERENCES users(id), PRIMARY KEY(project_id,user_id))""")
        if con.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("Cannot migrate projects: database contains inconsistent references.")
        con.execute("INSERT INTO schema_migrations VALUES(10,?)",(now(),))
        con.commit()


def event(con, ticket_id, actor_id, message, kind="activity", data=None):
    con.execute("INSERT INTO events(ticket_id,actor_id,at,message,kind,data) VALUES(?,?,?,?,?,?)",
                (ticket_id, actor_id, now(), message, kind, json.dumps(data or {})))


def bump(con, ticket_id):
    con.execute("UPDATE tickets SET version=version+1,updated_at=? WHERE id=?", (now(), ticket_id))
