"""The project's explicit choice of analysis engine, independent of saved API keys."""
from typing import Literal

Engine = Literal["codex", "claude", "api"]
CLI_LABELS = {"codex": "Codex", "claude": "Claude Code"}


def name(con, pid):
    row = con.execute("SELECT engine FROM project_ai_engine WHERE project_id=?", (pid,)).fetchone()
    return row[0] if row else "codex"


def using_cli(con, pid):
    return name(con, pid) in CLI_LABELS


def cli_label(engine):
    return CLI_LABELS[engine]


def cli_runner(engine):
    from . import claude_cli, codex_cli

    return {"codex": codex_cli, "claude": claude_cli}[engine]


def set_engine(con, pid, engine):
    con.execute("""INSERT INTO project_ai_engine(project_id,engine) VALUES(?,?)
                   ON CONFLICT(project_id) DO UPDATE SET engine=excluded.engine""", (pid, engine))
