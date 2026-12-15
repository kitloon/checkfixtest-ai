"""Project-scoped QA Pilot tools over stateless MCP Streamable HTTP."""

import base64
import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from . import auth, browser_config, codex_reviews, db

router = APIRouter()
STAFF_ROLES = ("admin", "staff")
TOKEN_PATTERN = re.compile(r"qap_mcp_[A-Za-z0-9_-]{43}")
MAX_ID = 2**53 - 1
MAX_EVIDENCE = 5 * 1024 * 1024
MAX_PROMPT = 50_000
MAX_REQUEST_BYTES = 96 * 1024
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
MODERN_VERSION = "2026-07-28"
VERSIONS = (MODERN_VERSION, *LEGACY_VERSIONS)
SERVER_INFO = {"name": "qa-pilot", "title": "QA Pilot", "version": "1.0.0"}
CAPABILITIES = {"tools": {"listChanged": False}}
PROTOCOL_META = "io.modelcontextprotocol/protocolVersion"


def init_schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS mcp_connections(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        label TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
        allow_fix_result INTEGER NOT NULL DEFAULT 0 CHECK(allow_fix_result IN (0,1)))""")
    if "allow_fix_result" not in {row[1] for row in con.execute("PRAGMA table_info(mcp_connections)")}:
        con.execute("""ALTER TABLE mcp_connections ADD COLUMN
            allow_fix_result INTEGER NOT NULL DEFAULT 0 CHECK(allow_fix_result IN (0,1))""")
    con.execute("""CREATE INDEX IF NOT EXISTS mcp_connections_owner
        ON mcp_connections(project_id, user_id, expires_at)""")


class ConnectionInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    label: str = Field(min_length=1, max_length=80)
    allow_fix_result: bool = Field(default=False, strict=True)


class ConnectionPermission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allow_fix_result: bool = Field(strict=True)


def connection_items(con, user_id, role, connection_id=None, active_after=None):
    rows = con.execute("""SELECT c.id,c.label,c.created_at,c.expires_at,c.allow_fix_result,
            u.name AS owner_name,c.user_id=? AS is_owner
        FROM mcp_connections c JOIN users u ON u.id=c.user_id
        WHERE c.project_id=? AND c.expires_at>? AND (?='admin' OR c.user_id=?)
        AND (? IS NULL OR c.id=?) ORDER BY c.id DESC""",
        (user_id, db.project_id(), active_after or db.now(), role, user_id, connection_id, connection_id))
    return [{**dict(row), "allow_fix_result": bool(row["allow_fix_result"]), "is_owner": bool(row["is_owner"])}
            for row in rows]


@router.get("/api/mcp-connections")
def connections(request: Request, user=Depends(auth.staff)):
    with db.reading() as con:
        con.execute("BEGIN")
        role = auth.role_for(con, user["id"], db.project_id())
        if role not in STAFF_ROLES:
            raise HTTPException(403, "Team access required.")
        rows = connection_items(con, user["id"], role)
    return {"connections": rows, "endpoint": str(request.url_for("mcp_request"))}


@router.post("/api/mcp-connections", status_code=201)
def create_connection(payload: ConnectionInput, request: Request, user=Depends(auth.staff)):
    now = datetime.now(timezone.utc)
    created_at, expires_at = now.isoformat(), (now + timedelta(days=30)).isoformat()
    owner = (db.project_id(), user["id"])
    token = "qap_mcp_" + secrets.token_urlsafe(32)
    with auth.project_write(user, STAFF_ROLES) as con:
        role = auth.role_for(con, user["id"], db.project_id())
        if payload.allow_fix_result and role != "admin":
            raise HTTPException(403, "A project administrator must grant fix result permission.")
        con.execute("DELETE FROM mcp_connections WHERE project_id=? AND user_id=? AND expires_at<=?",
                    (*owner, created_at))
        count = con.execute("SELECT count(*) FROM mcp_connections WHERE project_id=? AND user_id=?",
                            owner).fetchone()[0]
        if count >= 20:
            raise HTTPException(409, "Revoke an existing connection before creating another.")
        connection_id = con.execute("""INSERT INTO mcp_connections
            (project_id,user_id,label,token_hash,created_at,expires_at,allow_fix_result) VALUES(?,?,?,?,?,?,?)""",
            (*owner, payload.label, hashlib.sha256(token.encode()).hexdigest(), created_at, expires_at,
             payload.allow_fix_result)).lastrowid
        connection = connection_items(con, user["id"], role, connection_id)[0]
    return {"connection": connection, "token": token, "endpoint": str(request.url_for("mcp_request"))}


@router.patch("/api/mcp-connections/{connection_id}")
def set_connection_permission(connection_id: Annotated[int, Path(ge=1, le=MAX_ID)],
                              payload: ConnectionPermission, user=Depends(auth.admin)):
    project_id = db.project_id()
    with auth.project_write(user, ("admin",)) as con:
        now = db.now()
        target = con.execute("""SELECT user_id FROM mcp_connections
            WHERE id=? AND project_id=? AND expires_at>?""", (connection_id, project_id, now)).fetchone()
        if target is None:
            raise HTTPException(404, "Connection not found.")
        if payload.allow_fix_result and auth.role_for(con, target["user_id"], project_id) not in STAFF_ROLES:
            raise HTTPException(409, "The connection owner needs project team access.")
        con.execute("UPDATE mcp_connections SET allow_fix_result=? WHERE id=?",
                    (payload.allow_fix_result, connection_id))
        connection = connection_items(con, user["id"], "admin", connection_id, now)[0]
    return {"connection": connection}


@router.delete("/api/mcp-connections/{connection_id}", status_code=204)
def revoke_connection(connection_id: Annotated[int, Path(ge=1, le=MAX_ID)], user=Depends(auth.staff)):
    with auth.project_write(user, STAFF_ROLES) as con:
        deleted = con.execute("DELETE FROM mcp_connections WHERE id=? AND project_id=? AND user_id=?",
                              (connection_id, db.project_id(), user["id"]))
        if not deleted.rowcount:
            raise HTTPException(404, "Connection not found.")
    return Response(status_code=204)


def authenticate(con, request):
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    row = None
    if scheme.lower() == "bearer" and TOKEN_PATTERN.fullmatch(token):
        row = con.execute("""SELECT id,project_id,user_id,label,allow_fix_result
            FROM mcp_connections WHERE token_hash=? AND expires_at>?""",
            (hashlib.sha256(token.encode()).hexdigest(), db.now())).fetchone()
    if row is None or auth.role_for(con, row["user_id"], row["project_id"]) not in STAFF_ROLES:
        raise HTTPException(401, "Valid QA Pilot project connection required.",
                            headers={"WWW-Authenticate": 'Bearer realm="QA Pilot"'})
    return row


RecordID = Annotated[int, Field(strict=True, ge=1, le=MAX_ID)]


class TicketInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket_id: RecordID = Field(description="Numeric ID from the QA ticket number, e.g. 123 for QA-123.")


class EvidenceInput(TicketInput):
    kind: Literal["report_photo", "browser_screenshot"]
    evidence_id: RecordID


class FixResultInput(TicketInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    ticket_version: RecordID = Field(description="Current ticket_version from get_ticket.")
    summary: str = Field(min_length=1, max_length=2000, description="What was changed to fix the issue.")
    tests: str = Field(min_length=1, max_length=2000, description="Tests performed and their actual results.")
    build_version: str = Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f]+$",
                               description="Build or version available for retest.")
    pr_url: Optional[str] = Field(default=None, min_length=1, max_length=2048, description="Optional HTTPS pull request URL.")


WRITE_TOOL = "submit_fix_result"
TOOLS = {
    "get_ticket": (TicketInput, "Read a QA Pilot ticket with its reports, recorded reproduction and available image evidence."),
    "get_ticket_evidence": (EvidenceInput, "Retrieve one authorized screenshot or report photo using the evidence ID and kind listed by get_ticket."),
    WRITE_TOOL: (FixResultInput, "Submit the fix summary, test results and candidate build for a Fixing ticket, when the user requests it. QA Pilot retests separately."),
}


def text_content(text):
    return {"type": "text", "text": text}


def ticket_contents(con, args, connection, base_url, ticket_handoff):
    snapshot = ticket_handoff(con, args.ticket_id, connection["user_id"], base_url, external=True)
    prompt = TOKEN_PATTERN.sub("[REDACTED]", snapshot["prompt"])
    if len(prompt) > MAX_PROMPT:
        prompt = prompt[:MAX_PROMPT] + "\n\nTicket text was truncated. Open QA Pilot for the full report."
    rows = con.execute("""SELECT 'report_photo' AS kind,p.id AS evidence_id,
                NULL AS run_id, f.created_at AS recorded_at
            FROM photos p JOIN feedback f ON p.feedback_id=f.id WHERE f.ticket_id=? AND f.project_id=?
            UNION ALL
            SELECT 'browser_screenshot',s.id,r.id,r.created_at
            FROM browser_screenshots s JOIN browser_runs r ON s.run_id=r.id
            JOIN tickets t ON r.ticket_id=t.id WHERE t.id=? AND t.project_id=?
            ORDER BY recorded_at DESC,evidence_id DESC LIMIT 31""",
        (args.ticket_id, db.project_id(), args.ticket_id, db.project_id())).fetchall()
    evidence = ["Image evidence for QA-" + str(args.ticket_id)]
    for row in rows[:30]:
        label = f", browser run {row['run_id']}" if row["run_id"] is not None else ""
        evidence.append(f"- kind={row['kind']}, evidence_id={row['evidence_id']}{label}")
    if not rows:
        evidence.append("No images recorded.")
    if len(rows) > 30:
        evidence.append("The 30 newest images are listed. Open QA Pilot to view older evidence.")
    metadata = {"ticket_id": args.ticket_id, "ticket_version": snapshot["version"], "status": snapshot["status"]}
    header = f"QA-{args.ticket_id} · status: {metadata['status']} · ticket_version: {metadata['ticket_version']}"
    return {"content": [text_content(header + "\n\n" + prompt), text_content("\n".join(evidence))],
            "structuredContent": metadata}


def evidence_contents(con, args):
    if args.kind == "report_photo":
        source = """photos e JOIN feedback f ON e.feedback_id=f.id
                    JOIN tickets t ON f.ticket_id=t.id AND f.project_id=t.project_id"""
        mime = "e.mime"
    else:
        source = """browser_screenshots e JOIN browser_runs r ON e.run_id=r.id
                    JOIN tickets t ON r.ticket_id=t.id"""
        mime = "'image/png'"
    # Only include the BLOB after the matching evidence passes the size bound.
    row = con.execute(f"""SELECT {mime} AS mime,length(e.content) AS size,
                CASE WHEN length(e.content)<=? THEN e.content END AS content
            FROM {source} WHERE e.id=? AND t.id=? AND t.project_id=? AND t.archived=0""",
        (MAX_EVIDENCE, args.evidence_id, args.ticket_id, db.project_id())).fetchone()
    if row is None:
        raise HTTPException(404, "Evidence not found for this ticket.")
    if row["size"] > MAX_EVIDENCE:
        raise HTTPException(413, "This image exceeds the MCP size limit. Open QA Pilot to view it.")
    if row["mime"] not in ("image/jpeg", "image/png"):
        raise HTTPException(422, "This evidence is not a supported image.")
    return [{"type": "image", "mimeType": row["mime"],
             "data": base64.b64encode(row["content"]).decode("ascii")}]


def fix_result_response(ticket, args, submitted_version, duplicate):
    message = (f"Fix result for QA-{args.ticket_id} was already recorded." if duplicate else
               f"Fix result for QA-{args.ticket_id} recorded. Ask QA to run a retest on the reported build.")
    return {"content": [text_content(message)], "structuredContent": {
        "ticket_id": args.ticket_id, "ticket_version": ticket["version"] if duplicate else submitted_version,
        "submitted_ticket_version": submitted_version, "status": ticket["status"],
        "build_version": args.build_version, "duplicate": duplicate}}


def submit_fix_result(request, args):
    with db.transaction() as con:
        connection = authenticate(con, request)
        if not connection["allow_fix_result"]:
            raise HTTPException(403, "A project administrator must grant permission to submit fix results.")
        project_id = connection["project_id"]
        ticket = con.execute("""SELECT status,version FROM tickets
            WHERE id=? AND project_id=? AND archived=0""", (args.ticket_id, project_id)).fetchone()
        if ticket is None:
            raise HTTPException(404, "Ticket not found.")
        submission = args.model_dump()
        if args.pr_url is not None:
            try:
                submission["pr_url"] = browser_config.validate_url(args.pr_url)
            except HTTPException:
                raise HTTPException(422, "Enter an HTTPS pull request URL without credentials.") from None
            if not submission["pr_url"].startswith("https://"):
                raise HTTPException(422, "Enter an HTTPS pull request URL without credentials.")
        payload_hash = hashlib.sha256(json.dumps(submission, sort_keys=True).encode()).hexdigest()
        if ticket["version"] != args.ticket_version:
            duplicate = con.execute("""SELECT 1 FROM events WHERE ticket_id=? AND kind='ai_fix_result'
                AND json_extract(data,'$.connection_id')=? AND json_extract(data,'$.ticket_version')=?
                AND json_extract(data,'$.payload_hash')=? LIMIT 1""",
                (args.ticket_id, connection["id"], args.ticket_version, payload_hash)).fetchone()
            if duplicate:
                return fix_result_response(ticket, args, args.ticket_version + 1, duplicate=True)
            raise HTTPException(409, "This ticket changed. Read it again before submitting the fix result.")
        if ticket["status"] != "Fixing":
            raise HTTPException(409, "Fix results require a Fixing ticket. Ask your team to start fixing it in QA Pilot.")
        if con.execute("""SELECT 1 FROM browser_runs WHERE ticket_id=? AND mode='retest'
                AND status IN ('queued','running') LIMIT 1""", (args.ticket_id,)).fetchone():
            raise HTTPException(409, "Wait for the active retest to finish before submitting a new fix result.")
        with db.project_scope(project_id):
            credentials = codex_reviews.project_credentials(con, project_id)
        clean = codex_reviews.sanitize({**submission, "connection_label": connection["label"]}, credentials)
        if clean["build_version"] != args.build_version or clean["pr_url"] != submission["pr_url"]:
            raise HTTPException(422, "Remove sensitive values from the build label or pull request URL.")
        db.event(con, args.ticket_id, connection["user_id"], "AI fix result submitted", "ai_fix_result",
                 {**clean, "connection_id": connection["id"], "payload_hash": payload_hash})
        db.bump(con, args.ticket_id)
        return fix_result_response(ticket, args, args.ticket_version + 1, duplicate=False)


def rpc_error(rpc_id, code, message, status=200, data=None):
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return JSONResponse({"jsonrpc": "2.0", "id": rpc_id, "error": error}, status_code=status)


def modern_header_matches(request, method, params, version):
    if (request.headers.get("mcp-method") != method or
            request.headers.get("mcp-protocol-version") != version):
        return False
    if method == "tools/call":
        name = request.headers.get("mcp-name")
        if name and name.startswith("=?base64?") and name.endswith("?="):
            try:
                name = base64.b64decode(name[9:-2], validate=True).decode("utf-8")
            except (ValueError, UnicodeError):
                return False
        return isinstance(name, str) and name == params.get("name")
    return True


def dispatch(request, message, ticket_handoff):
    with db.reading() as con:
        con.execute("BEGIN")
        connection = authenticate(con, request)
        if message is None and request.method != "POST":
            return Response(status_code=405, headers={"Allow": "POST"})
        if not isinstance(message, dict):
            return rpc_error(None, -32600, "Invalid request", 400)
        method, rpc_id = message.get("method"), message.get("id")
        if (message.get("jsonrpc") != "2.0" or not isinstance(method, str)
                or ("id" in message and type(rpc_id) not in (str, int))):
            return rpc_error(None, -32600, "Invalid request", 400)
        params = message.get("params", {})
        if not isinstance(params, dict):
            return rpc_error(rpc_id, -32602, "Invalid params", 400)
        version = request.headers.get("mcp-protocol-version")
        meta = params.get("_meta")
        modern = (version == MODERN_VERSION or request.headers.get("mcp-method") is not None
                  or (isinstance(meta, dict) and PROTOCOL_META in meta))
        if modern and (not isinstance(meta, dict) or not isinstance(meta.get(PROTOCOL_META), str)
                       or not modern_header_matches(request, method, params, meta[PROTOCOL_META])):
            return rpc_error(rpc_id, -32020, "MCP metadata header mismatch", 400)
        if modern and version != MODERN_VERSION:
            return rpc_error(rpc_id, -32022, "Unsupported protocol version", 400,
                             {"requested": version, "supported": list(VERSIONS)})
        if not modern and version and version not in LEGACY_VERSIONS:
            return rpc_error(rpc_id, -32600, "Unsupported MCP protocol version", 400)
        if "id" not in message:
            return Response(status_code=202)
        if method == "initialize" and not modern:
            preferred = params.get("protocolVersion")
            if not isinstance(preferred, str):
                return rpc_error(rpc_id, -32602, "protocolVersion is required", 400)
            result = {"serverInfo": SERVER_INFO, "capabilities": CAPABILITIES,
                      "protocolVersion": preferred if preferred in LEGACY_VERSIONS else LEGACY_VERSIONS[0]}
        elif method == "server/discover" and modern:
            result = {"supportedVersions": list(VERSIONS), "capabilities": CAPABILITIES,
                      "_meta": {"io.modelcontextprotocol/serverInfo": SERVER_INFO},
                      "instructions": "Read QA Pilot tickets and evidence for the authorized project."}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [{"name": name, "description": description,
                                 "inputSchema": model.model_json_schema(),
                                 "annotations": {"readOnlyHint": name != WRITE_TOOL, "openWorldHint": False,
                                                 **({"destructiveHint": False, "idempotentHint": True}
                                                    if name == WRITE_TOOL else {})}}
                                for name, (model, description) in TOOLS.items()
                                if name != WRITE_TOOL or connection["allow_fix_result"]]}
        elif method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in TOOLS:
                return rpc_error(rpc_id, -32602, "Unknown tool")
            try:
                args = TOOLS[name][0].model_validate(params.get("arguments", {}))
            except ValidationError:
                return rpc_error(rpc_id, -32602, "Invalid tool arguments. Refer to tools/list for the input schema.")
            try:
                if name == WRITE_TOOL:
                    if not connection["allow_fix_result"]:
                        raise HTTPException(403, "A project administrator must grant permission to submit fix results.")
                    con.rollback()  # Release the read snapshot before acquiring the write lock.
                    result = submit_fix_result(request, args)
                else:
                    with db.project_scope(connection["project_id"]):
                        if name == "get_ticket":
                            result = ticket_contents(con, args, connection, str(request.base_url), ticket_handoff)
                        else:
                            result = {"content": evidence_contents(con, args)}
            except HTTPException as exc:
                message = exc.detail if exc.status_code < 500 else "QA Pilot could not complete the tool request."
                result = {"isError": True, "content": [text_content(message)]}
        else:
            return rpc_error(rpc_id, -32601, "Method not found", 404 if modern else 200)
        if modern:
            result["resultType"] = "complete"
        return JSONResponse({"jsonrpc": "2.0", "id": rpc_id, "result": result})


async def handle(request, ticket_handoff):
    origin = request.headers.get("origin")
    if origin is not None:
        same_origin = origin == str(request.base_url).rstrip("/")
        trusted_origin = (request.base_url.hostname in {"localhost", "127.0.0.1", "::1"}
                          or origin == os.getenv("QA_MCP_PUBLIC_ORIGIN", "").rstrip("/"))
        if not same_origin or not trusted_origin:
            raise HTTPException(403, "This request origin is not allowed.")
    message = None
    if request.method == "POST":
        if len(await request.body()) > MAX_REQUEST_BYTES:
            return rpc_error(None, -32600, "MCP request exceeds 96 KB", 413)
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            return rpc_error(None, -32600, "Use application/json", 415)
        try:
            message = await request.json()
        except (ValueError, RecursionError):
            return rpc_error(None, -32700, "Invalid JSON", 400)
    return await run_in_threadpool(dispatch, request, message, ticket_handoff)
